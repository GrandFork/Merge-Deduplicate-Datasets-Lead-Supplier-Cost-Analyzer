"""Apify saved Google access. No test authorizes or contacts a real account."""

import asyncio
import csv
import json
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest

from lead_audit import connections, platform, sheets
from tests.test_platform import Host

BASE = "https://mcp.apify.com/proxy/"
PICK = {"googleConnector": "connection-opaque", "googleSheet": "private-id"}
AUTH = {"proxy_base": BASE, "run_token": "run-secret"}


def test_picker_and_advanced():
    props = json.loads(Path(".actor/input_schema.json").read_text())["properties"]
    field = props["googleConnector"]
    assert field["title"] == "Connect Google Account"
    assert field["resourceType"] == "mcpConnector" and field["editor"] == "resourcePicker"
    assert field["type"] == "string" and "default" not in field
    assert {s["url"] for s in field["mcpServers"]} == {
        f"https://sheetsmcp.googleapis.com/mcp/{v}" for v in ("v1", "v1self")
    }
    for rule in field["mcpServers"]:
        assert rule["tools"] == {"required": ["get_spreadsheet", "get_values"], "readOnly": True}
    assert list(props).index("googleConnector") < list(props).index("googleSheet")
    assert props["googleAccessToken"]["sectionCaption"].startswith("Advanced")
    assert all(props[k]["isSecret"] for k in ("googleAccessToken", "privateSheetIds"))


def test_only_run_local():
    raw, settings = connections.extract(PICK, **AUTH)
    assert raw == {"googleSheet": "private-id"}
    assert "connection-opaque" not in repr(settings) and "run-secret" not in repr(settings)
    assert settings.google_proxy and "run-secret" not in repr(settings.google_proxy)


@pytest.mark.parametrize(
    "data",
    [
        {"googleConnector": value}
        for value in ("", " ", None, 22, ["id"], "/secret", "x?token", "x..", "a\rb", "x" * 129)
    ]
    + [{"action": "demo"}, {"googleAccessToken": "token", "privateSheetIds": "id"}],
)
def test_fail_closed(data):
    with pytest.raises(ValueError):
        connections.extract({**PICK, **data}, **AUTH)


@pytest.mark.parametrize(
    "base, token",
    [
        ("", "secret"),
        (BASE, None),
        (BASE, "bad\ntoken"),
        ("http://mcp.apify.com", "secret"),
        ("https://mcp.apify.com.example.test/", "secret"),
        ("https://evil@api.apify.com", "secret"),
        (BASE + "?x", "secret"),
        (BASE + "../", "secret"),
    ],
)
def test_proxy_must_be_apify(base, token):
    with pytest.raises(ValueError):
        connections.extract(PICK, proxy_base=base, run_token=token)


async def test_require_sheet_and_hosted_credentials(monkeypatch, tmp_path):
    monkeypatch.setattr(sheets, "_get", Mock(side_effect=AssertionError))
    monkeypatch.setenv("ACTOR_MCP_CONNECTOR_BASE_URL", BASE)
    monkeypatch.setenv("APIFY_TOKEN", "publisher")
    host = Host()
    with pytest.raises(ValueError, match="Google"):
        await platform.execute(host, host.cfg, PICK, tmp_path / "absent")
    host = Host()
    host.cfg.token = "run-secret"
    with pytest.raises(ValueError, match="Google"):
        await platform.execute(
            host,
            host.cfg,
            {"googleConnector": "connection-opaque", "csvText": "email\na@b.test"},
            tmp_path / "nosheet",
        )
    assert not host.storages["output"].rows


class Reply(BytesIO):
    def __init__(self, obj=None, *, status=200, sse=False, session="", raw=None):
        msg = json.dumps(obj).encode()
        self.status = status
        self.headers = {"Content-Type": "application/json; charset=utf-8"}
        if session:
            self.headers["Mcp-Session-Id"] = session
        if sse:
            msg = (
                b': ping\r\n\r\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\r\n\r\nevent: message\ndata: '
                + msg
                + b"\n\n"
            )
            self.headers["Content-Type"] = "text/event-stream"
        super().__init__(raw if raw is not None else msg)
        self.getheader = self.headers.get


def ok(n, result, **kwargs):
    return Reply({"jsonrpc": "2.0", "id": n, "result": result}, **kwargs)


