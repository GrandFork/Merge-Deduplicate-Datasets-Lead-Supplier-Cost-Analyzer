"""Webhook contract. Replace both DNS and TLS so tests cannot contact a recipient."""

import asyncio
import hashlib
import hmac
import json
import socket
import ssl
from unittest.mock import AsyncMock, Mock

import pytest

from lead_audit import notifications as hooks

URL = "https://hooks.example.org:8443/events/opaque?key=endpoint-private"
SECRET = "private-signing-key"
RESULT = {
    "action": "compare",
    "status": "COMPLETE",
    "runId": "audit-01",
    "scanned": 10,
    "delivered": 4,
    "combinedSpendUsd": "22",
    "combinedCostPerLeadUsd": "5.5",
    "datasetId": "clean-dataset",
    "keyValueStoreId": "report-store",
    "suppliers": [{"label": "private supplier"}],
    "manifest": [{"name": "private.csv"}],
    "crm": {"private@example.org": 3},
    "batchId": "private-batch",
    "warnings": ["private note"],
}
OPT_IN = {"webhook": True, "csvText": "email\nprivate@example.org", "datasetId": "private-source"}


def address(ip):
    return (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 8443))


@pytest.fixture(autouse=True)
async def endpoint(monkeypatch):
    monkeypatch.setenv("LEAD_AUDIT_WEBHOOK_URL", URL)
    monkeypatch.delenv("LEAD_AUDIT_WEBHOOK_SECRET", raising=False)
    lookup = AsyncMock(return_value=[address("93.184.216.34")])
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", lookup)
    reader = asyncio.StreamReader()
    reader.feed_data(b"HTTP/1.1 204 No Content\r\n\r\n")
    writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
    connect = AsyncMock(return_value=(reader, writer))
    monkeypatch.setattr(asyncio, "open_connection", connect)
    return lookup, connect, writer


def request(writer):
    data = writer.write.call_args.args[0]
    head, body = data.split(b"\r\n\r\n", 1)
    method, *lines = head.decode("ascii").split("\r\n")
    headers = dict(line.split(": ", 1) for line in lines)
    assert method == "POST /events/opaque?key=endpoint-private HTTP/1.1"
    assert headers["Host"] == "hooks.example.org:8443"
    assert headers["Content-Type"] == "application/json"
    assert int(headers["Content-Length"]) == len(body)
    return headers, body


@pytest.mark.parametrize("value", ["https://other.example.org/", 1, None, {}, ["url"]])
def test_opt_in_is_just_a_boolean(value):
    with pytest.raises(ValueError, match="webhook"):
        hooks.validate_webhook({"webhook": value})


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://hooks.example.org/private",
        "https://user:private@hooks.example.org/path",
        "https://hooks.example.org/path#private",
        "https://hooks.example.org:70000/",
        "https://hooks.example.org:0/",
        "https://hooks.example.org/\r\nX-Other: private",
        "https://[invalid/",
        "https://localhost/",
        "https://sub.localhost/",
        "https://192.168.1.1/",
        "https://127.1/",
        "https://2130706433/",
        "https://169.254.169.254/",
        "https://100.64.0.1/",
        "https://224.0.0.1/",
        "https://[::1]/",
        "https://[fec0::abcd]/",
        "https://[::ffff:127.0.0.1]/",
        "https://[fe80::1%25eth0]/",
    ],
)
def test_validate_receiver_before_comparison(monkeypatch, url):
    monkeypatch.setenv("LEAD_AUDIT_WEBHOOK_URL", url)
    with pytest.raises(ValueError, match="LEAD_AUDIT_WEBHOOK_URL") as err:
        hooks.validate_webhook(OPT_IN)
    assert "private" not in str(err.value)


def test_offline_defaults_do_not_require_configuration(monkeypatch):
    monkeypatch.delenv("LEAD_AUDIT_WEBHOOK_URL")
    hooks.validate_webhook({})
    hooks.validate_webhook({"webhook": False})
    with pytest.raises(ValueError, match="LEAD_AUDIT_WEBHOOK_URL"):
        hooks.validate_webhook(OPT_IN)


@pytest.mark.parametrize(
    "raw,change",
    [
        ({}, {}),
        ({"webhook": False}, {}),
        ({"webhook": 1}, {}),
        (dict(OPT_IN, demo=True), {}),
        (dict(OPT_IN, action="demo"), {}),
        (dict(OPT_IN, action="preview"), {}),
        (OPT_IN, {"demo": True}),
        (OPT_IN, {"status": "REPLAY", "previous": RESULT}),
        (OPT_IN, {"status": "INCOMPLETE"}),
        (OPT_IN, {"status": "HELD"}),
        (OPT_IN, {"status": "CLOSED_PARTIAL"}),
        (OPT_IN, {"action": "preview"}),
        (OPT_IN, {"action": "stage"}),
        (OPT_IN, {"action": "purge"}),
    ],
)
async def test_only_new_explicit_completions_can_reach_dns(endpoint, raw, change):
    lookup, connect, _ = endpoint
    assert await hooks.notify(raw, {**RESULT, **change}) == {}
    lookup.assert_not_called()
    connect.assert_not_called()


