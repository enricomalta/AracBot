# ARAC-01 — Estabilização do back-end

Status: implementado · Suíte: 52 testes (`python tests/run_all.py`) · Branch: `arena/98f18e81-aracbot`

## 1. Problema central: `historical.tail(24)`

`run_serverless_cycle` analisava `historical.tail(24)` com os detectores de
padrões. O maior requisito de janela dos detectores é 40 velas
(`detect_head_shoulders(window=40)`), portanto **nenhum sinal poderia jamais ser
emitido**: o ciclo rodava, gravava preço, criava previsão — mas o funil
`collected_signals → trade_suggestions → /api/approve-purchase → positions`
ficava estruturalmente vazio. Não se trata de "24 → 130" por tentativa e erro:
a política abaixo deriva dos requisitos reais de cada detector.

## 2. Mapeamento individual dos detectores (medido no código)

### 2.1 ContinuationPatterns.detect_triangles(window=20)
- Loop: `range(20, len-3)` → um sinal no índice `i` exige `i ≥ 20` e `i ≤ len-4`.
- **Convergência**: `prev_range` compara o range atual `[i-20, i)` com o range
  anterior `[i-40, i-20)`. Para `i < 40` o código faz fallback
  `prev_range = recent_range` → `convergence_ratio = 1.0` → `continue`.
  **Um triângulo só pode disparar com `i ≥ 40`.**
- Breakout: `next_price = close[i+1]` (vela de confirmação) → existe pois `i ≤ len-4`.
- **Mínimo estrutural: 44 velas** (i=40 acessível com len-3 > 40).

### 2.2 ContinuationPatterns.detect_flags_pennants(window=15)
- Loop: `range(15, len-5)` → `i ≤ len-6`.
- `_check_prior_move`: `start_idx = i - 30`; `i < 30` ⇒ movimento anterior
  impossível ⇒ sem sinal.
- **Mínimo estrutural: 36 velas** (i=30 com len-5 > 30).

### 2.3 ReversalPatterns.detect_double_tops_bottoms(window=25)
- Loop: `range(25, len-5)` → `i ≤ len-6`.
- RSI: `talib.RSI(close[max(0, i-39):i])`. A validação de divergência só é
  completa quando o pico/vale referenciado está em posição ≥ 14 do slice
  (warm-up do RSI). Padrões que terminam perto de `i` (caso das detecções
  relevantes) satisfazem isso para todo `i ≥ 25`.
- Ressalva conhecida (pré-existente, fora do escopo): para `i < 39` com
  pico/vale no início da janela de 25, `rsi1`/`rsi2` podem ser NaN; as
  comparações com NaN são `False` e o detector aceita com confiança 0.75 sem
  divergência. Essas posições são antigas (lag ≥ 33) e, com a política de
  frescor, **nunca se tornam sugerências** — apenas telemetria.
- **Mínimo estrutural: 31 velas** (loop vazio abaixo disso).

### 2.4 ReversalPatterns.detect_head_shoulders(window=40)
- Loop: `range(40, len-10)` → `i ≤ len-11`; segmento de 40 velas por `i`.
- **Mínimo estrutural: 51 velas.**
- **Bug pré-existente descoberto (tripwire no teste)**: `_find_peaks` retorna
  picos ordenados por valor (DESC), mas `_validate_head_shoulders` faz
  `left_shoulder, head, right_shoulder = peaks` esperando ordem cronológica.
  Como `peaks[0]` é o pico mais alto, a condição
  `head > left_shoulder * 1.01` é **insatisfatível**: o detector não emite
  sinal para nenhuma entrada (comprovado em 2.000 random walks de 80 velas:
  0 sinais). Corrigir isso é lógica quantitativa — fora do escopo ARAC-01
  conforme restrição. A política de janela mantém 72 ≥ 51 para que o detector
  rode integralmente quando o bug for corrigido em etapa futura.

### 2.5 ElliottWavePatterns
- `detect()` retorna `[]` (desabilitado por design, win rate 42%).

### 2.6 FeatureEngineer.create_technical_features (features do ciclo)
- Warm-ups: RSI(14/21) 14/21, MACD(12,26,9) **33** (linha sinal), BBANDS(20) 19,
  ATR(14) 14, ADX(14) 27, médias/volatilidade ≤ 20.