def handshake(session="sess1"):
    return [
        ok(1, {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}, session=session),
        Reply(status=202, raw=b""),
    ]


def metadata(tabs=None):
    return ok(
        2,
        {
            "structuredContent": {
                "content": {
                    "sheets": [
                        {"properties": props}
                        for props in (
                            tabs
                            if tabs is not None
                            else [
                                {"sheetId": 80, "index": 1, "title": "Team's CRM"},
                                {"sheetId": 0, "index": 0, "title": "Leads"},
                            ]
                        )
                    ]
                }
            }
        },
        sse=True,
    )


def values(rows):
    return ok(3, {"content": [{"type": "text", "text": json.dumps({"values": rows})}]})


def install(monkeypatch, responses):
    from lead_audit import google_connector

    monkeypatch.setenv("ACTOR_MCP_CONNECTOR_BASE_URL", BASE)
    monkeypatch.setattr(sheets, "_get", Mock(side_effect=AssertionError))
    calls = []

    def new_client(host, timeout):
        assert host == "mcp.apify.com" and timeout <= 20
        client = Mock()

        def request(method, path, body=None, headers=None):
            assert path in responses
            msg = json.loads(body) if body else {}
            calls.append((method, path, msg, dict(headers)))
            client.getresponse.return_value = (
                Reply(status=204) if method == "DELETE" else responses[path].pop(0)
            )

        client.request.side_effect = request
        return client

    monkeypatch.setattr(google_connector, "HTTPSConnection", new_client)
    return calls


async def test_hosted_google_tab_crm_session_and_redaction(monkeypatch, tmp_path, caplog):
    path = "/proxy/connection-opaque"
    source = [["email", "name"], ["one@example.test", "One"], ["two@example.test"]]
    calls = install(
        monkeypatch,
        {
            path: [
                *handshake(),
                metadata(),
                values(source),
                *handshake("sess2"),
                metadata(),
                values([["email"], ["one@example.test"]]),
            ]
        },
    )
    host = Host()
    host.cfg.token = "run-secret"
    raw = dict(
        PICK,
        googleSheet="https://docs.google.com/spreadsheets/d/private-id/edit#gid=0",
        sheetRange="A1:B3",
        exclusions=[
            {
                "googleSheet": "https://docs.google.com/spreadsheets/d/private-id/edit#gid=80",
                "sheetRange": "A1:A2",
            }
        ],
    )
    result = await platform.execute(host, host.cfg, raw, tmp_path)
    assert result["delivered"] == 1 and "two@example.test" in repr(host.storages["output"].rows)
    assert len(calls) == 10
    for i, selection in enumerate(("'Leads'!A1:B3", "'Team''s CRM'!A1:A2")):
        group = calls[i * 5 : i * 5 + 5]
        assert [item[2].get("method") for item in group] == [
            "initialize",
            "notifications/initialized",
            "tools/call",
            "tools/call",
            None,
        ]
        assert "id" not in group[1][2] and group[-1][0] == "DELETE"
        for j, (method, url, msg, headers) in enumerate(group):
            assert headers["Authorization"] == "Bearer run-secret" and url == path
            headers = {k.lower(): v for k, v in headers.items()}
            if j:
                assert headers["mcp-session-id"] == f"sess{i + 1}"
                assert headers["mcp-protocol-version"] == "2025-06-18"
            else:
                assert "mcp-session-id" not in headers
        meta = group[2][2]["params"]
        assert meta["name"] == "get_spreadsheet"
        assert meta["arguments"]["spreadsheetId"] == "private-id"
        assert set(meta["arguments"]["fields"]) == {
            f"sheets.properties.{key}" for key in ("index", "sheetId", "title")
        }
        assert group[3][2]["params"] == {
            "name": "get_values",
            "arguments": {"range": selection, "spreadsheetId": "private-id"},
        }
    artifacts = caplog.text + repr(result) + repr([s.records for s in host.storages.values()])
    assert all(
        x not in artifacts
        for x in ("connection-opaque", "run-secret", "private-id", "sess1", "sess2")
    )


