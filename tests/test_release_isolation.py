"""Offline buyer isolation through the worker's saved Google connection route."""

import asyncio
import csv
import json
import logging
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from threading import Barrier
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile
from zlib import decompress

import pytest

from lead_audit import google_connector, notifications, sheets
from tests.test_google_connector import Reply, handshake, metadata, values
from tests.test_integration_proof import start_run
from tests.test_meter import PaidHost
from tests.test_paid_platform import execute
from tests.test_platform import Storage


def install_worker(monkeypatch, inputs):
    """The same picker alias is local to each account. Route only by run bearer."""
    together = Barrier(2, timeout=10)
    monkeypatch.setenv("ACTOR_MCP_CONNECTOR_BASE_URL", "http://10.0.86.231:8012/")
    fallback = Mock(side_effect=AssertionError)
    monkeypatch.setattr(sheets, "_get", fallback)
    monkeypatch.setattr(google_connector, "HTTPSConnection", Mock(side_effect=AssertionError))

    def connect(host, port, timeout):
        assert (host, port) == ("10.0.86.231", 8012)
        client = Mock()

        def request(method, path, headers, body=None):
            assert path == "/~shared-picker"
            token = headers["Authorization"]
            replies = inputs[token]
            message = json.loads(body) if body else {}
            if message.get("method") == "initialize":
                together.wait()  # Force both sessions open before either can read.
                assert "MCP-Session-Id" not in headers
            else:
                assert headers["MCP-Session-Id"] == "session-" + token.split()[-1]
            if message.get("id") in (2, 3):
                args = message["params"]["arguments"]
                assert args["spreadsheetId"] == "book-" + token.split("-")[-1]
                if "range" in args:
                    assert args["range"] == "'Leads'!A1:G13"
            client.getresponse.return_value = (
                Reply(status=204) if method == "DELETE" else replies.pop(0)
            )

        client.request.side_effect = request
        return client

    monkeypatch.setattr(google_connector, "HTTPConnection", connect)
    return fallback


def stored_bytes(host):
    """Include every run's rows, journals, receipts, queue claims and binary contents."""
    for storage in set(host.storages.values()):
        assert storage.meta.user_id == host.cfg.user_id
        # A denied read exits before the empty overview is opened.
        if storage is host.storages["totals"] and not host.counts:
            assert not storage.rows and not storage.writes
        else:
            assert storage.meta.general_access == "RESTRICTED"
        yield repr((storage.rows, storage.records, storage.requests)).encode()
        for key, data in storage.records.items():
            if key.startswith("block-"):
                yield decompress(data)
            if key == "REPORT.xlsx":
                with ZipFile(BytesIO(data)) as workbook:
                    for name in workbook.namelist():
                        yield workbook.read(name)


