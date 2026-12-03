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

**If the task shows `FAILED` with `CouldNotDetermineMessageSource`,** SQS can't tell which queue the
message came from. This happens to messages sent straight to the DLQ, such as a test message.
Failed messages stay in the DLQ. Find out how the message got there, then start the move again
with its main queue as the destination:

```bash
aws sqs start-message-move-task --source-arn "$DLQ" --destination-arn "${DLQ%-dlq}" \
  --max-number-of-messages-per-second 1
```

## 3. Check

1. The move task shows `COMPLETED` and the DLQ is empty (run the first check again).
2. The relay log has a new `Relayed ...` line for each message.
3. The alarm is back to `OK`. This can take several minutes:
   `aws cloudwatch describe-alarms --alarm-names $ENV-amazon-$Q-dlq --query 'MetricAlarms[].StateValue' --output text`.
   `DeveloperAccess` can't run this, so use `AWS_PROFILE=sincerelyhers-prod-readonly` for prod.

`COMPLETED` only means the messages were moved. **The `Relayed` lines show that Odoo accepted
them.** A failed message takes up to about 70 minutes (reports) or 20 (orders) to return to
the DLQ, so check the DLQ again after that.

## Pausing a relay

Pause `ReportRelay` or `OrderRelay` **before** Odoo is stopped for longer than its retries can
cover, or before going back to Odoo's old code. While a relay is paused, notifications wait in
its main queue **without using up their tries**, so they don't reach the DLQ. **Each pause and
resume needs the user's go.** The feed and Data Kiosk relays aren't covered.

```bash
uv run python scripts/relay_pause.py status --env prod
uv run python scripts/relay_pause.py pause --env prod --relay both           # dry run
uv run python scripts/relay_pause.py pause --env prod --relay both --apply
```

- Each run creates a CloudFormation change set with the deployed template and every other
  parameter unchanged. In prod, it runs as `DeploymentRole`. **If the change set would change
  anything except the relay triggers, it's deleted and nothing changes.** Without `--apply`, it
  only shows the change set and deletes it.
- **Wait until `status` shows nothing in flight before stopping Odoo.** A delivery already in
  progress can still fail and use up one try.
- Messages are deleted **14 days after Amazon sent them**, even while paused. Resume well before
  then.
- **If you're going back to Odoo's old code, turn off both new Odoo endpoints too.** The old code
  returns `200 ok` without processing these notifications, and SQS deletes anything that gets a
  200.
- To resume, run `resume` with `--apply`. **Do this only after the endpoints are back on, and
  signed tests have passed.** Signed tests go straight to Odoo, so they work while a relay is
  paused. Waiting messages are then delivered, possibly out of order, at most 2 at a time.
- `make deploy-amazon-*` keeps the current setting, so **a deploy doesn't resume a paused
  relay**.

## Setup

**These alerts need the permissions added in #24.** In prod, they must be merged, applied from
`main` and checked before the alerts are merged. Follow "Changing permissions later" in the
[org-setup README](../../infrastructure/org-setup/README.md).

1. **Deploy the stack from `main`.** Open the SNS confirmation email and confirm the
   subscription. **No alerts arrive until you do.** Dev and prod each send their own.
2. **Check that the subscription is confirmed.** This should show one confirmed and none pending:

   ```bash
   aws sns get-topic-attributes --topic-arn arn:aws:sns:$AWS_REGION:$ACCT:$ENV-amazon-dlq-alerts \
     --query 'Attributes.[SubscriptionsConfirmed,SubscriptionsPending]' --output text
   ```

   Set the variables as in section 1. If access is denied, use a read-only profile.
   **Don't click the unsubscribe link in alert emails.** It doesn't need an AWS login, so it would
   turn the alerts off. Check again after the first alert, in case an email scanner opened it.
3. **Test it in dev.** Tell OdooV15 first, because the redrive sends the message to Odoo **dev**.
   - Send a made-up message straight to the DLQ. Use **the same format as a real notification**,
     with made-up seller, order, report and notification IDs, so Odoo accepts it without changing
     anything.
   - Wait for the alert email. **Then redrive it with `--destination-arn`, as shown in section 2.**
     Without that, the move fails because the message has no original queue.
   - Follow section 3, then ask OdooV15 to check that there's just one webhook event and nothing
     else changed.
4. **In prod, test only the email:** `aws sns publish` to `prod-amazon-dlq-alerts`, using an
   elevated principal.
