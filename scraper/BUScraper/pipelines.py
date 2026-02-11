import os
from pathlib import Path
import pymongo 
from queue import Queue
from threading import Thread


class BuscraperPipeline:

    def open_spider(self, spider):
        # Mongo metadados
        mongo_host = os.getenv("MONGO_HOST", "mongodb://localhost:27017/")
        self.client = pymongo.MongoClient(mongo_host)
        db = self.client["bu"]
        self.colecao = db[spider.diretorio]

        # Copia em disco
        self.dir = os.getenv("DADOS_DIR", "./dados") + "/BUs/" + spider.diretorio + "/" 
        
        # Bufferização de insersão
        self.buffer = []
        self.buffer_size = 150

        # I/O Paralelo
        self.queue = Queue(maxsize=1000)
        self.worker = Thread(target=self.writer, daemon=True)
        self.worker.start()

    def process_item(self, item, spider):
        path = self.dir + item.get("uf") + "/" + str(item.get("arquivo"))

        # Salva em disco e no Banco de dados
        self.queue.put((path, item.get("data")))

        meta = {"arquivo": item.get("arquivo"), "path": path, "url": item.get("url"), "timestamp": item.get("timestamp"), "status": item.get("status")}
        self.buffer.append(meta)
        if len(self.buffer) >= self.buffer_size :
            self.colecao.insert_many(self.buffer)
            self.buffer.clear()

        return item

    #Envia tudo para o backend
    def close_spider(self, spider):
        if self.buffer : 
            self.colecao.insert_many(self.buffer)
            self.buffer.clear()
        self.queue.join()
        self.client.close()
    
    def writer(self):
        while True:
            path, data = self.queue.get()
            try:
                Path(path).write_bytes(data)
            finally:
                self.queue.task_done()