- `dropna()` remove todas as linhas com qualquer indicador NaN ⇒ a última vela
  só produz features com **34 velas** (fronteira medida: 33 → 0 linhas,
  34 → 1 linha). Abaixo disso o ciclo ainda funciona (`if not feature_df.empty`)
  mas não gera previsão.

### 2.7 Tabela-resumo

| Componente | Mínimo (velas 1h) | Restrição vinculante |
|---|---|---|
| Features ML (última linha) | 34 | warm-up MACD(12,26,9) = 33 |
| double tops/bottoms | 31 | loop `range(25, len-5)` |
| flags/pennants | 36 | movimento prévio 30 + loop |
| triangles | 44 | caminho prev-range exige i ≥ 40 + vela de breakout i+1 |
| head & shoulders | 51 | janela 40 + loop `range(40, len-10)` |

## 3. Política adotada (não arbitrária)

```
ANALYSIS_WINDOW_CANDLES   = 72   (1h) — máx(51) + ~40% de folga; 3 dias de contexto
SIGNAL_FRESHNESS_CANDLES  = 6          — maior lag "comprável" (5) + 1 de tolerância
```

- **72**: cobre o maior mínimo (51) com folga para qualquer pequena escassez de
  dados; cabe no fetch `limit=100` da Binance; dá contexto multi-dia para
  picos/vales. O guard do worker passa a exigir exatamente esse mínimo
  (fail-loud, QStash faz retry).
- **Frescor**: um sinal só se torna *sugestão* se a vela do padrão está a até 6
  velas da mais recente. Lags medidos dos detectores na posição mais recente
  possível: triangle 3, double_bottom 5, flags 5 ('continuation' — não
  comprável), head_shoulders 10 ('sell' — não comprável pelo ciclo). Portanto 6
  não silencia nenhum detector comprável.
- **Contexto × oportunidade (requisito 4)**:
  - *Todo* sinal detectado na janela continua indo para `collected_signals`
    (telemetria/contexto), agora com o **timestamp e preço da vela do padrão**
    (antes: timestamp do ciclo e preço atual — um padrão de 30h atrás era
    registrado como se tivesse sido detectado "agora").
  - O snapshot `market_data` passa a recortar as 10 velas **ao redor do padrão**,
    não as 10 finais da janela.
  - `dedupe_key` passa a usar a vela do sinal
    (`SYMBOL:pattern:buy:<ts da vela>`) em vez da vela mais recente. O mesmo
    padrão, enquanto permanecer dentro da política de frescor nos ciclos
    seguintes, produz a **mesma chave** → `ON CONFLICT DO NOTHING` no Supabase
    impede sugestões duplicadas. Antes, cada ciclo gerava uma chave nova para o
    mesmo padrão histórico.
  - O guard de frescor fica **no ponto de ação** (criação de sugestão), não na
    telemetria — exatamente "contexto sim, oportunidade não".

## 4. Logging serverless (requisito 1)

- `utils/helpers.py`: `setup_logging` tentava abrir `bot_execution.log` no cwd.
  No Vercel (`/var/task` somente leitura) isso derrubava **toda invocação** do
  worker com `PermissionError` antes de qualquer operação (reproduzido).
- Agora: stdout é sempre handler (capturado pelos logs da Vercel); o arquivo é
  best-effort — se `LOG_FILE` (env opcional) ou `cwd/bot_execution.log` não
  puderem ser abertos, cai para stdout-only com mensagem informativa. Comportamento
  local preservado (arquivo continua sendo criado em cwd gravável).

## 5. Qualidade de dados do coletor (requisito 5/6)

- `fetch_funding_rate` gravava `fundingRate` (ex.: `0.00006574`) no campo
  `mark_price`. Verificado ao vivo em `/fapi/v1/fundingRate` (resposta real):
  o endpoint retorna `markPrice` separado (ex.: `42254.10`). Corrigido para
  usar o campo da API (fallback `None`) e o INSERT em `funding_rates` passou a
  persistir `mark_price`.
- `_save_to_db` captura exceções (erro de DB do coletor degrada para log —
  nunca derruba o ciclo). Comportamento travado por teste.
- Correção de registro da análise anterior: os nomes de tabela em `_save_to_db`
  **estão corretos** (`funding_rates`, `market_dominance`, `macro_correlations`);
  a suspeita de mismatch estava errada e foi descartada.

