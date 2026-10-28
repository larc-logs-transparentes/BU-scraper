import os
import sqlite3
from contextlib import closing

import requests

BACKEND_URL = 'http://127.0.0.1:9090'


def commit_all_trees():
    response = requests.post(f'{BACKEND_URL}/tree/commit-all-trees')
    print(response.json())
    return response


def send_file_to_backend(file_path: str):
    print(f"Sending file {file_path} to backend")
    with open(file_path, "rb") as file:
        response = requests.post(f'{BACKEND_URL}/bu/create', files={"file": (os.path.basename(file_path), file)})
        print(response.json())
    
        return response


def read_bu_or_busa_files():
    files = [os.path.join(root, name)
                for root, dirs, files in os.walk("./assets/bus")
                for name in files if name.endswith(("-bu.dat", "-busa.dat"))]
    
    if not files:
        files = os.listdir("./assets/mocked_bus")
        files = [f"./assets/mocked_bus/{file}" for file in files]

    return files

# envia BUs na ordem em que foram recebidos pelo servidor do TSE
# le o catalogo SQLite gerado pelo scraper (<DADOS_DIR>/catalogo.sqlite3, padrao ./dados)
def read_bu_or_busa_files_in_order():
    dados_dir = os.getenv("DADOS_DIR", "./dados")
    catalogo = os.path.join(dados_dir, "catalogo.sqlite3")
    if not os.path.isfile(catalogo):
        print(f"Catalogo nao encontrado: {catalogo}")
        exit()

    with closing(sqlite3.connect(catalogo)) as conn:
        sessoes = [row[0] for row in conn.execute("SELECT DISTINCT sessao FROM arquivos ORDER BY sessao")]
        print(f"Sessoes disponiveis: {sessoes}")
        escolha = input("Escolha uma sessao: ")
        if escolha not in sessoes:
            print("Sessao nao encontrada, nenhum BU enviado")
            exit()

        # ignora arquivos marcados como invalidos pelo 'verify' e tipos que nao sao BU (rdv, log, vota)
        rows = conn.execute(
            "SELECT caminho_relativo FROM arquivos "
            "WHERE sessao = ? AND invalido = 0 AND tipo IN ('bu', 'busa') "
            "ORDER BY timestamp, id",
            (escolha,),
        )
        return [os.path.join(dados_dir, row[0]) for row in rows]

def insert_list_bus_to_db():
    for file in read_bu_or_busa_files_in_order():
        send_file_to_backend(file)
    print("---- Finished")

if __name__ == '__main__':
    insert_list_bus_to_db()
    commit_all_trees()
