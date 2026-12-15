"""Exercise the entire Sheets write protocol without contacting a Google account."""

import json
from base64 import urlsafe_b64decode
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from urllib.parse import parse_qs

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from lead_audit import sheet_export
from lead_audit.delivery import digest, encoded

DOC = "private-doc"
EMAIL = "private-actor@my-project.iam.gserviceaccount.com"
TOKEN = "ya29.private-bearer"
LEAD = {
    "name": "=literal",
    "supplierIds": ["a", "b"],
    "phone": "+012345",
    "exclusiveTo": None,
    "customId": "00012",
    "fieldSources": {"name": {"row": 1}},
    "customFields": {"a": [{"fields": {"hidden": "private-field"}}]},
}


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def credentials(key):
    return json.dumps(
        {
            "type": "service_account",
            "client_email": EMAIL,
            "private_key_id": "a" * 40,
            "private_key": key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode(),
            "token_uri": "https://oauth2.googleapis.com/token",
        },
        indent=2,
    )


@pytest.fixture(scope="module")
def destination(credentials):
    return sheet_export.bind(
        f"https://docs.google.com/spreadsheets/d/{DOC}/edit?usp=sharing#gid=900", credentials
    )


def delivery(folder, leads):
    data = b"".join(encoded(lead) + b"\n" for lead in leads)
    name = "dataset.jsonl"
    (folder / name).write_bytes(data)
    manifest = [{"name": name, "rows": len(leads), "bytes": len(data), "sha256": digest(data)}]
    return {
        "action": "compare",
        "runId": "run-A",
        "status": "COMPLETE",
        "delivered": len(leads),
        "manifest": manifest,
    }


class Reply(BytesIO):
    def __init__(self, obj, status=200):
        super().__init__(encoded(obj))
        self.status = status
        self.getheader = {"Content-Type": "application/json; charset=UTF-8"}.get


class Google:
    def __init__(self):
        self.calls: list[tuple] = []
        self.failure = None

    def connect(self, host, timeout):
        assert 0 < timeout <= 30
        client = Mock()

        def respond():
            method, path = client.request.call_args.args
            req = client.request.call_args.kwargs
            body, headers = req["body"], req["headers"]
            self.calls.append((host, path, body, headers))
            assert method == "POST"
            if host == "oauth2.googleapis.com":
                obj: dict = {"access_token": TOKEN, "token_type": "Bearer"}
            else:
                payload = json.loads(body)
                obj = {"spreadsheetId": DOC}
                if path.endswith(":batchUpdate"):
                    (command,) = payload["requests"]
                    if "addSheet" in command:
                        obj["replies"] = [command]
                    else:
                        obj["replies"] = [{}]
                else:
                    (data,) = payload["data"]
                    nr, nc = len(data["values"]), len(data["values"][0])
                    obj.update(
                        totalUpdatedRows=nr,
                        totalUpdatedColumns=nc,
                        totalUpdatedCells=nr * nc,
                        totalUpdatedSheets=1,
                        responses=[
                            {
                                "dataFilter": data["dataFilter"],
                                "updatedRows": nr,
                                "updatedColumns": nc,
                                "updatedCells": nr * nc,
                            }
                        ],
                    )
            if self.failure:
                return self.failure(len(self.calls), obj)
            return Reply(obj)

        client.getresponse.side_effect = respond
        return client


@pytest.fixture(autouse=True)
def google(monkeypatch):
    api = Google()
    monkeypatch.setattr(sheet_export, "HTTPSConnection", api.connect)
    return api


@pytest.mark.parametrize(
    "value",
    [
        "",
        "abc/def",
        "a\n",
        "a?b",
        "https://docs.google.com.evil.test/spreadsheets/d/secret",
        "https://docs.google.com/spreadsheets/d/secret/edit?token=private",
    ],
)
def test_invalid_destinations_do_not_leak(value, credentials, google):
    with pytest.raises(ValueError) as caught:
        sheet_export.bind(value, credentials)
    assert str(caught.value) == sheet_export.INVALID and not google.calls