## 6. Nunca sucesso em ciclo falho (requisito 6)

- Falhas duras (Binance sem vela 1m, histórico < 72, erro de persistência)
  propagam como `RuntimeError`; o worker marca `analysis_runs.status='failed'`
  com o erro e re-lança → 502/500 para o QStash → retry (Upstash-Retries: 3).
  Testado de ponta a ponta com assinatura QStash válida forjada.
- Coletor e sentimento degradam (log + defaults), por design — travado por teste
  que o ciclo completa nessas condições com `oi_ratio=1.0`/`funding=0`.
- Limitação documentada: `PredictionTracker.create_prediction` retorna `-1` em
  erro (log only) — o sumário do run registra `prediction_id=-1`, auditável;
  semântica mantida para não alterar contrato além do escopo.

## 7. Deploy serverless (requisito 7)

- **Limites**: confirmado na documentação oficial — funções Python têm **500 MB
  descomprimidos** (padrão) e **até 5 GB na beta Large Functions/Fluid Compute**
  (novos projetos já elegíveis). As dependências instaladas somam ≈ 311 MB ⇒
  **não é bloqueador**; nenhuma dependência foi removida.
  Fontes: vercel.com/changelog/python-vercel-functions-bundle-size-limit-increased-to-500mb;
  vercel.com/i/serverless-python; vercel.com/i/what-is-fastapi.
- **Runtime**: Python 3.12 é o padrão da Vercel (3.13/3.14 disponíveis);
  `pyproject.toml` exige ≥ 3.12 ✓. Wheel `ta_lib-0.8.4-cp312-manylinux`
  confirmada por download (`pip download --python-version 3.12`), então TA-Lib
  instala sem C library no runtime alvo.
- **vercel.json**: `maxDuration: 300` compatível (Fluid: 300s Hobby / 800s Pro);
  `includeFiles` dos .pkl ok; `.vercelignore` exclui apenas `models/versions/`.
- **Variáveis novas documentadas** em `.env.example`:
  `ANALYSIS_WINDOW_CANDLES`, `SIGNAL_FRESHNESS_CANDLES`, `LOG_FILE`.
- Sem `crons` no vercel.json — o agendamento é cron-job.org → `POST /api/cron`
  com bearer (design intencional; mantido).

## 8. Arquivos alterados

| Arquivo | Mudança |
|---|---|
| `utils/helpers.py` | `setup_logging` à prova de FS read-only (+ `_resolve_log_file`, override `LOG_FILE`) |
| `config/settings.py` | `ANALYSIS_WINDOW_CANDLES=72`, `SIGNAL_FRESHNESS_CANDLES=6` (documentados) |
| `main.py` | guard de histórico ≥ 72; janela `tail(72)`; guarda de frescor no ponto de sugestão; telemetria com ts/preço/contexto da vela do sinal; `dedupe_key` pela vela do sinal |
| `data/market_data_collector.py` | `mark_price` usa `markPrice` da API; INSERT persiste `mark_price` |
| `.env.example` | 3 variáveis novas documentadas |
| `tests/` (novo) | 52 testes em 5 módulos + fixtures determinísticas + runner (`run_all.py`) + README |
| `requirements-dev.txt` (novo) | pytest + httpx (somente dev) |
| `docs/ARAC01_BACKEND_STABILIZATION.md` (novo) | este documento |

**Front-end intocado** (0 arquivos de UI alterados — ver `git status`).

## 9. Limitações e pendências (para etapas futuras — não executar sem aprovação)

1. **`detect_head_shoulders` é código morto** (bug de ordenação de picos;
   tripwire `test_head_shoulders_validator_known_bug_pinned`). Correção = etapa
   de estratégia, requer aprovação.
2. **`double_bottom` não gera sugestão mesmo fresco**: ausente de
   `RiskManager.pattern_performance` → sizing 0. Regra de risco congelada no
   escopo ARAC-01 (testado e documentado).
3. **`flag_pennant` emite `'continuation'`** e o ciclo só age em `'buy'` —
   conversão existe só no backtester. Decisão de estratégia futura.
4. `PredictionTracker` usa conexões fora de context manager (leak em exceção) e
   retorna `-1` em erro de inserção.
