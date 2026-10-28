"""Coleta ponta a ponta contra o espelho: catálogo, retomada, duplicados, verify e filtros."""

import json
import sqlite3
from contextlib import closing

import pytest

from bu_scraper.app import describe_exception, download, status, verify
from bu_scraper.models import DownloadError, Filters, Settings, parse_types
from bu_scraper.store import output_lock

TODOS = parse_types("bu,busa,rdv,log,vota")


def settings(tmp_path, mirror, **extra):
    return Settings(
        tmp_path,
        "sessao",
        "3221",
        concurrency=4,
        rate_limit=100,
        base_url=mirror.url,
        retries=0,
        **extra,
    )


def docs(output, table="arquivos", where="1=1", params=()):
    with closing(sqlite3.connect(output / "catalogo.sqlite3")) as connection:
        connection.row_factory = sqlite3.Row
        sql = f"SELECT * FROM {table} WHERE {where}"
        return [dict(row) for row in connection.execute(sql, params)]


async def test_coleta_completa_com_todos_os_tipos(tmp_path, mirror):
    result, code = await download(settings(tmp_path, mirror, types=TODOS), Filters())
    assert code == 0 and result["erros"] == 0
    arquivos = docs(tmp_path)
    # 2 UFs x (hash-one com 4 tipos + hash-two com 1)
    assert len(arquivos) == 10
    assert {d["tipo"] for d in arquivos} == {"bu", "rdv", "log", "vota"}
    secoes = {(d["uf"], d["secao"]): d["aux_status"] for d in docs(tmp_path, "secoes")}
    assert secoes[("ac", "0008")] == "disponivel"
    assert secoes[("ac", "0009")] == "agregada"
    assert secoes[("ac", "0010")] == "nao_publicado"
    # seções agregadas ou não publicadas não geram requisições de aux nem de arquivo
    assert not any("/0009/" in p or "/0010/" in p for p in mirror.requests)
    for d in arquivos:
        assert (tmp_path / d["caminho_relativo"]).read_bytes().startswith(b"original-")
        assert d["path"] == str(tmp_path / d["caminho_relativo"])
    assert not list(tmp_path.rglob("*.part"))


async def test_tipos_padrao_baixam_so_bu(tmp_path, mirror):
    await download(settings(tmp_path, mirror), Filters())
    assert {d["tipo"] for d in docs(tmp_path)} == {"bu"}
    assert len(docs(tmp_path)) == 4


async def test_mesmo_nome_com_hash_diferente_nao_se_sobrescreve(tmp_path, mirror):
    await download(settings(tmp_path, mirror), Filters(states=("ac",)))
    bus = docs(tmp_path, where="uf='ac'")
    assert len(bus) == 2
    assert len({d["arquivo"] for d in bus}) == 1  # mesmo nome de arquivo
    assert len({d["path"] for d in bus}) == 2  # caminhos distintos
    assert {(tmp_path / d["caminho_relativo"]).read_bytes() for d in bus} == {
        b"original-ac-hash-one-bu",
        b"original-ac-hash-two-bu",
    }


async def test_segunda_execucao_nao_baixa_nem_duplica(tmp_path, mirror):
    config = settings(tmp_path, mirror)
    first, _ = await download(config, Filters())
    antes = len(docs(tmp_path))
    second, code = await download(config, Filters())
    assert code == 0
    assert first["arquivos_baixados"] == antes and second["arquivos_baixados"] == 0
    assert second["arquivos_pulados"] == antes
    assert len(docs(tmp_path)) == antes
    assert mirror.not_modified[mirror.aux_path("ac")] >= 1  # requisição condicional


async def test_recibo_novo_e_baixado_sozinho(tmp_path, mirror):
    config = settings(tmp_path, mirror)
    await download(config, Filters(states=("ac",)))
    mirror.add_receipt("ac", "hash-three", ("bu",))
    result, _ = await download(config, Filters(states=("ac",)))
    assert result["arquivos_baixados"] == 1
    assert len(docs(tmp_path, where="uf='ac'")) == 3