@pytest.mark.parametrize(
    "change",
    [
        {"type": "authorized_user"},
        {"private_key": "private-pem"},
        {"client_email": "private@evil.test"},
        {"token_uri": "https://oauth2.googleapis.com.evil.test/token"},
    ],
)
def test_invalid_key_files_fail_offline(change, credentials, google):
    for secret in (
        "{private",
        "ENCRYPTED_VALUE:private",
        json.dumps(json.loads(credentials) | change),
    ):
        with pytest.raises(ValueError) as caught:
            sheet_export.bind(DOC, secret)
        assert str(caught.value) == sheet_export.INVALID
    assert not google.calls


async def test_only_confirmed_real_deliveries(tmp_path, destination, google):
    result = delivery(tmp_path, [LEAD])
    assert not await sheet_export.publish(None, tmp_path, result)
    for change in (
        {"action": "demo"},
        {"demo": True},
        {"action": "preview"},
        {"status": "INCOMPLETE"},
        {"status": "REPLAY"},
        {"status": "CLOSED_PARTIAL"},
    ):
        assert not await sheet_export.publish(destination, tmp_path, result | change)
    receipt = await sheet_export.publish(destination, tmp_path, delivery(tmp_path, []))
    assert receipt == {"status": "SKIPPED", "reason": "NO_ROWS"}
    assert not google.calls


