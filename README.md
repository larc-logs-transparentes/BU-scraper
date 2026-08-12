# BU Scraper

Este script realiza o download dos Boletins de Urna (BUs) gerados pelas urnas eletrônicas durante uma eleição, conforme instruções disponíveis [aqui](https://www.tse.jus.br/eleicoes/informacoes-tecnicas-sobre-a-divulgacao-de-resultados).

## Build
Requer `docker-compose` instalado.\
Após clonar o repositório, inicie o build com `docker-compose build`.\
Esse processo baixa e descompacta os BUs das eleições municipais de 2024, juntos de seus metadados (aprox. 2,8 GB), portanto pode levar algum tempo.


## Scraper
Para executar o scraper, basta usar o comando\
`docker-compose run scraper`\
e seguir as instruções.\
\
É possível executar o scraper passando as informações necessárias por linha de comando, na forma\
`docker-compose run scraper --dir <diretorio> --pleito <pleito>`\
\
Há também um script de comparação de BUs, que pode ser executado com o comando\
`python3 comparar_BUs.py <diretorio_1> <diretorio_2>`\
\
O scraper roda em um container Docker e se conecta automaticamente ao banco de dados MongoDB definido no docker-compose. Cada sessão de scraping gera uma nova coleção no banco, nomeada conforme o diretório informado, onde ficam armazenados os metadados dos BUs baixados.\


### Timestamp de processamento

Cada BU possui um `timestamp_processamento`, que representa o momento em que o TSE processou/recebeu aquele BU.

Esse valor é obtido pelo BU Scraper a partir dos campos `dr` (data) e `hr` (hora) retornados pelo TSE para cada BU. Os dois campos são combinados para formar o timestamp correspondente àquele arquivo.

Dessa forma, o `timestamp_processamento` é específico para cada BU, permitindo identificar individualmente o momento de processamento/recebimento informado pelo TSE.

O timestamp não é extraído do conteúdo ASN.1 do BU e não é gerado pelo LogServer. Ele é uma informação fornecida pelo TSE e coletada pelo BU Scraper durante o processo de scraping.

Além de ser armazenado junto aos metadados no MongoDB, o timestamp de cada BU é registrado no arquivo `bu_index.json`, gerado ao final da raspagem em:

`dados/json_index/<diretorio>/bu_index.json`

O `bu_index.json` relaciona cada arquivo de BU ao seu respectivo timestamp de processamento. Sua estrutura contém uma entrada para cada BU, por exemplo:

```json
{
  "o00407-0101500020092.bu": {
    "timestamp": "2024-10-06 14:23:10"
  }
}
```

Assim, o arquivo funciona como um índice que permite associar diretamente cada BU ao seu `timestamp_processamento`.

Durante a população do LogServer, o script `populate_db.py` possui a opção `--index-json`, que permite informar o caminho do `bu_index.json` gerado pelo BU Scraper:

```bash
python3 populate_db.py /dados/boletins \
    --index-json /dados/json_index/primeiro_turno/bu_index.json
```

Quando essa opção é utilizada, o `populate_db.py` consulta o `bu_index.json` e, para cada BU que possui uma entrada correspondente no índice, utiliza o valor de `timestamp` registrado para enviar o campo `timestamp_processamento` junto com o BU para o LogServer.

Dessa forma, o `bu_index.json` permite que o `timestamp_processamento` específico de cada BU seja transportado do BU Scraper para o LogServer. Caso o arquivo não seja informado ou não exista uma entrada correspondente para determinado BU, o arquivo é enviado normalmente, sem o campo `timestamp_processamento`.



### Aviso
É comum receber erros 404 ao iniciar o scraper e selecionar o pleito, o que não impede seu funcionamento. Caso o pleito escolhido não tenha ocorrido em determinado estado brasileiro, o servidor do TSE não terá o arquivo de configuração correspondente, resultando em erro. Esses erros são ignorados automaticamente pelo scraper, que processa apenas os arquivos acessíveis.


## Populando logserver
Com o script `populate_db.py` é possível enviar os BUs na ordem cronológica de recebimento a um logserver local, disponível [aqui](https://github.com/larc-logs-transparentes/config/tree/main). É necessário, além dos arquivos de BU baixados, que seus metadados estejam preenchidos no banco de dados, o que pode ser feito rodando o scraper. Após isso, com o logserver rodando, basta executar o script com `python3 populate_db.py` e seguir as instruções.


## Mongosh
É possível consultar e filtrar os BUs baixados e logados no banco de dados (mongodb) por meio do terminal mongosh, com o comando\
`docker-compose run mongosh`\
\
Para consultar as tabelas de BUs de cada sessão de scraping, use o comando `show collections`.\
Para listar todos os BUs de uma tabela, use o comando `db.<nome_da_tabela>.find()`.\
\
É possível filtrar e ordenar buscas concatenando funções. Por exemplo, para ordenar os BUs na ordem cronológica em que foram recebidos, use o comando `db.<nome_da_tabela>.find().sort({ timestamp: 1 })`, e para filtrar somente os BUs com estado "Totalizado" e então ordená-los em ordem cronológica, use o comando `db.<nome_da_tabela>.find({ status: "Totalizado" }).sort({ timestamp: 1 })`