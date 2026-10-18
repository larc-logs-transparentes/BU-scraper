import asyncio
import os
import scrapy
import redis
import time
import json

from pathlib import Path
from pymongo import MongoClient
from datetime import datetime


class BUSpider(scrapy.Spider):
    name = "BUSpider"
    MAX_TENTATIVAS_BU = 3
    INTERVALO_INDICE = 600  # segundos entre gravacoes do bu_index.json durante a passada

    def __init__(self, diretorio, espera=15, reindexar="0", *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.diretorio = diretorio
        # minutos ate consultar de novo uma secao que ainda nao publicou o BU (evita enxurrada de 404)
        self.espera = int(espera) * 60
        # reindexar: consulta de novo todas as secoes (sem baixar BUs que ja existem) para refazer Mongo e indice
        self.reindexar = str(reindexar).lower() in ("1", "true", "sim")

        redis_host = os.getenv("REDIS_HOST", "localhost")
        redis_port = int(os.getenv("REDIS_PORT", 6379))
        self.redis_client = redis.Redis(redis_host, redis_port, db=0)
        print(f"Itens na fila Redis: {self.redis_client.llen('aux_queue')}")

        mongo_host = os.getenv("MONGO_HOST", "mongodb://localhost:27017/")
        client = MongoClient(mongo_host)
        db = client["bu"]
        self.colecao = db[self.diretorio]
        self.colecao.create_index("arquivo")  # sem indice, cada upsert varre a colecao inteira
        # BUs duplicados (mesmo nome de arquivo, hash diferente) ficam numa colecao propria
        self.colecao_dup = db[f"{self.diretorio}_duplicados"]
        self.colecao_dup.create_index("arquivo")

        self.chave_feitos = f"feitos:{self.diretorio}"
        self.chave_novos = f"novos:{self.diretorio}"
        self.chave_pend = f"pendentes:{self.diretorio}"
        self.pendencias = {}

        # carrega o indice de passadas anteriores para nao sobrescrever
        self.json_path = Path(os.getenv("DADOS_DIR", "./dados")) / "json_index" / self.diretorio / "bu_index.json"
        self.bu_dict_global = {}
        if self.json_path.exists():
            try:
                self.bu_dict_global = json.loads(self.json_path.read_text(encoding="utf-8"))
            except Exception:
                self.bu_dict_global = {}

        # o Mongo e a fonte da verdade: secoes ja concluidas em passadas anteriores sao puladas
        # e nunca voltam pelo parse(), entao o indice e completado a partir dele
        self._completar_indice_com_mongo()
        self._ultimo_salvo = time.monotonic()

    def _completar_indice_com_mongo(self):
        adicionados = 0
        for doc in self.colecao.find({}, {"_id": 0}):
            nome = doc.get("arquivo")
            if not nome or nome in self.bu_dict_global:
                continue
            url = doc.get("url") or ""
            ts = doc.get("timestamp")
            caminho = doc.get("path")
            self.bu_dict_global[nome] = {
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
            adicionados += 1
        self._indice_pendente = adicionados > 0
        if adicionados:
            self.logger.info(f"{adicionados} BUs do Mongo adicionados ao indice")

    def registrar_mongo(self, filename, file_path, url, timestamp, status):
        self.colecao.update_one(
            {"arquivo": filename},
            {"$set": {
                "arquivo": filename,
                "path": str(file_path),
                "url": url,
                "timestamp": timestamp,
                "status": status
            }},
            upsert=True
        )

    def registrar_mongo_duplicado(self, filename, file_path, url, timestamp, status, hash_bu):
        self.colecao_dup.update_one(
            {"arquivo": filename, "hash": hash_bu},
            {"$set": {
                "arquivo": filename,
                "hash": hash_bu,
                "path": str(file_path),
                "url": url,
                "timestamp": timestamp,
                "status": status
            }},
            upsert=True
        )

    def talvez_salvar_indice(self):
        if time.monotonic() - self._ultimo_salvo > self.INTERVALO_INDICE:
            self.salvar_indice()

    def salvar_indice(self):
        """Grava o indice de forma atomica (arquivo temporario + rename), seguro contra queda de energia."""
        if not self.bu_dict_global:
            return
        self.json_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.json_path.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.bu_dict_global, f, ensure_ascii=False)
        os.replace(tmp, self.json_path)
        self._ultimo_salvo = time.monotonic()

    def caminho_bu(self, uf, filename):
        return Path(os.getenv("DADOS_DIR", "./dados")) / "BUs" / self.diretorio / uf / filename

    def caminho_duplicado(self, uf, filename, hash_bu):
        """BUs duplicados vao para <DADOS_DIR>/duplicados/<diretorio>/<uf>/<nome>__<hash>.<ext>
        (fora de BUs/ para nao se misturar com os originais)."""
        p = Path(filename)
        nome = f"{p.stem}__{hash_bu}{p.suffix}"
        return Path(os.getenv("DADOS_DIR", "./dados")) / "duplicados" / self.diretorio / uf / nome

    # Scrapy >= 2.13 usa start() (start_requests() deixou de ser chamado nas versoes novas)
    async def start(self):
        if self._indice_pendente:
            # grava ja o indice reconstruido, para o arquivo existir desde o inicio da passada
            self.salvar_indice()
            self._indice_pendente = False
        n = 0
        for request in self._gerar_requests():
            yield request
            n += 1
            if n % 200 == 0:
                await asyncio.sleep(0)  # deixa o loop processar downloads durante a leitura da fila

    # compatibilidade com Scrapy antigo
    def start_requests(self):
        yield from self._gerar_requests()

    def _gerar_requests(self):
        while self.redis_client.llen('aux_queue') > 0:
            item = self.redis_client.rpop('aux_queue')
            if item:
                item = json.loads(item)
                url = item['url']
                uf = item['uf']
                # secoes ja baixadas em passadas anteriores nao precisam ser consultadas de novo
                if not self.reindexar and self.redis_client.sismember(self.chave_feitos, url):
                    continue
                if not self.reindexar and self.espera and self.redis_client.exists(f"espera:{self.diretorio}:{url}"):
                    self.redis_client.incr(self.chave_pend)
                    continue
                yield scrapy.Request(url, callback=self.parse, errback=self.erro_aux, meta={'uf': uf})
            else:
                time.sleep(5)

    def erro_aux(self, failure):
        resp = getattr(failure.value, "response", None)
        if resp is not None and resp.status == 404 and self.espera:
            # secao ainda sem arquivo no TSE: so tenta de novo depois da espera
            self.redis_client.setex(f"espera:{self.diretorio}:{failure.request.url}", self.espera, 1)
        self.redis_client.incr(self.chave_pend)

    def parse(self, response):
        urlSecao = response.url.rsplit('/', 1)[0] + '/'
        uf = response.meta.get("uf")

        aux_url = response.url
        a_baixar = []
        tem_bu = False
        nomes_secao = {}  # nome do arquivo -> hash ja escolhido nesta secao

        for hash_item in response.json()['hashes']:
            cdHash = hash_item['hash']
            data = hash_item['dr']
            hora = hash_item['hr']
            status = hash_item['st']
            timestamp_str = f"{data} {hora}"
            timestamp_str = timestamp_str.strip()

            if timestamp_str:
                timestamp_str = timestamp_str.strip()

                if timestamp_str:
                    timestamp = datetime.strptime(
                        timestamp_str,
                        "%d/%m/%Y %H:%M:%S"
                    )
                else:
                    timestamp = None
            else:
                timestamp = None

            for arquivo in hash_item['arq']:
                nmArquivo = arquivo['nm']
                tpArquivo = arquivo['tp']

                if tpArquivo in ["bu", "busa"]:
                    tem_bu = True
                    url = f"{urlSecao}{cdHash}/{nmArquivo}"

                    destino = self.caminho_bu(uf, nmArquivo)
                    hash_existente = (self.bu_dict_global.get(nmArquivo) or {}).get("hash")
                    em_disco = destino.exists() and destino.stat().st_size > 0

                    # duplicado = ja existe um BU com esse nome (em disco ou escolhido antes nesta mesma secao)
                    # e o hash e diferente. Mesmo hash = o mesmo arquivo visto de novo, nao e duplicado.
                    if nmArquivo in nomes_secao:
                        duplicado = nomes_secao[nmArquivo] != cdHash
                        ja_tratado = nomes_secao[nmArquivo] == cdHash
                    elif em_disco:
                        duplicado = bool(hash_existente) and hash_existente != cdHash
                        ja_tratado = not duplicado
                    else:
                        duplicado = False
                        ja_tratado = False
                    nomes_secao.setdefault(nmArquivo, cdHash)

                    if duplicado:
                        destino_dup = self.caminho_duplicado(uf, nmArquivo, cdHash)
                        if destino_dup.exists() and destino_dup.stat().st_size > 0:
                            if self.reindexar:
                                self.registrar_mongo_duplicado(nmArquivo, destino_dup, url, timestamp, status, cdHash)
                            continue
                        a_baixar.append(scrapy.Request(
                            url=url,
                            callback=self.parse_bu,
                            errback=self.erro_bu,
                            meta={'uf': uf, 'timestamp': timestamp, 'status': status, 'aux_url': aux_url,
                                  'duplicado': True, 'hash': cdHash}
                        ))
                        continue

                    # nao e duplicado: o indice guarda a versao original, como antes
                    self.bu_dict_global[nmArquivo] = {
                        "hash": cdHash,
                        "data": data,
                        "hora": hora,
                        "timestamp": str(timestamp) if timestamp else None,
                        "status": status,
                        "tipo_arquivo": tpArquivo,
                        "uf": uf,
                        "url_base": urlSecao,
                        "url_completa": url,
                    }

                    if em_disco or ja_tratado:
                        if self.reindexar and em_disco:
                            self.registrar_mongo(nmArquivo, destino, url, timestamp, status)
                        continue

                    a_baixar.append(scrapy.Request(
                        url=url,
                        callback=self.parse_bu,
                        errback=self.erro_bu,
                        meta={'uf': uf, 'timestamp': timestamp, 'status': status, 'aux_url': aux_url,
                              'hash': cdHash}
                    ))

        self.talvez_salvar_indice()

        if a_baixar:
            self.pendencias[aux_url] = {"faltam": len(a_baixar), "falhou": False}
            yield from a_baixar
        elif tem_bu:
            # todos os BUs da secao ja existem em disco
            self.redis_client.sadd(self.chave_feitos, aux_url)
        else:
            # arquivo auxiliar existe, mas o BU ainda nao foi publicado
            self.redis_client.incr(self.chave_pend)
            if self.espera:
                self.redis_client.setex(f"espera:{self.diretorio}:{aux_url}", self.espera, 1)

    def fim_de_arquivo(self, aux_url, ok):
        pend = self.pendencias.get(aux_url)
        if not pend:
            return
        pend["faltam"] -= 1
        if not ok:
            pend["falhou"] = True
        if pend["faltam"] <= 0:
            if not pend["falhou"]:
                self.redis_client.sadd(self.chave_feitos, aux_url)
            del self.pendencias[aux_url]

    def erro_bu(self, failure):
        req = failure.request
        resp = getattr(failure.value, "response", None)
        motivo = f"HTTP {resp.status}" if resp is not None else repr(failure.value)
        tent = req.meta.get("bu_tentativa", 0)

        if tent < self.MAX_TENTATIVAS_BU:
            self.logger.warning(f"BU falhou ({motivo}), nova tentativa {tent + 1}/{self.MAX_TENTATIVAS_BU}: {req.url}")
            meta = {k: req.meta[k] for k in ('uf', 'timestamp', 'status', 'aux_url', 'duplicado', 'hash') if k in req.meta}
            meta['bu_tentativa'] = tent + 1
            # prioridade menor: a nova tentativa vai para o fim da fila, dando tempo ao servidor
            return req.replace(dont_filter=True, priority=-10 * (tent + 1), meta=meta)

        self.logger.warning(f"BU falhou ({motivo}), desistindo nesta passada: {req.url}")
        self.fim_de_arquivo(req.meta.get("aux_url"), ok=False)

    def parse_bu(self, response):
        filename = response.url.split("/")[-1]
        uf = response.meta.get("uf")
        timestamp = response.meta.get("timestamp")
        status = response.meta.get("status")

        if response.meta.get("duplicado"):
            hash_bu = response.meta.get("hash")
            file_path = self.caminho_duplicado(uf, filename, hash_bu)
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_bytes(response.body)
            self.registrar_mongo_duplicado(filename, file_path, response.url, timestamp, status, hash_bu)
            self.redis_client.incr(f"duplicados:{self.diretorio}")
            self.logger.info(f"BU duplicado salvo em {file_path}")
            self.fim_de_arquivo(response.meta.get("aux_url"), ok=True)
            return

        file_path = self.caminho_bu(uf, filename)
        file_path.parent.mkdir(parents=True, exist_ok=True)

        file_path.write_bytes(response.body)

        self.registrar_mongo(filename, file_path, response.url, timestamp, status)
        self.redis_client.incr(self.chave_novos)
        self.fim_de_arquivo(response.meta.get("aux_url"), ok=True)
        self.talvez_salvar_indice()

    def closed(self, reason):
        """Grava o indice final com todos os BUs"""
        if not self.bu_dict_global:
            self.logger.info("Nenhum BU processado, JSON não será criado.")
            return
        self.salvar_indice()
        self.logger.info(f"JSON de índice salvo em: {self.json_path} ({len(self.bu_dict_global)} BUs)")


if __name__ == "__main__":
    from scrapy.crawler import CrawlerProcess

    process = CrawlerProcess()
    process.crawl(BUSpider, diretorio="primeiro_turno")
    process.start()
