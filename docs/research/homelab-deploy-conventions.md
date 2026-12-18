# Homelab deployment conventions

Research for issue #3: how a new Python service (FastAPI web + RQ worker + Redis + Postgres,
Helm-packaged, devcontainer for dev) should be packaged and exposed on the k8s homelab.

Evidence comes from `/home/codespace/workspaces/Programming/k8s-homelab` (paths below are relative
to that repo root). The closest precedents are the `securo` app (multi-component app with its own
Postgres/Redis) and `n8n` (HelmRelease + hand-rolled Postgres).

## 1. Flux app layout

- Apply order is `cluster/base/` → `cluster/crds/` → `cluster/apps/`; apps are grouped by
  namespace under `cluster/apps/<namespace>/<app>/` (`AGENTS.md`, `README.md` "Folder Structure").
- The `apps` Kustomization syncs `./cluster/apps` with `prune: true`, interval 10m
  (`cluster/base/apps.yaml`).
- Reference app n8n: `cluster/apps/default/n8n/` holds `n8n-helm-release.yaml`,
  `secrets.enc.yaml`, and a hand-rolled `postgresql/` (deployment, pvc, svc, secrets.enc.yaml).
- Closest analog for this app — securo, a multi-component app with its own DB and cache:
  `cluster/apps/securo/` holds `namespace.yaml` plus per-component dirs
  (`securo/`, `postgresql/`, `redis/`), each with its own `secrets.enc.yaml`.
- Most single-app deployments live in the `default` namespace with flat manifests
  (e.g. `cluster/apps/default/actual-budget/sms-proxy/`).

## 2. SOPS secrets and Flux decryption

- `.sops.yaml` encrypts `^(data|stringData)$` for PGP key
  `2D47B9C25AAD87860CC1778F7022B8F414F4AEED`.
- Flux decrypts at sync time: the `apps` Kustomization sets
  `decryption: {provider: sops, secretRef: {name: sops-gpg}}` and
  `postBuild.substituteFrom` a `cluster-secrets` Secret that supplies `${SECRET_DOMAIN}` /
  `${SECRET_EMAIL}` for substitution (`cluster/base/apps.yaml`,
  `cluster/base/cluster-secrets.yaml`).
- Convention: one SOPS Secret per component, named `<app>-secrets` / `<component>-secrets`
  (e.g. `securo-postgresql-secrets`, `securo-redis-secrets`, `n8n-secrets`). Workloads consume
  them with `envFrom: secretRef` or `secretKeyRef`; Helm charts take them via
  `global.existingSecret` (see `cluster/apps/securo/securo/securo-helm-release.yaml`).
- Never commit plaintext secrets; pre-commit runs `forbid-secrets` (`AGENTS.md`).

## 3. Ingress, DNS, and TLS naming

- Two ingress-nginx controllers in `networking`: `nginx-external` (ingressClass `external`) and
  `nginx-internal` (class `internal`) (`cluster/apps/networking/nginx/external.yaml`,
  `internal.yaml`).
- Hostname pattern: `<app>.${SECRET_DOMAIN}` (n8n, ntfy, securo, `auth`, `actual-sms-proxy`).
- Public host → `ingressClassName: external` + annotations
  `external-dns/is-public: "true"` and `external-dns.kubernetes.io/target: "ipv4.${SECRET_DOMAIN}"`.
  Private host → class `internal` + `external-dns/is-public: "false"`
  (`cluster/apps/securo/securo/ingress.yaml` vs `mcp-ingress.yaml`;
  `cluster/apps/default/n8n/n8n-helm-release.yaml` ingress values).
- Always add `nginx.ingress.kubernetes.io/ssl-redirect: "true"`; long-running endpoints also set
  `proxy-read-timeout`/`proxy-send-timeout: "1800"` (securo ingress, sms-proxy ingress).
- external-dns: Cloudflare provider, `--cloudflare-proxied`, `domainFilters: ["${SECRET_DOMAIN}"]`,
  `sources: [ingress]`, `policy: sync`
  (`cluster/apps/networking/external-dns/external-dns-helm-release.yaml`).
