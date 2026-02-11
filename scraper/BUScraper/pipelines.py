import os
from pathlib import Path
import pymongo 



class BuscraperPipeline:

    def open_spider(self, spider):
        # Mongo metadados
        mongo_host = os.getenv("MONGO_HOST", "mongodb://localhost:27017/")
        self.client = pymongo.MongoClient(mongo_host)
        db = self.client["bu"]
        self.colecao = db[spider.diretorio]

        # Copia em disco
        self.dir = os.getenv("DADOS_DIR", "./dados") + "/BUs/" + spider.diretorio + "/" 
        

    def process_item(self, item, spider):
        path = self.dir + item.get("uf") + "/" + str(item.get("arquivo"))

        # Salva em disco e no Banco de dados
        Path(path).write_bytes(item.get("data"))

        meta = {"arquivo": item.get("arquivo"), "path": path, "url": item.get("url"), "timestamp": item.get("timestamp"), "status": item.get("status")}
        self.colecao.insert_one(meta)

        return item

    #Envia tudo para o backend
    def close_spider(self, spider):
        self.client.close()
    