async def test_concurrent_connections_and_zero_gid(tmp_path, monkeypatch):
    def responses(key):
        return [
            *handshake(""),
            metadata(),
            ok(
                3,
                {
                    "structuredContent": {
                        "values": [
                            ["email", "other"],
                            [f"{key}@example.test", 42],
                            ["same@example.test", True],
                        ]
                    }
                },
            ),
        ]

    calls = install(monkeypatch, {f"/proxy/connection-{k}": responses(k) for k in "ab"})

    async def run(k):
        h = Host()
        h.cfg.token = f"secret-{k}"
        result = await platform.execute(
            h,
            h.cfg,
            {
                "googleConnector": f"connection-{k}",
                "suppliers": [
                    {
                        "id": "test",
                        "sources": [
                            {
                                "googleSheet": "https://docs.google.com/spreadsheets/d/same/edit?gid=0#gid=0"
                            }
                        ],
                    }
                ],
            },
            tmp_path / k,
        )
        assert result["delivered"] == 2
        assert f"{k}@example.test" in repr(h.storages["output"].rows)

    await asyncio.gather(run("a"), run("b"))
    assert len(calls) == 8
    for method, path, msg, headers in calls:
        assert headers["Authorization"] == "Bearer secret-" + path[-1]
        if msg.get("id") == 3:
            assert msg["params"]["arguments"]["range"] == "'Leads'"


@pytest.mark.parametrize(
    "responses",
    [
        [Reply(status=302)],
        [Reply(status=403, raw=b"private-id run-secret")],
        [ok(1, {"protocolVersion": "unknown"})],
        [ok(1, {"protocolVersion": "2025-06-18"}, session="x\ny")],
        [*handshake(), Reply({"jsonrpc": "2.0", "id": 2, "error": {"message": "run-secret"}})],
        [
            *handshake(),
            ok(2, {"isError": True, "content": [{"type": "text", "text": "run-secret"}]}),
        ],
        [*handshake(), metadata([])],
        [*handshake(), metadata(), Reply(raw=b"not JSON")],
        [*handshake(), metadata(), ok(7, {"structuredContent": {"values": [["email"]]}})],
        [*handshake(), metadata(), values([["email"], [{}]])],
        [*handshake(), metadata(), values([["email"], [float("inf")]])],
        [*handshake(), metadata(), ok(3, {"content": [{"type": "text", "text": "private-id"}]})],
        [*handshake(), metadata(), Reply(raw=b"x" * 1025)],
    ],
)
async def test_bad_proxy_data_stops_without_fallback(responses, tmp_path, monkeypatch, caplog):
    from lead_audit import google_connector

    install(monkeypatch, {"/proxy/connection-opaque": responses})
    monkeypatch.setattr(google_connector, "MAX_BYTES", 1024)
    h = Host()
    h.cfg.token = "run-secret"
    with pytest.raises(ValueError, match="Google") as err:
        await platform.execute(h, h.cfg, PICK, tmp_path)
    msg = h.storages["report"].records["SUMMARY"]["message"]
    assert "Google" in msg and not h.storages["output"].rows
    assert not any(
        k in msg + str(err.value) + caplog.text
        for k in ("connection-opaque", "run-secret", "private-id")
    )
    sheets._get.assert_not_called()


@pytest.mark.parametrize(
    "action,crm,expected", [("preview", False, 0), ("compare", False, 10), ("compare", True, 8)]
)
async def test_fictional_google_workbook(monkeypatch, tmp_path, action, crm, expected):
    tabs = [
        {"index": 0, "sheetId": 0, "title": "Leads"},
        {"index": 1, "sheetId": 80, "title": "CRM"},
    ]
    responses = []
    for name in ["Leads", "CRM"] if crm else ["Leads"]:
        with (Path(__file__).parent / "fixtures/google" / f"{name}.csv").open(newline="") as stream:
            responses.extend([*handshake(), metadata(tabs), values(list(csv.reader(stream)))])
    calls = install(monkeypatch, {"/proxy/connection-opaque": responses})
    host = Host()
    host.cfg.token = "run-secret"
    raw = dict(
        PICK,
        googleSheet="https://docs.google.com/spreadsheets/d/private-id/edit#gid=0",
        action=action,
        sheetRange="A1:F13",
        suppliers=[{"id": "Pilot", "spendUsd": "40"}],
    )
    if crm:
        raw["exclusions"] = [
            {
                "googleSheet": "https://docs.google.com/spreadsheets/d/private-id/edit#gid=80",
                "sheetRange": "A1:C4",
            }
        ]
    result = await platform.execute(host, host.cfg, raw, tmp_path)
    assert result["delivered"] == len(host.storages["output"].rows) == expected
    ranges = [msg["params"]["arguments"]["range"] for _, _, msg, _ in calls if msg.get("id") == 3]
    assert ranges == ["'Leads'!A1:F13"] + (["'CRM'!A1:C4"] if crm else [])
    if action == "preview":
        assert result["status"] == "PREVIEW" and result["supplierRows"] == 12
        source = result["sources"][0]
        assert source["sampledRows"] == source["coverage"]["email"] == 12
        assert source["missingKeyRows"] == 0 and not source["warnings"]
    else:
        assert result["status"] == "COMPLETE" and result["scanned"] == 12
        assert result["dispositions"]["duplicateWithin"] == 2
        assert result["dispositions"]["crm"] == (2 if crm else 0)
        assert result["combinedCostPerLeadUsd"] == ("5" if crm else "4")