5. Coletor: `liquidations`, `exchange_flow`, OI-histórico, dominância, IV e
   macro continuam stubs → tabelas correspondentes permanecem vazias (dados
   "—" na UI de Market).
6. Conexões do `DatabaseManager` não usam pool (uma conexão por método) —
   adequado ao volume atual, revisável com Fluid Compute.
7. Validação ao vivo com Supabase/Binance reais continua pendente de credenciais
   (executar `python tests/run_all.py` + um ciclo de staging quando disponível).

## 10. Portabilidade da suíte (Windows / versões locais)

Primeira rodada do usuário (Windows, Python 3.13) expôs três fragilidades, todas corrigidas:

1. **`sentry_sdk.init(..., enable_logs=True)`** quebrava o import de `api.server`
   com SDKs que não conhecem a opção (`TypeError: Unknown option 'enable_logs'`).
   `init_sentry` agora degrada em dois níveis (com/sem `enable_logs`), testado
   contra sentry-sdk 2.19.2 e 3.0.x — qualquer versão local ou do Vercel funciona.
2. **Re-wrap de stdout/stderr no Windows**: cada chamada de `setup_logging`
   recriava `TextIOWrapper(sys.stdout.buffer)`; o GC do wrapper antigo fechava o
   buffer compartilhado e o processo morria com
   `ValueError('I/O operation on closed file.')` + `lost sys.stderr` (mecanismo
   reproduzido). Agora usa `stream.reconfigure(encoding='utf-8')`, que não cria
   objetos novos.
3. **`.env` local vazando nos testes** (`load_dotenv`): `SENTRY_DSN` e
   `ALERT_WEBHOOK_URL` são forçados a vazio nos módulos de teste e no `conftest`
   — nenhum evento vai para Sentry real e nenhum webhook dispara durante os
   testes (requisito "sem credenciais de produção nos testes").
4. Handlers de logging presos a buffers de `redirect_stdout` são desmontados ao
   fim de cada teste (`fresh_logging`), evitando flush em arquivo fechado no
   shutdown do interpretador.
5. Offsets de timestamp dos fixtures usam aritmética pura de `datetime`
   (`build_*(..., base=...)`) em vez de `Series + pd.Timedelta`, eliminando o
   DeprecationWarning de "generic unit" do NumPy observado em versões locais.

Validação dupla executada: suíte 52/52 com sentry-sdk 3.0.2 **e** com 2.19.2.

