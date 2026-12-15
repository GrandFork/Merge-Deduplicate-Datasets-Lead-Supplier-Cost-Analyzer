"""Direct inputs must go through the same validated snapshot path as storage inputs."""

import json
from copy import deepcopy
from io import BytesIO
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from lead_audit import sheets, sources
from lead_audit.contracts import parse_spec
from lead_audit.delivery import Ports
from lead_audit.intake import prepare

SHEET = "1_test-worksheet"
LINK = f"https://docs.google.com/spreadsheets/d/{SHEET}/edit?usp=sharing#gid=120"
CSV = 'Email,Name\r\n"ada@example.test","Ada, ""A""\nL."\r\n'


@pytest.fixture
def google(monkeypatch):
    """Replace the TLS client, including redirects. Never contact a real account."""
    monkeypatch.delenv("LEAD_AUDIT_GOOGLE_TOKEN", raising=False)
    monkeypatch.delenv("LEAD_AUDIT_GOOGLE_SHEET_IDS", raising=False)
    calls = []
    replies: list[tuple[int, dict[str, str], bytes]] = []

    class Response(BytesIO):
        def __init__(self, status, headers, body):
            super().__init__(body)
            self.status = status
            self.getheader = headers.get

    class Connection:
        def __init__(self, host, *, timeout):
            self.host = host
            assert 0 < timeout <= 30

        def request(self, method, path, *, headers):
            assert method == "GET"
            calls.append((self.host, path, headers))

        def getresponse(self):
            return Response(*replies.pop(0))

        def close(self):
            pass

    monkeypatch.setattr(sheets, "HTTPSConnection", Connection)
    return calls, replies


@pytest.mark.parametrize(
    "data",
    [
        {"csvText": "\ufeff" + CSV},
        {"excelText": 'Email\tName\r\nada@example.test\t"Ada, ""A""\nL."'},
        {"jsonText": '[{"Email":"ada@example.test","Name":"Ada, \\"A\\"\\nL."}]'},
        {"jsonText": '{\n  "Email":"ada@example.test","Name":"Ada, \\"A\\"\\nL."\n}'},
    ],
)
async def test_quick_source_roundtrip(data, tmp_path):
    ports = Ports(tmp_path, {})
    original = deepcopy(data)
    result = await prepare(data, ports)
    assert data == original
    assert "ada@example" not in json.dumps(result)
    assert not result.keys() & data.keys()
    spec = parse_spec(result)
    assert spec.suppliers[0]["id"] == "source"
    ref = spec.suppliers[0]["sources"][0]["id"]
    path = ports.resources[ref]
    assert ports.temporary_inputs == [path] and path.parent == tmp_path
    assert path.stat().st_mode & 0o077 == 0
    (source,) = await sources.snapshot(spec, tmp_path / "snapshot", ports.resources)
    rows = [r.values async for r in sources.read_rows(source)]
    assert rows == [{"email": "ada@example.test", "name": 'Ada, "A"\nL.'}]
    assert await prepare(data, Ports(tmp_path, {})) == result


async def test_mixed_storage_and_inline_crm_and_supplier(tmp_path):
    raw = {
        "sourceDatasets": ["original"],
        "suppliers": [
            {"id": "A", "sources": [{"id": "original"}, {"csvText": CSV}]},
            {"id": "B", "sources": [{"jsonText": '{"a":{"b":1}}\n{"a":{"b":2}}\n'}]},
        ],
        "exclusions": [
            {"excelText": "old\nold@example.test", "mapping": {"email": "old"}},
            {"jsonText": '{"email":"other@example.test"}', "type": "contact"},
        ],
    }
    old = tmp_path / "old.jsonl"
    old.write_text('{"email":"old@example.test"}\n')
    ports = Ports(tmp_path, {"original": old})
    spec = parse_spec(await prepare(raw, ports))
    assert ports.resources["original"] == old
    assert len(ports.resources) == 5 and len(ports.temporary_inputs) == 4
    assert "example.test" not in json.dumps(spec.raw)
    assert {"email": "old"} in [r.get("mapping") for r in spec.exclusions]
    supplier_b = spec.suppliers[1]["sources"][0]["id"]
    assert [json.loads(line) for line in ports.resources[supplier_b].read_text().splitlines()] == [
        {"a": {"b": 1}},
        {"a": {"b": 2}},
    ]
    # Independently prepared stages must have distinct source IDs at finalization.
    refs = []
    for supplier in ("A", "B"):
        item = {"suppliers": [{"id": supplier, "sources": [{"csvText": CSV}]}]}
        refs.append((await prepare(item, Ports(tmp_path, {})))["suppliers"][0]["sources"][0]["id"])
    assert refs[0] != refs[1]