@pytest.mark.parametrize("picker", ["~my-custom-connector", "connection-opaque"])
async def test_iphone_picker_and_copy_link(monkeypatch, tmp_path, caplog, picker):
    """Exercise the Console picker and iPhone sharing-link syntax together."""
    with (Path(__file__).parent / "fixtures/google/Leads.csv").open(newline="") as stream:
        rows = list(csv.reader(stream))
    path = f"/proxy/{picker}"
    calls = install(monkeypatch, {path: [*handshake(), values(rows)]})
    host = Host()
    host.cfg.token = "run-secret"
    tracking = "usp=drivesdk&ouid=111222333444555666777&rtpof=true&sd=true"
    raw = {
        "action": "preview",
        "googleConnector": picker,
        "googleSheet": f"https://docs.google.com/spreadsheets/d/private-key/edit?{tracking}",
        "sheetRange": "A1:F13",
        "webhook": False,
        "entity": "contact",
        "filterMode": "all",
        "smartMatching": "off",
        "confirmEntity": False,
        "preserveCustomFields": True,
        "excelReport": True,
    }
    result = await platform.execute(host, host.cfg, raw, tmp_path)
    assert result["status"] == "PREVIEW" and result["delivered"] == 0
    assert result["supplierRows"] == result["sources"][0]["coverage"]["email"] == 12
    assert result["sources"][0]["missingKeyRows"] == 0
    assert len(calls) == 4 and all(c[1] == path for c in calls)
    assert calls[2][2]["params"]["name"] == "get_values"
    assert calls[2][2]["params"]["arguments"] == {
        "spreadsheetId": "private-key",
        "range": "A1:F13",
    }
    assert "111222333444555666777" not in repr(calls)
    artifacts = repr(result) + caplog.text + repr([s.records for s in host.storages.values()])
    assert all(
        k not in artifacts for k in (picker, "private-key", "111222333444555666777", "run-secret")
    )
    assert not host.storages["output"].rows
    sheets._get.assert_not_called()


@pytest.mark.parametrize(
    "value",
    ["~", "~~name", "other~name", "~bad/path", "~a?x", "~a#x", "~a%2Fb", "~a..b", "~" + "x" * 128],
)
def test_picker_name_is_exactly_one_local_segment(value):
    with pytest.raises(ValueError):
        connections.extract(dict(PICK, googleConnector=value), **AUTH)


@pytest.mark.parametrize(
    "query",
    [
        "usp=drivesdk&ouid=100&sd=true&rtpof=true&gid=80#gid=80",
        "usp=sharing&ouid=100&rtpof=true&sd=true#gid=80",
        "usp=drivesdk#gid=80",
    ],
)
def test_mobile_metadata_preserves_explicit_tab_only(query):
    link = "https://docs.google.com/spreadsheets/d/private-key/edit?"
    assert sheets.parse_sheet(link + query, "A1:C4") == sheets.Sheet("private-key", "80", "A1:C4")


@pytest.mark.parametrize(
    "query",
    [
        "usp=drivesdk&ouid=invalid",
        "usp=drivesdk&rtpof=other",
        "usp=drivesdk&sd=abc",
        "usp=drivesdk&access_token=secret",
        "usp=drivesdk&gid=0#gid=80",
        "usp=drivesdk&ouid=1%2F2",
    ],
)
def test_mobile_metadata_rejects_malformed_parameters(query):
    with pytest.raises(ValueError):
        sheets.parse_sheet("https://docs.google.com/spreadsheets/d/private-key/edit?" + query)


