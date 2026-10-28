"""Catálogo SQLite com um único escritor em lote e leitores paginados.

O arquivo ``catalogo.sqlite3`` fica no diretório de dados. Todas as tabelas levam a coluna
``sessao`` (o valor de ``--dir``), então várias sessões convivem no mesmo catálogo:

- ``arquivos``: arquivos completos, com localização, recebimento no TSE e integridade.
- ``secoes``: estado de cada seção (aux publicado, falha, agregada, não publicada).
- ``metadados``: documentos JSON de origem, com ETag para requisições condicionais.
- ``execucoes``: histórico das execuções.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import sqlite3
from collections.abc import AsyncIterator, Iterable
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from .models import DownloadError, Filters, Settings

LOTE_MAXIMO = 256

SCHEMA = """
CREATE TABLE IF NOT EXISTS execucoes (
    id TEXT PRIMARY KEY, sessao TEXT NOT NULL, inicio TEXT NOT NULL, fim TEXT,
    status TEXT NOT NULL, pleito TEXT NOT NULL, tipos TEXT NOT NULL, filtros TEXT NOT NULL,
    detalhes TEXT
);
CREATE TABLE IF NOT EXISTS metadados (
    url TEXT PRIMARY KEY, relative_path TEXT NOT NULL, sha256 TEXT NOT NULL,
    etag TEXT, last_modified TEXT, verificado_em TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS secoes (
    id INTEGER PRIMARY KEY, sessao TEXT NOT NULL, pleito TEXT NOT NULL,
    uf TEXT NOT NULL, municipio TEXT NOT NULL, zona TEXT NOT NULL, secao TEXT NOT NULL,
    municipio_nome TEXT, secao_principal TEXT NOT NULL, agregada INTEGER NOT NULL,
    secoes_agregadas TEXT NOT NULL, data_publicacao TEXT, hora_publicacao TEXT,
    aux_url TEXT, aux_status TEXT NOT NULL, aux_idg TEXT, situacao TEXT, ultimo_erro TEXT,
    execucao TEXT NOT NULL,
    UNIQUE (sessao, uf, municipio, zona, secao)
);
CREATE TABLE IF NOT EXISTS arquivos (
    id INTEGER PRIMARY KEY, sessao TEXT NOT NULL, pleito TEXT NOT NULL,
    uf TEXT NOT NULL, municipio TEXT NOT NULL, zona TEXT NOT NULL, secao TEXT NOT NULL,
    hash TEXT NOT NULL, arquivo TEXT NOT NULL, tipo TEXT NOT NULL, url TEXT NOT NULL,
    path TEXT NOT NULL, caminho_relativo TEXT NOT NULL,
    timestamp TEXT, status TEXT,
    tamanho INTEGER NOT NULL, sha256 TEXT NOT NULL, etag TEXT, last_modified TEXT,
    tentativas INTEGER NOT NULL DEFAULT 1, baixado_em TEXT NOT NULL,
    invalido INTEGER NOT NULL DEFAULT 0, ultimo_erro TEXT,
    UNIQUE (sessao, uf, municipio, zona, secao, hash, arquivo)
);
CREATE INDEX IF NOT EXISTS arquivos_timestamp ON arquivos(sessao, timestamp);
CREATE INDEX IF NOT EXISTS arquivos_secao ON arquivos(sessao, uf, municipio, zona, secao);
PRAGMA user_version = 1;
"""


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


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
        self.sessao = settings.session
        self.path = settings.database
        self.readonly = readonly
        self.connection: sqlite3.Connection | None = None
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=1024)
        self.writer: asyncio.Task | None = None
        self.failure: BaseException | None = None

    async def __aenter__(self):
        if self.readonly:
            # Somente leitura: não cria o catálogo nem o esquema.
            if not self.path.is_file():
                raise DownloadError(f"Catálogo não encontrado: {self.path}")
            return self

        def initialize():
            self.settings.output.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path, check_same_thread=False)
            try:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version not in {0, 1}:
                    raise DownloadError(f"Versão de esquema do catálogo não suportada: {version}")
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA busy_timeout = 30000")
                connection.executescript(SCHEMA)
                connection.commit()
                return connection
            except BaseException:
                connection.close()
                raise

        try:
            self.connection = await asyncio.to_thread(initialize)
        except sqlite3.Error as error:
            raise DownloadError(f"Não foi possível abrir {self.path}: {error}") from error
        self.writer = asyncio.create_task(self._writer())
        return self

    async def __aexit__(self, *_):
        if self.writer:
            await self.queue.put(None)
            await self.writer
        if self.connection:
            await asyncio.to_thread(self.connection.close)

    async def write(self, sql: str, params: tuple = (), *, rows: Iterable[tuple] | None = None):
        """Enfileira um comando (ou um executemany, com ``rows``) e espera o commit do lote."""
        many = rows is not None
        await self.transaction([(sql, tuple(rows) if many else params, many)])

    async def transaction(self, statements: list[tuple[str, tuple, bool]]):
        if self.failure:
            raise self.failure
        future = asyncio.get_running_loop().create_future()
        await self.queue.put((statements, future))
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

            def commit(batch=batch):
                assert self.connection is not None
                with self.connection:
                    for statements, _ in batch:
                        for sql, params, many in statements:
                            if many:
                                self.connection.executemany(sql, params)
                            else:
                                self.connection.execute(sql, params)

            try:
                if self.failure:
                    raise self.failure
                await asyncio.to_thread(commit)
            except Exception as error:
                self.failure = error
                for *_, future in batch:
                    if not future.done():
                        future.set_exception(error)
            else:
                for *_, future in batch:
                    if not future.done():
                        future.set_result(None)

    async def query(self, sql: str, params: tuple = ()) -> list[dict]:
        def read():
            with closing(sqlite3.connect(self.path)) as connection:
                connection.row_factory = sqlite3.Row
                return [dict(row) for row in connection.execute(sql, params)]

        return await asyncio.to_thread(read)

    async def pages(
        self, table: str, where: str, params: tuple = (), batch_size: int = 512
    ) -> AsyncIterator[dict]:
        """Percorre ``table`` em páginas por ``id``, sem manter uma transação de leitura aberta."""
        last_id = 0
        while True:
            rows = await self.query(
                f"SELECT * FROM {table} WHERE ({where}) AND id > ? ORDER BY id LIMIT ?",
                (*params, last_id, batch_size),
            )
            if not rows:
                return
            for row in rows:
                yield row
            last_id = rows[-1]["id"]

    async def summary(self, filters: Filters | None = None) -> dict:
        where, params = (filters or Filters()).sql()
        by_status = await self.query(
            f"SELECT aux_status, COUNT(*) AS total FROM secoes "
            f"WHERE sessao=? AND {where} GROUP BY aux_status",
            (self.sessao, *params),
        )
        by_type = await self.query(
            f"SELECT tipo, COUNT(*) AS arquivos, COALESCE(SUM(tamanho), 0) AS bytes, "
            f"COALESCE(SUM(invalido), 0) AS invalidos FROM arquivos "
            f"WHERE sessao=? AND {where} GROUP BY tipo",
            (self.sessao, *params),
        )
        return {
            "secoes": {row["aux_status"]: row["total"] for row in by_status},
            "arquivos": {
                row["tipo"]: {
                    "total": row["arquivos"],
                    "bytes": row["bytes"],
                    "invalidos": row["invalidos"],
                }
                for row in by_type
            },
        }
