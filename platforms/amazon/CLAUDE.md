# platforms/amazon — Amazon SP-API Reports

Scoped context for the Amazon platform. The monorepo-wide [root CLAUDE.md](../../CLAUDE.md) covers shared AWS conventions, region, accounts, access model, toolchain, and Python rules — do not duplicate that here.

This platform has its own SAM template at [platforms/amazon/template.yaml](template.yaml). It imports shared resources from the base stack (see [infrastructure/base-stack.yaml](../../infrastructure/base-stack.yaml)) via `Fn::ImportValue`. Production writes to Secrets Manager go only through `DeploymentRole` (enforced by the `ProtectProductionSecrets` SCP).

**Visual references** (mermaid diagrams that render on GitHub):
- [docs/architecture/02-amazon-runtime.md](../../docs/architecture/02-amazon-runtime.md) — runtime sequence + resource topology
- [docs/architecture/04-secrets-and-auth.md](../../docs/architecture/04-secrets-and-auth.md) — per-seller secret layout + LWA token-exchange flow
- [docs/architecture/05-state-map.md](../../docs/architecture/05-state-map.md) — whole-system state map (all pipelines, base, governance, roadmap) colored by deployment status

## Overview

Serverless AWS system that uses the Amazon SP-API Reports API to schedule, retrieve, store, and deliver reports for Sincerely Hers plus three additional seller accounts. Operated by Sincerely Services as a private SP-API app (not published to the Selling Partner Appstore).

## Architecture — Locked Decisions

These are final. Do not re-open them.

- **Report scheduling**: EventBridge rules trigger a Lambda that calls `createReport`. We do **not** use SP-API's native `createReportSchedule` — we need explicit date-window control.
- **Queueing**: Separate SQS queues per notification type, each with its own DLQ.
- **Storage**: S3 for report payloads.
- **Job tracking**: DynamoDB.
- **Email delivery**: SES.
- **SP-API client library**: `python-amazon-sp-api`.

## Do Not Suggest

- Do **not** suggest `createReportSchedule` — EventBridge-triggered `createReport` is chosen for date-window control.
- Do **not** suggest a single shared SQS queue — per-notification-type queues with DLQs are the pattern.
- Do **not** suggest alternative SP-API clients — `python-amazon-sp-api` is the chosen library.

## SP-API App Context