@pytest.mark.parametrize(
    "overrides,expected",
    [
        ({"googleConnector": "bad/name"}, "Reselect"),
        ({"googleSheet": "not a link"}, "document ID"),
        ({"googleAccessToken": "test-value", "privateSheetIds": "private-id"}, "Clear both"),
        ({"googleConnector": "~sample"}, "usable Google connector route"),
    ],
)
async def test_google_validation_messages_are_specific_and_private(
    tmp_path, monkeypatch, overrides, expected
):
    monkeypatch.setenv(
        "ACTOR_MCP_CONNECTOR_BASE_URL", "" if expected.startswith("usable") else BASE
    )
    monkeypatch.setattr(sheets, "_get", Mock(side_effect=AssertionError))
    host = Host()
    host.cfg.token = "run-secret"
    with pytest.raises(ValueError):
        await platform.execute(host, host.cfg, {**PICK, **overrides}, tmp_path)
    msg = host.storages["report"].records["SUMMARY"]["message"]
    assert expected in msg and "No leads delivered" in msg
    assert not any(
        secret in msg
        for secret in ("private-id", "run-secret", "bad/name", "test-value", "~sample")
    )
    assert not host.storages["output"].rows
    sheets._get.assert_not_called()


@pytest.mark.parametrize(
    "variable", ["ACTOR_MCP_CONNECTOR_BASE_URL", "ACTOR_MCP_PROXY_URL", "APIFY_MCP_PROXY_URL"]
)
async def test_hosted_worker_proxy_preview(monkeypatch, tmp_path, caplog, variable):
    """A run-local address, without TLS or a path prefix, supplied by Apify."""
    from lead_audit import google_connector

    for key in ("ACTOR_MCP_CONNECTOR_BASE_URL", "ACTOR_MCP_PROXY_URL", "APIFY_MCP_PROXY_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(variable, "http://10.0.86.231:8012/")
    monkeypatch.setattr(sheets, "_get", Mock(side_effect=AssertionError))
    monkeypatch.setattr(google_connector, "HTTPSConnection", Mock(side_effect=AssertionError))
    with (Path(__file__).parent / "fixtures/google/Leads.csv").open(newline="") as stream:
        rows = list(csv.reader(stream))
    client = Mock()
    client.getresponse.side_effect = [
        handshake()[0],
        Reply(status=204),
        values(rows),
        Reply(status=204),
    ]
    dial = Mock(return_value=client)
    monkeypatch.setattr(google_connector, "HTTPConnection", dial)
    host = Host()
    host.cfg.token = "run-secret"
    result = await platform.execute(
        host,
        host.cfg,
        dict(PICK, action="preview", googleConnector="~demo", sheetRange="A1:F13"),
        tmp_path,
    )
    assert result["status"] == "PREVIEW" and result["delivered"] == 0
    assert result["supplierRows"] == result["sources"][0]["coverage"]["email"] == 12
    assert dial.call_count == client.request.call_count == 4
    requests = client.request.call_args_list
    assert json.loads(requests[0].kwargs["body"])["method"] == "initialize"
    assert json.loads(requests[1].kwargs["body"])["method"] == "notifications/initialized"
    assert requests[2].kwargs["headers"]["MCP-Protocol-Version"] == "2025-06-18"
    assert requests[2].kwargs["headers"]["MCP-Session-Id"] == "sess1"
    assert requests[3].args[0] == "DELETE"
    for call in dial.call_args_list:
        assert call.args == ("10.0.86.231", 8012)
    for call in client.request.call_args_list:
        assert call.args[1] == "/~demo"
        assert call.kwargs["headers"]["Authorization"] == "Bearer run-secret"
    assert json.loads(client.request.call_args_list[2].kwargs["body"])["params"]["arguments"] == {
        "spreadsheetId": "private-id",
        "range": "A1:F13",
    }
    assert not any(
        k in repr(result) + caplog.text for k in ("10.0.", "run-secret", "private-id", "~demo")
    )
    sheets._get.assert_not_called()


@pytest.mark.parametrize(
    "address",
    [
        "http://10.0.1.2:80",
        "http://10.0.1.2:8012/other",
        "http://10.0.1.2:8012?token",
        "http://10.0.1.2:8012#x",
        "http://10.0.1.2:8012@attacker.test",
        "http://10.0.1.2.attacker.test:8012",
        "http://10.256.0.1:8012",
        "http://10.0.01.2:8012",
        "http://10.0.0.2:8012\n",
        "http://127.0.0.1:8012",
        "http://169.254.169.254:8012",
        "http://8.8.8.8:8012",
        "http://mcp.apify.com:8012",
        "http://localhost:8012",
    ],
)
async def test_reject_non_worker_route_without_fallback(monkeypatch, tmp_path, address):
    from lead_audit import google_connector

    monkeypatch.setenv("ACTOR_MCP_CONNECTOR_BASE_URL", address)
    monkeypatch.setenv("APIFY_MCP_PROXY_URL", BASE)
    for attr in ("HTTPConnection", "HTTPSConnection"):
        monkeypatch.setattr(google_connector, attr, Mock(side_effect=AssertionError))
    host = Host()
    host.cfg.token = "run-secret"
    with pytest.raises(ValueError, match="Google"):
        await platform.execute(host, host.cfg, PICK, tmp_path)
    message = host.storages["report"].records["SUMMARY"]["message"]
    assert address not in message and "run-secret" not in message and "Google" in message


def test_worker_address_never_accepted_as_local_config():
    with pytest.raises(ValueError):
        connections.extract(PICK, proxy_base="http://10.0.1.2:8012", run_token="secret")


async def test_proxy_stage_diagnostic_is_redacted(monkeypatch, tmp_path):
    install(
        monkeypatch,
        {
            "/proxy/connection-opaque": [
                *handshake(),
                Reply(status=403, raw=b"private-id run-secret"),
            ]
        },
    )
    h = Host()
    h.cfg.token = "run-secret"
    with pytest.raises(ValueError, match="Google"):
        await platform.execute(h, h.cfg, PICK, tmp_path)
    msg = h.storages["report"].records["SUMMARY"]["message"]
    assert "metadata" in msg and "403" in msg
    assert all(x not in msg for x in ("run-secret", "private-id", "connection-opaque"))


@pytest.mark.parametrize("success", [202, 204])
def test_proxy_notification_allows_no_content(monkeypatch, success):
    from lead_audit import google_connector

    steps = [handshake("")[0], Reply(status=success, raw=b""), metadata()]
    calls = install(monkeypatch, {"/proxy/connection-opaque": steps})
    _, cfg = connections.extract(PICK, **AUTH)
    session = google_connector.Session(cfg.google_proxy)
    session.start()
    assert "content" in session.read("get_spreadsheet", spreadsheetId="private-id")
    assert len(calls) == 3 and calls[1][2]["method"] == "notifications/initialized"


@pytest.mark.parametrize("position,status", [(0, 204), (1, 301), (1, 401), (1, 418), (2, 204)])
def test_no_content_never_substitutes_for_data(monkeypatch, position, status):

    steps = [*handshake(""), metadata()]
    steps[position] = Reply(status=status, raw=b"")
    calls = install(monkeypatch, {"/proxy/connection-opaque": steps})
    _, cfg = connections.extract(PICK, **AUTH)
    with pytest.raises(ValueError, match=f"HTTP {status}"):
        sheets.download(sheets.Sheet("private-id", "0", "A1:F13"), connections=cfg)
    assert len(calls) == position + 1


@pytest.mark.parametrize(
    "result,reason",
    [
        (
            {"resultType": "input_required", "requestState": "private-id"},
            "interactive approval required",
        ),
        (
            {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": "This operation is not supported for this document. private-id",
                    }
                ],
            },
            "unsupported document",
        ),
    ],
)
def test_google_rejection_reason_without_content(monkeypatch, result, reason):
    calls = install(monkeypatch, {"/proxy/connection-opaque": [*handshake(""), ok(2, result)]})
    _, cfg = connections.extract(PICK, **AUTH)
    with pytest.raises(ValueError, match=reason) as failure:
        sheets.download(sheets.Sheet("private-id", "0", "A1:F13"), connections=cfg)
    assert "private-id" not in str(failure.value) and len(calls) == 3


