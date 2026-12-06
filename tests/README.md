# Suíte de regressão ARAC-01

52 testes que travam o comportamento do back-end serverless: segurança dos 4
endpoints, política de janela histórica, logging em filesystem somente leitura,
qualidade de dados do coletor e o ciclo `run_serverless_cycle` com serviços
simulados (Binance, Supabase, QStash, sentimento, webhook).

## Como executar

```bash
# 1) Runtime + dependências de teste
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt

# 2) Rodar tudo (runner puro, um subprocess por módulo — isola o cache de env)
python tests/run_all.py

# 2b) Alternativa com pytest
python -m pytest tests/ -v
```

Observação: rode sempre a partir da raiz do repositório (os artefatos de ML
`ml_models.pkl`/`ml_scalers.pkl` são carregados por caminho relativo).

## Módulos

| Módulo | O que trava |
|---|---|
| `test_api_http_contract.py` | Contrato HTTP da superfície `/api` (ARAC-01.4): **todas as respostas são `application/json`, jamais HTML**; falha de enqueue nunca mascarada como sucesso; 404 JSON para endpoint inexistente; sem `/docs`/`/redoc`. Define env cedo (compartilha `PUBLIC_BASE_URL` com o módulo de endpoints por causa do cache de `config.settings` sob pytest). |
| `test_endpoint_security.py` | Os 14 testes de endpoints da rodada de validação original (preservados 1:1) + validação de `DATABASE_URL` e alias do DatabaseManager. **Precisa ser o primeiro módulo** (define env antes de `config.settings` ser importado/cached). |
| `test_deploy_readiness.py` | Prontidão de deploy (ARAC-01.3): dependências declaradas no pyproject.toml (fonte do build Vercel), paridade dirigida com requirements.txt (divergência local-only: matplotlib/seaborn), imports da cadeia serverless declarados, dev-deps fora dos manifests, sentry <3, runtime 3.12 fixado, vercel.json coerente e artefatos ML carregáveis. |
| `test_qstash_publish.py` | Publicação no QStash (ARAC-01.5): destination **cru** no path (formato do SDK oficial — regressão da causa raiz do 400), cabeçalhos documentados, dedupe id horário estável, corpo do erro 400/401 aparece na exceção **sem vazar token**, 2xx sem `messageId` não é sucesso. Usa `FakeQStash` local (127.0.0.1). |
| `test_qstash_receiver_protocol.py` | Protocolo do receiver QStash (ARAC-01.6): claim `body` **com e sem padding** aceita (causa raiz do 401 em produção), assinatura com padding aceita (compat PyJWT/SDK oficial), claims obrigatórias (iss/sub/exp/nbf) exigidas, rotação de keys, corpo adulterado/expirado/sub errado rejeitados, JSON com espaços/unicode/emoji (hash sobre bytes brutos). Builder **independente** da implementação testada + **PyJWT como oráculo** (o mesmo verificador do SDK oficial). |
| `test_historical_window.py` | Mapeamento e política de janela: mínimo estrutural de cada detector (positivo e negativo), warm-up do FeatureEngineer e constantes de política. Inclui tripwire do bug conhecido do `detect_head_shoulders`. |
| `test_logging_serverless.py` | `setup_logging` em cwd somente leitura (Vercel), cwd gravável (arquivo local) e override por `LOG_FILE`. |
| `test_market_data_collector.py` | `mark_price` do funding rate (campo real da API), INSERT em `funding_rates`, degradação silenciosa em erro de DB. |
| `test_serverless_cycle.py` | Ciclo completo com serviços simulados: sugestão para sinal fresco, sinal antigo virando apenas telemetria, falhas (sem vela atual, histórico insuficiente, DB fora), degradação (coletor/sentimento fora), dedupe estável entre ciclos, fluxo de saída com release em falha e worker marcando run como `failed`. |

## Arquitetura dos testes

- **Sem dependência de framework**: cada módulo tem funções `test_*` com zero
  argumentos e um runner `__main__` (`helpers.run_tests`), então
  `python tests/<módulo>.py` também funciona isoladamente.
- **Zero rede e zero banco real**: Binance, Supabase, QStash e sentimento são
  stubs; as credenciais usadas são valores de teste inúteis (`test-cron-secret`,
  `test-current-key`). Nenhuma ordem real é colocada na Binance.
- **Fixtures determinísticas** (`pattern_fixtures.py`): OHLCV sintético
  calibrado para disparar cada detector em um índice conhecido. Os negativos
  (comprimentos truncados) provam os mínimos estruturais.

## Convenções

- **Assinaturas de teste**: o builder de `test_qstash_receiver_protocol.py` é
  independente da implementação em `api.common` (implementa a doc oficial com
  padding configurável) e usa PyJWT como oráculo — `tests/helpers.make_qstash_signature`
  produz apenas o formato canônico sem padding, então não exercita sozinho a
  variante com padding (limitação documentada; coberta pelo módulo novo).
- **FakeQStash** (`fake_qstash.py`): servidor HTTP local que captura request
  line/headers — usado para travar o formato de publicação no QStash sem
  credenciais reais.
- **Patch do frontend** (`deploy/frontend-patch/`): o roteamento `/api/*` em
  produção envolve dois projetos Vercel (backend aqui, Next.js em outra fonte).
  O patch (404 JSON em `/api/*` desconhecido + rewrites opcionais) é aplicado
  no projeto do frontend — ver `deploy/frontend-patch/README.md`.
- **Manifests de dependência**: a Vercel instala de `pyproject.toml` (uv) e o
  `requirements.txt` é a fonte local. `test_deploy_readiness.py` garante que
  pyproject ⊆ requirements com divergência exata `{matplotlib, seaborn}`
  (report CLI local) — qualquer drift desses arquivos quebra a suíte.
- Nenhum teste altera arquivos fora de `tempfile`/cwd temporário; o log local
  `bot_execution.log` criado por testes de logging é gitignored.
- `test_endpoint_security.py` muta `os.environ` no topo do módulo antes de
  importar `api.server`; ao adicionar módulos novos, mantenha este como o
  primeiro em ordem alfabética (ou use `run_all.py`, que isola por processo).
- `SENTRY_DSN` e `ALERT_WEBHOOK_URL` são forçados a vazio no `conftest.py` e nos
  módulos que importam `config.settings`/`api.server`: o `.env` local do
  desenvolvedor (carregado por `load_dotenv`) **não** vaza para os testes —
  nenhum evento vai para o Sentry real e nenhum webhook dispara.
- `init_sentry` (api/common.py) é compatível com qualquer sentry-sdk 2.x/3.x
  (degrada sem `enable_logs` em SDKs antigos) — validado contra 2.19.2 e 3.0.x.
- No Windows, `setup_logging` usa `stream.reconfigure()` (nunca recrie
  `TextIOWrapper` sobre o mesmo buffer: o GC do wrapper antigo fecha o buffer
  compartilhado e mata o processo com "I/O operation on closed file").
- Os fixtures aceitam `base=...` (datetime) para deslocar a janela temporal —
  prefira aritmética pura de `datetime` a `Series + pd.Timedelta` nos testes
  (DeprecationWarning de "generic unit" no NumPy).
- **Nunca simule filesystem não-gravável com `os.chmod(dir, 0o555)`**: no
  Windows o chmod mapeia para o atributo DOS read-only, que em diretórios é
  ignorado (arquivos são criados dentro dele normalmente). Use mocks
  determinísticos de `open` levantando `PermissionError`/`OSError(EROFS)`
  (ver `test_setup_logging_survives_readonly_cwd`).
