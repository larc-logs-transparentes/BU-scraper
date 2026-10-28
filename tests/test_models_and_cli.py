"""Validação de entrada, filtros, modelos de URL e a CLI."""

import asyncio
import json
import sys

import pytest

from bu_scraper.cli import main
from bu_scraper.models import (
    DownloadError,
    Filters,
    Settings,
    Templates,
    parse_types,
    session_name,
)


def test_tipos_validos_e_invalidos():
    assert parse_types("bu, BUSA") == {"bu", "busa"}
    with pytest.raises(DownloadError):
        parse_types("bu,xyz")
    with pytest.raises(DownloadError):
        parse_types("")


@pytest.mark.parametrize("nome", ["", "../x", "a b", "a/b", "x" * 65])
def test_nome_de_sessao_invalido(nome):
    with pytest.raises(DownloadError):
        session_name(nome)


def test_filtros_viram_consulta_mongo():
    filters = Filters(states=("ac", "sp"), municipality="01120", zone="0008", section="0001")
    assert filters.query() == {
        "uf": {"$in": ["ac", "sp"]},
        "municipio": "01120",
        "zona": "0008",
        "secao": "0001",
    }
    assert Filters().query() == {}
    assert Filters(states=("ac",)).matches("ac", "1", "2", "3")
    assert not Filters(zone="0008").matches("ac", "01120", "0009", "0001")


def test_limites_de_taxa_e_pleito():
    base = {"output": ".", "session": "s", "poll": "1"}
    with pytest.raises(DownloadError):
        Settings(**base, rate_limit=101)
    with pytest.raises(DownloadError):
        Settings(output=".", session="s", poll="abc")
    with pytest.raises(DownloadError):
        Settings(**base, base_url="ftp://x")


def test_modelo_de_diretorio_rejeita_traversal():
    config = {
        "f": "o",
        "arq": [{"tp": t, "dir": "<base>/<ambiente>/<ciclo>/../x"} for t in ("cm", "cs", "aux")],
        "pl": [{"cd": "1", "c": "ele2026", "e": []}],
    }
    templates = Templates("https://exemplo.test", config, "1")
    with pytest.raises(DownloadError, match="inseguro"):
        templates.directory("cs")


def test_modelo_exige_fase_oficial():
    with pytest.raises(DownloadError, match="oficial"):
        Templates("https://exemplo.test", {"f": "s", "arq": [], "pl": []}, "1")


async def test_cli_lista_pleitos(mirror, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["bu-scraper", "pleitos", "--base-url", mirror.url])
    code = await asyncio.to_thread(main)
    saida = json.loads(capsys.readouterr().out)
    assert code == 0
    assert [p["pleito"] for p in saida] == ["3221", "999"]
    assert saida[0]["eleicoes"] == ["6258", "6260"]


async def test_cli_erro_de_mongo_indisponivel(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        ["bu-scraper", "status", "--dir", "x", "--output", str(tmp_path),
         "--mongo", "mongodb://127.0.0.1:1/"],
    )  # fmt: skip
    code = await asyncio.to_thread(main)
    assert code == 1
    assert "MongoDB" in capsys.readouterr().err