@pytest.mark.parametrize(
    "failure,reason",
    [
        ({"error": {"code": -32602, "message": "private-id"}}, "invalid arguments"),
        ({"error": {"code": -32601, "message": "private-id"}}, "method unavailable"),
        (
            {
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": "private-id"}],
                    "structuredContent": {"error": {"status": "FAILED_PRECONDITION"}},
                }
            },
            "precondition failed",
        ),
        (
            {
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": "NOT_FOUND private-id"}],
                }
            },
            "document not found",
        ),
        (
            {
                "result": {
                    "isError": True,
                    "content": [
                        {"type": "text", "text": "Insufficient authentication scopes. private-id"}
                    ],
                }
            },
            "insufficient access scope",
        ),
    ],
)
def test_direct_range_error_is_private_and_never_falls_back(monkeypatch, failure, reason):
    steps = [*handshake(""), Reply({"jsonrpc": "2.0", "id": 3, **failure})]
    calls = install(monkeypatch, {"/proxy/connection-opaque": steps})
    _, cfg = connections.extract(PICK, **AUTH)
    with pytest.raises(ValueError, match=reason) as error:
        sheets.download(sheets.Sheet("private-id", "", "A1:F13"), connections=cfg)
    assert len(calls) == 3 and "private-id" not in str(error.value)
    assert calls[-1][2]["params"] == {
        "name": "get_values",
        "arguments": {"spreadsheetId": "private-id", "range": "A1:F13"},
    }
    sheets._get.assert_not_called()


