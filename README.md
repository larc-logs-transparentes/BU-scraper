# BU Scraper

Baixa os Boletins de Urna (BUs) gerados pelas urnas eletrônicas durante uma eleição, conforme as [informações técnicas do TSE](https://www.tse.jus.br/eleicoes/informacoes-tecnicas-sobre-a-divulgacao-de-resultados), e registra cada arquivo em um catálogo SQLite local.

O programa descobre os locais pelas configurações do TSE (`ele-c.json`, `cm`, `cs`) e obtém os nomes exatos dos arquivos em cada **arquivo auxiliar de seção** (`aux`). Ele não adivinha nomes de arquivos.

## Requisitos
- [uv](https://docs.astral.sh/uv/) e Python 3.12 ou superior, **ou** Docker.

## Uso com uv

```bash
uv sync --locked
uv run bu-scraper pleitos                       # lista os pleitos publicados
uv run bu-scraper download --dir minha_sessao --pleito 3221
```

Por padrão usa `$DADOS_DIR` (ou `./dados`) para os arquivos e para o catálogo (`catalogo.sqlite3`). O diretório pode ser passado com `--output`.

Para testar com poucos BUs, filtre por local:

```bash
uv run bu-scraper download --dir teste --pleito 3221 \
  --uf ac --municipio 01457 --zona 0003
```

Os códigos de município são do TSE (não do IBGE); códigos numéricos curtos recebem zeros à esquerda. Repita `--uf` para várias UFs. Seções agregadas também indexam e baixam a seção principal.

### Opções do `download`

| Opção | Padrão | Descrição |
|---|---|---|
| `--dir` | (obrigatória) | Nome da sessão: identifica o conjunto de BUs no catálogo e a pasta dos BUs |
| `--pleito` | (obrigatória) | Código do pleito (veja `pleitos`) |
| `--tipos` | `bu,busa` | Tipos de arquivo: `bu`, `busa`, `rdv`, `log`, `vota` |
| `--uf`, `--municipio`, `--zona`, `--secao` | todos | Filtros geográficos |
| `--concurrency` | 64 | Requisições simultâneas |
| `--rate-limit` | 80 | Requisições por segundo (máximo 100) |
| `--retries`, `--timeout` | 5, 120 | Tentativas extras e timeout de leitura (s) |

Reexecutar o mesmo comando **retoma** a coleta: as configurações são revalidadas (ETag), arquivos já baixados são pulados e as falhas são refeitas. Nada é duplicado no catálogo.

### Outros comandos

```bash
uv run bu-scraper status --dir minha_sessao   # resumo do catálogo, sem tocar o TSE
uv run bu-scraper verify --dir minha_sessao   # confere tamanho e SHA-256 dos arquivos
```

`verify` marca arquivos ausentes ou corrompidos como inválidos; o próximo `download` os baixa de novo. Códigos de saída: `0` sem falhas, `1` falha ou verificação sem sucesso, `130` interrupção (Ctrl+C).

## Uso com Docker

```bash
docker-compose build
docker-compose run scraper pleitos
docker-compose run scraper download --dir minha_sessao --pleito 3221
```

Os arquivos ficam em `./dados` (ou em `$DADOS_HOST_DIR`). **Mudança de uso:** o comando agora tem subcomando (`download`), e a escolha do pleito não é mais interativa; use `pleitos` para listá-los.

O scraper não precisa de nenhum serviço além do container dele. Os serviços `mongo` e `mongosh` ficam no perfil `legado` e só servem para restaurar os dados das eleições municipais de 2024 (aprox. 2,8 GB, build demorado): `docker-compose --profile legado up mongo`. O scraper **não usa** esse Mongo.

## Limites e proteções
- O TSE limita o acesso a **100 requisições por segundo por IP**; a CLI recusa valores maiores. Use um processo por IP.
- HTTP 403/429 pausa todas as requisições por pelo menos 10 minutos (ou o `Retry-After`).
- Falhas de rede e HTTP 5xx têm até 5 tentativas com backoff exponencial.
- 20 respostas 404 seguidas interrompem a execução, para evitar bloqueio de IP.
- Os arquivos são gravados em `.part` e renomeados de forma atômica. Um lock impede dois processos no mesmo diretório.

## Dados gerados

```text
dados/
  BUs/<sessao>/<uf>/<municipio>/<zona>/<secao>/<hash-do-recibo>/<arquivo>
  metadata/oficial/.../<nome>.<sha256>.json       # configurações de origem, versionadas por hash
```

O diretório do **hash do recibo** evita que dois BUs com o mesmo nome e hashes diferentes (retransmissões) se sobrescrevam.

O catálogo é o arquivo `catalogo.sqlite3` no diretório de dados, com as tabelas (todas com a coluna `sessao`):

| Tabela | Conteúdo |
|---|---|
| `arquivos` | Um registro por arquivo completo: `arquivo`, `path`, `url`, `timestamp` (recebimento no TSE), `status`, `pleito`, `uf`, `municipio`, `zona`, `secao`, `hash`, `tipo`, `tamanho`, `sha256`, `caminho_relativo`, `baixado_em`, `invalido` |
| `secoes` | Estado de cada seção: `aux_status` (`disponivel`, `pendente`, `nao_publicado`, `agregada`, `falha`) |
| `metadados` | Documentos de origem e ETags, para requisições condicionais |
| `execucoes` | Histórico das execuções |

Só há um escritor por vez (um lock no diretório impede dois processos), mas o catálogo pode ser lido durante a coleta (modo WAL).

## Populando o logserver
`populate_db.py` envia os BUs, na ordem cronológica de recebimento, a um logserver local ([config](https://github.com/larc-logs-transparentes/config/tree/main)). Ele lê o catálogo `<DADOS_DIR>/catalogo.sqlite3`, que o `download` preenche, e ignora arquivos inválidos e tipos que não sejam BU.

```bash
uv sync --group scripts
uv run --group scripts python populate_db.py
```

> **Atenção:** o script ainda reenvia todos os BUs da sessão a cada execução; não use para envios incrementais.

## Consultando o catálogo
Com o CLI `sqlite3` (ou qualquer cliente SQLite):

```bash
sqlite3 dados/catalogo.sqlite3 "SELECT sessao, tipo, COUNT(*) FROM arquivos GROUP BY sessao, tipo"
sqlite3 dados/catalogo.sqlite3 \
  "SELECT arquivo, timestamp, status FROM arquivos WHERE sessao='minha_sessao' ORDER BY timestamp LIMIT 10"
```

Para filtrar por estado de totalização: `... WHERE status = 'Totalizado' ORDER BY timestamp`.

## Comparando duas sessões
`uv run python scripts/comparar_BUs.py <diretorio_1> <diretorio_2>` compara dois diretórios de BUs arquivo a arquivo.

## Desenvolvimento

```bash
uv sync --locked --group dev
uv run pytest -q
uv run ruff check src tests
uv run ruff format --check src tests
```

Os testes usam um espelho HTTP local do TSE e um catálogo SQLite temporário; não precisam de rede nem de serviços externos.
