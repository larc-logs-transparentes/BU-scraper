"""
Gera (ou completa) o bu_index.json a partir do Mongo, sem baixar nada.

Uso (dentro do container do scraper):
    docker compose run --rm --entrypoint python scraper gerar_indice.py --dir eleicao_2026_1turno
"""
import argparse
import json
import os
from datetime import datetime
from pathlib import Path

from pymongo import MongoClient


def entrada(doc):
    nome = doc["arquivo"]
    url = doc.get("url") or ""
    ts = doc.get("timestamp")
    caminho = doc.get("path")
    return {
        "hash": url.rsplit("/", 2)[-2] if url.count("/") >= 2 else None,
        "data": ts.strftime("%d/%m/%Y") if isinstance(ts, datetime) else None,
        "hora": ts.strftime("%H:%M:%S") if isinstance(ts, datetime) else None,
        "timestamp": str(ts) if ts else None,
        "status": doc.get("status"),
        "tipo_arquivo": "busa" if nome.endswith("-busa.dat") else "bu",
        "uf": Path(caminho).parent.name if caminho else None,
        "url_base": url.rsplit("/", 2)[0] + "/",
        "url_completa": url,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="eleicao_2026_1turno", help="mesmo --dir usado no scraper")
    ap.add_argument("--saida", default=None, help="caminho do JSON (padrao: <DADOS_DIR>/json_index/<dir>/bu_index.json)")
    args = ap.parse_args()

    saida = Path(args.saida) if args.saida else Path(os.getenv("DADOS_DIR", "./dados")) / "json_index" / args.dir / "bu_index.json"

    indice = {}
    if saida.exists():
        indice = json.loads(saida.read_text(encoding="utf-8"))
        print(f"Indice existente: {len(indice)} entradas")

    colecao = MongoClient(os.getenv("MONGO_HOST", "mongodb://localhost:27017/"))["bu"][args.dir]
    total = colecao.count_documents({})
    print(f"Registros no Mongo ({args.dir}): {total}")

    novos = 0
    for doc in colecao.find({}, {"_id": 0}):
        nome = doc.get("arquivo")
        if nome and nome not in indice:
            indice[nome] = entrada(doc)
            novos += 1

    if not indice:
        print("Nada para gravar: a colecao esta vazia.")
        return

    saida.parent.mkdir(parents=True, exist_ok=True)
    tmp = saida.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(indice, f, ensure_ascii=False)
    os.replace(tmp, saida)
    print(f"{novos} entradas adicionadas. Total: {len(indice)}. Salvo em {saida}")


if __name__ == "__main__":
    main()