async def test_timestamp_vazio_nao_impede_o_registro(tmp_path, mirror):
    mirror.add_receipt("ac", "hash-sem-data", ("bu",), date="", time="")
    await download(settings(tmp_path, mirror), Filters(states=("ac",)))
    doc = docs(tmp_path, where="hash='hash-sem-data'")[0]
    assert doc["timestamp"] is None
    comum = docs(tmp_path, where="hash='hash-one'")[0]
    assert comum["timestamp"].startswith("2026-10-25 18:00:00") and comum["status"] == "Totalizado"


async def test_verify_marca_invalidos_e_download_repara(tmp_path, mirror):
    config = settings(tmp_path, mirror)
    await download(config, Filters(states=("ac",)))
    bus = sorted(docs(tmp_path), key=lambda d: d["hash"])
    (tmp_path / bus[0]["caminho_relativo"]).write_bytes(b"adulterado")
    (tmp_path / bus[1]["caminho_relativo"]).unlink()
    counts, code = await verify(config, Filters())
    assert code == 1
    assert counts["corrompidos"] == 1 and counts["ausentes"] == 1
    assert len(docs(tmp_path, where="invalido=1")) == 2
    result, code = await download(config, Filters(states=("ac",)))
    assert result["arquivos_baixados"] == 2 and code == 0
    counts, code = await verify(config, Filters())
    assert code == 0 and counts["verificados"] == 2
    assert not docs(tmp_path, where="invalido=1")


async def test_filtro_de_uf_nao_consulta_as_outras(tmp_path, mirror):
    await download(settings(tmp_path, mirror), Filters(states=("ac",)))
    assert not any("/zz/" in path for path in mirror.requests)
    assert {d["uf"] for d in docs(tmp_path)} == {"ac"}


async def test_filtro_sem_correspondencia_falha_com_mensagem(tmp_path, mirror):
    config = settings(tmp_path, mirror)
    # O erro nasce dentro do TaskGroup; a CLI o desembrulha com describe_exception.
    with pytest.raises(BaseExceptionGroup) as info:
        await download(config, Filters(municipality="99999"))
    assert any("Nenhuma seção" in m for m in describe_exception(info.value))


async def test_pleito_inexistente(tmp_path, mirror):
    config = Settings(tmp_path, "sessao", "777", rate_limit=100, base_url=mirror.url, retries=0)
    with pytest.raises(DownloadError, match="não encontrado"):
        await download(config, Filters())


async def test_status_resume_o_catalogo(tmp_path, mirror):
    config = settings(tmp_path, mirror)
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


async def test_status_das_secoes_de_uma_zona_grande_nao_fica_pendente(tmp_path, mirror):
    """Regressão: o status era atualizado antes de a seção existir no catálogo."""
    zona = mirror.documents["/oficial/ele2026/custom-urns/config/ac/ac-p003221-cs.json"]["abr"][0][
        "mu"
    ][0]["zon"][0]
    base = mirror.aux_path("ac").rsplit("/", 2)[0]
    for numero in range(100, 350):
        secao = f"{numero:04d}"
        zona["sec"].append({"ns": secao, "da": "25/10/2026", "ha": "18:00:00"})
        aux = f"{base}/{secao}/p003221-ac-m01120-z0008-s{secao}-aux.json"
        nome = f"o03221ac01120{secao}-bu.dat"
        mirror.documents[aux] = {
            "f": "o",
            "idg": "1",
            "st": "Totalizada",
            "hashes": [
                {
                    "hash": f"h{secao}",
                    "dr": "25/10/2026",
                    "hr": "18:00:00",
                    "st": "Totalizado",
                    "arq": [{"tp": "bu", "nm": nome}],
                }
            ],
        }
        mirror.documents[f"{base}/{secao}/h{secao}/{nome}"] = f"bu-{secao}".encode()
    config = Settings(
        tmp_path, "sessao", "3221", concurrency=64, rate_limit=100,
        base_url=mirror.url, retries=0,
    )  # fmt: skip
    await download(config, Filters(states=("ac",)))
    assert docs(tmp_path, "secoes", "aux_status='pendente'") == []
    assert len(docs(tmp_path, "secoes", "aux_status='disponivel'")) == 251