async def test_no_override_of_existing_storage_or_picker(tmp_path):
    first = await prepare({"csvText": CSV}, Ports(tmp_path, {}))
    ref = first["suppliers"][0]["sources"][0]["id"]
    original = tmp_path / "known.csv"
    ports = Ports(tmp_path, {ref: original})
    with pytest.raises(ValueError):
        await prepare({"csvText": CSV}, ports)
    assert ports.resources == {ref: original}
    with pytest.raises(ValueError):
        await prepare({"csvText": CSV, "crmStores": first["sourceStores"]}, Ports(tmp_path, {}))


@pytest.mark.parametrize(
    "data",
    [
        {"jsonText": "[1]"},
        {"jsonText": []},
        {"jsonText": "[]"},
        {"jsonText": "null"},
        {"jsonText": '{ "x": 1, "x": 2 }'},
        {"jsonText": '[{"x":{"k":0,"k":1}}]'},
        {"jsonText": '{"x":1e999}'},
        {"jsonText": '{"x":NaN}'},
        {"jsonText": '{"x":1}\n{"x":2}\n[]'},
        {"csvText": ""},
        {"csvText": "x,y\n1"},
        {"csvText": 'x\n"sensitive'},
        {"csvText": "x,X\nsensitive,1"},
        {"excelText": "x\t\na\tb"},
        {"excelText": "x\n\x00"},
        {"csvText": CSV, "jsonText": "{}"},
        {"csvText": CSV, "datasetId": "a"},
        {"csvText": CSV, "sheetRange": "A:A"},
        {"suppliers": [{"id": "a", "sources": [{"id": "test", "csvText": CSV}]}]},
        {"datasetId": "a", "exclusions": [{"sheetRange": "A:A", "id": "b"}]},
        {"action": "demo", "csvText": CSV},
        {"action": "demo", "history": {"scope": "any"}},
        {"action": "demo", "webhook": True},
        {"action": "demo", "googleSheet": LINK},
    ],
)
async def test_invalid_inputs_fail_with_safe_diagnostics(data, tmp_path, google):
    ports = Ports(tmp_path, {})
    with pytest.raises(ValueError) as caught:
        await prepare(data, ports)
    assert "sensitive" not in str(caught.value)
    assert not ports.resources and not google[0]


@pytest.mark.parametrize(
    "extras",
    [
        {"history": {"scope": "test"}, "batchId": "retry"},
        {"upstreamRunId": "scheduled"},
        {"exclusions": [{"csvText": CSV, "maxAgeHours": 48}]},
    ],
)
async def test_cannot_pass_old_crm_as_fresh_paste(tmp_path, extras):
    raw = {"datasetId": "test", "exclusions": [{"csvText": CSV}], **extras}
    with pytest.raises(ValueError, match="fresh|timestamp"):
        await prepare(raw, Ports(tmp_path, {}))


async def test_demo_is_isolated_and_uses_real_sources(tmp_path, google):
    ports = Ports(tmp_path, {})
    raw = {
        "action": "demo",
        "entity": "contact",
        "confirmEntity": False,
        "webhook": False,
        "excelReport": True,
        "preserveCustomFields": True,
        "smartMatching": "off",
        "filterMode": "all",
    }
    spec = parse_spec(await prepare(raw, ports))
    assert spec.action == "compare" and ports.demo
    assert not (spec.raw.keys() & {"history", "group", "batchId"})
    assert len(spec.suppliers) == 2 and len(spec.exclusions) == 1
    assert all(float(s["spendUsd"]) > 0 for s in spec.suppliers)
    assert spec.raw["smartMatching"] == "review" and spec.raw["filters"]
    assert spec.raw["matchBy"] == ["customId", "email", "linkedin", "phone"]
    snapshots = await sources.snapshot(spec, tmp_path / "snapshot", ports.resources)
    emails = [{row.values.get("email") async for row in sources.read_rows(s)} for s in snapshots]
    assert emails[0] & emails[1] & emails[2]
    assert (emails[0] & emails[1]) - emails[2]
    assert not google[0]


@pytest.mark.parametrize(
    "extra",
    [
        {"googleSheet": "http://docs.google.com/spreadsheets/d/key/edit"},
        {"googleSheet": "https://docs.google.com.evil.test/spreadsheets/d/key/edit"},
        {"googleSheet": "https://docs.google.com@evil.test/spreadsheets/d/key/edit"},
        {"googleSheet": "https://docs.google.com/spreadsheets/d/../edit"},
        {"googleSheet": LINK + "&access_token=sensitive"},
        {"googleSheet": "key?token=sensitive"},
        {"googleSheet": LINK, "apiToken": "sensitive"},
        {"sheetRange": "A:A&gid=333"},
        {"sheetRange": None},
        {"sheetRange": "A:AA%0d%0a"},
        {"sheetRange": "Other!A1:F3"},
        {"exclusions": [{"googleSheet": LINK, "maxAgHours": 12}]},
        {"exclusions": [{"googleSheet": "https://evil.test"}]},
        {"exclusions": [{"csvText": "a,b\n1"}]},
        {"history": {}},
    ],
)
async def test_invalid_sheet_or_configuration_fails_before_any_request(extra, tmp_path, google):
    with pytest.raises(ValueError) as caught:
        await prepare({"googleSheet": LINK, **extra}, Ports(tmp_path, {}))
    assert "sensitive" not in str(caught.value)
    assert not google[0]


