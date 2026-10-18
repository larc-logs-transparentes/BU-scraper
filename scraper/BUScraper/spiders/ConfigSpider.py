import os
import json
import redis
import scrapy

from datetime import datetime, timedelta, timezone


class ConfigSpider(scrapy.Spider):
    name = "ConfigSpider"
    BASE = "https://resultados.tse.jus.br/oficial"
    start_urls = [f"{BASE}/comum/config/ele-c.json"]

    def __init__(self, diretorio, pleito="hoje", *args, **kwargs):
        super(ConfigSpider, self).__init__(*args, **kwargs)
        self.diretorio = diretorio
        self.pleito = (pleito or "hoje").strip()
        self.ufs = ["ac", "al", "am", "ap", "ba", "ce", "df", "es", "go", "ma", "mg", "ms", "mt", "pa", "pb", "pe", "pi", "pr", "rj", "rn", "ro", "rr", "rs", "sc", "se", "sp", "to", "zz"]

        redis_host = os.getenv("REDIS_HOST", "localhost")
        redis_port = int(os.getenv("REDIS_PORT", 6379))
        self.redis_queue = redis.Redis(redis_host, redis_port, db=0)
        self.redis_queue.delete('aux_queue')

    @staticmethod
    def _data(pleito):
        return datetime.strptime(pleito["dt"], "%d/%m/%Y").date()

    def selecionar(self, pleitos):
        """
        'hoje' (padrao): pleitos da data mais recente que nao esteja no futuro
                         (em horario de Brasilia). No dia da eleicao = a eleicao de hoje.
        'todos'        : todos os pleitos do arquivo (inclui 2024 e suplementares, MUITO grande)
        '3220,3221'    : codigos de pleito especificos
        """
        escolha = self.pleito.lower()
        if escolha == "todos":
            return pleitos

        if escolha in ("hoje", "recente"):
            hoje = datetime.now(timezone(timedelta(hours=-3))).date()
            passados = [p for p in pleitos if self._data(p) <= hoje]
            if not passados:
                return []
            ultima = max(self._data(p) for p in passados)
            return [p for p in passados if self._data(p) == ultima]

        codigos = {c.strip() for c in escolha.split(",") if c.strip()}
        return [p for p in pleitos if p["cd"] in codigos]

    # processa o arquivo de configuracao de eleicoes e constroi a url para os arquivos de configuracao de secao
    def parse(self, response):
        dados = response.json()
        pleitos = dados.get("pl", [])
        escolhidos = self.selecionar(pleitos)

        if not escolhidos:
            recentes = sorted(pleitos, key=self._data)[-10:]
            self.logger.error(
                f"Nenhum pleito encontrado para '{self.pleito}'. Ultimos pleitos disponiveis: "
                + ", ".join(f"{p['cd']} ({p['dt']}, {p.get('c')})" for p in recentes)
            )
            return

        for p in escolhidos:
            pleito = p["cd"]
            # a partir de 2026 o ciclo vem dentro de cada pleito (antes era um campo unico na raiz)
            ciclo = p.get("c") or dados.get("c")
            urlBase = f"{self.BASE}/{ciclo}/arquivo-urna/"
            self.logger.info(f"Pleito {pleito} ({p['dt']}, ciclo {ciclo})")

            for uf in self.ufs:
                filename = f"{uf}-p{pleito.zfill(6)}-cs.json"
                url = urlBase + f"{pleito}/config/{uf}/{filename}"
                yield scrapy.Request(
                    url=url,
                    callback=self.parse_secoes_config,
                    meta={'urlBase': urlBase, 'pleito': pleito}
                )

    # processa os arquivos de configuracao de secao e controi a url para os arquivos auxiliares de secao
    def parse_secoes_config(self, response):
        urlBase = response.meta['urlBase']
        dados = response.json()
        cdPleito = dados.get('cdp') or response.meta['pleito']

        for abrangencia in dados['abr']:
            uf = abrangencia['cd'].lower()
            dir = os.getenv("DADOS_DIR", "./dados") + "/BUs/" + self.diretorio + "/" + uf + "/"
            os.makedirs(dir, exist_ok=True)

            for municipio in abrangencia['mu']:
                cdMunicipio = municipio['cd'].zfill(5)

                for zona in municipio['zon']:
                    cdZona = zona['cd'].zfill(4)

                    for secao in zona['sec']:
                        if 'nsp' not in secao:
                            nSecao = secao['ns'].zfill(4)

                            filename = f"p{cdPleito.zfill(6)}-{uf}-m{cdMunicipio}-z{cdZona}-s{nSecao}-aux.json"
                            url = urlBase + f"{cdPleito}/dados/{uf}/{cdMunicipio}/{cdZona}/{nSecao}/{filename}"
                            item = {'url': url, 'uf': uf}
                            self.redis_queue.lpush('aux_queue', json.dumps(item))
