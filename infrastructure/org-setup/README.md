# infrastructure/org-setup

AWS Organizations, OU structure, SCPs, IAM Identity Center, and CloudTrail setup artifacts for the cloud-monorepo.

Authoritative walkthrough: [docs/chat-summaries/08-Organization Setup](../../docs/chat-summaries/08-Organization%20Setup/08-Organization%20Setup.md).

Visual overview: [docs/architecture/01-organizations.md](../../docs/architecture/01-organizations.md) — mermaid diagrams of the account tree, SCP attachments, and deploy-time identity flow. See also [03-iac-topology.md](../../docs/architecture/03-iac-topology.md) for the base/platform stack pattern and DeploymentRole flow.

## Status: fully applied (Phases 1–9 done)

### Applied

- **Organization**: `<ORG-ID>`
- **Root**: `<ORG-ROOT-ID>`
- **Management**: `sincerelyhers-management` — `<MGMT-ACCOUNT-ID>` (aws-mgmt@sincerelyhers.com)
- **OUs**:
  - `sincerelyhers-internal` — `<INTERNAL-OU-ID>`
  - `sincerelyhers-saas` — `<SAAS-OU-ID>` (empty; reserved)
- **Member accounts, both in `sincerelyhers-internal`**:
  - `sincerelyhers` — `<PROD-ACCOUNT-ID>` (rarrington@sincerelyhers.com) — PROD, joined 2026/04/17
  - `sincerelyhers-dev` — `<DEV-ACCOUNT-ID>` (aws-dev@sincerelyhers.com) — DEV, created 2026/04/21
- **SCPs attached to `sincerelyhers-internal`**: `RegionLockdown`, `ProtectCloudTrail` (alongside inherited `FullAWSAccess`).
- **SCP attached to `sincerelyhers` (prod) account**: `ProtectProductionSecrets`.
- **DeploymentRole deployed in both accounts** (CloudFormation stack `DeploymentRole`, same template):
  - Prod: `arn:aws:iam::<PROD-ACCOUNT-ID>:role/DeploymentRole` — bootstrapped 2026-04-21 via the rarrington IAM user + console upload (had to precede the `ProtectProductionSecrets` SCP attachment).
  - Dev: `arn:aws:iam::<DEV-ACCOUNT-ID>:role/DeploymentRole` — deployed 2026-04-25 via `aws cloudformation deploy --profile sincerelyhers-dev` (AdministratorAccess SSO). Optional in dev (no SCP forces its use), but kept for command-shape symmetry with prod.
- **IAM Identity Center** (region `us-east-2`): permission sets `AdministratorAccess` (AWS managed), `DeveloperAccess` (custom, from `permission-set-developer-access.json`), `ReadOnlyAccess` (AWS managed). Assignments: `sincerelyhers-dev` → AdministratorAccess; `sincerelyhers` (prod) → DeveloperAccess + ReadOnlyAccess; `sincerelyhers-management` → ReadOnlyAccess.
- **SSO profiles on WSL2** (all four share a single `sincerelyhers-sso` session block in `~/.aws/config`):
  - `sincerelyhers-prod` (DeveloperAccess) and `sincerelyhers-dev` (AdministratorAccess) — verified via `aws sts get-caller-identity` on 2026-04-21.
  - `sincerelyhers-prod-readonly` (ReadOnlyAccess) — added 2026-04-25 for read-only introspection of services not in DeveloperAccess's read scope (notably CloudTrail).
  - `sincerelyhers-mgmt` (ReadOnlyAccess on `sincerelyhers-management`) — added 2026-04-25; verified by calling `organizations:ListAccounts` (a management-only API). Use for org/SSO audit APIs not callable from member accounts.