async def test_public_import_never_gets_deployer_token(tmp_path, google, monkeypatch):
    calls, replies = google
    monkeypatch.setenv("LEAD_AUDIT_GOOGLE_TOKEN", "sensitive")
    monkeypatch.setenv("LEAD_AUDIT_GOOGLE_SHEET_IDS", SHEET + "X")
    replies.append((200, {"Content-Type": "text/csv; charset=utf-8"}, CSV.encode()))
    ports = Ports(tmp_path, {})
    spec = parse_spec(await prepare({"googleSheet": LINK, "sheetRange": "A1:D10"}, ports))
    ((host, path, headers),) = calls
    assert host == "docs.google.com" and "Authorization" not in headers
    assert path.startswith(f"/spreadsheets/d/{SHEET}/export?")
    assert parse_qs(urlsplit(path).query) == {
        "format": ["csv"],
        "gid": ["120"],
        "range": ["A1:D10"],
    }
    assert SHEET not in json.dumps(spec.raw) and "sensitive" not in json.dumps(spec.raw)
    (snap,) = await sources.snapshot(spec, tmp_path / "snapshot", ports.resources)
    assert snap.count == 1


async def test_private_import_pins_token_to_google_and_resolves_tab(tmp_path, google, monkeypatch):
    calls, replies = google
    monkeypatch.setenv("LEAD_AUDIT_GOOGLE_TOKEN", "sensitive")
    monkeypatch.setenv("LEAD_AUDIT_GOOGLE_SHEET_IDS", f"other, {SHEET}")
    meta = {"sheets": [{"properties": {"sheetId": 120, "title": "Mia's #1", "index": 1}}]}
    rows = {"values": [["Email", "Name"], ["ada@example.test"]]}
    replies.extend(
        (200, {"Content-Type": "application/json"}, json.dumps(doc).encode())
        for doc in (meta, rows)
    )
    ports = Ports(tmp_path, {})
    data = {"datasetId": "a", "exclusions": [{"googleSheet": LINK, "sheetRange": "A:B"}]}
    spec = parse_spec(await prepare(data, ports))
    assert len(calls) == 2
    for host, path, headers in calls:
        assert host == "sheets.googleapis.com"
        assert path.startswith(f"/v4/spreadsheets/{SHEET}")
        assert headers["Authorization"] == "Bearer sensitive"
        assert "sensitive" not in path
    assert "'Mia''s #1'!A:B" in unquote(calls[-1][1])
    assert "ada@example.test," in ports.resources[spec.exclusions[0]["id"]].read_text()
    assert SHEET not in json.dumps(spec.raw) and "sensitive" not in json.dumps(spec.raw)


@pytest.mark.parametrize(
    "status,headers,body",
    [
        (302, {"Location": "https://evil.test/data"}, b""),
        (200, {"Content-Type": "text/html"}, b"<html>sensitive</html>"),
        (403, {"Content-Type": "application/json"}, b'{"error":"sensitive"}'),
        (200, {"Content-Type": "text/csv"}, b""),
        (200, {"Content-Type": "text/csv"}, b"\xff"),
        (200, {"Content-Type": "text/csv", "Content-Length": "500"}, b"email\na@b.test"),
    ],
)
async def test_sheet_errors_are_closed_and_redacted(tmp_path, google, status, headers, body):
    calls, replies = google
    replies.append((status, headers, body))
    with pytest.raises(ValueError) as caught:
        await prepare({"googleSheet": SHEET}, Ports(tmp_path, {}))
    assert len(calls) == 1
    assert "sensitive" not in str(caught.value) and SHEET not in str(caught.value)


async def test_public_download_redirect_is_limited_to_google_export_host(tmp_path, google):
    calls, replies = google
    export_host = "doc-00-12-spreadsheets.googleusercontent.com"
    replies.append((302, {"Location": f"https://{export_host}/export/private"}, b""))
    replies.append((200, {"Content-Type": "text/csv"}, CSV.encode()))
    await prepare({"googleSheet": SHEET}, Ports(tmp_path, {}))
    assert calls[-1][0] == export_host
    assert all("Authorization" not in h for _, _, h in calls)