- **App type**: private (Sincerely Services internal; not listed on the Appstore).
- **App name**: Sincerely Services
- **Client ID (LWA)**: `<LWA-CLIENT-ID>` — literal value lives in `.identifiers.local` (gitignored) and in each per-seller secret in Secrets Manager; never embedded in code or config.
- **Marketplace ID**: `ATVPDKIKX0DER` (US).
- **Sellers**: six total, each identified internally by a short alias used as the path segment in secret names and S3 keys. All six (`SH`, `KK`, `LLG`, `73J`, `OH`, `CO`) are onboarded to dev with all six **report** EventBridge rules currently `DISABLED` (SH/KK post-shake-out per commit 8f2a059; LLG/73J/OH/CO post-3-day-trial 2026-05-04, with trial S3 + DDB data deleted). These rules drive the reports feature, which has not been cut over to prod; they are independent of the `FEED_PROCESSING_FINISHED` relay that went live in prod 2026-06-09 (see [Production deployment](#production-deployment)).
- **Refresh tokens**: one per seller, stored in Secrets Manager (see naming below). Sincerely Hers's refresh token is the first one onboarded.
- **Credentials rule**: never hardcoded. All SP-API and AWS credentials come from Secrets Manager at runtime.

## Secrets Manager Naming

Two secret paths under `sp-api/{app-prefix}/`:

- `app/credentials` — app-level, one secret per SPP app. `{client_id, client_secret}`. Rotated via the SP-API Application Management API (see [docs/design/credential-rotation.md](../../docs/design/credential-rotation.md)).
- `{seller-alias}/credentials` — per-seller, one secret per onboarded seller. `{refresh_token}` only. Issued at SPP self-authorization time and replaced if the seller re-authorizes; not rotatable via API.

The Lambda runtime reads both and merges before handing to `python-amazon-sp-api`. See `src/sincerelyhers_amazon/credentials.py`. App prefixes in use today: `sp-api/sincerely-services/` (live), `sp-api/bobnathan-test/` (sandbox for rotation smoke testing — only `app/credentials` populated).

In **dev** these credential secrets are created directly via the CLI. In **prod** the `ProtectProductionSecrets` SCP forbids CLI writes, so `app/credentials` + per-seller `credentials` are bootstrapped from a `DeploymentRole` deploy of [`secrets-template.yaml`](secrets-template.yaml) (`make deploy-amazon-secrets-prod`), a deliberately separate, rarely-deployed stack. Full prod deploy sequence and gotchas: [Production deployment](#production-deployment) below.

### Odoo-webhook secrets (notification relay pattern)

For SP-API notifications relayed to Odoo webhooks, each seller has one secret per notification
domain. Two instances exist today: `FEED_PROCESSING_FINISHED` → `amazon_feed_status` (webhook-code
`amazon-feed`, live in prod) and `DATA_KIOSK_QUERY_PROCESSING_FINISHED` → `amazon_datakiosk_status`
(webhook-code `amazon-datakiosk`, live in prod 2026-07-08 for all six sellers; see
[docs/handoffs/datakiosk_query_finished_webhook.md](../../docs/handoffs/datakiosk_query_finished_webhook.md)).

- **Secret name**: `sp-api/{app-prefix}/{seller-alias}/webhooks/{webhook-code}` — e.g. `sp-api/sincerely-services/KK/webhooks/amazon-feed`.
- **Shape**: `{secret, url, <dispatch-id>}` — HMAC key, Odoo endpoint URL, and the Amazon id the relay dispatches on to find the alias. The dispatch field differs by domain: feed carries `seller_id` (from `payload…sellerId`); Data Kiosk carries `account_id`, the **full** merchant customer id `amzn1.merchant.o.<merchantToken>` (from `payload.accountId`) — not the bare merchant token, and not necessarily equal to `sellerId`.
- **`{webhook-code}`** mirrors the Odoo `webhook.endpoint` code (handler-key prefix, minus the trailing seller alias). The Odoo URL path component is `{webhook-code}-{alias-lower}`.

**Local staging file convention** (operator workflow, never committed):

- Each secret has a corresponding JSON file under `secrets/` (gitignored): `secrets/{webhook-code}-{alias-lower}.json` — e.g. `secrets/amazon-feed-kk.json`.
- The file name matches the Odoo URL path component exactly, so the file → URL → secret mapping is unambiguous when staging values for `aws secretsmanager create-secret --secret-string file://...`.
- The operator deletes the file after the secret is created.

This pattern generalizes to other notification types (order changes, listing changes, pricing, etc.) without renaming or migrating existing secrets — each new domain gets its own `webhooks/{webhook-code}` leaf under the same per-seller prefix.

## Credential rotation pipeline

A second SAM stack ([`rotation-template.yaml`](rotation-template.yaml)) deploys per-app rotation infrastructure: two SQS queues + DLQs (expiry, new-secret), a DynamoDB rotation-events table, and four Lambdas (`ExpiryHandler`, `RotationRequester`, `CredentialRotationProcessor`, `OldSecretMonitor`). Deployed once per SPP app via `make deploy-rotation-services-dev` and `make deploy-rotation-bobnathan-dev`. Design rationale, decision history, and smoke-test plan in [docs/design/credential-rotation.md](../../docs/design/credential-rotation.md). D3 currently policy C (alert-only); operator triggers rotation by `aws lambda invoke` of `RotationRequester`. D6 verify-then-write enforced in `CredentialRotationProcessor`; D7 daily monitoring via `OldSecretMonitor`.

## Production deployment

The prod Amazon foundation is **live as of 2026-06-09**: the base stack
(`sincerelyhers-base-prod`), the secrets stack (`sincerelyhers-amazon-secrets-prod` — all
seven `sp-api/sincerely-services/*` secrets) and the platform stack
(`sincerelyhers-amazon-prod`) are deployed, and the `FEED_PROCESSING_FINISHED` → Odoo relay
is serving KK/LLG/CO (end-to-end verified, one real feed per seller relayed HTTP 200, DLQ
clean). The report EventBridge rules stay `DISABLED` — the reports feature is a separate prod
cutover, not yet done.

**Deploy order** (the platform stack imports base exports; subscriptions authenticate as each
seller and so need the credential secrets present): base → (secrets + platform, either order)
→ SP-API subscriptions → verify. Deploy from `main`.

**Two prod-only deploy gotchas** — both are why the prod `make` targets differ from their
`-dev` counterparts (locked-down prod; neither bites in dev):

- **`sam deploy` corrupts JSON secret values.** samcli's `--parameter-overrides` parser
  truncates a JSON value like `{"a":"b"}` to `{`. The secrets stack therefore deploys via
  `aws cloudformation deploy --parameter-overrides file://…`, with the params file built by
  [`scripts/build_cfn_params.py`](../../scripts/build_cfn_params.py) (validates each staged
  file is JSON, re-emits compact). This is also why *every* secret value — webhook configs
  included — flows through the secrets stack, never the platform stack.
- **`--resolve-s3` can't be used in prod.** It bootstraps an artifact bucket as the human SSO
  identity, which `DeveloperAccess` is intentionally not allowed to do in locked-down prod (no
  `s3:PutBucketPublicAccessBlock` / `s3:DeleteBucket`). Instead the base stack creates
  `sincerelyhers-deploy-artifacts-prod` via `DeploymentRole`, and prod deploys pass
  `--s3-bucket sincerelyhers-deploy-artifacts-prod`. So base must deploy before the others.

**Operator permission-set additions** (one-time, applied to the `DeveloperAccess` permission
set from the management account): `s3:PutObject` on `sincerelyhers-deploy-artifacts-*` (Lambda
artifact upload) and `secretsmanager:GetSecretValue` on `sp-api/sincerely-services/*` (verify
secrets, run the subscription script). See
[`permission-set-developer-access.json`](../../infrastructure/org-setup/permission-set-developer-access.json).

**Rotation-drift caveat:** once the prod credential-rotation pipeline is live (the D1 SCP
carve-out per [credential-rotation.md](../../docs/design/credential-rotation.md)), the
`CredentialRotationProcessorRole` owns the *value* of `app/credentials`. Since 2026-11-11
`make deploy-amazon-secrets-prod` is **partial**: it passes only the `secrets/*.json` files
that are staged, and every other parameter keeps its current stack value. So a deploy leaves
`app/credentials` alone unless `secrets/app-credentials.json` is staged, and the target warns
loudly when it is. Never stage a stale copy of it, or the deploy clobbers the rotated secret. Per-seller
refresh tokens are not API-rotatable, so they carry no such hazard.

## Status & pending work

- **`DATA_KIOSK_QUERY_PROCESSING_FINISHED` → Odoo relay is live in prod (completed 2026-07-08).** Second instance of the notification-relay pattern (Data Kiosk SKU Economics). Prod: platform stack (`prod-DataKioskRelay` + `prod-sp-api-datakiosk-ready` queue/DLQ, ESM enabled) deployed; nine new secrets created via `DeploymentRole` (six `sp-api/sincerely-services/{alias}/webhooks/amazon-datakiosk` + `73J/OH/SH` per-seller `credentials`); prod SP-API destination `cb91dc51-286a-48fe-b943-7c902dfa5ad2` created and all six `DATA_KIOSK_QUERY_PROCESSING_FINISHED` subscriptions **re-pointed** from the dev queue to it; verified end-to-end — real SH query-finished notification (`queryId 935126020642`) relayed HTTP 200 to `https://sh-3.sincerelyapps.com/webhook/amazon-datakiosk-sh`, DLQ clean. Dispatch is on `payload.accountId` (`amzn1.merchant.o.<merchantToken>`), **not** the feed relay's `sellerId`. Contract: [docs/handoffs/datakiosk_query_finished_webhook.md](../../docs/handoffs/datakiosk_query_finished_webhook.md).
  - **Re-point gotcha:** dev and prod share one SPP app, so notification subscriptions are app-global with one per (seller × type); cutover meant `delete-subscription` then `create-subscription` per seller (dev datakiosk delivery stopped as a result). `scripts/sp_api_notifications.py` gained a `delete-subscription` command for this. The pending **reports** prod cutover will hit the same wall (dev holds all six `REPORT_PROCESSING_FINISHED` subs). Dev verification was 2026-07-06 (OH/SH relayed HTTP 200 via a Tailscale funnel).
- **Feed relay covers all six sellers (2026-11-11).** SH, 73J and OH stay silent by design: Odoo only submits feeds for sellers with an FBM location. See [docs/handoffs/feed_relay_extend_sh_73j_oh.md](../../docs/handoffs/feed_relay_extend_sh_73j_oh.md).
- **Report and order relays: code written, not deployed (2026-11-30).** Odoo requests **every** report; this repo requests none and writes nothing to S3. `ReportRelay` (`REPORT_PROCESSING_FINISHED` → `amazon-report-finished`) and `OrderRelay` (`ORDER_CHANGE` → `amazon-order-change`) run the same handler, [`webhook_relay.py`](src/handlers/webhook_relay.py).
  - **Everything goes to Odoo.** There is no routing by seller, type or the report-jobs table. Each webhook has one `{secret, url}` secret for all sellers, at `sp-api/{app-prefix}/webhooks/{webhook-code}` (no alias), and Odoo dispatches on the seller id.
  - **401/410 retry and then go to the DLQ** (the feed and Data Kiosk relays drop them), because Odoo doesn't poll for report completion. Reports get 10 tries over 63 minutes (DLQ at about 70), so they outlast an Odoo upgrade; orders get 10 over about 18 (DLQ at about 20). Both relays are capped at 2 concurrent.
  - **`ReportRelay` must be the only reader of `{env}-sp-api-report-ready`.** `ReportProcessor` is kept but has no event source. Don't reconnect it: two readers would split the messages. It also writes `FAILED` rows before checking that we requested the report (4,649 such rows in dev), so the jobs table is **not** a record of our requests.
  - **Before prod notifications arrive, add both prod webhook secrets.** Stage `secrets/amazon-report-finished.json` and `secrets/amazon-order-change.json`, each `{secret, url}` with the **prod** Odoo URL (the dev values use the same secret names in the dev account), then run `make deploy-amazon-secrets-prod`. **Stage both for the first deploy:** until both have been deployed, every deploy of the secrets stack fails without them, including one that only updates `app/credentials`. After that, stage only what changes. Without its secret, a relay's messages retry and then go to the DLQ. For reports, deploy Odoo, then re-point the six subscriptions straight away, in the same window.

## First Milestone

**Complete (2026-04-21).** EventBridge cron → `ReportRequester` Lambda → SP-API `createReport` → DynamoDB (`REQUESTED`); then SP-API `REPORT_PROCESSING_FINISHED` → SQS (`sp-api-report-ready`, DLQ 3× redrive) → `ReportProcessor` Lambda → SP-API `getReportDocument` + download + gunzip → S3 (`sincerelyhers-reports-dev/amazon/sincerely-services/SH/.../{reportId}.tsv`) → DynamoDB `COMPLETED` → SES email with 12-hour pre-signed URL. Full round-trip verified against dev in 33–39 seconds end-to-end.

Out of scope for this milestone and still pending:

- Reports-feature prod cutover. The base + platform stacks are now deployed to prod (2026-06-09 — see [Production deployment](#production-deployment)), but the report EventBridge rule ships `DISABLED` and no prod `REPORT_PROCESSING_FINISHED` subscriptions exist, so the reports round-trip has not been exercised in prod.
- Graduate pre-signed URL expiry from 12 h to 7 days (needs CloudFront signed URLs or long-lived IAM user creds — not a Lambda-role thing).
- Domain-identity SES + production-access request before prod cutover.

## Environmental knowns (SP-API app-level, outside this monorepo)

These exist in Amazon's SP-API infrastructure, attached to the Sincerely Services app, and are **not managed by this codebase**. Recorded here so they don't get rediscovered later as surprises.

- **Active `createReportSchedule` rule** (discovered 2026-04-21 via `getReportSchedules`):
  - `reportScheduleId = <EXTERNAL-REPORT-SCHEDULE-ID>` (literal in `.identifiers.local`)
  - `reportType = GET_FBA_MYI_UNSUPPRESSED_INVENTORY_DATA`
  - `period = PT4H`, `marketplaceIds = [ATVPDKIKX0DER]`
  - Origin unknown — predates this monorepo.
- **External integration in the prod account (`<PROD-ACCOUNT-ID>`)** is actively using the Sincerely Services app with SH's credentials. Evidence:
  - Pre-existing notification destination `SH-OrderChange-Queue` (destinationId `<EXTERNAL-DESTINATION-ID>`, literal in `.identifiers.local`) points at an `OrderChangesQueue` in that account.
  - 24h `getReports` audit shows ~30 `GET_FBA_MYI_UNSUPPRESSED_INVENTORY_DATA` and ~4 `GET_FLAT_FILE_OPEN_LISTINGS_DATA` reports per day that this monorepo did not request, at a cadence higher than the PT4H schedule would produce (implies direct `createReport` calls from that integration in addition to the schedule).
  - That integration does **not** appear to use SP-API Notifications — our `REPORT_PROCESSING_FINISHED` subscription succeeded at creation time, and SP-API allows only one subscription per `(seller × app × notificationType)`, so no prior subscription existed. It likely polls `getReports` to discover completed reports.
- **Runtime consequence**: every report the external integration requests via the Sincerely Services app for SH produces a `REPORT_PROCESSING_FINISHED` event that Amazon routes to our `sp-api-report-ready` queue, regardless of which tool issued the underlying `createReport`. `ReportProcessor` catches the `KeyError` from `dynamodb.get_job` on these unknown report_ids, emits a `WARN` log, and drops the SQS message — no DDB write, no S3 write, no email. Expect roughly 30 such skips per day in dev. SQS costs are trivial (<$0.01/mo at that volume).
- **Eventual cleanup options** (not required for current operation): (a) track down and migrate the external integration into this monorepo, at which point the "unknown report" skip becomes dead code; (b) leave the two systems running side by side indefinitely; (c) restrict our subscription to narrower notification criteria if SP-API adds filter support.
