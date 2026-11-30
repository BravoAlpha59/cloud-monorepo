# DLQ alerts and redrive (report and order relays)

You get an email when `{env}-sp-api-report-ready-dlq` or `{env}-sp-api-order-change-dlq`
holds a message, meaning Odoo didn't accept a notification despite retries. **Messages are
deleted 14 days after Amazon first sent them. Time spent retrying counts towards that.**

**You get one email per problem, not per message.** The alarm stays on until the DLQ is
empty, so more messages arriving meanwhile don't send another email. There are no reminders,
so deal with the first one. If the queue has been idle, SQS metrics can start up to 15
minutes late. The feed and Data Kiosk DLQs have **no alert**, but you can redrive them this way.

## 1. Find and fix the cause

Set the environment and queue. The relays are `ReportRelay` for `report-ready` and
`OrderRelay` for `order-change`.

```bash
ENV=prod; Q=report-ready; FN=ReportRelay
export AWS_PROFILE=sincerelyhers-$ENV AWS_REGION=us-east-2
ACCT=$(aws sts get-caller-identity --query Account --output text)
DLQ=arn:aws:sqs:$AWS_REGION:$ACCT:$ENV-sp-api-$Q-dlq
DLQ_URL=$(aws sqs get-queue-url --queue-name $ENV-sp-api-$Q-dlq --query QueueUrl --output text)

aws sqs get-queue-attributes --queue-url "$DLQ_URL" \
  --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible
aws logs filter-log-events --log-group-name /aws/lambda/$ENV-$FN \
  --start-time $(( ($(date +%s) - 86400) * 1000 )) \
  --filter-pattern '?"Odoo POST failed" ?"Odoo did not process" ?Timeout ?ConnectError ?ResourceNotFoundException' \
  --query 'events[].message' --output text
```

This searches the last 24 hours. If the message is older, change `86400`.

| In the log | Likely cause |
|---|---|
| `status=401` | The HMAC secrets in Odoo and Secrets Manager don't match |
| `status=404` | The Odoo endpoint is missing or inactive, or the URL is wrong |
| `status=5xx`, `Timeout` or `ConnectError` | Odoo, or the proxy in front of it, failed or was unavailable |
| `Odoo did not process` | A 2xx response that wasn't from Odoo's webhook controller |
| `ResourceNotFoundException` | The relay's webhook secret doesn't exist |

**Fix the cause first.** Otherwise the messages go through every retry again and return to
the DLQ. **Don't use `receive-message` to look at them:** it hides them for a while, so a
redrive can miss them, and order messages include customer postal codes.

## 2. Redrive

A redrive moves the messages to their original queue, and the relay sends them again. **This is
safe to repeat:** Odoo ignores duplicates (`reportId` for reports, `NotificationId` for
orders). Moved messages get a new message ID and a new retention period.

```bash
aws sqs start-message-move-task --source-arn "$DLQ" --max-number-of-messages-per-second 1
aws sqs list-message-move-tasks --source-arn "$DLQ"
```

To stop one, run `aws sqs cancel-message-move-task --task-handle <TaskHandle>`, using the
handle from either command above. Messages already moved stay in the main queue.

## 3. Check

1. The move task shows `COMPLETED` and the DLQ is empty (run the first check again).
2. The relay log has a new `Relayed ...` line for each message.
3. The alarm is back to `OK`. This can take several minutes:
   `aws cloudwatch describe-alarms --alarm-names $ENV-amazon-$Q-dlq --query 'MetricAlarms[].StateValue' --output text`.
   `DeveloperAccess` can't run this, so use `AWS_PROFILE=sincerelyhers-prod-readonly` for prod.

`COMPLETED` only means the messages were moved. **The `Relayed` lines show that Odoo accepted
them.** A failed message takes up to about 70 minutes (reports) or 20 (orders) to return to
the DLQ, so check the DLQ again after that.

## Setup, in this order

**Don't merge or deploy the alert until step 1 is done.** In prod, the whole stack update
would fail, including any unrelated fix in the same deploy.

1. **Prod `DeploymentRole`:** update the `DeploymentRole` stack from
   [`deployment-role.yaml`](../../infrastructure/org-setup/deployment-role.yaml), using an
   elevated principal. **Review the change set first:** it should only modify
   `DeploymentRole`, with no replacement.
2. **`DeveloperAccess`:** in the management account's Identity Center, replace the inline
   policy with
   [`permission-set-developer-access.json`](../../infrastructure/org-setup/permission-set-developer-access.json),
   filling in every `<PROD-ACCOUNT-ID>`. **Compare it with the live policy first**, so you
   don't undo a change made only in the console. Then reprovision it to the prod account.
3. **Deploy the stack.** Open the SNS confirmation email and confirm the subscription. **No
   alerts arrive until you do.** Dev and prod each send their own.
4. **Test it.** In dev, send a harmless message directly to the DLQ, with a body such as
   `{"test": "dlq-alert"}`. Check that the email arrives, then redrive it. The relay will
   send it to Odoo **dev**, so tell OdooV15 first. In prod, test only the email:
   `aws sns publish` to `prod-amazon-dlq-alerts`, using an elevated principal.
