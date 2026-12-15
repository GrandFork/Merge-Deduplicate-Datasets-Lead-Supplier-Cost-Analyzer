"""Hosted credentials belong to exactly one run. No network services are used."""

import asyncio
import gzip
import hmac
import json
from io import BytesIO
from unittest.mock import AsyncMock, Mock
from urllib.parse import unquote
from zipfile import ZipFile

import pytest

from lead_audit import connections, notifications, platform, sheets
from lead_audit.delivery import Ports
from lead_audit.intake import prepare
from tests.test_notifications import RESULT, address
from tests.test_platform import Host

SHEETS = {"googleAccessToken": "token-private", "privateSheetIds": "sheet-private"}
HOOK = {
    "webhook": True,
    "webhookUrl": "https://receiver.example.test/private",
    "webhookSecret": "sign-private",
}


@pytest.fixture(autouse=True)
def publisher(monkeypatch):
    monkeypatch.setenv("LEAD_AUDIT_GOOGLE_TOKEN", "publisher-token")
    monkeypatch.setenv("LEAD_AUDIT_GOOGLE_SHEET_IDS", "public,sheet-private")
    monkeypatch.setenv("LEAD_AUDIT_WEBHOOK_URL", "https://publisher.example.test")
    monkeypatch.setenv("LEAD_AUDIT_WEBHOOK_SECRET", "publisher-secret")
    monkeypatch.setattr(sheets, "HTTPSConnection", Mock(side_effect=AssertionError))
    monkeypatch.setattr(asyncio, "open_connection", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", AsyncMock(side_effect=AssertionError))


@pytest.mark.parametrize(
    "raw",
    [
        {"googleAccessToken": "private"},
        {"privateSheetIds": "private"},
        dict(SHEETS, googleAccessToken=None),
        dict(SHEETS, googleAccessToken="private\nheader"),
        dict(SHEETS, googleAccessToken="ENCRYPTED_VALUE:private"),
        dict(SHEETS, privateSheetIds=["private"]),
        dict(SHEETS, privateSheetIds="private, ,other"),
        dict(SHEETS, privateSheetIds="private/other"),
        dict(SHEETS, action="demo"),
        {"webhook": True},
        {"webhook": True, "webhookUrl": HOOK["webhookUrl"]},
        {"webhookSecret": "private", "webhook": True},
        dict(HOOK, webhook=False),
        dict(HOOK, webhook=1),
        dict(HOOK, webhookSecret=" "),
        dict(HOOK, webhookSecret="ENCRYPTED_VALUE:private"),
        dict(HOOK, webhookSecret=" ENCRYPTED_JSON:private:AA=="),
        dict(HOOK, webhookUrl="http://private.example.test"),
        dict(HOOK, webhookUrl="https://127.0.0.1/private"),
        dict(HOOK, action="demo"),
        dict(HOOK, **SHEETS, webhookSecret=SHEETS["googleAccessToken"]),
    ],
)
def test_reject_bad_combinations_without_disclosing_values(raw, caplog):
    with pytest.raises(ValueError) as error:
        connections.extract(raw)
    assert "private" not in str(error.value) + caplog.text


async def test_empty_settings_ignore_all_publisher_credentials(tmp_path, monkeypatch):
    raw = {"googleSheet": "public"}
    _, settings = connections.extract(raw)
    get = Mock(return_value="email\na@example.test\n")
    monkeypatch.setattr(sheets, "_get", get)
    host = Host()
    with pytest.raises(ValueError):
        await platform.execute(host, host.cfg, dict(raw, webhook=True), tmp_path / "invalid")
    get.assert_not_called()
    host = Host()
    result = await platform.execute(host, host.cfg, raw, tmp_path / "public")
    assert result["delivered"] == 1
    get.assert_called_once_with(
        "docs.google.com", "/spreadsheets/d/public/export?format=csv", "text/csv"
    )
    with pytest.raises(ValueError):
        notifications.validate_webhook({"webhook": True}, connections=settings)
    receipt = await notifications.notify({"webhook": True}, RESULT, connections=settings)
    assert receipt["status"] == "FAILED"
    asyncio.BaseEventLoop.getaddrinfo.assert_not_called()


async def test_concurrent_accounts_isolate_public_and_private_crm_sheets(tmp_path, monkeypatch):
    calls = []

    def get(host, path, mime, token=""):
        calls.append((host, unquote(path), token))
        if host == "docs.google.com":
            return "email\nnew@example.test\n"
        if "/values/" in path:
            return json.dumps({"values": [["email"], [f"{token[-1]}@example.test"]]})
        return json.dumps({"sheets": [{"properties": {"sheetId": 9, "title": "CRM"}}]})

    monkeypatch.setattr(sheets, "_get", get)

    async def account(key):
        sheet = f"private-{key}"
        raw = {
            "googleAccessToken": f"token-{key}",
            "privateSheetIds": f"other, {sheet}",
            "suppliers": [{"id": "same", "sources": [{"googleSheet": "public"}]}],
            "exclusions": [
                {
                    "googleSheet": f"https://docs.google.com/spreadsheets/d/{sheet}/edit#gid=9",
                    "sheetRange": "A:B",
                }
            ],
        }
        clean, settings = connections.extract(raw)
        assert clean.keys() == {"suppliers", "exclusions"}
        ports = Ports(tmp_path / key, {}, account=key)
        normalized = await prepare(clean, ports, connections=settings)
        assert "token-" not in repr(settings) + repr(normalized)
        assert "private-" not in repr(settings) + repr(normalized)
        crm = ports.resources[normalized["exclusions"][0]["id"]]
        assert crm.read_text() == f"email\n{key}@example.test\n"

    await asyncio.gather(account("A"), account("B"))
    assert len(calls) == 6
    assert calls.count(("docs.google.com", "/spreadsheets/d/public/export?format=csv", "")) == 2
    for key in "AB":
        paths = [
            path
            for host, path, token in calls
            if host == "sheets.googleapis.com" and token == f"token-{key}"
        ]
        assert len(paths) == 2 and all(
            path.startswith(f"/v4/spreadsheets/private-{key}") for path in paths
        )
        assert "'CRM'!A:B" in paths[1]


async def test_denied_private_sheet_never_retries_public_or_exposes_error(
    tmp_path, monkeypatch, caplog
):
    get = Mock(side_effect=OSError("token-private sheet-private"))
    monkeypatch.setattr(sheets, "_get", get)
    clean, settings = connections.extract(dict(SHEETS, googleSheet="sheet-private"))
    with pytest.raises(ValueError) as error:
        await prepare(clean, Ports(tmp_path, {}), connections=settings)
    get.assert_called_once()
    assert "private" not in str(error.value) + caplog.text


async def test_concurrent_webhooks_use_distinct_endpoints_and_signing_keys(monkeypatch, caplog):
    writers = {}

    async def connect(*args, server_hostname, **kwargs):
        reader = asyncio.StreamReader()
        reader.feed_data(b"HTTP/1.1 204 No Content\r\n\r\n")
        writer = writers[server_hostname] = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        return reader, writer

    lookup = AsyncMock(return_value=[address("93.184.216.34")])
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", lookup)
    monkeypatch.setattr(asyncio, "open_connection", connect)

    async def account(key):
        host = f"{key}.example.test"
        secret = f"sign-private-{key}"
        clean, settings = connections.extract(
            {
                "webhook": True,
                "webhookUrl": f"https://{host}/private-{key}",
                "webhookSecret": secret,
                **SHEETS,
            }
        )
        assert clean == {"webhook": True}
        notifications.validate_webhook(clean, connections=settings)
        result = dict(RESULT, runId=key, customFields={"data": "private"})
        receipt = await notifications.notify(clean, result, connections=settings)
        assert receipt["status"] == "SENT"
        head, body = writers[host].write.call_args.args[0].split(b"\r\n\r\n", 1)
        assert head.startswith(f"POST /private-{key} HTTP/1.1".encode())
        signature = hmac.digest(secret.encode(), body, "sha256").hex()
        assert f"X-Lead-Audit-Signature: sha256={signature}".encode() in head
        assert json.loads(body)["runId"] == key
        assert "private" not in repr(settings) + str(receipt) + body.decode() + caplog.text

    await asyncio.gather(account("first"), account("second"))
    assert lookup.await_count == 2


async def test_hosted_credentials_stay_out_of_reports_history_and_failed_receipt(
    tmp_path, monkeypatch, caplog
):
    from apify._crypto import decrypt_input_secrets, public_encrypt
    from cryptography.hazmat.primitives.asymmetric import rsa

    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    get = Mock(
        side_effect=[
            '{"sheets":[{"properties":{"index":0,"title":"Supplier"}}]}',
            '{"values":[["email","team"],["new@example.test","Blue"]]}',
        ]
    )
    monkeypatch.setattr(sheets, "_get", get)
    post = AsyncMock(side_effect=OSError(str(HOOK)))
    monkeypatch.setattr(notifications, "_post", post)
    raw = dict(
        SHEETS,
        **HOOK,
        googleSheet="sheet-private",
        batchId="one",
        history={"scope": "same", "initialize": True},
        excelReport=True,
    )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    encrypted = raw.copy()
    for name in connections.SECRET_FIELDS.intersection(raw):
        box = public_encrypt(raw[name], public_key=key.public_key())
        encrypted[name] = f"ENCRYPTED_VALUE:{box['encrypted_password']}:{box['encrypted_value']}"
        with pytest.raises(ValueError):
            connections.extract({**raw, name: encrypted[name]})
    host = Host()
    with pytest.raises(ValueError):
        await platform.execute(host, host.cfg, encrypted.copy(), tmp_path / "undecrypted")
    get.assert_not_called()
    post.assert_not_called()
    assert not host.storages["output"].rows and not host.storages["state"].records
    assert "ENCRYPTED_VALUE" not in repr(host.storages["report"].records) + caplog.text

    host = Host()
    decrypted = decrypt_input_secrets(key, encrypted)
    result = await platform.execute(host, host.cfg, decrypted, tmp_path / "decrypted")
    assert result["status"] == "COMPLETE" and result["delivered"] == 1
    assert get.call_count == 2
    assert all(call.args[3] == raw["googleAccessToken"] for call in get.call_args_list)
    post.assert_awaited_once()
    url, _, body, secret = post.await_args.args
    assert url.geturl() == raw["webhookUrl"] and secret == raw["webhookSecret"]
    assert b"new@example.test" not in body and b"Blue" not in body
    report = host.storages["report"].records
    assert report["SUMMARY"] == result and report["WEBHOOK"]["status"] == "FAILED"
    assert host.storages["state"].records
    assert "Blue" in repr(host.storages["output"].rows)

    artifacts = [body, caplog.text.encode(), repr(result).encode()]
    for storage in host.storages.values():
        artifacts.append(repr((storage.rows, storage.records, storage.requests)).encode())
    for path in tmp_path.rglob("*"):
        if path.is_file():
            artifacts.append(path.read_bytes())
            if path.suffix == ".gz":
                artifacts.append(gzip.decompress(path.read_bytes()))
    with ZipFile(BytesIO(report["REPORT.xlsx"])) as workbook:
        artifacts.extend(workbook.read(name) for name in workbook.namelist())
    for name in connections.SECRET_FIELDS.intersection(raw):
        assert all(raw[name].encode() not in data for data in artifacts)