@pytest.mark.parametrize(
    "payload,expected",
    [
        (
            {
                "isError": True,
                "content": [{"text": "Spreadsheet not found or unavailable. sensitive"}],
            },
            "file not found or unavailable",
        ),
        (
            {
                "code": -32603,
                "message": "sensitive",
                "data": {"status": "UNAVAILABLE", "code": 503},
            },
            "upstream 503",
        ),
        (
            {
                "isError": True,
                "content": [{"text": "This service is unavailable for your account. sensitive"}],
            },
            "account unavailable",
        ),
        (
            {
                "isError": True,
                "content": [{"text": "sensitive", "type": "text"}],
                "_meta": {
                    "google.com/error": {
                        "status": "PERMISSION_DENIED",
                        "code": 403,
                        "message": "sensitive",
                    }
                },
            },
            "permission denied",
        ),
    ],
)
def test_unavailability_scope_not_logged_as_outage(payload, expected):
    from lead_audit import google_connector

    reason = google_connector._rejection(payload)
    assert reason == expected
    failure = google_connector.ConnectorError(3, reason)
    assert str(failure) in google_connector.MESSAGES and expected in str(failure)
    assert "sensitive" not in str(failure)


@pytest.mark.parametrize(
    "status,reply,expected",
    [
        (
            200,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "result": {
                    "isError": True,
                    "content": [
                        {"type": "text", "text": "Spreadsheet not found or unavailable. private-id"}
                    ],
                },
            },
            "Google couldn't open this file",
        ),
        (
            502,
            {"error": {"message": "Upstream returned HTTP 429 private-id", "type": "bad-gateway"}},
            "quota exceeded",
        ),
        (
            502,
            {"error": {"message": "MCP proxy invalid upstream response private-id"}},
            "invalid upstream reply",
        ),
        (
            502,
            {"error": {"message": "OAuth token refresh failed private-id"}},
            "authentication required",
        ),
        (502, {"error": {"message": "private-id"}}, "HTTP 502"),
    ],
)
async def test_actionable_file_or_gateway_message(monkeypatch, tmp_path, status, reply, expected):
    calls = install(
        monkeypatch, {"/proxy/connection-opaque": [*handshake(""), Reply(reply, status=status)]}
    )
    host = Host()
    host.cfg.token = "run-secret"
    raw = dict(PICK, action="preview", sheetRange="A1:F13")
    with pytest.raises(ValueError):
        await platform.execute(host, host.cfg, raw, tmp_path)
    msg = host.storages["report"].records["SUMMARY"]["message"]
    assert expected in msg and "No leads delivered" in msg
    assert "private-id" not in msg and "run-secret" not in msg
    if status == 200:
        assert "Excel" in msg and "connected account" in msg
    assert len(calls) == 3 and not host.storages["output"].rows
    sheets._get.assert_not_called()
