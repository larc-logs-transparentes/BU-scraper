"""Coleta ponta a ponta contra o espelho: catálogo, retomada, duplicados, verify e filtros."""

import json

import pytest
from pymongo import MongoClient

from bu_scraper.app import describe_exception, download, status, verify
from bu_scraper.models import DownloadError, Filters, Settings, parse_types
from bu_scraper.store import output_lock

TODOS = parse_types("bu,busa,rdv,log,vota")


def settings(tmp_path, mirror, mongo_uri, mongo_db, **extra):
    return Settings(
        tmp_path,
        "sessao",
        "3221",
        mongo_uri=mongo_uri,
        mongo_db=mongo_db,
        concurrency=4,
        rate_limit=100,
        base_url=mirror.url,
        retries=0,
        **extra,
    )


def docs(mongo_uri, mongo_db, collection="sessao", query=None):
    client = MongoClient(mongo_uri)
    try:
        return list(client[mongo_db][collection].find(query or {}))
    finally:
        client.close()


async def test_coleta_completa_com_todos_os_tipos(tmp_path, mirror, mongo_uri, mongo_db):
    result, code = await download(
        settings(tmp_path, mirror, mongo_uri, mongo_db, types=TODOS), Filters()
    )
    assert code == 0 and result["erros"] == 0
    arquivos = docs(mongo_uri, mongo_db)
    # 2 UFs x (hash-one com 4 tipos + hash-two com 1)
    assert len(arquivos) == 10
    assert {d["tipo"] for d in arquivos} == {"bu", "rdv", "log", "vota"}
    secoes = {
        (d["uf"], d["secao"]): d["aux_status"] for d in docs(mongo_uri, mongo_db, "sessao_secoes")
    }
    assert secoes[("ac", "0008")] == "disponivel"
    assert secoes[("ac", "0009")] == "agregada"
    assert secoes[("ac", "0010")] == "nao_publicado"
    # seções agregadas ou não publicadas não geram requisições de aux nem de arquivo
    assert not any("/0009/" in p or "/0010/" in p for p in mirror.requests)
    for d in arquivos:
        assert (tmp_path / d["caminho_relativo"]).read_bytes().startswith(b"original-")
        assert d["path"] == str(tmp_path / d["caminho_relativo"])
    assert not list(tmp_path.rglob("*.part"))


async def test_tipos_padrao_baixam_so_bu(tmp_path, mirror, mongo_uri, mongo_db):
    await download(settings(tmp_path, mirror, mongo_uri, mongo_db), Filters())
    assert {d["tipo"] for d in docs(mongo_uri, mongo_db)} == {"bu"}
    assert len(docs(mongo_uri, mongo_db)) == 4


async def test_mesmo_nome_com_hash_diferente_nao_se_sobrescreve(
    tmp_path, mirror, mongo_uri, mongo_db
):
    await download(settings(tmp_path, mirror, mongo_uri, mongo_db), Filters(states=("ac",)))
    bus = docs(mongo_uri, mongo_db, query={"uf": "ac"})
    assert len(bus) == 2
    assert len({d["arquivo"] for d in bus}) == 1  # mesmo nome de arquivo
    assert len({d["path"] for d in bus}) == 2  # caminhos distintos
    assert {(tmp_path / d["caminho_relativo"]).read_bytes() for d in bus} == {
        b"original-ac-hash-one-bu",
        b"original-ac-hash-two-bu",
    }


async def test_segunda_execucao_nao_baixa_nem_duplica(tmp_path, mirror, mongo_uri, mongo_db):
    config = settings(tmp_path, mirror, mongo_uri, mongo_db)
    first, _ = await download(config, Filters())
    antes = len(docs(mongo_uri, mongo_db))
    second, code = await download(config, Filters())
    assert code == 0
    assert first["arquivos_baixados"] == antes and second["arquivos_baixados"] == 0
    assert second["arquivos_pulados"] == antes
    assert len(docs(mongo_uri, mongo_db)) == antes
    assert mirror.not_modified[mirror.aux_path("ac")] >= 1  # requisição condicional


