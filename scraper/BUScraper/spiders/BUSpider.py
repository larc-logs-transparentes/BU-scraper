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

    def __init__(self, diretorio, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.diretorio = diretorio

        redis_host = os.getenv("REDIS_HOST", "localhost")
        redis_port = int(os.getenv("REDIS_PORT", 6379))
        self.redis_client = redis.Redis(redis_host, redis_port, db=0)
        print(f"Itens na fila Redis: {self.redis_client.llen('aux_queue')}")

        mongo_host = os.getenv("MONGO_HOST", "mongodb://localhost:27017/")
        client = MongoClient(mongo_host)
        db = client["bu"]
        self.colecao = db[self.diretorio]

        self.bu_dict_global = {}

    def start_requests(self):
        while self.redis_client.llen('aux_queue') > 0:
            item = self.redis_client.rpop('aux_queue')
            if item:
                item = json.loads(item)
                url = item['url']
                uf = item['uf']
                yield scrapy.Request(url, callback=self.parse, meta={'uf': uf})
            else:
                time.sleep(5)

    def parse(self, response):
        urlSecao = response.url.rsplit('/', 1)[0] + '/'
        uf = response.meta.get("uf")

        for hash_item in response.json()['hashes']:
            cdHash = hash_item['hash']
            data = hash_item['dr']
            hora = hash_item['hr']
            status = hash_item['st']
            timestamp_str = f"{data} {hora}"
            timestamp = datetime.strptime(timestamp_str, "%d/%m/%Y %H:%M:%S")

            for arquivo in hash_item['arq']:
                nmArquivo = arquivo['nm']
                tpArquivo = arquivo['tp']

                if tpArquivo in ["bu", "busa"]:
                    url = f"{urlSecao}{cdHash}/{nmArquivo}"

                    self.bu_dict_global[nmArquivo] = {
                        "hash": cdHash,
                        "data": data,
                        "hora": hora,
                        "timestamp": str(timestamp),
                        "status": status,
                        "tipo_arquivo": tpArquivo,
                        "uf": uf,
                        "url_base": urlSecao,
                        "url_completa": url,
                    }

                    yield scrapy.Request(
                        url=url,
                        callback=self.parse_bu,
                        meta={'uf': uf, 'timestamp': timestamp, 'status': status}
                    )

    def parse_bu(self, response):
        filename = response.url.split("/")[-1]
        uf = response.meta.get("uf")
        timestamp = response.meta.get("timestamp")
        status = response.meta.get("status")

        dir_path = Path(os.getenv("DADOS_DIR", "./dados")) / "BUs" / self.diretorio / uf
        dir_path.mkdir(parents=True, exist_ok=True)
        file_path = dir_path / filename

        file_path.write_bytes(response.body)

        self.colecao.insert_one({
            "arquivo": filename,
            "path": str(file_path),
            "url": response.url,
            "timestamp": timestamp,
            "status": status
        })

    def closed(self, reason):
        """Cria o JSON com o índice de todos os BUs processados"""
        if not self.bu_dict_global:
            self.log("Nenhum BU processado, JSON não será criado.")
            return

        json_dir = Path(os.getenv("DADOS_DIR", "./dados")) / "json_index" / self.diretorio
        json_dir.mkdir(parents=True, exist_ok=True)
        json_path = json_dir / "bu_index.json"

        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(self.bu_dict_global, f, indent=2, ensure_ascii=False)

        self.log(f"JSON de índice salvo em: {json_path}")


if __name__ == "__main__":
    from scrapy.crawler import CrawlerProcess

    process = CrawlerProcess()
    process.crawl(BUSpider, diretorio="primeiro_turno")
    process.start()
