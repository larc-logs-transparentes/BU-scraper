import os
import scrapy
import redis
import time
import json

from datetime import datetime

class BUSpider(scrapy.Spider):
    name = "BUSpider"
    custom_settings = {
        'ITEM_PIPELINES' : {
            "BUScraper.pipelines.BuscraperPipeline": 300,
        }

    }
    def __init__(self, diretorio, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.diretorio = diretorio
        redis_host = os.getenv("REDIS_HOST", "localhost")
        redis_port = int(os.getenv("REDIS_PORT", 6379))
        self.redis_client = redis.Redis(redis_host, redis_port, db=0)
        print(self.redis_client.llen('aux_queue'))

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
    
    # processa os arquivos auxiliares de secao e constroi a url para os BUs
    def parse(self, response):
        urlSecao = response.url.rsplit('/', 1)[0] + '/'
        for hash in response.json()['hashes']:
            cdHash = hash['hash']
            data = hash['dr']
            hora = hash['hr']
            status = hash['st']
            timestamp_string = f"{data} {hora}"
            timestamp = datetime.strptime(timestamp_string, "%d/%m/%Y %H:%M:%S")

            for arquivo in hash['arq']:
                nmArquivo = arquivo['nm']
                tpArquivo = arquivo['tp']

                if tpArquivo == "bu" or tpArquivo == "busa":
                    url = urlSecao + f"{cdHash}/{nmArquivo}"
                    uf = response.meta.get("uf")
                    yield scrapy.Request(url=url, callback=self.parse_bu, meta={'uf': uf, 'timestamp': timestamp, 'status': status})

    # baixa os BUs
    def parse_bu(self, response):
        filename = response.url.split("/")[-1]


        timestamp = response.meta.get("timestamp")
        status = response.meta.get("status")

        yield {"arquivo": filename, "uf": response.meta.get("uf"), "url": response.url, "timestamp": timestamp, "status": status, "data":response.body}



