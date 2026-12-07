# Patch de frontend — `ReferenceError: CHART_LIMIT is not defined`

Erro reportado em produção (exibido ao usuário como JSON cru):

```json
{
    "error": "Falha ao consultar dados do AracBot",
    "detail": "ReferenceError: CHART_LIMIT is not defined"
}
```

## Diagnóstico (evidências)

1. **`ReferenceError` é um erro exclusivo de JavaScript.** O backend (Python/FastAPI)
   emitiria `NameError` — nunca `ReferenceError`. Logo, esse JSON **não vem do
   backend AracBot**; é montado pelo **próprio frontend**, no `catch` da função de
   consulta de dados, algo no formato:
   ```js
   try {
       // ...consulta que usa CHART_LIMIT...
   } catch (e) {
       return { error: "Falha ao consultar dados do AracBot", detail: e.message };
   }
   ```
2. `CHART_LIMIT is not defined` = o código **referencia um identificador que nunca
   foi declarado** em nenhum escopo acessível. Causas típicas (em ordem de
   probabilidade):
   - constante citada no código mas **jamais declarada** (comum em código
     gerado/refatorado por IA);
   - declarada **dentro de outro escopo** (função/componente) e usada fora dele;
   - definida num módulo **sem `export`** ou com o `import` perdido numa refactor;
   - definida num **arquivo que foi removido** (ex.: alterações na rota catch-all
     do patch ARAC-01.4, se a constante morava lá).
3. Auditoria: **nenhum ref do repo `enricomalta/AracBot` contém `CHART_LIMIT` ou a
   string "Falha ao consultar"** — o bug vive 100% no projeto de frontend
   (`D:\Dados\Coding\AracBot`), fora deste repositório.

## Como localizar o ponto exato (no diretório local do frontend)

**Opção A — pela string do wrapper (mais rápida):** o arquivo que **produz** esse
JSON contém a mensagem literal. Procurar por ela aponta direto para o `catch` e o
`try` que falhou:

```powershell
cd D:\Dados\Coding\AracBot
Get-ChildItem -Recurse -Include *.ts,*.tsx,*.js,*.jsx -NotMatch node_modules |
  Select-String -Pattern "Falha ao consultar dados"
```
(ou `findstr /s /n /i "Falha ao consultar" *.ts *.tsx *.js *.jsx`)

**Opção B — pelo identificador:**

```powershell
Get-ChildItem -Recurse -Include *.ts,*.tsx,*.js,*.jsx | Select-String -Pattern "CHART_LIMIT"
```

**Opção C — pelo stack trace:** abrir o dashboard no navegador, F12 → Console → o
`ReferenceError` mostra **arquivo e linha** exatos (ou o overlay do Next.js em dev).

## Correção (menor possível)

Na linha apontada pela busca, `CHART_LIMIT` aparece usado como limite de pontos/
registros do gráfico (ex.: `dados.slice(0, CHART_LIMIT)` ou
`` `/api/...?limit=${CHART_LIMIT}` ``). Declarar a constante **no escopo do módulo
onde é usada**, imediatamente acima do componente/função:

```diff
+ // Limite de pontos renderizados na consulta de dados do gráfico
+ const CHART_LIMIT = 200;
+
  export default function ConsultaDados() {
      ...
  }
```

- **Valor**: usar o que o contexto indica (nome/uso da variável e o limite que o
  gráfico precisa suportar — tipicamente 200–500 pontos). Não é um número do
  backend; é uma decisão de renderização do frontend.
- Se a constante for usada em **mais de um arquivo**, criar `lib/constants.ts` com
  `export const CHART_LIMIT = 200;` e importar onde for usado.
- Se for usada **uma única vez**, alternativa ainda menor: trocar a referência por
  um literal (`slice(0, 200)`).

## Defesa (evitar recorrência)

1. Se o projeto é TypeScript, rodar `npx tsc --noEmit` **uma vez**: qualquer outro
   identificador indefinido do mesmo tipo aparece listado (o fato de esse erro ter
   chegado a produção sugere que pode haver mais um no mesmo arquivo).
2. No `catch` do wrapper, adicionar `console.error(e)` antes de montar o JSON —
   preserva o stack trace completo no console e acelera qualquer diagnóstico futuro.

## Validação

