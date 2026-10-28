# BU Scraper

Baixa os Boletins de Urna (BUs) gerados pelas urnas eletrônicas durante uma eleição, conforme as [informações técnicas do TSE](https://www.tse.jus.br/eleicoes/informacoes-tecnicas-sobre-a-divulgacao-de-resultados), e registra cada arquivo no MongoDB.

O programa descobre os locais pelas configurações do TSE (`ele-c.json`, `cm`, `cs`) e obtém os nomes exatos dos arquivos em cada **arquivo auxiliar de seção** (`aux`). Ele não adivinha nomes de arquivos.

## Requisitos
- [uv](https://docs.astral.sh/uv/) e Python 3.12 ou superior, **ou** Docker.
- Um MongoDB acessível (o `docker-compose.yml` sobe um).

## Uso com uv

```bash
uv sync --locked
uv run bu-scraper pleitos                       # lista os pleitos publicados
uv run bu-scraper download --dir minha_sessao --pleito 3221
```

Por padrão usa `$DADOS_DIR` (ou `./dados`) para os arquivos e `$MONGO_HOST` (ou `mongodb://localhost:27017/`) para o banco. Ambos podem ser passados com `--output` e `--mongo`.

Para testar com poucos BUs, filtre por local:

```bash
uv run bu-scraper download --dir teste --pleito 3221 \
  --uf ac --municipio 01457 --zona 0003
```

Os códigos de município são do TSE (não do IBGE); códigos numéricos curtos recebem zeros à esquerda. Repita `--uf` para várias UFs. Seções agregadas também indexam e baixam a seção principal.

### Opções do `download`

| Opção | Padrão | Descrição |
|---|---|---|
| `--dir` | (obrigatória) | Nome da sessão: vira o nome da coleção no Mongo e a pasta dos BUs |
| `--pleito` | (obrigatória) | Código do pleito (veja `pleitos`) |
| `--tipos` | `bu,busa` | Tipos de arquivo: `bu`, `busa`, `rdv`, `log`, `vota` |
| `--uf`, `--municipio`, `--zona`, `--secao` | todos | Filtros geográficos |
| `--concurrency` | 64 | Requisições simultâneas |
| `--rate-limit` | 80 | Requisições por segundo (máximo 100) |
| `--retries`, `--timeout` | 5, 120 | Tentativas extras e timeout de leitura (s) |

Reexecutar o mesmo comando **retoma** a coleta: as configurações são revalidadas (ETag), arquivos já baixados são pulados e as falhas são refeitas. Nada é duplicado no Mongo.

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

O build da imagem `mongo` baixa e descompacta os BUs das eleições municipais de 2024 (aprox. 2,8 GB) e pode demorar. Para usar apenas o scraper com um Mongo já existente, aponte `--mongo` para ele e rode sem o compose (`uv run`).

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

No MongoDB (banco `bu`), para a sessão `<sessao>`:

| Coleção | Conteúdo |
|---|---|
| `<sessao>` | Um documento por arquivo completo: `arquivo`, `path`, `url`, `timestamp`, `status` (formato histórico) e `pleito`, `uf`, `municipio`, `zona`, `secao`, `hash`, `tipo`, `tamanho`, `sha256`, `caminho_relativo`, `baixado_em` |
| `<sessao>_secoes` | Estado de cada seção: `aux_status` (`disponivel`, `pendente`, `nao_publicado`, `agregada`, `falha`) |
| `<sessao>_metadados` | Documentos de origem e ETags, para requisições condicionais |
| `<sessao>_execucoes` | Histórico das execuções |

## Populando o logserver
`populate_db.py` envia os BUs, na ordem cronológica de recebimento, a um logserver local ([config](https://github.com/larc-logs-transparentes/config/tree/main)). Os metadados precisam estar no banco, o que o `download` faz. Ele ignora arquivos inválidos e tipos que não sejam BU.

```bash
uv sync --group scripts
uv run --group scripts python populate_db.py
```

## Mongosh
`docker-compose run mongosh` abre um terminal no banco. `show collections` lista as sessões, e `db.<sessao>.find().sort({ timestamp: 1 })` ordena os BUs por recebimento. Para filtrar por estado: `db.<sessao>.find({ status: "Totalizado" }).sort({ timestamp: 1 })`.

## Comparando duas sessões
`uv run python scripts/comparar_BUs.py <diretorio_1> <diretorio_2>` compara dois diretórios de BUs arquivo a arquivo.

## Desenvolvimento

```bash
uv sync --locked --group dev
uv run pytest -q
uv run ruff check src tests
uv run ruff format --check src tests
```

Os testes usam um espelho HTTP local do TSE e um MongoDB real; sem MongoDB acessível, eles são pulados. Defina `BU_TEST_MONGO` (padrão `mongodb://localhost:27017/`) para apontar para outra instância.