@pytest.mark.parametrize("with_history", [False, True])
@pytest.mark.parametrize("deny_second", [False, True])
async def test_shared_picker_batch_and_scope(
    tmp_path, monkeypatch, caplog, deny_second, with_history
):
    caplog.set_level(logging.DEBUG, logger="lead_audit")
    if with_history:
        monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    else:
        monkeypatch.delenv("LEAD_AUDIT_PRIVATE_STATE", raising=False)
    inputs: dict[str, list[Reply]] = {}
    fallback = install_worker(monkeypatch, inputs)
    post = AsyncMock(return_value=True)
    monkeypatch.setattr(notifications, "_post", post)
    with (Path(__file__).parent / "fixtures/google/Leads.csv").open(newline="") as stream:
        rows = list(csv.reader(stream))
    accounts = ("tenantA", "tenantB")

    async def buyer(account, exclude):
        host = PaidHost()
        host.cfg.user_id = account
        crm = host.storages["crm"] = Storage("crm")
        for storage in host.storages.values():
            storage.meta.user_id = account
        crm.meta.act_id = crm.meta.act_run_id = None
        crm.meta.modified_at = datetime.now(UTC)
        crm.rows = [{"email": exclude}]
        leads = [rows[0] + ["cohort"], *[r + [f"private-{account}"] for r in rows[1:]]]
        leads[10][1] = f"{account}@example.test"
        raw = {
            "googleConnector": "~shared-picker",
            "googleSheet": f"https://docs.google.com/spreadsheets/d/book-{account}/edit#gid=0",
            "sheetRange": "A1:G13",
            "batchId": "same-batch",
            "history": {"scope": "contactList", "initialize": True},
            "crmDatasets": ["crm"],
            "exclusions": [{"id": "crm"}],
            "preserveCustomFields": True,
            "excelReport": True,
        }
        if not with_history:
            del raw["history"], raw["batchId"]
            host.key_value_stores = Mock(side_effect=AssertionError("opened named store"))
            host.request_queues = Mock(side_effect=AssertionError("opened named queue"))
        for action in ("preview", "compare"):
            start_run(host, action)
            token = host.cfg.token = f"secret-{action}-{account}"
            denied = action == "compare" and deny_second and account == accounts[1]
            reply = Reply(status=403, raw=token.encode()) if denied else values(leads)
            inputs[f"Bearer {token}"] = [*handshake("session-" + token), metadata(), reply]
            if action == "compare":
                raw.update(
                    webhook=True,
                    webhookUrl=f"https://{account.lower()}.example.test/receive",
                    webhookSecret=f"signing-{account}",
                )
            path = tmp_path / account / action
            report = host.storages["report"].records
            output = host.storages["output"].rows
            run = execute(host, path, dict(raw, action=action))
            if denied:
                with pytest.raises(google_connector.ConnectorError, match="403") as error:
                    await run
                assert token not in str(error.value)
                assert set(report) == {"SUMMARY"} and report["SUMMARY"]["status"] == "HELD"
                assert not output and not host.calls and not host.storages["totals"].rows
                assert not host.storages["state"].records and not host.storages["queue"].requests
                return host
            result = await run
            assert report["SUMMARY"] == result and result["runId"] == host.cfg.actor_run_id
            totals = host.storages["totals"].rows
            assert totals and "@" not in repr(totals) and "private-" not in repr(totals)
            if action == "preview":
                assert result["status"] == "PREVIEW" and result["supplierRows"] == 12
                assert set(report) == {"SUMMARY"} and not output and not host.calls
                assert not host.storages["state"].records and not host.storages["queue"].requests
                continue
            expected = {r[1].lower() for r in leads[1:]} - {exclude}
            assert result["status"] == "COMPLETE" and len(output) == result["delivered"] == 9
            assert {r["email"].lower() for r in output} == expected
            assert all(f"private-{account}" in repr(r["customFields"]) for r in output)
            assert host.counts == {"source-row": 12, "new-lead": 9}
            for event, count in host.counts.items():
                billing = report[f"BILLING-{event}-0"]
                assert billing["account"] == account and billing["runId"] == result["runId"]
                assert billing["phase"] == "CONFIRMED" and billing["count"] == count
            assert "REPORT.xlsx" in report and report["WEBHOOK"]["status"] == "SENT"
            if with_history:
                assert host.storages["state"].records["HEAD"]["ready"]
            else:
                assert not host.storages["state"].records and not host.storages["queue"].requests
        return host

    first, second = await asyncio.gather(
        buyer(accounts[0], rows[2][1]), buyer(accounts[1], rows[3][1])
    )
    assert len(inputs) == 4 and not any(inputs.values())
    fallback.assert_not_called()
    assert post.await_count == (1 if deny_second else 2)
    for host, other in ((first, second), (second, first)):
        account = host.cfg.user_id
        data = b"\n".join(stored_bytes(host)) + caplog.text.encode()
        assert other.cfg.user_id.lower().encode() not in data.lower()
        for marker in (b"secret-", b"signing-", b"book-tenant", b"~shared-picker", b"session-"):
            assert marker not in data
        if host.counts:
            event = host.storages["report"].records["WEBHOOK"]["id"]
            (call,) = [c for c in post.await_args_list if c.args[1] == event]
            url, _, body, secret = call.args
            assert (
                url.hostname == f"{account.lower()}.example.test" and secret == f"signing-{account}"
            )
            assert json.loads(body)["runId"] == host.cfg.actor_run_id
            assert other.cfg.user_id.lower().encode() not in body.lower()
            assert b"private-" not in body and b"@" not in body and secret.encode() not in body
    if not deny_second:
        if with_history:
            assert first.storages["state"].meta.name != second.storages["state"].meta.name
        ids = [{r["leadId"] for r in h.storages["output"].rows} for h in (first, second)]
        assert ids[0].isdisjoint(ids[1])
