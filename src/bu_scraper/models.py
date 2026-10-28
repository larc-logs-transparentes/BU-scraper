"""Identificadores de pleito, validação de entrada e helpers de pipeline limitado."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterable, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

TIPOS_PADRAO = frozenset({"bu", "busa"})
TIPOS_CONHECIDOS = frozenset({"bu", "busa", "rdv", "log", "vota"})


class DownloadError(Exception):
    """Erro de coleta ou de entrada, com mensagem acionável."""


class CircuitOpen(DownloadError):
    """Interrompe as requisições depois de uma sequência potencialmente perigosa de erros."""


def is_official_metadata(data: object) -> bool:
    """O TSE publica a fase oficial tanto como 'o' quanto como 'O'."""
    return isinstance(data, dict) and data.get("f") in ("o", "O")


def padded(value: str, width: int) -> str:
    if not re.fullmatch(r"[0-9]{1," + str(width) + r"}", str(value)):
        raise DownloadError(f"Esperado código numérico com no máximo {width} dígitos: {value!r}")
    return str(value).zfill(width)


def safe_component(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}", value):
        raise DownloadError(f"Componente de URL ou caminho inseguro: {value!r}")
    return value


def state_code(value: str) -> str:
    value = value.lower()
    if not re.fullmatch(r"[a-z]{2}", value) or value == "br":
        raise DownloadError(f"Código de UF inválido: {value!r}")
    return value


def session_name(value: str) -> str:
    """Nome da sessão: identifica o conjunto de BUs no catálogo e a pasta em disco."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value or ""):
        raise DownloadError(
            "O nome da sessão deve ter até 64 caracteres (letras, números, '_' ou '-')"
        )
    return value


def parse_types(value: str) -> frozenset[str]:
    tipos = frozenset(t.strip().lower() for t in value.split(",") if t.strip())
    if not tipos or not tipos <= TIPOS_CONHECIDOS:
        raise DownloadError(
            f"Tipos inválidos: {sorted(tipos - TIPOS_CONHECIDOS) or value!r}. "
            f"Use: {', '.join(sorted(TIPOS_CONHECIDOS))}"
        )
    return tipos


@dataclass(frozen=True)
class Filters:
    states: tuple[str, ...] = ()
    municipality: str | None = None
    zone: str | None = None
    section: str | None = None

    def matches_state(self, value: str) -> bool:
        return not self.states or value in self.states

    def matches(self, state: str, municipality: str, zone: str, section: str) -> bool:
        return (
            self.matches_state(state)
            and (self.municipality is None or municipality == self.municipality)
            and (self.zone is None or zone == self.zone)
            and (self.section is None or section == self.section)
        )

    def sql(self, prefix: str = "") -> tuple[str, tuple]:
        """Cláusula WHERE (sem a palavra WHERE) sobre as colunas uf, municipio, zona e secao."""
        clauses: list[str] = []
        params: list[str] = []
        if self.states:
            clauses.append(f"{prefix}uf IN ({','.join('?' for _ in self.states)})")
            params.extend(self.states)
        for column, value in (
            ("municipio", self.municipality),
            ("zona", self.zone),
            ("secao", self.section),
        ):
            if value is not None:
                clauses.append(f"{prefix}{column} = ?")
                params.append(value)
        return " AND ".join(clauses) or "1=1", tuple(params)


@dataclass(frozen=True)
class Settings:
    output: Path
    session: str
    poll: str
    types: frozenset[str] = TIPOS_PADRAO
    concurrency: int = 64
    rate_limit: float = 80
    base_url: str = "https://resultados.tse.jus.br"
    retries: int = 5
    timeout: float = 120

    @property
    def database(self) -> Path:
        return self.output / "catalogo.sqlite3"

    def __post_init__(self):
        session_name(self.session)
        if not re.fullmatch(r"[0-9]{1,6}", self.poll):
            raise DownloadError("O pleito deve ser numérico (use o comando 'pleitos' para listar)")
        if not 1 <= self.concurrency <= 1024:
            raise DownloadError("A concorrência deve estar entre 1 e 1024")
        if not 0 < self.rate_limit <= 100:
            raise DownloadError("O limite de taxa deve ser maior que zero e no máximo 100 req/s")
        if self.timeout <= 0 or self.retries < 0:
            raise DownloadError("Timeout deve ser positivo e tentativas não podem ser negativas")
        parsed = urlsplit(self.base_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.query
            or parsed.fragment
        ):
            raise DownloadError("A URL base deve ser HTTP(S), sem query nem fragmento")


