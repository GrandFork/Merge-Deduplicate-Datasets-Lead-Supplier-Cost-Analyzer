"""Two simulated buyers use the hosted adapter concurrently. No network or live fees."""

import asyncio
import hmac
import json
from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
from urllib.parse import unquote
from zlib import decompress

import pytest

from lead_audit import notifications, sheets
from tests.test_meter import PaidHost
from tests.test_notifications import address
from tests.test_paid_platform import execute
from tests.test_platform import EVENT, Storage


def start_run(host, phase):
    """Give each synthetic run distinct default storages, including the overview."""
    account = host.cfg.user_id
    run_id = f"{phase}-{account}"
    host.next_run(run_id)
    host.cfg.default_dataset_id = f"output-{run_id}"
    host.cfg.default_key_value_store_id = f"report-{run_id}"
    host.cfg.default_request_queue_id = f"runlock-{run_id}"
    host.cfg.actor_storages = {"datasets": {"overview": f"totals-{run_id}"}}
    host.storages["totals"] = Storage("totals")
    for kind in ("output", "report", "runlock", "totals"):
        storage = host.storages[kind]
        storage.id = storage.meta.id = f"{kind}-{run_id}"
        host.storages[storage.id] = storage
        storage.meta.act_run_id = run_id
        storage.meta.user_id = account
        storage.meta.general_access = "FOLLOW_USER_SETTING"