async def test_recibo_novo_e_baixado_sozinho(tmp_path, mirror, mongo_uri, mongo_db):
    config = settings(tmp_path, mirror, mongo_uri, mongo_db)
    await download(config, Filters(states=("ac",)))
    mirror.add_receipt("ac", "hash-three", ("bu",))
    result, _ = await download(config, Filters(states=("ac",)))
    assert result["arquivos_baixados"] == 1
    assert len(docs(mongo_uri, mongo_db, query={"uf": "ac"})) == 3


async def test_timestamp_vazio_nao_impede_o_registro(tmp_path, mirror, mongo_uri, mongo_db):
    mirror.add_receipt("ac", "hash-sem-data", ("bu",), date="", time="")
    await download(settings(tmp_path, mirror, mongo_uri, mongo_db), Filters(states=("ac",)))
    doc = docs(mongo_uri, mongo_db, query={"hash": "hash-sem-data"})[0]
    assert doc["timestamp"] is None
    comum = docs(mongo_uri, mongo_db, query={"hash": "hash-one"})[0]
    assert comum["timestamp"].year == 2026 and comum["status"] == "Totalizado"


async def test_verify_marca_invalidos_e_download_repara(tmp_path, mirror, mongo_uri, mongo_db):
    config = settings(tmp_path, mirror, mongo_uri, mongo_db)
    await download(config, Filters(states=("ac",)))
    bus = sorted(docs(mongo_uri, mongo_db), key=lambda d: d["hash"])
    (tmp_path / bus[0]["caminho_relativo"]).write_bytes(b"adulterado")
    (tmp_path / bus[1]["caminho_relativo"]).unlink()
    counts, code = await verify(config, Filters())
    assert code == 1
    assert counts["corrompidos"] == 1 and counts["ausentes"] == 1
    assert len(docs(mongo_uri, mongo_db, query={"invalido": True})) == 2
    result, code = await download(config, Filters(states=("ac",)))
    assert result["arquivos_baixados"] == 2 and code == 0
    counts, code = await verify(config, Filters())
    assert code == 0 and counts["verificados"] == 2
    assert not docs(mongo_uri, mongo_db, query={"invalido": True})


async def test_filtro_de_uf_nao_consulta_as_outras(tmp_path, mirror, mongo_uri, mongo_db):
    await download(settings(tmp_path, mirror, mongo_uri, mongo_db), Filters(states=("ac",)))
    assert not any("/zz/" in path for path in mirror.requests)
    assert {d["uf"] for d in docs(mongo_uri, mongo_db)} == {"ac"}


async def test_filtro_sem_correspondencia_falha_com_mensagem(tmp_path, mirror, mongo_uri, mongo_db):
    config = settings(tmp_path, mirror, mongo_uri, mongo_db)
    # O erro nasce dentro do TaskGroup; a CLI o desembrulha com describe_exception.
    with pytest.raises(BaseExceptionGroup) as info:
        await download(config, Filters(municipality="99999"))
    assert any("Nenhuma seção" in m for m in describe_exception(info.value))


async def test_pleito_inexistente(tmp_path, mirror, mongo_uri, mongo_db):
    config = Settings(
        tmp_path, "sessao", "777", mongo_uri=mongo_uri, mongo_db=mongo_db,
        rate_limit=100, base_url=mirror.url, retries=0,
    )  # fmt: skip
    with pytest.raises(DownloadError, match="não encontrado"):
        await download(config, Filters())


async def test_status_resume_o_catalogo(tmp_path, mirror, mongo_uri, mongo_db):
    config = settings(tmp_path, mirror, mongo_uri, mongo_db)
    await download(config, Filters(states=("ac",)))
    resumo = await status(config, Filters())
    assert resumo["arquivos"]["bu"]["total"] == 2
    assert resumo["secoes"] == {"disponivel": 1, "agregada": 1, "nao_publicado": 1}
    assert resumo["ultima_execucao"]["status"] == "parcial"
    json.dumps(resumo, default=str)


def test_lock_impede_dois_escritores(tmp_path):
    with output_lock(tmp_path), pytest.raises(DownloadError, match="Outro processo"):
        with output_lock(tmp_path):
            pass
