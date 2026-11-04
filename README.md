# BU Scraper

Baixa os Boletins de Urna (BUs) gerados pelas urnas eletrônicas durante uma eleição, conforme as [informações técnicas do TSE](https://www.tse.jus.br/eleicoes/informacoes-tecnicas-sobre-a-divulgacao-de-resultados), e registra cada arquivo em um catálogo SQLite local.

O programa descobre os locais pelas configurações do TSE (`ele-c.json`, `cm`, `cs`) e obtém os nomes exatos dos arquivos em cada **arquivo auxiliar de seção** (`aux`). Ele não adivinha nomes de arquivos.

## Requisitos
- [uv](https://docs.astral.sh/uv/) e Python 3.12 ou superior, **ou** Docker.
- Opcional: o CLI `sqlite3`, para consultar o catálogo (há alternativa em Python abaixo).

## Uso com uv

```bash
uv sync --locked
uv run bu-scraper pleitos                       # lista os pleitos publicados
uv run bu-scraper download --dir minha_sessao --pleito 3221
```

Por padrão usa `$DADOS_DIR` (ou `./dados`) para os arquivos e para o catálogo (`catalogo.sqlite3`). O diretório pode ser passado com `--output`.

### Pleito não é eleição
O `--pleito` é o **dia de votação**, não o cargo. Cada pleito reúne várias eleições; por exemplo, o pleito `3221` (25/10/2026, 2º turno) contém a eleição `6258` (presidente) e a `6260` (governador). Usar um código de eleição em `--pleito` dá erro de "pleito não encontrado". O BU da urna traz todas as eleições da seção de uma vez, então não há escolha de cargo. `uv run bu-scraper pleitos` mostra os pleitos e suas eleições.

### Testando com poucos BUs
Sem filtro, o programa baixa o **Brasil inteiro**. Para testar, filtre por local (a zona abaixo tem 120 seções e leva poucos segundos):

```bash
uv run bu-scraper download --dir teste --pleito 3221 \
  --uf ac --municipio 01457 --zona 0003
```

Para uma única seção, acrescente `--secao 0168`. Os códigos de município são do TSE (**não** do IBGE); códigos numéricos curtos recebem zeros à esquerda. Repita `--uf` para várias UFs. Seções agregadas também indexam e baixam a seção principal.

Para descobrir os códigos de município e zona de uma UF, consulte o arquivo de configuração dela, que lista `mu[].cd` (código), `nm` (nome) e `zon[].cd` (zonas):
`https://resultados.tse.jus.br/oficial/<ciclo>/arquivo-urna/<pleito>/config/<uf>/<uf>-p<pleito com 6 dígitos>-cs.json`
(ex.: `.../ele2026/arquivo-urna/3221/config/sc/sc-p003221-cs.json`).

### Tipos de arquivo
Por padrão só os BUs são baixados. Os outros tipos são bem maiores (medidos em 292 seções de Joinville/SC):

| Tipo | O que é | Tamanho médio | Parte do volume |
|---|---|---|---|
| `bu` | Boletim de urna (resultado da seção) | ~1 KB | 0,4% |
| `busa` | BU de seção agregada | não medido | — |
| `rdv` | Registro digital do voto | ~3 KB | 1,1% |
| `vota` | Assinaturas | ~63 KB | 24% |
| `log` | Log de funcionamento da urna | ~195 KB | **73%** |

`--tipos bu,rdv` custa pouco mais que só `bu`; `log` e `vota` é que pesam.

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

Reexecutar o mesmo comando **retoma** a coleta: as configurações são revalidadas (ETag), arquivos já baixados são pulados e as falhas são refeitas. Nada é duplicado no catálogo. Cada seção ainda custa uma requisição condicional (aux) para reconferir se há recibos novos, o que torna a reexecução rápida, mas não instantânea em coletas grandes.

### Desempenho
Medidas em uma conexão de ~30 Mbit/s (variam com a rede e o servidor do TSE):

| Amostra | Requisições | Tempo |
|---|---|---|
| 120 seções, só BUs | 242 | ~4 s |
| 292 seções, 4 tipos (77 MB) | 1.462 | 20 a 33 s |

Projeção linear para as 499.248 seções do país: **~3,5 h só com BUs** (~1 milhão de requisições) e **~9 a 10 h com os 4 tipos** (~2,5 milhões de requisições e ~133 GB). É uma extrapolação de uma amostra, sem contar pausas por 403/429.

### Outros comandos

```bash
uv run bu-scraper status --dir minha_sessao   # resumo do catálogo, sem tocar o TSE
uv run bu-scraper verify --dir minha_sessao   # confere tamanho e SHA-256 dos arquivos
```

`verify` marca arquivos ausentes ou corrompidos como inválidos; o próximo `download` os baixa de novo. Códigos de saída: `0` sem falhas, `1` falha ou verificação sem sucesso, `130` interrupção (Ctrl+C).

## Uso com Docker

```bash
docker-compose build
docker-compose run --rm scraper pleitos
docker-compose run --rm scraper download --dir minha_sessao --pleito 3221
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

Todos os tipos de uma seção ficam **na mesma pasta**, a do recibo, distinguidos pela extensão do arquivo: `...-bu.dat`, `...-rdv.dat`, `...-log.jez`, `...-vota.vsc`. Para listar, por exemplo, todos os logs: `find dados/BUs/minha_sessao -name '*-log.jez'`. O diretório do **hash do recibo** evita que dois BUs com o mesmo nome e hashes diferentes (retransmissões) se sobrescrevam; uma seção retransmitida tem uma pasta por recibo.

O `dados/` é relativo à pasta onde você roda o comando (ou `$DADOS_DIR`). O caminho exato de cada arquivo está na coluna `path` do catálogo.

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

> **Atenção:** o script ainda **reenvia todos os BUs da sessão a cada execução** e não guarda o que já enviou; não o use para envios incrementais. O endereço do backend está fixo no código (`BACKEND_URL = http://127.0.0.1:9090`). Pelo código do backend (`fabricaLogServer_backEnd`), o endpoint `/bu/create` só aceita nomes terminando em `.bu` ou `.busa`, enquanto os arquivos do TSE terminam em `-bu.dat`; isso não foi testado contra um backend em execução e precisa ser conferido antes de usar.

## Consultando o catálogo
Com o CLI `sqlite3` (ou qualquer cliente SQLite):

```bash
sqlite3 dados/catalogo.sqlite3 "SELECT sessao, tipo, COUNT(*) FROM arquivos GROUP BY sessao, tipo"
sqlite3 dados/catalogo.sqlite3 \
  "SELECT arquivo, timestamp, status FROM arquivos WHERE sessao='minha_sessao' ORDER BY timestamp LIMIT 10"
```

Para filtrar por estado de totalização: `... WHERE status = 'Totalizado' ORDER BY timestamp`. Sem o CLI `sqlite3`, o mesmo em Python:

```bash
uv run python -c "import sqlite3; print(sqlite3.connect('dados/catalogo.sqlite3').execute('SELECT tipo, COUNT(*) FROM arquivos GROUP BY tipo').fetchall())"
```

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