- **IAM billing access** activated in each member account root on 2026-04-25 (Phase 8). Cost Explorer enabled in `sincerelyhers-management` on the same date.
- **CloudTrail trails** (Phase 9, both created 2026-04-25, both multi-region with global service events, management Read+Write only, no data/insights events):
  - Dev: `sincerelyhers-dev-cloudtrail` → `aws-cloudtrail-logs-<DEV-ACCOUNT-ID>-<DEV-CT-BUCKET-SUFFIX>`. Log file validation **off** (the trail was created via the CloudTrail Dashboard quickstart by mistake; the `ProtectCloudTrail` SCP blocks `UpdateTrail` so this can't be flipped on without a temporary SCP detach — not worth the gymnastics).
  - Prod: `sincerelyhers-prod-cloudtrail` → `aws-cloudtrail-logs-<PROD-ACCOUNT-ID>-<PROD-CT-BUCKET-SUFFIX>`. Log file validation **on**. Created via the legacy `rarrington` IAM user because `DeveloperAccess` is read-only on CloudTrail and `ReadOnlyAccess` can't write either.

### Phases to execute

1. ~~Create the management account (new root email).~~ **Done.**
2. ~~Enable AWS Organizations — **all features** mode (required for SCPs).~~ **Done.**
3. ~~Invite `sincerelyhers` (`<PROD-ACCOUNT-ID>`) as a member account.~~ **Done.**
4. ~~Create OUs: `sincerelyhers-internal`, `sincerelyhers-saas`.~~ **Done.**
5. ~~Create `sincerelyhers-dev` account under Organizations. Move both member accounts into `sincerelyhers-internal`.~~ **Done.**
6. ~~Enable and attach SCPs (RegionLockdown + ProtectCloudTrail on `sincerelyhers-internal`; ProtectProductionSecrets on prod after DeploymentRole bootstrap).~~ **Done.**
7. ~~Enable IAM Identity Center in the management account. Create user, permission sets (`AdministratorAccess`, `DeveloperAccess`, `ReadOnlyAccess`), and account assignments.~~ **Done.**
8. ~~Activate IAM billing access in each member-account root (one root login each, one-time).~~ **Done 2026-04-25.**
9. ~~Enable CloudTrail (all regions) in each member account.~~ **Done 2026-04-25** — see the CloudTrail trails entry under "Applied" above.

Day-to-day access is via `aws configure sso` using the Identity Center portal URL. No root logins needed going forward.

### Management SSO profile (done 2026-04-25)

`sincerelyhers-mgmt` profile (ReadOnlyAccess on the management account) is configured and verified — see the SSO profiles entry under "Applied" above. Unlocks org-level audit APIs that member accounts cannot call (`organizations:List*`, `sso-admin:List*`), so SCP attachment / Identity Center assignment / account placement audits can be done from the CLI instead of screenshots.

## SCP definitions

- [`scp-region-lockdown.json`](scp-region-lockdown.json) — **attached** to `sincerelyhers-internal` OU (`<INTERNAL-OU-ID>`). Denies every action whose `aws:RequestedRegion` is not `us-east-2` or `us-east-1`, except for callers assuming `OrganizationAccountAccessRole`.
- [`scp-protect-cloudtrail.json`](scp-protect-cloudtrail.json) — **attached** to `sincerelyhers-internal` OU. Denies `cloudtrail:StopLogging`, `DeleteTrail`, `UpdateTrail` for every principal, including admins.
- [`scp-protect-production-secrets.json`](scp-protect-production-secrets.json) — **attached** to `sincerelyhers` prod account (`<PROD-ACCOUNT-ID>`) only. Denies Secrets Manager writes on `sp-api/*` except when the caller is `arn:aws:iam::<PROD-ACCOUNT-ID>:role/DeploymentRole`.

When attaching in the console, leave the default `FullAWSAccess` policy attached alongside these — SCPs are deny-only, and removing `FullAWSAccess` turns the attachment into an allowlist (which is not what we want).

## DeploymentRole

[`deployment-role.yaml`](deployment-role.yaml) — CloudFormation template that creates `DeploymentRole` in the account it is deployed into. This is the role `sam deploy` passes via `--role-arn`; in prod it is the only principal the `ProtectProductionSecrets` SCP allows to write `sp-api/*` Secrets Manager values.

**Trust**: `cloudformation.amazonaws.com`, with an `aws:SourceAccount == <this-account>` condition so the role can only be assumed by CloudFormation operating in its own account.

**Permissions**: broad on stack-managed services (`lambda`, `dynamodb`, `sqs`, `events`, `s3`, `ses`, `logs`, `cloudformation`), scoped IAM role management on roles in the same account (for Lambda execution roles etc.), Secrets Manager writes restricted to `sp-api/*`, and the DLQ alert alarms and SNS topic (named `*-amazon-*-dlq` and `*-amazon-dlq-alerts`). `cloudwatch:DescribeAlarms` and `sns:Unsubscribe` aren't limited by name. This is pragmatic rather than minimal — tighten once deploy surface stabilizes.

### Bootstrap order (one-time per account)

1. Deploy this template using an elevated principal — currently the `rarrington` user in prod, or `OrganizationAccountAccessRole` assumed from management. Use `--region us-east-2` (the `RegionLockdown` SCP will deny anything else).

   ```
   aws cloudformation deploy \
     --template-file infrastructure/org-setup/deployment-role.yaml \
     --stack-name DeploymentRole \
     --capabilities CAPABILITY_NAMED_IAM \
     --region us-east-2
   ```

2. In prod only: attach `ProtectProductionSecrets` to the `sincerelyhers` account via the Organizations console (Policies tab on the account → Attach → `ProtectProductionSecrets`). **Order matters** — the SCP's `ArnNotLike` exception references this role by ARN, so attaching before the role exists locks every principal out of `sp-api/*` writes.

3. Stack outputs the role ARN. From then on, `sam deploy` passes it via `--role-arn`:

   ```
   sam deploy \
     --template platforms/amazon/template.yaml \
     --stack-name sincerelyhers-amazon-prod \
     --role-arn arn:aws:iam::<PROD-ACCOUNT-ID>:role/DeploymentRole \
     --profile sincerelyhers-prod \
     --capabilities CAPABILITY_IAM \
     --resolve-s3
   ```

Deploying the same template in dev (`<DEV-ACCOUNT-ID>`) is optional but recommended for consistency — the `ProtectProductionSecrets` SCP does not apply there, so dev also works without a service role, but keeping the `sam deploy` invocation shape identical across envs avoids foot-guns.

## Identity Center permission sets (Phase 7)

Three permission sets will be created in IAM Identity Center and assigned per the plan:

| Permission set | Source | Assigned to |
|---|---|---|
| `AdministratorAccess` | AWS managed | `sincerelyhers-dev` |
| `DeveloperAccess` | Custom — [`permission-set-developer-access.json`](permission-set-developer-access.json) | `sincerelyhers` (prod) |
| `ReadOnlyAccess` | AWS managed | `sincerelyhers-management` |

### DeveloperAccess design notes

The custom policy is intentionally lean. What it grants:

- **Read-only** on every service our SAM stacks touch (Lambda, DynamoDB, SQS, EventBridge, S3, SES, Secrets Manager metadata, CloudFormation, IAM, STS) plus CloudWatch Logs with query/live-tail capability for debugging.
- **`lambda:InvokeFunction`** on any Lambda — lets the developer manually trigger functions for smoke-testing without needing EventBridge.
- **`cloudformation:*Stack*` / `*ChangeSet*`** so `sam deploy` works.
- **`s3:*` scoped to `aws-sam-cli-managed-*`** — enough for SAM's deployment bucket (created on first `sam deploy --resolve-s3`) without granting bucket access elsewhere.
- **`iam:PassRole`** narrowed to `arn:aws:iam::<PROD-ACCOUNT-ID>:role/DeploymentRole` *and* `iam:PassedToService = cloudformation.amazonaws.com` — the developer can hand DeploymentRole to CFN during deploy but cannot pass it to any other service (e.g., cannot assume-role-via-Lambda).

- **DLQ redrive, limited to our four prod notification queues** (`report-ready`, `order-change`, `feed-ready`, `datakiosk-ready`): start or cancel a move on each `-dlq`, plus the `sqs:DeleteMessage` (DLQ) and `sqs:SendMessage` (main queue) permissions that a redrive needs. **These also let the user delete DLQ messages and send messages straight to a main queue.** It's the one exception to the rule against prod data writes below.

What it deliberately **does not** grant:

- `secretsmanager:GetSecretValue` — prod secret values cannot be read by humans. Retrieval goes through Lambda execution roles or DeploymentRole writes only.
- Any `Put`/`Update`/`Delete` on the data plane of Lambda / DynamoDB / SQS / EventBridge in prod, except the DLQ redrive above. If you need to write prod state, do it via `sam deploy`. Emergency hotfix path is undefined on purpose — escalate to console + rarrington (still available) until we decide we need one.
- IAM writes of any kind. Role changes go via CFN + DeploymentRole.
- Any permissions on services outside our architecture. This policy does not pretend to protect EC2, RDS, etc. — it simply omits them, so inherited `FullAWSAccess` from the account plus the `RegionLockdown` SCP govern there.

Size: about 3.2 KB minified, well under the 10240-byte Identity Center inline-policy limit.

### Phase 7 execution steps

From the `sincerelyhers-management` account:

1. **IAM Identity Center → Enable** (choose "Enable in the management account"; region **`us-east-2`** — matches `RegionLockdown`).
2. **Users → Add user** — your canonical email. Accept the email invitation to set password + MFA.
3. **Permission sets → Create permission set**, three times:
   - `AdministratorAccess` → select the AWS-managed policy.
   - `ReadOnlyAccess` → select the AWS-managed policy.
   - `DeveloperAccess` → custom → **Inline policy** → paste the contents of `permission-set-developer-access.json`.
4. **AWS accounts** (the org tree in Identity Center):
   - `sincerelyhers-management` → assign your user → `ReadOnlyAccess`.
   - `sincerelyhers` (prod) → assign your user → `DeveloperAccess`.
   - `sincerelyhers-dev` → assign your user → `AdministratorAccess`.
5. **Settings → Access portal URL** — capture the `https://d-xxxxxxxxxx.awsapps.com/start` URL. Bookmark it; it's the single sign-in point from now on.
6. On WSL2: run `aws configure sso` twice to create named profiles:
   - `sincerelyhers-prod` (account `<PROD-ACCOUNT-ID>`, role `DeveloperAccess`)
   - `sincerelyhers-dev` (account `<DEV-ACCOUNT-ID>`, role `AdministratorAccess`)

After step 6, `sam deploy --profile sincerelyhers-prod --role-arn arn:aws:iam::<PROD-ACCOUNT-ID>:role/DeploymentRole ...` should work end to end and rarrington CLI use ends.

## Changing permissions later

**Merge first, then apply from an up-to-date `main`.** `sam deploy` doesn't update either policy,
so each one is applied separately. **If another change needs new permissions, put it in a later PR.
Merge that PR only after the permissions are live and checked.**

Before applying anything, compare the live policy with the version on `main` **before** the
permissions PR. If they differ, stop and find out why. Applying the new version could undo a
change made in the console.

- **`DeploymentRole` (prod):** use an elevated principal, not `DeveloperAccess`. Create a change set
  without applying it:

  ```
  aws cloudformation deploy \
    --template-file infrastructure/org-setup/deployment-role.yaml \
    --stack-name DeploymentRole \
    --capabilities CAPABILITY_NAMED_IAM \
    --region us-east-2 \
    --no-execute-changeset \
    --profile <elevated-prod-profile>
  ```

  Review it. For a policy change, it should only modify `DeploymentRole`, **with no
  replacement**. Then execute that change set in the CloudFormation console.
- **`DeveloperAccess`:** in the management account's Identity Center, replace the inline policy
  with `permission-set-developer-access.json`, filling in every `<PROD-ACCOUNT-ID>`. Then
  reprovision it to the prod account.

Afterwards, check that the live policies match `main`.

## Still to be added here

- **OrganizationAccountAccessRole** trust-policy reference for the record.
