"""Tests for the shared ReportRelay / OrderRelay handler."""

import hashlib
import hmac
import json

import boto3
import httpx
import pytest
from moto import mock_aws

REGION = "us-east-2"
SECRETS_PREFIX = "sp-api/sincerely-services"
OK_BODY = '{"status": "ok", "event_id": 1}'

REPORT = {
    "notificationType": "REPORT_PROCESSING_FINISHED",
    "payload": {
        "reportProcessingFinishedNotification": {
            "sellerId": "ANYSELLER",
            "reportId": "R-1",
            "processingStatus": "DONE",
        }
    },
    "notificationMetadata": {"notificationId": "N-1"},
}
ORDER = {
    "NotificationType": "ORDER_CHANGE",
    "Payload": {
        "OrderChangeNotification": {
            "SellerId": "ANYSELLER",
            "AmazonOrderId": "111-1",
            "Summary": {"DestinationPostalCode": "44114"},
        }
    },
    "NotificationMetadata": {"NotificationId": "N-2"},
}
CASES = {"amazon-report-finished": REPORT, "amazon-order-change": ORDER}


def _config(code: str, secret: str = "type-secret") -> dict:
    return {"secret": secret, "url": f"https://odoo.example.com/webhook/{code}"}


def _event(body: str) -> dict:
    return {"Records": [{"messageId": "m1", "body": body}]}


def _response(status: int, text: str = "") -> httpx.Response:
    return httpx.Response(status, text=text, request=httpx.Request("POST", "https://x"))


@pytest.fixture(params=list(CASES))
def relay(request, monkeypatch):
    """Yield (code, sample notification) with the type-level secret seeded."""
    from sincerelyhers_amazon import odoo_webhook

    code = request.param
    monkeypatch.setenv("WEBHOOK_CODE", code)
    odoo_webhook.clear_type_endpoint_cache()
    with mock_aws():
        boto3.client("secretsmanager", region_name=REGION).create_secret(
            Name=f"{SECRETS_PREFIX}/webhooks/{code}",
            SecretString=json.dumps(_config(code)),
        )
        yield code, CASES[code]
    odoo_webhook.clear_type_endpoint_cache()


def _patch_post(mocker, response: httpx.Response):
    return mocker.patch(
        "handlers.webhook_relay.odoo_webhook.post", return_value=response
    )


def test_posts_exact_bytes_signed_with_type_secret(relay, mocker):
    from handlers.webhook_relay import lambda_handler

    code, sample = relay
    raw = json.dumps(sample, indent=3) + "\n"  # re-serializing would change this
    post = _patch_post(mocker, _response(200, OK_BODY))

    lambda_handler(_event(raw), None)

    url, body, signature = post.call_args.args
    assert url == _config(code)["url"]
    assert body == raw.encode("utf-8")
    expected = hmac.new(b"type-secret", raw.encode("utf-8"), hashlib.sha256)
    assert signature == f"sha256={expected.hexdigest()}"


@pytest.mark.parametrize(
    "raw",
    ['{"notificationType": "SOMETHING_ELSE"}', "{}", "[]", "null", "not json"],
)
def test_nothing_is_dropped_by_type_or_shape(relay, mocker, raw):
    """The relay makes no routing decision; Odoo decides what it owns."""
    from handlers.webhook_relay import lambda_handler

    post = _patch_post(mocker, _response(200, OK_BODY))

    lambda_handler(_event(raw), None)

    assert post.call_args.args[1] == raw.encode("utf-8")


@pytest.mark.parametrize("status", ["DONE", "CANCELLED", "FATAL"])
def test_every_report_outcome_is_sent_without_the_jobs_table(
    monkeypatch, mocker, status
):
    """No DynamoDB lookup: CANCELLED and FATAL must reach Odoo too."""
    from handlers.webhook_relay import lambda_handler

    monkeypatch.setenv("WEBHOOK_CODE", "amazon-report-finished")
    monkeypatch.delenv("REPORT_JOBS_TABLE", raising=False)
    mocker.patch(
        "handlers.webhook_relay.odoo_webhook.load_type_endpoint",
        return_value=_config("amazon-report-finished"),
    )
    table = mocker.patch("sincerelyhers_amazon.dynamodb._table")
    post = _patch_post(mocker, _response(200, OK_BODY))
    body = json.loads(json.dumps(REPORT))
    body["payload"]["reportProcessingFinishedNotification"]["processingStatus"] = status

    lambda_handler(_event(json.dumps(body)), None)

    post.assert_called_once()
    table.assert_not_called()