- TLS needs no per-app certificate: a wildcard `Certificate` for `*.${SECRET_DOMAIN}` is issued by
  ClusterIssuer `letsencrypt-production`
  (`cluster/apps/networking/wildcard-certificate/certificate.yaml`); ingresses just declare
  `tls.hosts`.

## 4. oauth2-proxy guarding

- oauth2-proxy runs in `networking` with Google login, allowlisted email `${SECRET_EMAIL}`,
  host `auth.${SECRET_DOMAIN}` (`cluster/apps/networking/oauth2-proxy/oauth2-proxy-helm-release.yaml`).
- Guard pattern on a protected ingress (securo `ingress.yaml`):
  - `nginx.ingress.kubernetes.io/auth-url: "http://oauth2-proxy.networking.svc.cluster.local/oauth2/auth"`
  - `nginx.ingress.kubernetes.io/auth-signin: "https://auth.${SECRET_DOMAIN}/oauth2/sign_in"`
- The auth-url must be the in-cluster service DNS name, not the public hostname, or the cluster
  slows down via hairpin routing (`docs/content/apps/oauth2-proxy.md`).
- Public endpoints simply omit the auth annotations — e.g. `actual-sms-proxy.${SECRET_DOMAIN}` is
  public with no auth-url (`cluster/apps/default/actual-budget/sms-proxy/ingress.yaml`). This is
  the pattern for the SMS ingest endpoint (API-token protected in-app).

## 5. ntfy

- The instance lives in the `monitoring` namespace: `cluster/apps/monitoring/ntfy/`
  (bjw-s `app-template` chart, image `binwiederhier/ntfy:v2.38.4`).
- URL: `https://ntfy.${SECRET_DOMAIN}` (`base-url` in `cluster/apps/monitoring/ntfy/configmap.yaml`),
  exposed via the external ingress.
- Auth: `auth-default-access: "deny-all"` with `enable-login: true` — publishing requires a user or
  access token; topics are not pre-provisioned in the repo, and no topic-naming convention is
  documented anywhere in the repo.
- App-notification precedent: we-usage-tracker keeps an `APPRISE_URLS` value in its SOPS secret
  (`cluster/apps/default/we-usage-tracker/secrets.enc.yaml`) and loads it via `envFrom: secretRef`
  (`we-usage-tracker-helm-release.yaml`). Alerts go through a separate bridge,
  `ntfy-alertmanager` (`cluster/apps/monitoring/ntfy-alertmanager/`), which Prometheus alerts post
  to at `http://ntfy-alertmanager-svc.monitoring.svc.cluster.local:8080`
  (`cluster/apps/monitoring/kube-prometheus-stack/kube-prometheus-stack-release.yaml`).

## 6. PVC / Longhorn sizing

- Every PVC uses `storageClassName: longhorn` and `ReadWriteOnce` (all `pvc.yaml` files); RWX is
  only requested via chart values when multi-writer is needed (securo attachments, 10Gi).
- Postgres: 1Gi for n8n (`cluster/apps/default/n8n/postgresql/pvc.yaml`) and atuin
  (`cluster/apps/default/atuin/postgresql/pvc.yaml`); 8Gi for securo-postgresql because it runs
  pgvector (`cluster/apps/securo/postgresql/pvc.yaml`).
- Cache: securo-redis 2Gi (`cluster/apps/securo/redis/pvc.yaml`); ntfy cache 1Gi / auth 256Mi
  (`cluster/apps/monitoring/ntfy/pvc.yaml`).
- Every HelmRelease that mounts Longhorn volumes declares `dependsOn: longhorn`
  (n8n, ntfy, securo releases).
- DB/cache workloads use `strategy: Recreate`, `automountServiceAccountToken: false`, and an
  `fsGroup` for Longhorn `lost+found` handling (`cluster/apps/securo/redis/deployment.yaml`).

## 7. Helm chart patterns

- Standard shape: `HelmRelease` v2 with a pinned chart version, `sourceRef` to a `HelmRepository`
  in `flux-system`, `install/upgrade.remediation.retries: 3`, `upgrade.cleanupOnFail: true`,
  `dependsOn: longhorn` (all reference releases).
