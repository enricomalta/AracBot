# ARAC-01.4 — Patch de roteamento do frontend + runbook de produção

## Diagnóstico (evidências)

O `POST https://aracbot.vercel.app/api/cron` retornou **HTML do dashboard com
HTTP 200** e headers `X-Powered-By: Next.js`, `X-Matched-Path: /[...slug]`.

Fatos estabelecidos nesta auditoria:

1. **O repositório `enricomalta/AracBot` não contém frontend em nenhum ref**
   (`git log --all --diff-filter=A -- package.json next.config.* app/**` vazio;
   nenhum branch remoto tem `package.json`/`app/`). O commit base da sessão de
   frontend (`7a4e1022`) não existe neste histórico — a `main` foi reescrita em
   v1.3.3 e o código da página não está neste repo.
2. Logo, o deployment que responde em `aracbot.vercel.app` foi construído a
   partir de **outra fonte** (outro repo privado ou deploy CLI do diretório
   local `D:\Dados\Coding\AracBot`, que contém os arquivos do frontend).
3. **Causa raiz do roteamento**: nesse projeto Next.js, a rota catch-all
   `app/[...slug]/page.tsx` casa com `/api/cron` (precedência do Next.js:
   estático > dinâmico > catch-all; `/api/*` não é reservado) e responde o HTML
   do dashboard com 200. Nenhuma requisição chega ao FastAPI — por isso não há
   execuções Python nos logs nem registros em `analysis_runs`.
4. O cron-job.org mostrou 200 porque o **frontend** respondeu 200 — a falha foi
   mascarada pelo catch-all, não pelo backend.

## Arquitetura

```
ANTES (quebrado)                                DEPOIS (correto)
────────────────────────────                    ────────────────────────────────
cron-job.org ──POST──> aracbot.vercel.app       cron-job.org ──POST──> <backend-url>/api/cron
                 (projeto Next.js)                              │
                 └─[...slug] → HTML 200 ❌                      ▼
                                                    FastAPI (projeto backend)
QStash ──> aracbot.vercel.app/api/worker        QStash ──> PUBLIC_BASE_URL/api/worker
                 └─[...slug] → HTML ❌                          └─ FastAPI ✓
                                                            └─ analysis_runs ✓

Frontend: /api/dashboard, /api/session, /api/auth/* (nativos) ✓
          /api/cron etc. → 404 JSON (nunca mais HTML 200) ✓
```

Dois projetos Vercel na mesma conta, cada um com seu domínio — **nenhum
serviço novo**; única mudança estrutural é a configuração de URLs.

## Patch do frontend (2 arquivos, ~30 linhas)

1. **`app/api/[...slug]/route.ts`** — conteúdo em `app-api-catchall-route.ts`.
   Intercepta todo `/api/*` sem handler nativo e responde **404 JSON**.
   Precedência preserva os handlers nativos (`app/api/dashboard`, `/api/session`,
   `/api/auth/*`). Este é o requisito "endpoint de API inexistente → 404".
2. **(Opcional, modo domínio único)** `next.config.ts` com rewrites
   `beforeFiles` — conteúdo em `next.config-rewrites.example.mjs`, requer env
   `BACKEND_ORIGIN` no projeto do frontend. Encaminha `/api/cron`,
   `/api/worker`, `/api/approve-purchase` ao backend preservando método, corpo
   e headers (necessário para a assinatura QStash, que faz hash do body bruto).
   **Recomendado**: não usar — apontar cron-job.org e `PUBLIC_BASE_URL`
   diretamente ao backend (menos saltos no caminho assinado). Sem
   `BACKEND_ORIGIN`, `/api/cron` responde 404 JSON (falha alta, não mascarada).

Após aplicar: `npm run build` (validar) + redeploy do frontend.

## Runbook de produção (executar nesta ordem)

**Projeto backend (repo AracBot):**
1. Vercel → projeto do backend → Settings → Domains → **copiar a URL**
   (ex.: `https://aracbot-backend.vercel.app`). Framework Preset = **Other**;
   Root Directory = raiz do repo.
2. Env vars do projeto backend: `PUBLIC_BASE_URL` = **URL do backend** (passo 1).
   (QStash publica em `PUBLIC_BASE_URL/api/worker` e o `sub` do JWT é validado
   contra o mesmo valor — consistência automática.)
3. Redeploy do backend → Function Logs devem mostrar `ML models loaded: ...`.

**Agendador:**
4. cron-job.org → editar o job → URL = `<backend-url>/api/cron`, método
   **POST**, header `Authorization: Bearer <CRON_TRIGGER_SECRET>` → executar
   manualmente → resposta esperada **202** `{"accepted": true, "message_id": ...}`.

**Projeto frontend:**
5. Aplicar o patch (route.ts; rewrites opcionais com `BACKEND_ORIGIN` =
   `<backend-url>`), `npm run build`, redeploy.
6. Validação do contrato na URL pública:
   - `POST aracbot.vercel.app/api/cron` (sem auth) → **404 JSON** se sem
     rewrites (ou 401 JSON se com rewrites, vindo do FastAPI) — **nunca HTML**;
   - `GET aracbot.vercel.app/api/dashboard` → segue funcionando (nativo);
   - navegação do frontend intacta.

**Verificação ponta a ponta:**
7. QStash → entrega em `<backend-url>/api/worker` (Dashboard QStash mostra
   delivered); Function Logs do backend com `ML models loaded: ...`;
   `analysis_runs` nova linha `completed`; Sentry em caso de erro.

## Contrato HTTP (travado por testes no backend — 72 testes)

| Requisição | Resultado |
|---|---|
| GET `/api/cron` | 200 JSON `{"ok": true}` |
| POST `/api/cron` sem/invalid secret | 401 JSON |
| POST `/api/cron` secret válido | 202 JSON (500 JSON se QStash falhar — nunca 200 mascarado) |
| POST `/api/worker` sem assinatura válida | 401 JSON |
| `/api/approve-purchase` sem CSRF | 403 JSON |
| Endpoint de API inexistente | 404 JSON (frontend e backend) |
| **Qualquer** resposta `/api/*` | **`application/json` — jamais HTML** |
| Rotas nativas do frontend | intocadas |

## Limitações declaradas nesta etapa

- O código do frontend **não está acessível** neste ambiente (não está neste
  repo, em nenhum ref, nem em repositório acessível via GitHub) — o patch é
  entregue como arquivo exato a copiar; `npm run build`/typecheck do frontend
  não puderam ser executados aqui.
- `vercel build` real (backend e frontend) exige projeto vinculado — validação
  final de roteamento em produção depende do redeploy pelo runbook.
- Validações realizadas aqui: suíte completa 72/72 (contrato HTTP do backend,
  incluindo invariantes novos: JSON-only, 404 sem HTML, falha de enqueue não
  mascarada) em runner puro e pytest.