6. **Simulação de FS read-only no Windows**: `os.chmod(dir, 0o555)` não torna um
   diretório inacritável no Windows — o chmod mapeia para o atributo DOS
   read-only, que em diretórios é ignorado pelo sistema (arquivos continuam
   sendo criados dentro dele; a escrita real é controlada por permissões NTFS).
   Fontes: documentação do `os.chmod` ("you can only set the file's read-only
   flag with it"), discuss.python.org (CPython: "you can still add and remove
   files and directories from a 'readonly' directory") e Microsoft Q&A ("it
   does not prevent writing or deleting in the folder"). O teste
   `test_setup_logging_survives_readonly_cwd` foi reescrito com **mock
   determinístico**: `builtins.open` passa a levantar `PermissionError` e
   `OSError(EROFS)` ao abrir `bot_execution.log` (dois cenários no mesmo
   teste). Assertions fortalecidas (stdout funciona + nenhum `FileHandler`
   instalado + nenhum arquivo criado), sem `skip`/`xfail`, sem depender de
   enforcement de permissões do SO — comprovado pela suíte passar 52/52
   também rodando como root (chmod ignorado). O fallback do
   `setup_logging` (stdout-only) já estava correto em produção; o defeito era
   da simulação do teste, não do código.

Validação dupla executada: suíte 52/52 com sentry-sdk 3.0.2 **e** com 2.19.2.

## 11. ARAC-01.3 — Deploy Python na Vercel: dependências e inicialização

### Causa raiz do `ModuleNotFoundError: No module named 'sentry_sdk'`

Desde outubro/2025 a Vercel instala dependências Python com **uv** e, quando o
projeto tem `pyproject.toml`, **ele tem precedência sobre `requirements.txt`**
(vercel/vercel#14041). Nosso `pyproject.toml` tinha tabela `[project]` **sem
`dependencies`**, então o build de produção **não instalou pacote algum**; a
primeira importação de terceiros de `api/server.py` é `import sentry_sdk`
(linha 4) → crash em toda invocação.

Evidências:
- Reprodução local 1:1 (venv sem dependências): crash idêntico ao log da Vercel.
- Documentação: changelog da Vercel (uv default) e docs/functions/runtimes/python.
- Casos de terceiros com a mesma assinatura ("requirements.txt ignored when
  pyproject.toml exists").

O build real da Vercel (`vercel build`) não pôde ser executado no sandbox —
exige projeto vinculado/credenciais (`vercel pull`). A confirmação definitiva
acontecerá no próximo deploy do usuário.

### Correções

1. `pyproject.toml`: `[project.dependencies]` declarado — agora **fonte
   autoritativa do build Vercel** (13 deps de inferência). matplotlib/seaborn
   ficam de fora de propósito: nada da cadeia serverless os importa (só o CLI
   local `--mode report`) e o cluster deles custa ~110 MB do limite de 500 MB.
2. `requirements.txt`: fonte pip para máquinas locais — mantém
   matplotlib/seaborn; sentry-sdk preso em `>=2.19.2,<3.0.0` (a 3.x removeu o
   extra `[fastapi]`). Divergência documentada e travada por teste.
3. `.python-version`: `3.12` (runtime fixado; `requires-python` `>=3.12,<3.13`).
4. `vercel.json`: `excludeFiles` para `tests/**, docs/**, scripts/**,
   models/**, bitcoin_patterns.db` — nada disso é importado em runtime.
5. `ml/validator.py`: `load_models` registra python/sklearn/numpy/pandas no
   log; `ml/training_service.py`: treino grava `library_versions` nos
   metadados — compatibilidade treino×inferência auditável.
6. `pydantic>=2.0.0` declarado explicitamente (import direto em api/server.py).
7. Novo módulo `tests/test_deploy_readiness.py` (12 testes): deps declaradas no
   pyproject (a regressão exata deste bug), paridade dirigida
   requirements ⊇ pyproject com divergência local-only exata, todo import da
   cadeia serverless declarado nos dois manifests, dev-deps fora dos manifests,
   sentry <3 com extra, runtime 3.12 fixado, vercel.json coerente, artefatos ML
   carregáveis e nenhum import de deps local-only na cadeia serverless.

### Números medidos (ambiente limpo, instalação do zero)

| Métrica | Valor | Referência Vercel |
|---|---|---|
| site-packages de produção (sem matplotlib/seaborn/pip/setuptools) | **436 MB** | limite 500 MB ✓ (com modelos/app ≈ 445 MB) |
| Import completo `api.server` + tracker | **1,4 s** | cold start ok |
| RSS pico após imports (bundle ML incluído) | **192 MB** | memória default ✓ |
| Bundle local completo (com matplotlib, p/ referência) | 580 MB | excederia o limite — por isso a separação |

Fallback documentado caso o limite aperte: Large Functions beta (5 GB, Fluid).

### Por que o cron-job.org retornou HTTP 200 sem registros

Com o módulo quebrado, **toda** invocação falha no import e a Vercel responde
5xx — um 200 não veio dessa função. Explicações possíveis: (a) job configurado
com **GET** em `/api/cron` — o health check responde `200 {"ok": true}` por
design e **não enfileira nada** (enqueue só em POST com bearer); (b) o painel
do cron-job.org exibindo o status do agendamento, não o HTTP real; (c) a
requisição atingiu outro deployment/projeto. Runbook abaixo fecha a brecha.
Falha real nunca deve virar "sucesso": POST sem enqueue válido → 500/401
(falha no painel, com retry); worker com erro → `analysis_runs.status='failed'`
+ 5xx (QStash retry).

### Runbook de validação em produção (a executar pelo usuário)

1. `git pull` na main e **redeploy**; conferir no build log as dependências
   instaladas (uv).
2. `GET /api/cron` → `200 {"ok": true}`.
3. cron-job.org: **POST** em `/api/cron` com header `Authorization: Bearer
   <CRON_TRIGGER_SECRET>` → esperado **202** `{"accepted": true, ...}`.
4. Function Logs: sem `ModuleNotFoundError`; linha `ML models loaded:
   ['continuation', 'reversal'] | python 3.12.x | sklearn ...` presente.
5. Supabase: linha nova em `analysis_runs` (`status='completed'`) por ciclo;
   QStash entregando em `/api/worker`.
6. Sentry (se DSN): eventos em caso de erro.
7. `InconsistentVersionWarning` nos logs → re-treinar com as versões de
   `model_training_runs.metrics.library_versions` ou alinhar versões locais.

### Limitações desta etapa

- `vercel build`/deploy reais não executados no sandbox (exigem credenciais) —
  validação final de produção é do usuário via runbook.
- Runtime 3.12 não executável no sandbox (só 3.11; assets do
  python-build-standalone fora da allowlist de rede): validado por wheels
  cp312 (TA-Lib verificado por download; numpy/pandas/scipy/sklearn publicam
  cp312) + suíte 64/64 em 3.11 (sandbox) e 3.13 (máquina do usuário).
- `uv.lock` não gerado no sandbox (exige 3.12): builds resolvem fresh a partir
  do pyproject; para determinismo total, gerar localmente (`uv lock`) e
  commitar — os testes de paridade já garantem coerência entre manifests.

## 13. ARAC-01.4 — Roteamento entre Next.js e FastAPI na Vercel

### Diagnóstico (evidências coletadas)

`POST aracbot.vercel.app/api/cron` → **HTML do dashboard, HTTP 200**, headers
`X-Powered-By: Next.js`, `X-Matched-Path: /[...slug]`. Auditoria:

1. Este repositório **não contém frontend em nenhum ref** (`git log --all
   --diff-filter=A -- package.json next.config.* app/**` vazio; nenhum branch
   remoto tem `package.json`/`app/`; commit `7a4e1022` — base da sessão de
   frontend — não existe neste histórico).
2. Logo o deployment em `aracbot.vercel.app` vem de **outra fonte** (repo
   privado ou deploy CLI do diretório local). Patch exato entregue em
   `deploy/frontend-patch/` (route.ts de 404 JSON + rewrites opcionais + runbook).
3. **Causa raiz**: no projeto Next.js, a catch-all `app/[...slug]/page.tsx`
   casa `/api/cron` (precedência: estático > dinâmico > catch-all; `/api/*`
   não é reservado) e responde HTML 200 — a requisição **nunca chega ao
   FastAPI** (sem execuções Python, sem `analysis_runs`). O 200 do cron-job.org
   era o próprio frontend mascarando a falha.
4. Arquitetura correta: **dois projetos Vercel, dois domínios** — backend com
   `PUBLIC_BASE_URL` = URL própria (QStash publica/valida contra ela) e
   cron-job.org em POST `<backend>/api/cron`; frontend recebe patch que
   devolve **404 JSON** em `/api/*` desconhecido (nunca HTML) e preserva as
   rotas nativas. `deploy/frontend-patch/README.md` tem o runbook completo
   (contrato HTTP, ordem de execução, verificação ponta a ponta).

### Correções no backend (este repo)

- `api/server.py`: handler global de exceção — toda falha não tratada (ex.:
  QStash/Supabase fora) responde **500 JSON** estruturado (antes escapava
  `text/plain` do Starlette — mesma família de falha mascarada). Sentry segue
  capturando.
- Novo módulo `tests/test_api_http_contract.py` (8 testes): superfície `/api`
  **JSON-only** (jamais `text/html`), 404 JSON para endpoint inexistente,
  falha de enqueue nunca mascarada como 200/202, sem `/docs`/`/redoc` HTML.
- Suíte: **72 testes** (64 preservados + 8 novos), runner puro e pytest.

### Limitações

- Código do frontend inacessível neste ambiente: patch entregue como arquivo
  exato; `npm run build`/typecheck do frontend não executados aqui.
- `vercel build` real exige projeto vinculado — comprovação de roteamento em
  produção depende do redeploy pelo runbook (etapas 1–7).
- **ARAC-01 permanece formalmente aberta até a execução ponta a ponta em
  produção** (202 do cron → QStash → worker com ML → `analysis_runs` completed).

## 15. ARAC-01.5 — Publicação rejeitada pelo QStash (HTTP 400)

### Causa raiz (comprovada antes da correção)

Com o roteamento corrigido (01.4), o cron chegou ao FastAPI e o
`enqueue_hourly_cycle` finalmente tentou publicar no QStash — e recebeu **400
Bad Request** em
`https://qstash-us-east-1.upstash.io/v2/publish/https%3A%2F%2Farac-bot.vercel.app%2Fapi%2Fworker`.

Duas causas, ambas reproduzidas localmente:

1. **Codificação do destination**: o código enviava
   `quote(worker_url, safe='')` → path `https%3A%2F%2F...`. O SDK oficial da
   Upstash (upstash/qstash-py, `qstash/http.py:destination_path`) envia o
   destination **cru** no path — `/v2/publish/https://host/...` — e a doc define
   destination como "a valid URL ... prefixed with a valid protocol
   (http:// or https://)". O segmento percent-encoded não casa com o protocolo
   → rejeição 400. Reproduzido com servidor local capturando a request line:
   `POST /v2/publish/https%3A%2F%2Farac-bot.vercel.app%2Fapi%2Fworker HTTP/1.1`
   (exatamente a URL do erro de produção).
2. **Corpo do erro descartado**: `raise_for_status()` sem ler a resposta esconde
   o `{"error": "<string>"}` do QStash — o log de produção só mostrava
   "400 Client Error: Bad Request", sem o motivo.

Cabeçalhos auditados contra a doc oficial: `Authorization: Bearer`,
`Content-Type: application/json`, `Upstash-Deduplication-Id`,
`Upstash-Retries: 3` (idem default), `Upstash-Timeout: 300s` (formato
`<value><unit>`) — **todos válidos**. Host regional
(`qstash-us-east-1.upstash.io`) é legítimo (a própria doc exemplifica
`qstash-eu-central-1`); o problema não era o host nem as credenciais.

### Correções (`api/common.py`)

- Destination **cru** no path (idêntico ao SDK oficial) + validação prévia de
  `PUBLIC_BASE_URL` como origem http(s) limpa (erro claro, não 400 do QStash).
- Falha não-2xx → `RuntimeError` com status e **corpo do QStash sanitizado**
  (token é scrubbed; corpo limitado a 500 chars) — o motivo real aparece no log
  de produção.
- **202 só após publish aceito**: resposta 2xx sem `messageId` → `RuntimeError`
  (nunca sucesso mascarado); resposta com `messageId` → propaga ao endpoint.
- `.env.example`: nota de que hosts regionais são suportados.

### Testes (`tests/test_qstash_publish.py`, 8 novos; FakeQStash local em
`tests/fake_qstash.py`)

Regressão da causa raiz (request line com destination **cru**), cabeçalhos
documentados, dedupe id horário estável, corpo do 400/401 surfaced **sem vazar
token**, 2xx sem `messageId` rejeitado, `deduplicated` tratado, origem suja
rejeitada. Suíte: **80 testes** (72 preservados + 8), runner puro e pytest.

### Limitações

- O sandbox não alcança a API real do QStash (POST) nem há credenciais de
  teste — a validação definitiva é a execução em produção pelo runbook
  (esperado: 202 com `messageId`, entrega no worker, `analysis_runs` completed).
- Se o QStash ainda rejeitar por outro motivo, o motivo agora aparece no log
  (`QStash rejected the publish (HTTP 4xx): {"error": "..."}`) — diagnóstico
  direto sem nova rodada de adivinhação.

## 17. ARAC-01.6 — Verificação de integridade do QStash

### Causa raiz (comprovada antes da correção)

Com o publish corrigido (01.5), o QStash passou a entregar as mensagens, mas o
worker rejeitava **toda** entrega com
`401 {"detail":"QStash body integrity check failed"}` — e `analysis_runs`
permanecia vazia. Assinatura HMAC e claims iss/sub/exp/nbf **passavam**; só a
comparação do hash do corpo falhava.

**Fonte oficial** (upstash/qstash-py, `qstash/receiver.py`, verificação de corpo):

```python
body_hash_b64 = base64.urlsafe_b64encode(hashlib.sha256(body.encode()).digest()).decode().rstrip("=")
if not hmac.compare_digest(body_claim.rstrip("="), body_hash_b64):
```

O SDK oficial **normaliza o padding da claim recebida** (`body_claim.rstrip("=")`)
antes de comparar. Nossa implementação comparava a claim diretamente: quando o
QStash emite a claim `body` **com padding** (SHA-256 de 32 bytes → base64url com
exatamente um `=` final), a comparação de string falha. A doc oficial
(howto/signature) confirma o protocolo e o requisito de usar o **body bruto**
(nós já usávamos `await request.body()` ✓ — sem reserialização).

**Reprodução antes do fix** (assinatura construída conforme o SDK oficial —
claim `body` com padding, segmento de assinatura sem padding, JWT canônico):
`401 {"detail":"QStash body integrity check failed"}` — o erro exato de
produção, com uma assinatura que o SDK oficial aceita.

### Correção (`api/common.py` — alinhamento ao SDK oficial)

1. Corpo: `body_claim.rstrip("=")` antes do `hmac.compare_digest` — idêntico ao
   oficial; aceita claim com/sem padding.
2. Assinatura: `parts[2].rstrip("=")` — PyJWT (usado pelo oficial) decodifica
   segmentos base64url com ou sem padding.
3. Claims obrigatórias: `iss/sub/exp/nbf` agora **exigidas** (antes, `nbf`
   ausente era aceito por default) — alinhado ao
   `require=["iss","sub","exp","nbf"]` do PyJWT no SDK oficial. Verificação
   **endurecida**, não flexibilizada.

### Testes (`tests/test_qstash_receiver_protocol.py`, 14 novos)

Builder de assinaturas **independente** (implementa os passos manuais da doc
oficial com padding configurável — não usa `tests/helpers` nem `api.common`),
cobrindo: claim com padding (caso de produção) e sem padding, assinatura com
padding, corpo adulterado, JSON com espaços/unicode/emoji, assinatura inválida,
expirada, sub incorreto, rotação current→next key, key vazia, claim ausente
(novo endurecimento), claim body ausente e token sem vazamento em erros.
**Oráculo PyJWT** (a mesma lib criptográfica do SDK oficial, dev-only em
`requirements-dev.txt`): `jwt.encode` oficial → nosso verifier aceita; nosso
formato → decodificado por PyJWT com as opções exatas do SDK. O helper
`make_qstash_signature` dos testes antigos produzia apenas o formato canônico
sem padding — limitação documentada (tests/README.md), coberta pelo módulo novo.

Suíte: **94 testes** (80 preservados + 14), runner puro **e** pytest, exit 0;
validada também no ambiente limpo instalado do zero. Nenhuma dependência nova
em runtime; autenticação e assinaturas preservadas.

### Limitações

- Sem acesso a entregas reais do QStash (credenciais), a validação definitiva
  é a execução em produção: 202 → QStash delivered → worker sem 401 →
  `analysis_runs` com linha nova → status `completed`.
- Se o QStash variar qualquer outro aspecto do JWT, cada caso agora tem teste
  próprio para diagnóstico rápido.

## 18. Como validar manualmente

```bash
# 1. Suíte completa (52 testes, sem rede, sem banco real)
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
python tests/run_all.py          # esperado: ALL ARAC-01 REGRESSION MODULES PASSED

# 2. Logging em FS somente leitura (reproduz o bug original corrigido)
mkdir /tmp/ro && chmod 555 /tmp/ro && cd /tmp/ro
python -c "import sys; sys.path.insert(0,'<repo>'); import logging; \
from utils.helpers import setup_logging; setup_logging(logging.INFO); \
logging.getLogger('x').info('ok')"   # esperado: sem PermissionError, mensagem no stdout

# 3. Smoke do servidor FastAPI sem env (deve subir e responder)
python -c "from api.server import app; import uvicorn; uvicorn.run(app, host='0.0.0.0', port=8000)" &
curl -s localhost:8000/api/cron    # esperado: {"ok":true}

# 4. Revisão do diff
git diff main.py config/settings.py utils/helpers.py data/market_data_collector.py .env.example
```

Em staging (com env reais configuradas na Vercel): disparar
`POST /api/cron` com o bearer de `CRON_TRIGGER_SECRET` e conferir no Supabase
que `analysis_runs` recebe um run `completed`, que `collected_signals` passa a
ter registros com timestamps de velas (1h) e que — quando um triângulo com
breakout confirmado ocorrer — `trade_suggestions` recebe uma linha cujo
`dedupe_key` contém o timestamp da vela do padrão.
