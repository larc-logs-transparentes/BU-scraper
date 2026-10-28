"""Descobre cm/cs/aux de um pleito e baixa os arquivos publicados, registrando no Mongo."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from pymongo import UpdateOne

from .models import (
    CircuitOpen,
    DownloadError,
    Filters,
    Settings,
    Templates,
    append_url,
    bounded_map,
    is_official_metadata,
    padded,
    safe_component,
    state_code,
)
from .network import HTTPClient, HTTPFailure
from .store import Store, utc_now

LOG = logging.getLogger(__name__)

# Usada só se nenhuma eleição do pleito publicar a lista de UFs (arquivo cm).
UFS_PADRAO = (
    "ac al am ap ba ce df es go ma mg ms mt pa pb pe pi pr rj rn ro rr rs sc se sp to zz".split()
)
LOTE_SECOES = 2000
ERROS_RECUPERAVEIS = (HTTPFailure, DownloadError, KeyError, TypeError, ValueError)


@dataclass
class Metadata:
    data: dict
    relative_path: str


def decode_metadata(body: bytes, url: str) -> dict:
    try:
        data = json.loads(body)
    except (ValueError, UnicodeError) as error:
        raise DownloadError(f"JSON de metadados inválido: {url}: {error}") from error
    if not is_official_metadata(data):
        phase = data.get("f") if isinstance(data, dict) else None
        raise DownloadError(
            f"Esperado JSON oficial (campo 'f' deve ser 'o' ou 'O'; recebido {phase!r}): {url}"
        )
    return data


def atomic_bytes(path: Path, body: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".part")
    try:
        with temporary.open("wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


async def atomic_save(path: Path, body: bytes):
    await asyncio.to_thread(atomic_bytes, path, body)


def parse_timestamp(date: str | None, time: str | None) -> datetime | None:
    """Data e hora de recebimento no TSE; ausentes ou malformadas viram None."""
    text = f"{date or ''} {time or ''}".strip()
    if not date or not time:
        return None
    try:
        return datetime.strptime(text, "%d/%m/%Y %H:%M:%S")
    except ValueError:
        return None


def section_key(section: dict) -> dict:
    return {key: section[key] for key in ("uf", "municipio", "zona", "secao")}


class Collector:
    def __init__(self, settings: Settings, filters: Filters, store: Store, client: HTTPClient):
        self.settings = settings
        self.filters = filters
        self.store = store
        self.client = client
        self.run_id = uuid.uuid4().hex
        self.templates: Templates | None = None
        self.errors = 0
        self.auxiliaries = 0
        self.completed = 0
        self.skipped = 0
        self.stage = "configuração"

    # --- metadados ---------------------------------------------------------------------------

    async def metadata(self, url: str) -> Metadata:
        cached = await self.store.find_one("metadata", {"url": url})
        body = None
        headers = {}
        if cached:
            try:
                body = await asyncio.to_thread(
                    (self.settings.output / cached["relative_path"]).read_bytes
                )
                if hashlib.sha256(body).hexdigest() != cached["sha256"]:
                    body = None
            except OSError:
                body = None
            if body is not None:
                if cached.get("etag"):
                    headers["If-None-Match"] = cached["etag"]
                if cached.get("last_modified"):
                    headers["If-Modified-Since"] = cached["last_modified"]
        response = await self.client.get(url, headers)
        if response.status == 304:
            if body is None or cached is None:
                raise DownloadError(f"HTTP 304 sem documento em cache válido: {url}")
            data = decode_metadata(body, url)
            await self.store.write(
                "metadata",
                [UpdateOne({"url": url}, {"$set": {"verificado_em": utc_now()}})],
            )
            return Metadata(data, cached["relative_path"])
        assert response.body is not None and response.sha256 is not None
        data = decode_metadata(response.body, url)
        parts = [safe_component(part) for part in urlsplit(url).path.split("/") if part]
        original = Path("metadata", *parts)
        relative = original.with_name(f"{original.stem}.{response.sha256}.json")
        saving = asyncio.create_task(atomic_save(self.settings.output / relative, response.body))
        try:
            await asyncio.shield(saving)
        except asyncio.CancelledError:
            await saving
            raise
        await self.store.write(
            "metadata",
            [
                UpdateOne(
                    {"url": url},
                    {
                        "$set": {
                            "relative_path": str(relative),
                            "sha256": response.sha256,
                            "etag": response.headers.get("etag"),
                            "last_modified": response.headers.get("last-modified"),
                            "verificado_em": utc_now(),
                        }
                    },
                    upsert=True,
                )
            ],
        )
        return Metadata(data, str(relative))

    # --- descoberta --------------------------------------------------------------------------

    async def discover(self):
        root = self.settings.base_url.rstrip("/")
        config = await self.metadata(f"{root}/oficial/comum/config/ele-c.json")
        self.templates = Templates(root, config.data, self.settings.poll)
        LOG.info(
            "Pleito %s (ciclo %s, %s); eleições: %s",
            self.settings.poll,
            self.templates.cycle,
            self.templates.date,
            ", ".join(self.templates.elections) or "nenhuma",
        )

    async def election_states(self, election: str) -> set[str]:
        assert self.templates is not None
        directory = self.templates.directory("cm", cd_eleicao=election)
        url = f"{directory}/mun-e{election.zfill(6)}-cm.json"
        states: set[str] = set()
        try:
            metadata = await self.metadata(url)
            for area in metadata.data["abr"]:
                if str(area["cd"]).lower() != "br":
                    states.add(state_code(area["cd"]))
        except HTTPFailure as error:
            if error.status == 404:
                LOG.debug("Eleição %s não publica lista de municípios: %s", election, url)
            else:
                self.errors += 1
                LOG.error("Falha ao ler a cobertura da eleição %s: %s", election, error)
        except ERROS_RECUPERAVEIS as error:
            if isinstance(error, CircuitOpen):
                raise
            self.errors += 1
            LOG.error("Cobertura inválida na eleição %s: %s", election, error)
        return states

    async def discover_states(self) -> list[str]:
        assert self.templates is not None
        # Com --uf as UFs já estão definidas: dispensa as requisições de cobertura (cm).
        if self.filters.states:
            return list(self.filters.states)
        results = await asyncio.gather(*(self.election_states(e) for e in self.templates.elections))
        states = set().union(*results)
        if not states:
            LOG.warning("Nenhuma eleição publicou a lista de UFs; usando a lista padrão")
            states = set(UFS_PADRAO)
        return sorted(states)

    async def sections(self) -> AsyncIterator[dict]:
        """Indexa as seções de cada UF e entrega as que têm aux publicado."""
        assert self.templates is not None
        self.stage = "seções"
        found = 0
        for state in await self.discover_states():
            directory = self.templates.directory("cs", uf=state)
            url = f"{directory}/{state}-p{self.settings.poll.zfill(6)}-cs.json"
            try:
                document = await self.metadata(url)
                async for section in self.index_sections(state, document.data):
                    found += 1
                    yield section
            except ERROS_RECUPERAVEIS as error:
                if isinstance(error, CircuitOpen):
                    raise
                if isinstance(error, HTTPFailure) and error.status == 404:
                    LOG.debug("Sem configuração de seções para %s (%s)", state, url)
                    continue
                self.errors += 1
                LOG.error("Configuração de seções falhou para %s: %s", state, error)
        self.stage = "arquivos"
        if not found and not self.errors:
            raise DownloadError(
                "Nenhuma seção publicada corresponde aos filtros na configuração atual"
            )

    async def index_sections(self, expected_state: str, data: dict) -> AsyncIterator[dict]:
        assert self.templates is not None
        if str(data.get("cdp")) != self.settings.poll:
            raise DownloadError(
                "A configuração de seções traz um identificador de pleito diferente"
            )
        operations: list[UpdateOne] = []
        for area in data["abr"]:
            state = state_code(area["cd"])
            if state != expected_state:
                raise DownloadError("A configuração de seções traz uma UF inesperada")
            for municipality in area["mu"]:
                code = padded(municipality["cd"], 5)
                if self.filters.municipality and code != self.filters.municipality:
                    continue
                for zone in municipality["zon"]:
                    zone_code = padded(zone["cd"], 4)
                    if self.filters.zone and zone_code != self.filters.zone:
                        continue
                    sections = {padded(s["ns"], 4): s for s in zone["sec"]}
                    if len(sections) != len(zone["sec"]):
                        raise DownloadError("A configuração traz números de seção duplicados")
                    selected = {
                        number
                        for number in sections
                        if self.filters.matches(state, code, zone_code, number)
                    }
                    for number in tuple(selected):
                        principal = padded(sections[number].get("nsp", number), 4)
                        if principal not in sections or sections[principal].get("nsp"):
                            raise DownloadError(
                                f"Seção principal inválida em {state}/{code}/{zone_code}/{number}"
                            )
                        selected.add(principal)
                    for number in sorted(selected):
                        section = sections[number]
                        principal = padded(section.get("nsp", number), 4)
                        aggregated = principal != number
                        available = bool(section.get("da") and section.get("ha"))
                        status = (
                            "agregada"
                            if aggregated
                            else "pendente"
                            if available
                            else "nao_publicado"
                        )
                        aux_url = (
                            None
                            if aggregated
                            else self.templates.auxiliary_url(state, code, zone_code, number)
                        )
                        record = {
                            "uf": state,
                            "municipio": code,
                            "zona": zone_code,
                            "secao": number,
                        }
                        operations.append(
                            UpdateOne(
                                record,
                                {
                                    "$set": {
                                        "pleito": self.settings.poll,
                                        "municipio_nome": municipality.get("nm"),
                                        "secao_principal": principal,
                                        "agregada": aggregated,
                                        "secoes_agregadas": [
                                            padded(n, 4) for n in section.get("nsa", [])
                                        ],
                                        "data_publicacao": section.get("da"),
                                        "hora_publicacao": section.get("ha"),
                                        "aux_url": aux_url,
                                        "aux_status": status,
                                        "execucao": self.run_id,
                                    }
                                },
                                upsert=True,
                            )
                        )
                        if len(operations) >= LOTE_SECOES:
                            await self.store.write("sections", operations)
                            operations = []
                        if status == "pendente":
                            yield {**record, "aux_url": aux_url}
        if operations:
            await self.store.write("sections", operations)

    # --- coleta ------------------------------------------------------------------------------

    async def collect(self):
        await bounded_map(self.sections(), self.collect_section, self.settings.concurrency)

    async def collect_section(self, section: dict):
        key = section_key(section)
        try:
            document = await self.metadata(section["aux_url"])
            files = self.list_files(section, document.data)
            existing = {
                (d.get("hash"), d.get("arquivo")): d
                for d in await self.store.find("files", {**key, "hash": {"$exists": True}})
            }
            failure = None
            for info in files:
                error = await self.collect_file(info, existing.get((info["hash"], info["arquivo"])))
                failure = failure or error
            update = {"aux_status": "falha" if failure else "disponivel", "ultimo_erro": failure}
            update.update(
                {"aux_idg": document.data.get("idg"), "situacao": document.data.get("st")}
            )
            await self.store.write("sections", [UpdateOne(key, {"$set": update})])
            self.auxiliaries += 1
        except ERROS_RECUPERAVEIS as error:
            self.errors += 1
            await self.store.write(
                "sections",
                [UpdateOne(key, {"$set": {"aux_status": "falha", "ultimo_erro": str(error)}})],
            )
            LOG.error("Auxiliar falhou: %s: %s", section["aux_url"], error)
            if isinstance(error, CircuitOpen):
                raise

    def list_files(self, section: dict, data: dict) -> list[dict]:
        base = section["aux_url"].rsplit("/", 1)[0]
        files = []
        for receipt in data["hashes"]:
            receipt_hash = safe_component(receipt["hash"])
            timestamp = parse_timestamp(receipt.get("dr"), receipt.get("hr"))
            for file in receipt["arq"]:
                if file["tp"] not in self.settings.types:
                    continue
                name = safe_component(file["nm"])
                relative = Path(
                    "BUs",
                    self.settings.session,
                    section["uf"],
                    section["municipio"],
                    section["zona"],
                    section["secao"],
                    receipt_hash,
                    name,
                )
                files.append(
                    {
                        **section_key(section),
                        "hash": receipt_hash,
                        "arquivo": name,
                        "tipo": file["tp"],
                        "url": append_url(base, receipt_hash, name),
                        "relative": relative,
                        "timestamp": timestamp,
                        "status": receipt.get("st"),
                    }
                )
        return files

    async def collect_file(self, info: dict, existing: dict | None) -> str | None:
        """Baixa um arquivo; devolve a mensagem de erro, ou None se concluído ou já presente."""
        path = self.settings.output / info["relative"]
        if existing and existing.get("sha256") and not existing.get("invalido"):
            try:
                size = await asyncio.to_thread(lambda: path.stat().st_size)
                if size == existing.get("tamanho"):
                    self.skipped += 1
                    return None
            except FileNotFoundError:
                pass
        try:
            response = await self.client.download(info["url"], path)
        except (HTTPFailure, CircuitOpen) as error:
            self.errors += 1
            LOG.error("Arquivo falhou: %s: %s", info["url"], error)
            if isinstance(error, CircuitOpen):
                raise
            return str(error)
        key = {k: info[k] for k in ("uf", "municipio", "zona", "secao", "hash", "arquivo")}
        await self.store.write(
            "files",
            [
                UpdateOne(
                    key,
                    {
                        "$set": {
                            "path": str(path),
                            "caminho_relativo": str(info["relative"]),
                            "url": info["url"],
                            "timestamp": info["timestamp"],
                            "status": info["status"],
                            "pleito": self.settings.poll,
                            "tipo": info["tipo"],
                            "tamanho": response.size,
                            "sha256": response.sha256,
                            "etag": response.headers.get("etag"),
                            "last_modified": response.headers.get("last-modified"),
                            "tentativas": response.attempts,
                            "baixado_em": utc_now(),
                        },
                        "$unset": {"invalido": ""},
                    },
                    upsert=True,
                )
            ],
        )
        self.completed += 1
        return None

    def run_filters(self) -> dict:
        return asdict(self.filters)
