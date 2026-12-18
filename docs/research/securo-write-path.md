# How should the service write to Securo?

Research answer to [issue #2](https://github.com/ShadyF/securo-sms-parser/issues/2), 2026-12-18.

## Answer

Use the **Actual sync API via `@actual-app/api`** — the pattern the old SMS proxy already proved. It is the only path with a long-lived credential that works without a human in the loop. Two prerequisites: the parser must be able to reach the sync endpoint (a NetworkPolicy change today), and a smoke test must confirm the securo build serves the sync protocol.

Keep **MCP** (`https://securo-mcp.shadyf.com/mcp`) as the interactive/assisted path. Its bearer token expires after 90 days with no self-service refresh, so it cannot keep an unattended service running.

The **REST API behind oauth2-proxy SSO** is not a service path at all: every request on the public host is intercepted by SSO and needs a logged-in browser session.

| Path | Unattended? | Credential | Lifetime | Network today |
|---|---|---|---|---|
| Sync API (`@actual-app/api`) | Yes, after netpol change | Server password (or budget-scoped API key if securo offers one) | Long-lived; rotates only in the app | Backend `:8000` reachable only from the external ingress controller |
| MCP server | No — token expiry stalls it | Bearer JWT | 90 days, manual regeneration in securo UI | Internal ingress, no SSO; works from anywhere that can resolve it |
| App REST API | No | oauth2-proxy SSO session | Browser session | Public ingress, SSO on all paths |

## Auth lifecycle

- **MCP bearer token.** A JWT signed by `securo-backend` (`iss=securo-backend`, `aud=securo-mcp`, `ext=true`). The token in `.opencode/opencode.json` has `exp − iat = 7,776,000 s` = exactly 90 days, matching the chart value `agentsMcpExternalTtlDays: "90"`. When it lapses every call fails with an auth error; there is no self-service refresh — the user regenerates the token in securo's UI and pastes it into the config (`SECURO_TOKEN` or `.opencode/opencode.json`). Source: securo `AGENTS.md` "Token expiry"; decoded token claims; `k8s-homelab/cluster/apps/securo/securo/securo-helm-release.yaml`.
- **Sync API server password.** `api.init({ serverURL, password })` takes "the password you use to log into the server" (upstream API docs). It is a static credential with no expiry; it changes only when the user changes the password in the app. The old proxy stored it in a sealed-secret (`ACTUAL_SERVER_PASSWORD`) and ran for months unattended. Upstream also offers **budget-scoped API keys** (Settings → General → Security → API keys), passed as `sessionToken`, which are revocable and scoped to one budget — strictly better for a service if the securo UI exposes them. Unconfirmed for securo; check the UI.
- **REST/SSO.** The public ingress (`securo.<domain>`, paths `/api` and `/`) carries `nginx.ingress.kubernetes.io/auth-url` pointing at oauth2-proxy, so all traffic needs an interactive SSO login. The securo workspace already uses this only from a logged-in browser console (`import/restyle_categories.js`, `import/delete_ignored2.js`).

## Transaction creation semantics

The two usable paths disagree on signs:

| | MCP (`propose_create_transaction`) | Sync SDK (`importTransactions`) |
|---|---|---|
| Amount | Must be `> 0` (exclusive minimum) | Signed integer in minor units (`utils.amountToInteger`); negative = debit |
| Direction | `type: "debit" \| "credit"` | Sign of `amount` |
| Idempotency | None built in | `imported_id` dedupe — set a stable id per source row |
| Dedupe/matching | Manual | `importTransactions` reconciles on `imported_id`, else amount+date+payee similarity; runs rules; can create transfer legs |
| Delete | No delete tool; suppress with `is_ignored: true` | `deleteTransaction` exists |

The old proxy used `importTransactions` with `amountToInteger(amount) * (type === "outflow" ? -1 : 1)`. Use `imported_id` for idempotency: the securo workspace's own import history shows how expensive dedupe bugs are (signed vs unsigned keys re-created every debit). Upstream reference: `packages/docs/docs/api/reference.md` (`importTransactions`, `addTransactions`).

## Categories and accounts

- **Categories are readable without SSO** on both usable paths: MCP `list_categories` (the import resolves category ids by name from it) and sync `getCategories()`. The REST `PATCH /api/categories/{id}` is SSO-only.
- **Category updates are limited.** MCP can only create categories (`propose_create_category` rejects an existing name); changing name/icon/color/group needs the app API (browser) or, on the sync path, `updateCategory`.
- **Accounts**: sync `getAccounts()` / MCP `list_accounts`, resolved by name (the old proxy matched `account.name === config account`). MCP hides stocks/crypto behind `list_assets`, and there is no create-asset-transaction tool — asset buys/sells stay manual in the app.
- Known MCP quirk: a minority of transactions accept `notes` but ignore `category_id` in `propose_update_transaction`. Unverified whether the sync path behaves the same.

## Evidence

| Fact | Source |
|---|---|
| MCP constraints: no delete, amount > 0, sign in `type`, no category-update tool, token expiry with manual refresh, REST behind SSO | securo workspace `AGENTS.md` |
| MCP token is a 90-day JWT (`exp − iat = 7,776,000 s`, `iss=securo-backend`, `ext=true`) | `.opencode/opencode.json` token claims + chart `agentsMcpExternalTtlDays: "90"` |
| Public ingress SSO-gates all paths; MCP ingress has no SSO (internal ingress class, port 8765) | `k8s-homelab/cluster/apps/securo/securo/ingress.yaml`, `mcp-ingress.yaml` |
| Backend `:8000` NetworkPolicy allows only the external ingress controller; MCP `:8765` allows internal ingress + securo backend/celery pods | `k8s-homelab/cluster/apps/securo/securo/network-policy.yaml` |
| Server runs securo-finance images, chart 0.27.0; `localAuthEnabled: "true"`, registration disabled | `securo-helm-release.yaml` |
| Old proxy: `init({dataDir, serverURL, password})`, `downloadBudget(syncId)`, `getAccounts`, `importTransactions` with signed integer amounts; ran in-cluster against `http://actual-budget-svc.default.svc.cluster.local:5006` (no SSO), password + budget id in sealed secret | `/tmp/opencode/absproxy` `src/actual.ts`, `src/env.ts`; `k8s-homelab/cluster/apps/default/actual-budget/sms-proxy/deployment.yaml` |
| Sync API auth model, Sync ID location, budget-scoped API keys | [Actual API docs](https://github.com/actualbudget/actual/blob/master/packages/docs/docs/api/index.md) |
| `importTransactions` dedupe/rules/transfers; `getCategories`; integer amounts | [API reference](https://github.com/actualbudget/actual/blob/master/packages/docs/docs/api/reference.md) |

Note: the old proxy targeted the *previous* Actual server (`actual-budget-svc.default:5006`), not securo. The pattern is proven against upstream Actual; securo compatibility needs the smoke test below.

## Open risks

1. **Reachability.** The backend NetworkPolicy admits only the external ingress controller, so an in-cluster parser cannot reach `securo-backend:8000` as-is. Smallest fix: extend the netpol to the parser's pods (small, reversible). Do not expose `/sync` through the SSO-gated public ingress.
2. **Fork divergence.** Securo runs securo-finance images, not upstream Actual. Confirm the backend serves the sync protocol and `@actual-app/api` works against it (smoke test below) before building on it.
3. **E2E encryption.** If the budget has end-to-end encryption enabled, `downloadBudget` needs the E2E password as well. Check in Settings.
4. **Credential storage.** The server password (or API key) and the Sync ID (Settings → Show advanced settings → Sync ID) must go into a sealed-secret, as the old proxy did.
5. **API key availability** in securo's UI is unconfirmed; fall back to the server password.

## Verification (before implementation)

From a pod that can reach the backend (or after the netpol change): run a one-off Node script with `@actual-app/api` — `init({ dataDir, serverURL: "http://securo-backend.securo.svc.cluster.local:8000", password })`, `downloadBudget(<sync id>)`, `getAccounts()`, `getCategories()`, then `shutdown()`. Success proves sync reachability, credential, and fork compatibility in one pass.