class Templates:
    """Resolve os diretórios publicados em ele-c.json para um pleito qualquer."""

    def __init__(self, base_url: str, config: dict, poll: str):
        if not is_official_metadata(config):
            raise DownloadError("A configuração de eleições não é da fase oficial")
        polls = [p for p in config.get("pl", []) if str(p.get("cd")) == poll]
        if len(polls) != 1:
            disponiveis = [str(p.get("cd")) for p in config.get("pl", [])]
            raise DownloadError(f"Pleito {poll} não encontrado. Disponíveis: {disponiveis}")
        self.poll = poll
        self.cycle = polls[0]["c"]
        self.date = polls[0].get("dt")
        self.elections = [str(e["cd"]) for e in polls[0].get("e", [])]
        self.base_url = base_url.rstrip("/")
        self.paths = {entry["tp"]: entry["dir"] for entry in config["arq"]}
        if not {"cm", "cs", "aux"} <= self.paths.keys():
            raise DownloadError("A configuração não traz os modelos de diretório cm, cs e aux")

    def directory(self, kind: str, **values: str) -> str:
        replacements = {
            "base": self.base_url,
            "ambiente": "oficial",
            "ciclo": self.cycle,
            "cd_pleito": self.poll,
            **values,
        }

        def replace(match):
            name = match.group(1)
            if name not in replacements:
                raise DownloadError(f"Variável de modelo ausente ou não suportada: {name}")
            return replacements[name]

        url = re.sub(r"<([^>]+)>", replace, self.paths[kind]).rstrip("/")
        parsed = urlsplit(url)
        base = urlsplit(self.base_url)
        if (
            parsed.scheme != base.scheme
            or parsed.netloc != base.netloc
            or parsed.query
            or parsed.fragment
            or not parsed.path.startswith(base.path.rstrip("/") + "/oficial/")
            or any(part in {".", ".."} or "%" in part for part in parsed.path.split("/"))
        ):
            raise DownloadError(f"Modelo de diretório inseguro: {url}")
        return url

    def auxiliary_url(self, state: str, municipality: str, zone: str, section: str) -> str:
        directory = self.directory(
            "aux", uf=state, municipio=municipality, zona=zone, secao=section
        )
        return (
            f"{directory}/p{self.poll.zfill(6)}-{state}-m{municipality}-z{zone}-s{section}-aux.json"
        )


def append_url(directory: str, *parts: str) -> str:
    return directory.rstrip("/") + "/" + "/".join(quote(safe_component(p)) for p in parts)


async def bounded_map[T](
    source: AsyncIterable[T], worker: Callable[[T], Awaitable[None]], concurrency: int
) -> None:
    """Limita tarefas em execução e trabalho enfileirado, mesmo com fontes muito grandes."""
    queue: asyncio.Queue = asyncio.Queue(maxsize=concurrency * 2)
    sentinel = object()

    async def produce():
        try:
            async for item in source:
                await queue.put(item)
            for _ in range(concurrency):
                await queue.put(sentinel)
        finally:
            close = getattr(source, "aclose", None)
            if close:
                await close()

    async def consume():
        while True:
            item = await queue.get()
            try:
                if item is sentinel:
                    return
                await worker(item)
            finally:
                queue.task_done()

    async with asyncio.TaskGroup() as group:
        group.create_task(produce())
        for _ in range(concurrency):
            group.create_task(consume())