async def test_concurrent_callbacks_use_own_crm_and_notify_once(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    # Both buyers see identical lead addresses. Each has a different history and CRM.
    other = {"alpha": "beta", "beta": "alpha"}
    messages = []
    customers: dict[str, PaidHost] = {}

    def get(host, path, mime, token=""):
        assert host == "sheets.googleapis.com" and mime == "application/json"
        account = token.removeprefix("read-only-")
        assert token == f"read-only-{account}" and account in other
        assert path.startswith(f"/v4/spreadsheets/prior-{account}")
        if "/values/" in path:
            assert "/values/'Contacts'!A1:A2?" in unquote(path)
            return json.dumps({"values": [["email"], [f"{other[account]}@example.test"]]})
        return json.dumps({"sheets": [{"properties": {"sheetId": 9, "title": "Contacts"}}]})

    async def connect(*args, server_hostname, **kwargs):
        host = customers[server_hostname]
        assert host.storages["report"].records["SUMMARY"]["status"] == "COMPLETE"
        assert host.storages["state"].records["HEAD"]["ready"]
        reader = asyncio.StreamReader()
        reader.feed_data(b"HTTP/1.1 204 No Content\r\n\r\n")
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        writer.write.side_effect = lambda data: messages.append((server_hostname, data))
        return reader, writer

    monkeypatch.setattr(sheets, "_get", get)
    lookup = AsyncMock(return_value=[address("93.184.216.34")])
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", lookup)
    monkeypatch.setattr(asyncio, "open_connection", connect)

    async def buyer(account):
        host = customers[f"{account}.example.test"] = PaidHost()
        host.cfg.user_id = account
        for resource in host.storages.values():
            resource.meta.user_id = account
        root = tmp_path / account
        start_run(host, "seed")
        seed = {
            "googleSheet": f"https://docs.google.com/spreadsheets/d/prior-{account}/edit#gid=9",
            "sheetRange": "A1:A2",
            "privateSheetIds": f"prior-{account}",
            "googleAccessToken": f"read-only-{account}",
            "history": {"scope": "contactList", "initialize": True},
            "batchId": "initial",
        }
        assert (await execute(host, root / "seed", seed))["delivered"] == 1
        host.storages["incoming"].rows = [
            {"email": f"{key}@example.test", "team": f"team-{account}"}
            for key in ("shared", "alpha", "beta", "known-alpha", "known-beta")
        ]
        # Stateful comparisons require a timestamped CRM export.
        crm = host.storages["crm"] = Storage("crm")
        crm.meta.user_id = account
        crm.meta.act_id = crm.meta.act_run_id = None
        crm.meta.modified_at = datetime.now(UTC)
        crm.rows = [{"email": f"known-{other[account]}@example.test"}]
        request: dict = deepcopy(EVENT)
        del request["datasetId"]  # Use the implicit callback's authorized dataset.
        request["payload"]["resource"]["userId"] = account
        request.update(
            crmDatasets=["crm"],
            exclusions=[{"id": "crm"}],
            webhook=True,
            webhookUrl=f"https://{account}.example.test/callback",
            webhookSecret=f"signing-{account}",
            preserveCustomFields=True,
        )
        start_run(host, "compare")
        result = await execute(host, root / "compare", request)
        assert result["status"] == "COMPLETE" and result["delivered"] == 3
        assert result["dispositions"]["crm"] == result["dispositions"]["history"] == 1
        assert host.counts == {"source-row": 5, "new-lead": 3}
        delivered = {row["email"]: row for row in host.storages["output"].rows}
        assert delivered.keys() == {
            "shared@example.test",
            f"{account}@example.test",
            f"known-{account}@example.test",
        }
        for row in delivered.values():
            assert row["customFields"]["one"][0]["fields"] == {"team": f"team-{account}"}
        for storage in host.storages.values():
            assert storage.meta.user_id == account and storage.meta.general_access == "RESTRICTED"
        totals = host.storages["totals"].rows
        assert {"metric": "Leads delivered", "value": "3"} in totals and "@" not in repr(totals)
        report = host.storages["report"].records
        assert result == report["SUMMARY"] and report["WEBHOOK"]["status"] == "SENT"

        start_run(host, "retry")
        replay = await execute(host, root / "retry", request)
        assert replay["status"] == "REPLAY" and not host.counts
        assert not host.storages["output"].rows and "WEBHOOK" not in host.storages["report"].records
        for name, block in host.storages["state"].records.items():
            if name.startswith("block-"):
                data = decompress(block)
                for marker in ("read-only-", "signing-", f"team-{other[account]}"):
                    assert marker.encode() not in data
        return delivered["shared@example.test"]["leadId"], report["WEBHOOK"]["id"]

    receipts = await asyncio.gather(*(buyer(account) for account in other))
    assert len({lead for lead, _ in receipts}) == len({event for _, event in receipts}) == 2
    assert len(messages) == lookup.await_count == 2
    for account, (_, event) in zip(other, receipts, strict=True):
        header, body = dict(messages)[f"{account}.example.test"].split(b"\r\n\r\n")
        assert header.startswith(b"POST /callback HTTP/1.1\r\n")
        assert f"Host: {account}.example.test".encode() in header
        signature = hmac.digest(f"signing-{account}".encode(), body, "sha256").hex()
        assert f"X-Lead-Audit-Signature: sha256={signature}".encode() in header
        assert f"Idempotency-Key: {event}".encode() in header
        assert json.loads(body) == {
            "event": "lead-audit.completed",
            "id": event,
            "action": "compare",
            "status": "COMPLETE",
            "runId": f"compare-{account}",
            "datasetId": f"output-compare-{account}",
            "keyValueStoreId": f"report-compare-{account}",
            "scanned": 5,
            "delivered": 3,
            "combinedSpendUsd": None,
            "combinedCostPerLeadUsd": None,
        }
    assert not any(marker in caplog.text for marker in ("@example.test", "read-only-", "signing-"))


@pytest.mark.parametrize("field", ["id", "user_id", "act_id", "act_run_id", "general_access"])
async def test_receipt_requires_current_report_ownership(tmp_path, monkeypatch, field):
    host = PaidHost()
    store = host.storages["report"]

    async def receiver(*args):
        assert store.records["SUMMARY"]["status"] == "COMPLETE"
        setattr(store.meta, field, "changed")
        return True

    post = AsyncMock(side_effect=receiver)
    monkeypatch.setattr(notifications, "_post", post)
    request = {
        "datasetId": "incoming",
        "webhook": True,
        "webhookUrl": "https://alpha.example.test/callback",
        "webhookSecret": "signing-alpha",
    }
    result = await execute(host, tmp_path, request)
    post.assert_awaited_once()
    assert getattr(store.meta, field) == "changed"
    assert result == store.records["SUMMARY"] and result["status"] == "COMPLETE"
    assert host.counts == {"source-row": 1, "new-lead": 1}
    assert host.storages["output"].writes == [1]
    assert "WEBHOOK" not in store.records