@pytest.mark.parametrize(
    ("status", "text"),
    [
        (200, '{"jsonrpc": "2.0", "id": null, "error": {"code": 200}}'),
        (200, ""),
        (404, '{"status": "error", "message": "Unknown endpoint"}'),
        (422, ""),
        (500, '{"status": "error", "message": "Processing failed"}'),
    ],
)
def test_unaccepted_response_raises(relay, mocker, status, text):
    from handlers.webhook_relay import lambda_handler

    _patch_post(mocker, _response(status, text))

    with pytest.raises(RuntimeError, match=f"status={status}"):
        lambda_handler(_event(json.dumps(relay[1])), None)


def test_network_error_propagates(relay, mocker):
    from handlers.webhook_relay import lambda_handler

    mocker.patch(
        "handlers.webhook_relay.odoo_webhook.post",
        side_effect=httpx.ConnectTimeout("timeout"),
    )

    with pytest.raises(httpx.ConnectTimeout):
        lambda_handler(_event(json.dumps(relay[1])), None)


@pytest.mark.parametrize("status", [401, 410])
def test_auth_failure_is_kept_and_counted(relay, mocker, status):
    """No polling backstop: raise (retry, then DLQ) instead of dropping."""
    from handlers.webhook_relay import lambda_handler

    code, sample = relay
    _patch_post(mocker, _response(status))
    metric = mocker.patch("handlers.webhook_relay._emit_auth_failure_metric")

    with pytest.raises(RuntimeError, match=f"status={status}"):
        lambda_handler(_event(json.dumps(sample)), None)

    metric.assert_called_once_with(code, status)


def test_retry_after_401_reads_the_updated_secret(relay, mocker):
    from handlers.webhook_relay import lambda_handler

    code, sample = relay
    raw = json.dumps(sample)
    mocker.patch("handlers.webhook_relay._emit_auth_failure_metric")
    post = _patch_post(mocker, _response(401))
    with pytest.raises(RuntimeError):
        lambda_handler(_event(raw), None)

    boto3.client("secretsmanager", region_name=REGION).put_secret_value(
        SecretId=f"{SECRETS_PREFIX}/webhooks/{code}",
        SecretString=json.dumps(_config(code, "new-secret")),
    )
    post.return_value = _response(200, OK_BODY)
    lambda_handler(_event(raw), None)

    expected = hmac.new(b"new-secret", raw.encode("utf-8"), hashlib.sha256)
    assert post.call_args.args[2] == f"sha256={expected.hexdigest()}"


def test_metric_failure_does_not_hide_the_delivery_error(relay, mocker):
    from handlers.webhook_relay import lambda_handler

    _patch_post(mocker, _response(401))
    client = mocker.Mock()
    client.put_metric_data.side_effect = RuntimeError("cloudwatch down")
    real_client = boto3.client
    mocker.patch(
        "handlers.webhook_relay.boto3.client",
        side_effect=lambda name, *a, **k: (
            client if name == "cloudwatch" else real_client(name, *a, **k)
        ),
    )

    with pytest.raises(RuntimeError, match="status=401"):
        lambda_handler(_event(json.dumps(relay[1])), None)

    client.put_metric_data.assert_called_once()


def test_log_label_has_ids_but_no_address_data():
    from handlers import webhook_relay

    assert webhook_relay._label(json.dumps(REPORT)) == (
        "notificationId=N-1 reportId=R-1"
    )
    assert webhook_relay._label(json.dumps(ORDER)) == (
        "NotificationId=N-2 AmazonOrderId=111-1"
    )
