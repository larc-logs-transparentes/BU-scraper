"""Ciclo de vida da coleta, progresso, verificação de integridade e status somente leitura."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import time
from pathlib import Path

from pymongo import UpdateOne
from pymongo.errors import PyMongoError

from .collector import Collector, decode_metadata
from .models import DownloadError, Filters, Settings
from .network import HTTPClient, finish_io
from .store import Store, output_lock, utc_now

LOG = logging.getLogger(__name__)


async def report_progress(collector: Collector):
    started = time.monotonic()
    while True:
        await asyncio.sleep(5)
        elapsed = max(0.001, time.monotonic() - started)
        client = collector.client
        LOG.info(
            "Etapa=%s requisições=%d auxiliares=%d baixados=%d pulados=%d erros=%d "
            "recebido=%.1f MiB média=%.2f MiB/s",
            collector.stage,
            client.requests,
            collector.auxiliaries,
            collector.completed,
            collector.skipped,
            collector.errors,
            client.bytes_received / 1024**2,
            client.bytes_received / 1024**2 / elapsed,
        )


async def download(settings: Settings, filters: Filters) -> tuple[dict, int]:
    with output_lock(settings.output):
        async with Store(settings) as store, HTTPClient(settings) as client:
            collector = Collector(settings, filters, store, client)
            runs = store.collection("runs")
            # Execuções anteriores sem fechamento foram encerradas abruptamente.
            await runs.update_many(
                {"status": "em_execucao"},
                {"$set": {"status": "interrompida", "fim": utc_now()}},
            )
            await runs.insert_one(
                {
                    "_id": collector.run_id,
                    "inicio": utc_now(),
                    "status": "em_execucao",
                    "pleito": settings.poll,
                    "tipos": sorted(settings.types),
                    "filtros": collector.run_filters(),
                }
            )
            progress = asyncio.create_task(report_progress(collector))
            status = "falhou"
            details: dict = {}
            try:
                await collector.discover()
                await collector.collect()
                details = await store.summary(filters)
                unpublished = details["secoes"].get("nao_publicado", 0)
                details.update(
                    {
                        "execucao": collector.run_id,
                        "pleito": settings.poll,
                        "erros": collector.errors,
                        "requisicoes": client.requests,
                        "bytes_recebidos": client.bytes_received,
                        "arquivos_baixados": collector.completed,
                        "arquivos_pulados": collector.skipped,
                        "filtros": collector.run_filters(),
                        "concorrencia": settings.concurrency,
                        "limite_taxa": settings.rate_limit,
                    }
                )
                status = "falhou" if collector.errors else "parcial" if unpublished else "completa"
                return details, 1 if collector.errors else 0
            except asyncio.CancelledError:
                status = "interrompida"
                details["erro"] = "Interrompida; os arquivos concluídos serão reaproveitados"
                raise
            except BaseException as error:
                details["erro"] = str(error)
                raise
            finally:
                progress.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await progress
                try:
                    await asyncio.shield(
                        runs.update_one(
                            {"_id": collector.run_id},
                            {"$set": {"fim": utc_now(), "status": status, "detalhes": details}},
                        )
                    )
                except Exception as error:
                    LOG.error("Não foi possível fechar o registro da execução: %s", error)


def file_digest(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


async def verify(settings: Settings, filters: Filters) -> tuple[dict, int]:
    """Confere tamanho e SHA-256 dos arquivos; os inválidos são refeitos no próximo download."""
    output = settings.output
    with output_lock(output):
        async with Store(settings) as store:
            counts = {
                "verificados": 0,
                "ausentes": 0,
                "corrompidos": 0,
                "sem_sha256": 0,
                "erros": 0,
            }
            started = time.monotonic()
            query = {**filters.query(), "hash": {"$exists": True}}
            async for doc in store.iterate("files", query):
                if not doc.get("sha256"):
                    counts["sem_sha256"] += 1
                    continue
                path = output / doc["caminho_relativo"]
                error = None
                try:
                    size, sha256 = await finish_io(file_digest, path)
                    if size != doc["tamanho"] or sha256 != doc["sha256"]:
                        counts["corrompidos"] += 1
                        error = "Tamanho ou SHA-256 local difere do download registrado"
                except FileNotFoundError:
                    counts["ausentes"] += 1
                    error = "Arquivo local ausente"
                except OSError as exc:
                    counts["erros"] += 1
                    error = str(exc)
                    LOG.error("Não foi possível verificar %s: %s", path, exc)
                if error:
                    await store.write(
                        "files",
                        [
                            UpdateOne(
                                {"_id": doc["_id"]},
                                {"$set": {"invalido": True, "ultimo_erro": error}},
                            )
                        ],
                    )
                elif doc.get("invalido"):
                    await store.write(
                        "files",
                        [
                            UpdateOne(
                                {"_id": doc["_id"]},
                                {"$unset": {"invalido": "", "ultimo_erro": ""}},
                            )
                        ],
                    )
                counts["verificados"] += 1
                if time.monotonic() - started >= 5:
                    LOG.info("Progresso da verificação: %s", counts)
                    started = time.monotonic()
            problems = (
                counts["ausentes"]
                or counts["corrompidos"]
                or counts["sem_sha256"]
                or counts["erros"]
            )
            return counts, int(bool(problems))


async def status(settings: Settings, filters: Filters) -> dict:
    # Somente leitura: não cria índices nem exige o lock exclusivo de escrita.
    async with Store(settings, readonly=True) as store:
        summary = await store.summary(filters)
        latest = await store.find("runs", {}, {"detalhes": 0})
        latest.sort(key=lambda run: run.get("inicio") or 0, reverse=True)
        summary["ultima_execucao"] = latest[0] if latest else None
        return summary


async def polls(settings: Settings) -> list[dict]:
    """Lista os pleitos publicados em ele-c.json."""
    async with HTTPClient(settings) as client:
        url = f"{settings.base_url.rstrip('/')}/oficial/comum/config/ele-c.json"
        response = await client.get(url)
        assert response.body is not None
        config = decode_metadata(response.body, url)
    return [
        {
            "pleito": str(p["cd"]),
            "ciclo": p.get("c"),
            "data": p.get("dt"),
            "eleicoes": [str(e["cd"]) for e in p.get("e", [])],
        }
        for p in config.get("pl", [])
    ]


def describe_exception(error: BaseException) -> list[str]:
    if isinstance(error, BaseExceptionGroup):
        return [message for inner in error.exceptions for message in describe_exception(inner)]
    if isinstance(error, OSError) and error.errno == 28:
        return ["Sem espaço em disco. Libere espaço e reexecute para retomar o trabalho."]
    if isinstance(error, PyMongoError):
        return [f"Erro do MongoDB: {error}"]
    if isinstance(error, DownloadError):
        return [str(error)]
    return [str(error) or type(error).__name__]