1. Recarregar o dashboard: a consulta de dados retorna registros (sem o JSON de
   erro) e o console **não** registra `ReferenceError`.
2. Aba Network: a requisição de dados (ex. `/api/dashboard`) dispara normalmente e
   responde JSON do backend.
3. Rodar `npx tsc --noEmit` (ou `npm run build`) e confirmar 0 erros de nome
   indefinido.

## Nota importante — backend não afetado por este erro

Este erro é apenas do frontend. **Porém**, auditoria deste turno confirmou que a
`main` do repo foi substituída por um snapshot `v1.3.2` **sem nenhuma correção
ARAC-01** (publish QStash, integridade do worker, handler global, dependências do
Vercel) — ver relatório da conversa. O backend em produção pode estar regredido
independente deste patch.

---

# Atualização — causa raiz CONFIRMADA no repo `enricomalta/AracBOT-Page`

Auditoria do repo (clone completo, 22 commits, `main` = `3497604`):

1. **Onde o erro nascia**: `app/api/dashboard/route.ts` (versão anterior a
   `36a0764`) tinha `const BASE_LIMIT = 2000` declarado, mas usava
   `.limit(CHART_LIMIT)` **sem nunca declarar `CHART_LIMIT`** —
   `git log -S "const CHART_LIMIT"` = vazio em todo o histórico. A referência
   entrou no commit `8456985` (fix de chart range).
2. **Como chegou a produção**: `next.config.mjs` tinha
   `typescript.ignoreBuildErrors: true` — o compilador teria acusado
   *TS2304: Cannot find name 'CHART_LIMIT'* e travado o build; a flag
   silenciou. Em runtime, `Promise.all([...])` avaliou o primeiro `.limit(CHART_LIMIT)`,
   lançou `ReferenceError`, o `catch` da rota devolveu
   `{"error":"Falha ao consultar dados do AracBot","detail":"ReferenceError: CHART_LIMIT is not defined"}` (502).
   (Detalhe: minifiers não renomeiam identificadores não declarados — por isso
   o nome aparece literal no erro de produção.)
3. **O bug pontual JÁ FOI CORRIGIDO na main**: `36a0764` (PR #9, já mergeado)
   removeu todo o bloco Supabase + os dois returns "Falha ao consultar".
   **Ação necessária**: garantir que o projeto Vercel do frontend rode a `main`
   atual (redeploy). O erro só persiste se o deploy estiver anterior ao PR #9.

## Patch de defesa (2 commits, validados)

Validação no HEAD: `npx tsc --noEmit` → 0 erros; `npm run build` → sucesso,
com as rotas nativas intactas (`/api/dashboard`, `/api/market/klines`,
`/api/trade/purchase`, `/api/auth/*`).

| Commit | Conteúdo |
|---|---|
| `0001` | Tipa os 8 callbacks `(row)` como `Record<string, any>` (TS7006, mecânico) **e remove `typescript.ignoreBuildErrors`** → `next build` volta a falhar em erro de tipo (o gate que faltava). |
| `0002` | **Patch ARAC-01.4 aplicado na origem**: novo `app/api/[...slug]/route.ts` responde **JSON 404** para `/api/*` desconhecida, em vez do catch-all de páginas devolver HTML 200 do dashboard (X-Matched-Path: `/[...slug]` observado em produção). |

Arquivos prontos (se preferir copiar manualmente em vez de `git am`):

- `files/next.config.mjs` — substituir `next.config.mjs` (raiz).
- `files/dashboard-route.ts` — substituir `app/api/dashboard/route.ts`.
- `files/api-catchall-route.ts` — criar como `app/api/[...slug]/route.ts`.

## Como aplicar

```powershell
cd D:\Dados\Coding\AracBot   # ou o clone local de enricomalta/AracBOT-Page
git checkout main
git pull
git am "caminho\para\patches\0001-fix-tipar-callbacks-map-do-dashboard-e-reativar-type.patch"
git am "caminho\para\patches\0002-fix-api-desconhecido-responde-JSON-404-em-vez-de-HTM.patch"
git push origin main
```

> **Nota de acesso**: a conexão GitHub desta sessão tem escopo somente no repo
> `enricomalta/AracBot` (push em `AracBOT-Page` → 403 "Resource not accessible
> by integration"). Reconectar o GitHub na Arena com acesso ao `AracBOT-Page`
> permite aplicar via PR automaticamente.