- Chart sources are either upstream repositories (n8n: `open-8gears-charts`; ntfy: `bjw-s`) or a
  custom OCI registry: securo publishes to `oci://ghcr.io/securo-finance/charts` via
  `cluster/base/flux-system-extras/oci-repositories/securo-charts.yaml`.
- Renovate pins versions with a `# renovate: registryUrl=...` comment above `chart:`/`version:`.
- When the app provides its own DB/cache/ingress, the chart's built-ins are disabled
  (`postgresql.enabled: false`, `redis.enabled: false`, `ingress.enabled: false` in the securo
  release) and credentials come from `global.existingSecret`.
- Security context the chart cannot express is patched with a `postRenderers` kustomize patch
  (securo release) — Helm hook Jobs are not processed by post-renderers.
- Older apps skip Helm entirely (sms-proxy is a plain Deployment + headless Service), but every
  current app addition uses HelmRelease.

## 8. Slim devcontainer

Reference: `/tmp/opencode/absproxy/.devcontainer/devcontainer.json` (actual-budget-sms-proxy):

- Slim official image: `mcr.microsoft.com/devcontainers/javascript-node:24-trixie` — the Python
  equivalent is `mcr.microsoft.com/devcontainers/python:3.13-trixie` (the homelab docs
  devcontainer uses `python:1-3.13-bookworm`, `k8s-homelab/docs/.devcontainer/devcontainer.json`).
- Features: fish + starship; `runArgs: ["--network=host"]`; `forwardPorts: [8080]`;
  `updateRemoteUserUID: true`; explicit `remoteUser`/`containerUser`.
- `customizations.jetbrains` with `backend` (WebStorm there) and a plugin list — for this app use
  the PyCharm backend.
- `postCreateCommand` installs dependencies and configures the shell (npm/poetry there).

## Recommended shape for this app

| Concern | Recommendation | Precedent |
|---|---|---|
| Namespace | Dedicated `securo-sms` namespace with `namespace.yaml`; four components justify it over `default` | `cluster/apps/securo/` |
| Layout | `cluster/apps/securo-sms/{namespace.yaml, securo-sms-helm-release.yaml, secrets.enc.yaml, ingress.yaml, postgresql/, redis/}` | securo + n8n |
| Secrets | SOPS `secrets.enc.yaml` per component; chart via `global.existingSecret`; `${SECRET_DOMAIN}` substitution stays automatic | securo |
| Helm | Chart built in this repo, pushed to an OCI registry, consumed as a pinned-version HelmRelease with `dependsOn: longhorn`; chart-managed postgres/redis/ingress disabled | securo release + `oci-repositories/securo-charts.yaml` |
| Web ingress | `securo-sms.${SECRET_DOMAIN}` (or `sms.${SECRET_DOMAIN}`), class `external`, `is-public: "true"`, ssl-redirect, oauth2-proxy `auth-url`/`auth-signin` annotations (frontend has no auth of its own) | securo `ingress.yaml` + oauth2-proxy runbook |
| Ingest endpoint | Same host, path without the auth annotations (public, API-token protected in-app) — or a separate internal host if it should not be internet-facing | sms-proxy ingress (no auth-url) |
| TLS | No per-app Certificate; wildcard covers it | `wildcard-certificate/certificate.yaml` |
| ntfy | apprise target `ntfy+tls://<token>@ntfy.${SECRET_DOMAIN}/securo-sms` stored in the SOPS secret as `APPRISE_URLS`; create the topic token once (server is deny-all) | we-usage-tracker `APPRISE_URLS` |
| Sizing | Postgres PVC 1Gi RWO longhorn; Redis PVC 256Mi–1Gi; web/worker requests 50m/128Mi, limits 500m/512Mi | n8n/atuin Postgres, securo resources |
| Hardening | Recreate + `automountServiceAccountToken: false` + fsGroup for DB/cache; NetworkPolicy allowing only ingress controller and same-namespace pods, as securo does | securo deployments + network-policy.yaml |
| Devcontainer | `mcr.microsoft.com/devcontainers/python:3.13-trixie`, JetBrains PyCharm backend, `forwardPorts: [8000]`, fish/starship features, deps installed in `postCreateCommand` | absproxy devcontainer.json |