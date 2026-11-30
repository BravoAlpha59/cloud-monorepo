"""Lambda handler — relay every notification on one queue to one Odoo webhook.

Deployed twice from this module, selected by ``WEBHOOK_CODE``:

* ``ReportRelay`` (``amazon-report-finished``) — REPORT_PROCESSING_FINISHED
* ``OrderRelay``  (``amazon-order-change``)    — ORDER_CHANGE

Unlike the feed and Data Kiosk relays (one secret and URL per seller), each
notification type has a single secret and URL, and Odoo dispatches on the
seller id. The relay therefore makes **no routing decision**: every message is
signed over its **exact body bytes** and POSTed. It never drops a message for
its type, seller or shape. Odoo acknowledges what it doesn't own with 2xx. The
body is parsed only to label log lines.

Error policy — every message is either accepted by Odoo or kept in the DLQ:

* 2xx with Odoo's controller body — delivered; SQS deletes the message.
* Anything else — raise; SQS redelivers, then moves it to the DLQ. That covers
  other 2xx bodies (``odoo_webhook.undelivered_reason``), all 4xx and 5xx,
  and network errors.
* 401, 410 — **also raise**, after emitting ``OdooWebhookAuthFailure``. The feed
  and Data Kiosk relays drop these because Odoo polls as a backstop. Odoo does
  not poll for report completion, so a drop here would lose the notification.
  The cached secret is cleared so the retry reads the current value.

Idempotency: Odoo de-dups on ``reportId`` (reports) and ``NotificationId``
(orders), so a redelivery or a DLQ redrive is safe.
"""

import json
import logging
import os

import boto3

from sincerelyhers_amazon import odoo_webhook

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

METRIC_NAMESPACE = "SincerelyHers/AmazonRelay"

# Identifiers safe to log, lower-cased: reports use camelCase keys and
# ORDER_CHANGE uses PascalCase.
_LABEL_KEYS = ("notificationid", "reportid", "amazonorderid")


def lambda_handler(event: dict, context: object) -> None:
    webhook_code = os.environ["WEBHOOK_CODE"]
    for record in event["Records"]:
        _relay(webhook_code, record["body"])


def _relay(webhook_code: str, raw_body: str) -> None:
    label = _label(raw_body)
    endpoint = odoo_webhook.load_type_endpoint(webhook_code)
    body_bytes = raw_body.encode("utf-8")
    signature = odoo_webhook.sign(body_bytes, endpoint["secret"])
    response = odoo_webhook.post(endpoint["url"], body_bytes, signature)
    status = response.status_code

    if 200 <= status < 300:
        reason = odoo_webhook.undelivered_reason(response)
        if reason is None:
            logger.info("Relayed %s to %s (HTTP %d)", label, webhook_code, status)
            return
        raise RuntimeError(
            f"Odoo did not process {label} code={webhook_code} "
            f"status={status} ({reason}) body={response.text[:200]!r}"
        )

    if status in (401, 410):
        odoo_webhook.clear_type_endpoint_cache()
        _emit_auth_failure_metric(webhook_code, status)

    raise RuntimeError(
        f"Odoo POST failed for {label} code={webhook_code} status={status} "
        f"body={response.text[:200]!r}"
    )


def _label(raw_body: str) -> str:
    """Return the known identifiers in *raw_body* for logging; never raises."""
    found: dict[str, str] = {}

    def walk(value: object) -> None:
        if not isinstance(value, dict):
            return
        for key, child in value.items():
            if key.lower() in _LABEL_KEYS and isinstance(child, str):
                found.setdefault(key.lower(), f"{key}={child}")
            else:
                walk(child)

    try:
        walk(json.loads(raw_body))
    except ValueError, RecursionError:
        return "unparseable notification"
    return " ".join(found[k] for k in _LABEL_KEYS if k in found) or "notification"


def _emit_auth_failure_metric(webhook_code: str, status: int) -> None:
    """Best effort: a metric failure must not hide the delivery error."""
    try:
        boto3.client("cloudwatch").put_metric_data(
            Namespace=METRIC_NAMESPACE,
            MetricData=[
                {
                    "MetricName": "OdooWebhookAuthFailure",
                    "Dimensions": [
                        {"Name": "HttpStatus", "Value": str(status)},
                        {"Name": "WebhookCode", "Value": webhook_code},
                    ],
                    "Value": 1,
                    "Unit": "Count",
                }
            ],
        )
    except Exception:
        logger.exception("Could not emit OdooWebhookAuthFailure")