async def test_google_credentials_cannot_follow_redirects(tmp_path, google, monkeypatch):
    calls, replies = google
    monkeypatch.setenv("LEAD_AUDIT_GOOGLE_TOKEN", "secret")
    monkeypatch.setenv("LEAD_AUDIT_GOOGLE_SHEET_IDS", SHEET)
    replies.append(
        (302, {"Location": "https://doc-00-00-spreadsheets.googleusercontent.com/x"}, b"")
    )
    with pytest.raises(ValueError):
        await prepare({"googleSheet": SHEET}, Ports(tmp_path, {}))
    assert len(calls) == 1


async def test_bounded_google_download(tmp_path, google, monkeypatch):
    calls, replies = google
    monkeypatch.setattr(sheets, "MAX_BYTES", 18)
    replies.append((200, {"Content-Type": "text/csv"}, CSV.encode()))
    with pytest.raises(ValueError):
        await prepare({"googleSheet": SHEET}, Ports(tmp_path, {}))
    assert len(calls) == 1


async def test_scheduled_crm_needs_verified_freshness(tmp_path, monkeypatch):
    monkeypatch.setenv("APIFY_ACTOR_RUN_ORIGIN", "SCHEDULER")
    with pytest.raises(ValueError, match="fresh|timestamp"):
        await prepare({"datasetId": "a", "exclusions": [{"csvText": CSV}]}, Ports(tmp_path, {}))


async def test_apify_schedule_requires_timestamp_for_crm(tmp_path, monkeypatch, google):
    monkeypatch.setenv("APIFY_META_ORIGIN", "SCHEDULER")
    with pytest.raises(ValueError, match="fresh|timestamp"):
        await prepare(
            {"datasetId": "a", "exclusions": [{"googleSheet": LINK}]}, Ports(tmp_path, {})
        )
    assert not google[0]


async def test_sheet_selection_bound_to_retry_without_saving_url(tmp_path, google):
    _, replies = google
    selections = []
    for cells in ("A1:B3", "A1:B3", "A1:B4"):
        replies.append((200, {"Content-Type": "text/csv"}, CSV.encode()))
        data = {"googleSheet": LINK, "sheetRange": cells}
        prepared = await prepare(data, Ports(tmp_path, {}))
        assert SHEET not in json.dumps(prepared)
        selections.append(prepared)
    assert selections[0] == selections[1] != selections[2]


async def test_private_missing_token_fails_without_fetch(tmp_path, google, monkeypatch):
    monkeypatch.setenv("LEAD_AUDIT_GOOGLE_SHEET_IDS", SHEET)
    with pytest.raises(ValueError, match="Sheets"):
        await prepare({"googleSheet": SHEET}, Ports(tmp_path, {}))
    assert not google[0]


async def test_quick_source_with_cost_preserves_supplier_details(tmp_path):
    data = {
        "csvText": CSV,
        "suppliers": [{"id": "sample", "label": "One source", "spendUsd": "3.25"}],
    }
    spec = parse_spec(await prepare(data, Ports(tmp_path, {})))
    assert len(spec.suppliers) == 1
    assert spec.suppliers[0]["spendUsd"] == "3.25" and spec.suppliers[0]["id"] == "sample"


async def test_invalid_json_scalar_or_paste_overflow(tmp_path):
    for invalid in ('{"email":"\\ud800"}', '{"email":"' + "é" * 2_000_000 + '"}'):
        with pytest.raises(ValueError):
            await prepare({"jsonText": invalid}, Ports(tmp_path, {}))


async def test_private_sheet_wide_row_reaches_source_diagnostics(tmp_path, google, monkeypatch):
    _, replies = google
    monkeypatch.setenv("LEAD_AUDIT_GOOGLE_TOKEN", "sensitive")
    monkeypatch.setenv("LEAD_AUDIT_GOOGLE_SHEET_IDS", SHEET)
    meta = {"sheets": [{"properties": {"sheetId": 120, "title": "private", "index": 0}}]}
    data = {"values": [["Email", "Name"], ["trimmed"], ["secret", "private", "extra"]]}
    replies.extend(
        (200, {"Content-Type": "application/json"}, json.dumps(doc).encode())
        for doc in (meta, data)
    )
    raw = {"datasetId": "a", "exclusions": [{"googleSheet": LINK}]}
    with pytest.raises(ValueError) as caught:
        await prepare(raw, Ports(tmp_path, {}))
    message = str(caught.value)
    assert "exclusions[0].googleSheet row 3" in message
    assert "Expected 2 columns from the header, found 3" in message
    assert "header" in message and "commas" not in message
    assert all(value not in message for value in ["private", "sensitive", "secret", SHEET])
