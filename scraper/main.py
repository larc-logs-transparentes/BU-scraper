import argparse
import os
import subprocess
import time

import redis

if __name__ == "__main__":

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--dir",
        type=str,
        default="eleicao_2026_1turno",
        help="O diretorio em que os BUs serao salvos"
    )

    parser.add_argument(
        "--pleito",
        type=str,
        default="hoje",
        help="Pleito a baixar: \"hoje\" (padrao: o mais recente ate hoje), codigo(s) separados por virgula (ex.: 3220) ou \"todos\" (inclui 2024, enorme)"
    )

    parser.add_argument(
        "--continuo",
        action="store_true",
        help="Repete as passadas ate nao haver mais BUs novos (use durante a apuracao)"
    )

    parser.add_argument(
        "--intervalo",
        type=int,
        default=120,
        help="Segundos de espera entre passadas no modo --continuo"
    )

    parser.add_argument(
        "--passadas-vazias",
        type=int,
        default=15,
        help="No modo --continuo, encerra apos N passadas seguidas sem nenhum BU novo"
    )

    parser.add_argument(
        "--concorrencia",
        type=int,
        default=8,
        help="Requisicoes simultaneas ao TSE (padrao 8). O TSE bloqueia o IP se for alto demais"
    )

    parser.add_argument(
        "--espera",
        type=int,
        default=15,
        help="Minutos ate consultar de novo uma secao cujo BU ainda nao foi publicado (padrao 15)"
    )

    parser.add_argument(
        "--reindexar",
        action="store_true",
        help="Consulta de novo todas as secoes e refaz o Mongo e o bu_index.json a partir delas, sem baixar de novo os BUs que ja existem (uma passada so, sem --continuo)"
    )

    args = parser.parse_args()
    dir = args.dir

    r = redis.Redis(os.getenv("REDIS_HOST", "localhost"), int(os.getenv("REDIS_PORT", 6379)), db=0)
    chave_novos = f"novos:{dir}"
    chave_feitos = f"feitos:{dir}"
    chave_pend = f"pendentes:{dir}"

    passada = 0
    vazias = 0
    try:
        while True:
            passada += 1
            print(f"\n=== Passada {passada} ===")
            r.delete(chave_novos)
            r.delete(chave_pend)

            p = subprocess.Popen(['scrapy', 'crawl', 'ConfigSpider', '-a', f'diretorio={dir}', '-a', f'pleito={args.pleito}'])
            p.wait()

            # dispara n processos para consumir a fila de URLs de arquivos de configuracao
            # inicialmente utilizado com rotatividade de ipv6 para download paralelo de BUs
            # porem, com a retirada do ipv6 dos servidores do TSE, o paralelismo nao e mais vantajoso
            n_spiders = 1
            processes = []
            for _ in range(n_spiders):
                p = subprocess.Popen(['scrapy', 'crawl', 'BUSpider', '-a', f'diretorio={dir}', '-a', f'espera={args.espera}', '-a', f'reindexar={int(args.reindexar)}',
                                      '-s', f'CONCURRENT_REQUESTS={args.concorrencia}',
                                      '-s', f'CONCURRENT_REQUESTS_PER_DOMAIN={args.concorrencia}'])
                processes.append(p)

            for p in processes:
                p.wait()

            novos = int(r.get(chave_novos) or 0)
            total = r.scard(chave_feitos)
            pendentes = int(r.get(chave_pend) or 0)
            print(f"=== Passada {passada}: {novos} BUs novos | {total} secoes completas no total | {pendentes} aguardando BU ===")

            if not args.continuo:
                break

            if pendentes == 0 and total > 0:
                print("Todas as secoes com BU publicado ja foram baixadas, encerrando.")
                break

            vazias = vazias + 1 if novos == 0 else 0
            if vazias >= args.passadas_vazias:
                print(f"{vazias} passadas seguidas sem BUs novos, encerrando.")
                break

            print(f"Aguardando {args.intervalo}s para a proxima passada (Ctrl+C para parar)...")
            time.sleep(args.intervalo)
    except KeyboardInterrupt:
        print("\nInterrompido pelo usuario.")