async def test_signed_minimal_message_pins_address_and_preserves_tls_name(endpoint, monkeypatch):
    lookup, connect, writer = endpoint
    monkeypatch.setenv("LEAD_AUDIT_WEBHOOK_SECRET", SECRET)
    hooks.validate_webhook(OPT_IN)
    lookup.assert_not_called()
    receipt = await hooks.notify(OPT_IN, RESULT)
    lookup.assert_awaited_once()
    connect.assert_awaited_once()
    assert connect.await_args.args == ("93.184.216.34", 8443)
    assert connect.await_args.kwargs["server_hostname"] == "hooks.example.org"
    context = connect.await_args.kwargs["ssl"]
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    headers, body = request(writer)
    event_id = headers["Idempotency-Key"]
    assert receipt == {"status": "SENT", "id": event_id}
    assert headers["X-Lead-Audit-Signature"] == (
        "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    )
    assert SECRET.encode() not in writer.write.call_args.args[0]
    assert json.loads(body) == {
        "event": "lead-audit.completed",
        "id": event_id,
        "status": "COMPLETE",
        "action": "compare",
        "runId": "audit-01",
        "datasetId": "clean-dataset",
        "keyValueStoreId": "report-store",
        "scanned": 10,
        "delivered": 4,
        "combinedSpendUsd": "22",
        "combinedCostPerLeadUsd": "5.5",
    }
    writer.close.assert_called_once()


async def test_local_finalize_can_report_zero_without_a_signature(endpoint):
    _, _, writer = endpoint
    result = dict(RESULT, action="finalize", delivered=0, combinedCostPerLeadUsd=None)
    del result["datasetId"], result["keyValueStoreId"]
    receipt = await hooks.notify(dict(OPT_IN, action="finalize"), result)
    assert receipt["status"] == "SENT"
    headers, body = request(writer)
    assert "X-Lead-Audit-Signature" not in headers
    data = json.loads(body)
    assert "datasetId" not in data and "keyValueStoreId" not in data
    assert data["delivered"] == 0 and data["combinedCostPerLeadUsd"] is None


@pytest.mark.parametrize(
    "answers", [[], [address("10.0.0.5")], [address("8.8.8.8"), address("::1")]]
)
async def test_reject_empty_private_or_mixed_dns_answers(endpoint, answers):
    lookup, connect, _ = endpoint
    lookup.return_value = answers
    assert (await hooks.notify(OPT_IN, RESULT))["status"] == "FAILED"
    connect.assert_not_called()


@pytest.mark.parametrize("status", [302, 307, 401, 503])
async def test_redirects_and_errors_are_terminal_and_private(endpoint, status):
    _, connect, writer = endpoint
    reader = asyncio.StreamReader()
    reader.feed_data(f"HTTP/1.1 {status} Error\r\nLocation: {URL}\r\n\r\nprivate".encode())
    connect.return_value = reader, writer
    receipt = await hooks.notify(OPT_IN, RESULT)
    headers, _ = request(writer)
    assert receipt == {"status": "FAILED", "id": headers["Idempotency-Key"]}
    connect.assert_awaited_once()
    writer.close.assert_called_once()


async def test_lost_ack_does_not_leak_or_retry_and_id_is_per_run(endpoint, caplog):
    _, connect, _ = endpoint
    connect.side_effect = OSError(f"private {URL}")
    failed = await hooks.notify(OPT_IN, RESULT)
    assert failed["status"] == "FAILED"
    connect.assert_awaited_once()
    assert "private" not in caplog.text + str(failed)
    connect.side_effect = None
    sent = await hooks.notify(OPT_IN, RESULT)
    assert sent == {"status": "SENT", "id": failed["id"]}
    connect.return_value[0].feed_data(b"HTTP/1.1 200 OK\r\n\r\n")
    other = await hooks.notify(OPT_IN, dict(RESULT, runId="next"))
    assert other["status"] == "SENT" and other["id"] != sent["id"]


async def test_total_timeout_also_covers_dns(endpoint, monkeypatch):
    lookup, connect, _ = endpoint

    async def stalled(*args, **kwargs):
        await asyncio.Event().wait()

    lookup.side_effect = stalled
    monkeypatch.setattr(hooks, "_TIMEOUT", 0.01)
    async with asyncio.timeout(1):
        assert (await hooks.notify(OPT_IN, RESULT))["status"] == "FAILED"
    connect.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"runId": "private@example.org"},
        {"datasetId": "https://example.org/private"},
        {"scanned": True},
        {"delivered": {"email": "private@example.org"}},
        {"combinedSpendUsd": "private"},
    ],
)
async def test_malformed_summary_never_crosses_the_boundary(endpoint, change):
    lookup, connect, _ = endpoint
    receipt = await hooks.notify(OPT_IN, {**RESULT, **change})
    assert receipt["status"] == "FAILED" and "private" not in str(receipt)
    lookup.assert_not_called()
    connect.assert_not_called()
