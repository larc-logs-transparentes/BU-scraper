"""Interface de linha de comando para coletar e consultar os BUs."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from . import __version__
from .app import describe_exception, download, polls, status, verify
from .models import (
    TIPOS_PADRAO,
    Filters,
    Settings,
    padded,
    parse_types,
    session_name,
    state_code,
)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        description="Baixa os Boletins de Urna (BUs) publicados pelo TSE"
    )
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command", required=True)
    for command in ("download", "status", "verify", "pleitos"):
        child = commands.add_parser(command)
        child.add_argument("--verbose", action="store_true", help="Inclui diagnóstico de retries")
        if command == "pleitos":
            child.add_argument("--base-url", default="https://resultados.tse.jus.br")
            continue
        child.add_argument("--dir", required=True, help="Nome da sessão (coleção e pasta dos BUs)")
        child.add_argument(
            "--output",
            type=Path,
            default=Path(os.getenv("DADOS_DIR", "./dados")),
            help="Diretório de dados (padrão: $DADOS_DIR ou ./dados)",
        )
        child.add_argument(
            "--mongo",
            default=os.getenv("MONGO_HOST", "mongodb://localhost:27017/"),
            help="URI do MongoDB (padrão: $MONGO_HOST ou mongodb://localhost:27017/)",
        )
        child.add_argument("--db", default="bu", help="Banco do MongoDB (padrão: bu)")
        child.add_argument("--uf", action="append", default=[], help="Repita para várias UFs")
        child.add_argument("--municipio", help="Código TSE do município (até 5 dígitos)")
        child.add_argument("--zona", help="Zona eleitoral (até 4 dígitos)")
        child.add_argument("--secao", help="Seção eleitoral (até 4 dígitos)")
        if command == "download":
            child.add_argument("--pleito", required=True, help="Código do pleito (veja 'pleitos')")
            child.add_argument(
                "--tipos",
                default=",".join(sorted(TIPOS_PADRAO)),
                help="Tipos de arquivo separados por vírgula (padrão: bu,busa)",
            )
            child.add_argument("--concurrency", type=int, default=64)
            child.add_argument(
                "--rate-limit",
                type=float,
                default=80,
                help="Requisições/s, máximo 100 (padrão: 80)",
            )
            child.add_argument("--retries", type=int, default=5)
            child.add_argument("--timeout", type=float, default=120)
            child.add_argument("--base-url", default="https://resultados.tse.jus.br")
    return root


def main() -> int:
    arguments = parser().parse_args()
    logging.basicConfig(
        level=logging.DEBUG if arguments.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        if arguments.command == "pleitos":
            settings = Settings(
                output=Path("."), session="pleitos", poll="0", base_url=arguments.base_url
            )
            result, exit_code = asyncio.run(polls(settings)), 0
        else:
            filters = Filters(
                states=tuple(sorted({state_code(s) for s in arguments.uf})),
                municipality=padded(arguments.municipio, 5) if arguments.municipio else None,
                zone=padded(arguments.zona, 4) if arguments.zona else None,
                section=padded(arguments.secao, 4) if arguments.secao else None,
            )
            common = {
                "output": arguments.output.expanduser().resolve(),
                "session": session_name(arguments.dir),
                "mongo_uri": arguments.mongo,
                "mongo_db": arguments.db,
            }
            if arguments.command == "download":
                settings = Settings(
                    **common,
                    poll=arguments.pleito,
                    types=parse_types(arguments.tipos),
                    concurrency=arguments.concurrency,
                    rate_limit=arguments.rate_limit,
                    base_url=arguments.base_url.rstrip("/"),
                    retries=arguments.retries,
                    timeout=arguments.timeout,
                )
                result, exit_code = asyncio.run(download(settings, filters))
            else:
                # O pleito só é usado na coleta; 'status' e 'verify' operam sobre o catálogo.
                settings = Settings(**common, poll="0")
                if arguments.command == "verify":
                    result, exit_code = asyncio.run(verify(settings, filters))
                else:
                    result, exit_code = asyncio.run(status(settings, filters)), 0
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return exit_code
    except KeyboardInterrupt:
        print("Interrompido. Reexecute o mesmo comando para retomar.", file=sys.stderr)
        return 130
    except Exception as error:
        for message in dict.fromkeys(describe_exception(error)):
            print(f"Erro: {message}", file=sys.stderr)
        if arguments.verbose:
            logging.exception("Comando falhou")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