async def test_scoped_signed_auth_and_hidden_id_bound_raw_export(
    tmp_path, google, destination, key, caplog, monkeypatch
):
    monkeypatch.setattr(sheet_export, "CHUNK_ROWS", 2)
    result = delivery(tmp_path, [LEAD, LEAD | {"name": "'+real"}, LEAD])
    receipt = await sheet_export.publish(destination, tmp_path, result)
    assert receipt == {"status": "SENT", "rows": 3, "tab": "Leads run-A", "source": "dataset.jsonl"}
    auth, add, first, second, show = google.calls
    assert auth[:2] == ("oauth2.googleapis.com", "/token")
    assert (
        "Authorization" not in auth[3]
        and auth[3]["Content-Type"] == "application/x-www-form-urlencoded"
    )
    form = parse_qs(auth[2].decode())
    assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
    header, claims, sig = form["assertion"][0].split(".")
    key.public_key().verify(
        urlsafe_b64decode(sig + "=="),
        f"{header}.{claims}".encode(),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    assert json.loads(urlsafe_b64decode(header + "=="))["alg"] == "RS256"
    data = json.loads(urlsafe_b64decode(claims + "=="))
    assert data["iss"] == EMAIL and "sub" not in data
    assert data["aud"] == "https://oauth2.googleapis.com/token"
    assert data["scope"] == "https://www.googleapis.com/auth/spreadsheets"
    assert 0 < data["exp"] - data["iat"] <= 3600
    for host, path, body, headers in google.calls[1:]:
        assert host == "sheets.googleapis.com"
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        assert path in (
            f"/v4/spreadsheets/{DOC}:batchUpdate",
            f"/v4/spreadsheets/{DOC}/values:batchUpdateByDataFilter",
        )
        assert len(body) <= 2_000_000
        assert b"private-field" not in body and b"PRIVATE KEY" not in body
    props = json.loads(add[2])["requests"][0]["addSheet"]["properties"]
    assert props["hidden"] is True and props["title"] == "Leads run-A"
    assert props["gridProperties"]["rowCount"] == 4 and props["sheetId"] != 900
    fields = json.loads(Path(".actor/dataset_schema.json").read_text())["views"]["clean"][
        "transformation"
    ]["fields"]
    rows = []
    for index, call in enumerate((first, second)):
        payload = json.loads(call[2])
        assert payload["valueInputOption"] == "RAW"
        (batch,) = payload["data"]
        grid = batch["dataFilter"]["gridRange"]
        assert grid["sheetId"] == props["sheetId"]
        assert (grid["startRowIndex"], grid["endRowIndex"]) == (2 * index, 2 * index + 2)
        assert grid["endColumnIndex"] == len(fields)
        rows.extend(batch["values"])
    assert rows[0] == fields
    assert [row[0] for row in rows[1:]] == ["=literal", "'+real", "=literal"]
    cells = dict(zip(fields, rows[1], strict=True))
    assert cells["supplierIds"] == "a, b" and cells["exclusiveTo"] == ""
    assert cells["phone"] == "+012345" and cells["customId"] == "00012"
    assert json.loads(show[2])["requests"] == [
        {
            "updateSheetProperties": {
                "properties": {"sheetId": props["sheetId"], "hidden": False},
                "fields": "hidden",
            }
        }
    ]
    assert "private" not in repr(receipt) + repr(destination) + caplog.text


async def test_custom_projection_matches_verified_split_csv_without_guessing_prefixes(
    tmp_path, destination, google
):
    from lead_audit import custom_export

    leads = [LEAD | {"name": name} for name in ("'=keep", "=keep", "A, B", "C\nD")]
    result = delivery(tmp_path, leads)
    result["action"] = "finalize"
    config = {"columns": [{"field": "name", "as": "Person"}, "phone"], "sort": [{"field": "name"}]}
    (item,) = custom_export.write_export(iter(leads), config, tmp_path)
    result["manifest"].append(item)
    receipt = await sheet_export.publish(destination, tmp_path, result, export=config)
    assert receipt["status"] == "SENT" and receipt["source"] == "EXPORT.csv"
    rows = json.loads(google.calls[2][2])["data"][0]["values"]
    assert rows[0] == ["Person", "phone"]
    assert rows[1:] == [[name, "+012345"] for name in ("'=keep", "=keep", "A, B", "C\nD")]

    raw = (tmp_path / item["name"]).read_bytes()
    header, _, body = raw.partition(b"\r\n")
    first, _, rest = body.partition(b"\r\n")
    result["manifest"].pop()
    for n, block, count in ((1, first + b"\r\n", 1), (2, rest, 3)):
        name = f"EXPORT-{n:05d}.csv"
        csv = header + b"\r\n" + block
        (tmp_path / name).write_bytes(csv)
        result["manifest"].append(
            {"name": name, "sha256": digest(csv), "rows": count, "bytes": len(csv)}
        )
    receipt = await sheet_export.publish(destination, tmp_path, result, export=config)
    assert receipt["source"] == "EXPORT-*.csv"
    assert json.loads(google.calls[6][2])["data"][0]["values"] == rows
    google.calls.clear()
    for wrong in (None, {"columns": ["phone", "name"]}):
        receipt = await sheet_export.publish(destination, tmp_path, result, export=wrong)
        assert receipt == {"status": "FAILED", "reason": "OUTPUT_INVALID"}
    assert not google.calls


async def test_limits_and_integrity_before_network(tmp_path, destination, google, monkeypatch):
    result = delivery(tmp_path, [LEAD | {"name": "🌍" * 25_001}])
    assert (await sheet_export.publish(destination, tmp_path, result))["reason"] == "SIZE_LIMIT"
    result = delivery(tmp_path, [LEAD])
    receipt = await sheet_export.publish(destination, tmp_path, result | {"delivered": 100_001})
    assert receipt["reason"] == "SIZE_LIMIT"
    changed: dict
    for changed in ({"delivered": 2}, {"runId": "secret?path"}, {"manifest": []}):
        receipt = await sheet_export.publish(destination, tmp_path, result | changed)
        assert receipt == {"status": "FAILED", "reason": "OUTPUT_INVALID"}
    result = delivery(tmp_path, [LEAD, LEAD])
    monkeypatch.setattr(sheet_export, "CHUNK_ROWS", 1)
    monkeypatch.setattr(sheet_export, "MAX_CHUNKS", 2)
    assert (await sheet_export.publish(destination, tmp_path, result))["reason"] == "SIZE_LIMIT"
    (tmp_path / "dataset.jsonl").write_bytes(b"{}\n")
    assert (await sheet_export.publish(destination, tmp_path, result))["reason"] == "OUTPUT_INVALID"
    assert not google.calls


@pytest.mark.parametrize(
    ("step", "error", "reason"),
    [
        (1, "redirect", "AUTH_FAILED"),
        (1, "token", "AUTH_FAILED"),
        (2, "rejected", "WRITE_REJECTED"),
        (2, "bad_id", "UNCONFIRMED"),
        (2, "visible", "UNCONFIRMED"),
        (3, "redirect", "UNCONFIRMED"),
        (3, "wrong_grid", "UNCONFIRMED"),
        (3, "partial", "UNCONFIRMED"),
        (3, "timeout", "UNCONFIRMED"),
        (3, "invalid", "UNCONFIRMED"),
        (4, "timeout", "UNCONFIRMED"),
        (4, "bad_id", "UNCONFIRMED"),
    ],
)
async def test_failed_or_ambiguous_requests_stop_without_retry_or_cleanup(
    tmp_path, destination, google, caplog, step, error, reason
):
    def fail(n, obj):
        if n != step:
            return Reply(obj)
        if error == "redirect":
            return Reply({"error": "private"}, status=307)
        if error == "rejected":
            return Reply({"error": "private"}, status=403)
        if error == "token":
            obj["access_token"] = "private\nX: a"
        if error == "bad_id":
            obj["spreadsheetId"] = "private-other"
        if error == "visible":
            obj["replies"][0]["addSheet"]["properties"]["hidden"] = False
        if error == "wrong_grid":
            obj["responses"][0]["dataFilter"]["gridRange"]["sheetId"] = 900
        if error == "partial":
            obj["totalUpdatedRows"] -= 1
        if error == "timeout":
            raise TimeoutError("private")
        if error == "invalid":
            return Reply({"error": "private"})
        return Reply(obj)

    google.failure = fail
    receipt = await sheet_export.publish(destination, tmp_path, delivery(tmp_path, [LEAD]))
    assert receipt["status"] == "FAILED" and receipt["reason"] == reason
    assert len(google.calls) == step
    assert "private" not in caplog.text + repr(receipt)


def test_output_opt_in_is_separate_from_read_credentials(credentials, google):
    from lead_audit import connections

    raw = {
        "googleAccessToken": "private-read",
        "privateSheetIds": "only-input",
        "googleServiceAccount": credentials,
        "outputSpreadsheetId": DOC,
        "exportToGoogleSheets": True,
    }
    clean, settings = connections.extract(raw, hosted=True)
    assert clean == {} and settings.private_sheet_ids == {"only-input"}
    assert settings.sheet_export and settings.sheet_export.spreadsheet_id == DOC
    assert "private" not in repr(settings)
    for field in ("googleServiceAccount", "outputSpreadsheetId", "exportToGoogleSheets"):
        with pytest.raises(ValueError):
            connections.extract({k: v for k, v in raw.items() if k != field}, hosted=True)
    for change in (
        {"action": "demo"},
        {"exportToGoogleSheets": False},
        {"exportToGoogleSheets": 1},
    ):
        with pytest.raises(ValueError):
            connections.extract(raw | change, hosted=True)
    assert not google.calls


async def test_hosted_preview_and_unverified_publication_never_reach_google(
    credentials, google, tmp_path
):
    from unittest.mock import AsyncMock

    from lead_audit import platform
    from tests.test_platform import Host

    raw = {
        "csvText": "email\na@example.test\n",
        "googleServiceAccount": credentials,
        "outputSpreadsheetId": DOC,
        "exportToGoogleSheets": True,
    }
    host: Any = Host()
    result = await platform.execute(
        host, host.cfg, raw | {"action": "preview"}, tmp_path / "preview"
    )
    assert result["status"] == "PREVIEW"
    assert "SHEETS_EXPORT" not in host.storages["report"].records
    host = Host()
    host.storages["output"].push_items = AsyncMock(side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        await platform.execute(host, host.cfg, raw, tmp_path / "failed")
    assert "SHEETS_EXPORT" not in host.storages["report"].records
    assert not google.calls


@pytest.mark.parametrize("denied", [True, False])
async def test_hosted_custom_copy_follows_summary_and_never_changes_primary_delivery(
    credentials, google, tmp_path, caplog, denied
):
    from apify._crypto import decrypt_input_secrets, public_encrypt

    from lead_audit import connections, platform
    from tests.test_platform import Host

    raw = {
        "csvText": "name,email\nKai,kai@example.test\n",
        "export": {"columns": [{"field": "name", "as": "Person"}]},
        "googleServiceAccount": credentials,
        "outputSpreadsheetId": DOC,
        "exportToGoogleSheets": True,
    }
    actor_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    encrypted = raw.copy()
    for name in ("googleServiceAccount", "outputSpreadsheetId"):
        box = public_encrypt(str(raw[name]), public_key=actor_key.public_key())
        encrypted[name] = f"ENCRYPTED_VALUE:{box['encrypted_password']}:{box['encrypted_value']}"
        with pytest.raises(ValueError):
            connections.extract(raw | {name: encrypted[name]}, hosted=True)
    assert not google.calls
    decrypted = decrypt_input_secrets(actor_key, encrypted)
    assert decrypted == raw
    host: Any = Host()
    records = host.storages["report"].records

    def check_primary(n, response):
        assert records["SUMMARY"]["status"] == "COMPLETE" and "SHEETS_EXPORT" not in records
        assert len(host.storages["output"].rows) == 1
        if denied and n == 2:
            return Reply({"error": "secret from upstream"}, status=403)
        return Reply(response)

    google.failure = check_primary
    result = await platform.execute(host, host.cfg, decrypted, tmp_path)
    assert (
        result == records["SUMMARY"] and result["status"] == "COMPLETE" and result["delivered"] == 1
    )
    receipt = records["SHEETS_EXPORT"]
    if denied:
        assert receipt == {"status": "FAILED", "reason": "WRITE_REJECTED"}
    else:
        assert receipt == {"status": "SENT", "rows": 1, "tab": "Leads run", "source": "EXPORT.csv"}
        assert json.loads(google.calls[2][2])["data"][0]["values"] == [["Person"], ["Kai"]]
        assert b"kai@example.test" not in google.calls[2][2]
    output = (repr(records) + repr(host.storages["output"].rows) + caplog.text).encode()
    artifacts = [output] + [f.read_bytes() for f in tmp_path.rglob("*") if f.is_file()]
    for secret in (DOC, EMAIL, TOKEN, "BEGIN PRIVATE KEY", "secret from upstream"):
        assert all(secret.encode() not in artifact for artifact in artifacts)


async def test_excel_to_joined_sheet_then_only_new_leads(tmp_path, credentials, google):
    from tests.test_paid_platform import execute
    from tests.test_workflow_options import EXCEL, EXPORT, book, host_with_file

    host = host_with_file(2)
    raw = dict(
        EXCEL,
        historyScope="weekly",
        export=EXPORT,
        exportToGoogleSheets=True,
        outputSpreadsheetId=DOC,
        googleServiceAccount=credentials,
    )
    for n, expected in enumerate((2, 1, 0)):
        if n:
            host.next_run(f"weekly{n}")
            host.storages["incoming"].records["Team List.xlsx"] = book(3)
        google.calls.clear()
        result = await execute(host, tmp_path / str(n), raw)
        records = host.storages["report"].records
        received = records["SHEETS_EXPORT"]
        assert result["delivered"] == expected and result["scanned"] == (3 if n else 2)
        assert result["dispositions"]["history"] == [0, 2, 3][n]
        assert host.counts.get("new-lead", 0) == expected
        if expected:
            assert received["status"] == "SENT" and received["rows"] == expected
            sent = json.loads(google.calls[2][2])["data"][0]["values"]
            assert sent[0] == ["Work email", "team", "label"]
            assert sent[1:] == (
                [["ben@example.test", "", "BEN"], ["ava@example.test", "Sales", "AVA"]]
                if not n
                else [["cy@example.test", "", "CY"]]
            )
        else:
            assert received == {"status": "SKIPPED", "reason": "NO_ROWS"} and not google.calls
