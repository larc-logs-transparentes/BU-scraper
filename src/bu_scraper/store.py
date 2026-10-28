"""Catálogo no MongoDB com um único escritor em lote e leitores assíncronos.

Coleções do banco ``bu`` (``<sessao>`` é o nome informado em ``--dir``):

- ``<sessao>``: arquivos completos, no formato histórico (``arquivo``, ``path``, ``url``,
  ``timestamp``, ``status``) mais os campos de localização e integridade.
- ``<sessao>_secoes``: estado de cada seção (aux publicado, falha, agregada).
- ``<sessao>_metadados``: documentos JSON de origem, com ETag para requisições condicionais.
- ``<sessao>_execucoes``: histórico das execuções.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
from collections.abc import AsyncIterator, Iterable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from pymongo import ASCENDING, AsyncMongoClient
from pymongo.errors import PyMongoError

from .models import DownloadError, Filters, Settings

LOTE_MAXIMO = 256


def utc_now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


@contextmanager
def output_lock(output: Path):
    """Usa um lock consultivo que o sistema operacional libera mesmo após encerramento abrupto."""
    output.mkdir(parents=True, exist_ok=True)
    with (output / ".bu-scraper.lock").open("a+") as stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise DownloadError(f"Outro processo está usando o diretório {output}") from error
        try:
            stream.seek(0)
            stream.truncate()
            stream.write(str(os.getpid()))
            stream.flush()
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


class Store:
    def __init__(self, settings: Settings, readonly: bool = False):
        self.settings = settings
        self.readonly = readonly
        session = settings.session
        self.names = {
            "files": session,
            "sections": f"{session}_secoes",
            "metadata": f"{session}_metadados",
            "runs": f"{session}_execucoes",
        }
        self.client: AsyncMongoClient | None = None
        self.db = None
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=1024)
        self.writer: asyncio.Task | None = None
        self.failure: BaseException | None = None

    def collection(self, name: str):
        assert self.db is not None
        return self.db[self.names[name]]

    async def __aenter__(self):
        self.client = AsyncMongoClient(self.settings.mongo_uri, serverSelectionTimeoutMS=5000)
        self.db = self.client[self.settings.mongo_db]
        try:
            await self.client.admin.command("ping")
            if not self.readonly:
                await self._indexes()
        except PyMongoError as error:
            await self.client.close()
            raise DownloadError(
                f"Não foi possível usar o MongoDB em {self.settings.mongo_uri}: {error}"
            ) from error
        if not self.readonly:
            self.writer = asyncio.create_task(self._writer())
        return self

    async def __aexit__(self, *_):
        if self.writer:
            await self.queue.put(None)
            await self.writer
        if self.client:
            await self.client.close()

    async def _indexes(self):
        # O índice único é parcial para conviver com documentos históricos, sem 'hash'.
        await self.collection("files").create_index(
            [
                ("uf", ASCENDING),
                ("municipio", ASCENDING),
                ("zona", ASCENDING),
                ("secao", ASCENDING),
                ("hash", ASCENDING),
                ("arquivo", ASCENDING),
            ],
            unique=True,
            partialFilterExpression={"hash": {"$exists": True}},
            name="arquivo_unico",
        )
        await self.collection("files").create_index([("timestamp", ASCENDING)])
        await self.collection("sections").create_index(
            [
                ("uf", ASCENDING),
                ("municipio", ASCENDING),
                ("zona", ASCENDING),
                ("secao", ASCENDING),
            ],
            unique=True,
            name="secao_unica",
        )
        await self.collection("metadata").create_index([("url", ASCENDING)], unique=True)

    async def write(self, collection: str, operations: Iterable):
        """Enfileira operações de escrita (UpdateOne, DeleteOne...) e espera o commit do lote."""
        operations = list(operations)
        if not operations:
            return
        if self.failure:
            raise self.failure
        future = asyncio.get_running_loop().create_future()
        await self.queue.put((collection, operations, future))
        await asyncio.shield(future)

    async def _writer(self):
        stopping = False
        while not stopping:
            first = await self.queue.get()
            if first is None:
                break
            batch = [first]
            await asyncio.sleep(0)
            while len(batch) < LOTE_MAXIMO and not self.queue.empty():
                item = self.queue.get_nowait()
                if item is None:
                    stopping = True
                    break
                batch.append(item)
            try:
                if self.failure:
                    raise self.failure
                grouped: dict[str, list] = {}
                for name, operations, _ in batch:
                    grouped.setdefault(name, []).extend(operations)
                for name, operations in grouped.items():
                    await self.collection(name).bulk_write(operations, ordered=True)
            except Exception as error:
                self.failure = error
                for *_, future in batch:
                    if not future.done():
                        future.set_exception(error)
            else:
                for *_, future in batch:
                    if not future.done():
                        future.set_result(None)

    async def find_one(self, collection: str, query: dict) -> dict | None:
        return await self.collection(collection).find_one(query)

    async def find(self, collection: str, query: dict, projection: dict | None = None) -> list:
        return await self.collection(collection).find(query, projection).to_list()

    async def iterate(
        self, collection: str, query: dict, projection: dict | None = None
    ) -> AsyncIterator[dict]:
        cursor = self.collection(collection).find(query, projection, batch_size=512)
        async for document in cursor:
            yield document

    async def count(self, collection: str, query: dict | None = None) -> int:
        return await self.collection(collection).count_documents(query or {})

    async def summary(self, filters: Filters | None = None) -> dict:
        query = filters.query() if filters else {}
        sections = self.collection("sections")
        files = self.collection("files")
        cursor = await sections.aggregate(
            [{"$match": query}, {"$group": {"_id": "$aux_status", "total": {"$sum": 1}}}]
        )
        by_status = await cursor.to_list()
        cursor = await files.aggregate(
            [
                {"$match": {**query, "hash": {"$exists": True}}},
                {
                    "$group": {
                        "_id": "$tipo",
                        "arquivos": {"$sum": 1},
                        "bytes": {"$sum": "$tamanho"},
                        "invalidos": {"$sum": {"$cond": [{"$eq": ["$invalido", True]}, 1, 0]}},
                    }
                },
            ]
        )
        by_type = await cursor.to_list()
        return {
            "secoes": {row["_id"]: row["total"] for row in by_status},
            "arquivos": {
                row["_id"]: {
                    "total": row["arquivos"],
                    "bytes": row["bytes"],
                    "invalidos": row["invalidos"],
                }
                for row in by_type
            },
        }
