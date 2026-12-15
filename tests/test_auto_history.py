"""Automatic cross-run history with real engine, synthetic run storage and no live writes."""

import asyncio
import json
import re
import zlib
from copy import deepcopy
from datetime import timedelta
from functools import partial
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from apify_client import ApifyClientAsync

from lead_audit import platform as sdk
from lead_audit.delivery import Ports, charges, digest, encoded
from tests.test_meter import PaidHost
from tests.test_paid_platform import execute
from tests.test_platform import NOW, Storage

PROJECT = {"datasetId": "incoming", "historyScope": "east-team"}


@pytest.fixture(autouse=True)
def no_pilot(monkeypatch):
    monkeypatch.delenv("LEAD_AUDIT_PRIVATE_STATE", raising=False)


async def test_persistent_compare_with_fresh_disks_and_paid_runs(tmp_path):
    host = PaidHost()
    history = host.storages["state"]
    queue = host.storages["queue"]
    for item in (history, queue):
        item.meta.act_id = item.meta.act_run_id = None
        item.meta.general_access = "FOLLOW_USER_SETTING"
    first = await execute(host, tmp_path / "one", PROJECT)
    assert first["batchId"] == "run"
    assert first["delivered"] == first["generation"] == 1
    assert first["charges"] == charges(1, 1)
    assert history.meta.name == queue.meta.name
    assert history.meta.general_access == queue.meta.general_access == "RESTRICTED"
    assert history.meta.name.startswith("lead-audit-private-")
    assert PROJECT["historyScope"] not in history.meta.name
    assert history.meta.name != "lead-audit-private-" + digest(encoded(["user", "analyzer"]))[:32]
    assert re.fullmatch("[a-z0-9-]{1,63}", history.meta.name)
    host.next_run("next")
    host.storages["incoming"].rows = [
        {"email": "A@example.test", "linkedin": "ada-card"},
        {"email": "new@example.test", "sensitiveNote": "private-input"},
    ]
    second = await execute(host, tmp_path / "two", dict(PROJECT, historyDays=180))
    assert second["batchId"] == "next"
    assert second["generation"] == 2
    assert second["dispositions"]["history"] == second["delivered"] == 1
    assert [row["email"] for row in host.storages["output"].rows] == ["new@example.test"]
    assert second["charges"] == charges(2, 1)
    host.next_run("third")
    host.storages["incoming"].rows = [{"linkedin": "ada-card"}]
    third = await execute(host, tmp_path / "three", PROJECT)
    assert third["status"] == "COMPLETE" and third["delivered"] == 0
    assert third["dispositions"]["history"] == 1
    assert third["charges"] == charges(1, 0)
    assert host.storages["output"].rows == []
    assert host.storages["report"].records["SUMMARY"] == third
    assert set(queue.requests) == {"generation-1", "generation-2", "generation-3"}
    head = history.records["HEAD"]
    assert head["ready"] and head["files"]
    assert all(path.startswith("history/") for path in head["files"])
    assert {k for keys in head["files"].values() for k in keys} == history.records.keys() - {"HEAD"}
    raw = json.dumps(head).encode() + b"".join(
        zlib.decompress(v) for k, v in history.records.items() if k != "HEAD"
    )
    for private in (b"@example.test", b"ada-card", b"east-team", b"private-input"):
        assert private not in raw


async def test_expiration_does_not_slide_on_suppression(tmp_path, monkeypatch):
    host = PaidHost()
    request = dict(PROJECT, historyDays=1)
    for i, hour in enumerate((0, 23, 24), start=1):
        host.next_run(f"run{i}")
        now = NOW + timedelta(hours=hour)
        monkeypatch.setattr(sdk, "Ports", partial(Ports, now=now))
        result = await execute(host, tmp_path / str(hour), request)
        assert result["delivered"] == int(hour != 23)
        assert result["dispositions"]["history"] == int(hour == 23)


@pytest.mark.parametrize(
    "options",
    [
        {"matchBy": ["linkedin", "email"]},
        {"smartMatching": "review"},
        {"entity": "company", "confirmEntity": True},
        {"historyDays": 2},
    ],
)
async def test_incompatible_rules_do_not_block_original_settings(tmp_path, options):
    host = PaidHost()
    await execute(host, tmp_path / "original", PROJECT)
    queue = host.storages["queue"]
    old = deepcopy(host.storages["state"].records)
    host.next_run("incompatible")
    with pytest.raises(ValueError, match="History settings changed"):
        await execute(host, tmp_path / "changed", dict(PROJECT, **options))
    assert host.storages["state"].records == old and len(queue.requests) == 1
    assert not host.counts and not host.storages["output"].writes
    host.next_run("originalAgain")
    result = await execute(
        host, tmp_path / "again", dict(PROJECT, matchBy=["email", "linkedin"], smartMatching="off")
    )
    assert result["dispositions"]["history"] == 1 and result["delivered"] == 0


@pytest.mark.parametrize(
    "options",
    [
        {"historyDays": 1},
        *[{"historyScope": value} for value in ("", " ", "../x", ".private", "a" * 65, 1, None)],
        *[dict(PROJECT, historyDays=value) for value in (0, 181, True, "1", 1.0, None)],
        *[dict(PROJECT, action=action) for action in ("demo", "stage", "purge", "finalize")],
        dict(PROJECT, history={"scope": "other"}),
        dict(PROJECT, batchId="fixed"),
        dict(PROJECT, group={"id": "daily"}),
        dict(PROJECT, upstreamRunId="untrusted"),
    ],
)
async def test_invalid_or_mixed_options_before_resource_access(tmp_path, options):
    host = PaidHost()
    with pytest.raises(ValueError):
        await execute(host, tmp_path, {"datasetId": "incoming", **options})
    assert not host.storages["incoming"].reads
    assert not hasattr(host.storages["state"].meta, "name")
    assert not host.calls


async def test_preview_and_default_leave_history_untouched(tmp_path, monkeypatch):
    host = PaidHost()
    monkeypatch.setattr(host, "key_value_stores", lambda: pytest.fail("Opened history"))
    preview = await execute(host, tmp_path / "preview", dict(PROJECT, action="preview"))
    assert preview["status"] == "PREVIEW" and not host.calls
    for key in ("first", "second"):
        host.next_run(key)
        result = await execute(host, tmp_path / key, {"datasetId": "incoming"})
        assert result["delivered"] == 1 and "generation" not in result


async def test_separate_projects_do_not_suppress_each_other(tmp_path, monkeypatch):
    host = PaidHost()
    names: dict[tuple[str, str], str] = {}

    def collection(prefix):
        async def get_or_create(*, name):
            key = names.setdefault((name, prefix), f"{prefix}{len(names)}")
            storage = host.storages.setdefault(key, Storage(key))
            storage.meta.name = name
            return await storage.get()

        return Obj(get_or_create=get_or_create)

    monkeypatch.setattr(host, "key_value_stores", lambda: collection("state"))
    monkeypatch.setattr(host, "request_queues", lambda: collection("queue"))
    for i, project in enumerate(("east", "west", "east")):
        host.next_run(f"run{i}")
        result = await execute(host, tmp_path / str(i), dict(PROJECT, historyScope=project))
        assert result["delivered"] == int(i < 2)
    assert len(names) == 4


@pytest.mark.parametrize("kind", ["store", "queue", "read", "foreign", "occupied", "wrongName"])
async def test_unsafe_or_denied_storage_never_falls_back_to_stateless(tmp_path, monkeypatch, kind):
    host = PaidHost()
    history, queue = host.storages["state"], host.storages["queue"]
    denied = AsyncMock(side_effect=PermissionError("private-value"))
    if kind == "store":
        monkeypatch.setattr(host, "key_value_stores", lambda: Obj(get_or_create=denied))
    elif kind == "queue":
        monkeypatch.setattr(host, "request_queues", lambda: Obj(get_or_create=denied))
    elif kind == "read":
        monkeypatch.setattr(history, "get_record", denied)
    elif kind == "foreign":
        queue.meta.user_id = "foreign"
    elif kind == "occupied":
        history.records["other"] = "private-value"
        history.meta.general_access = "FOLLOW_USER_SETTING"
    else:
        history.meta.name = "wrong-name"
    before = deepcopy(history.records)
    with pytest.raises((PermissionError, ValueError)):
        await execute(host, tmp_path, PROJECT)
    assert history.records == before and not queue.requests
    assert not host.calls and not host.storages["output"].rows
    summary = host.storages["report"].records["SUMMARY"]
    assert summary["status"] == "HELD" and "private-value" not in summary["message"]


@pytest.mark.parametrize("damage", ["missingHead", "block", "lock", "empty", "privacy", "binding"])
async def test_missing_state_cannot_implicitly_reinitialize(tmp_path, damage):
    host = PaidHost()
    await execute(host, tmp_path / "seed", PROJECT)
    host.next_run("other")
    store = host.storages["state"]
    head = store.records["HEAD"]
    if damage == "missingHead":
        del store.records["HEAD"]
    elif damage == "block":
        del store.records[next(k for k in store.records if k.startswith("block-"))]
    elif damage in {"lock", "empty"}:
        if damage == "empty":
            head["files"] = {}
        else:
            del head["files"][next(k for k in head["files"] if k.endswith(".lock"))]
        head["digest"] = digest(encoded(head["files"]))
    elif damage == "privacy":
        store.meta.general_access = "ANYONE_WITH_ID_CAN_READ"
    else:
        del head["binding"]
    before = deepcopy(store.records)
    with pytest.raises(ValueError):
        await execute(host, tmp_path / "loss", PROJECT)
    assert store.records == before and not host.counts and not host.storages["output"].rows


@pytest.mark.parametrize("existing", (False, True))
async def test_writer_held_through_publication(tmp_path, monkeypatch, existing):
    first, second = PaidHost(), PaidHost()
    if existing:
        await execute(first, tmp_path / "seed", PROJECT)
        first.next_run("again")
        first.storages["incoming"].rows = [{"email": "next@example.test"}]
    second.next_run("concurrent")
    for key in ("state", "queue"):
        second.storages[key] = first.storages[key]
    append = first.storages["output"].push_items
    publishing = asyncio.Event()
    release = asyncio.Event()

    async def pause(items):
        publishing.set()
        await release.wait()
        await append(items)

    monkeypatch.setattr(first.storages["output"], "push_items", pause)
    task = asyncio.create_task(execute(first, tmp_path / "first", PROJECT))
    try:
        await asyncio.wait_for(publishing.wait(), timeout=5)
        with pytest.raises(ValueError, match="Writer active"):
            await execute(second, tmp_path / "second", PROJECT)
        assert not second.counts and not second.storages["output"].writes
    finally:
        release.set()
        result = await task
    assert result["delivered"] == 1


@pytest.mark.parametrize("budget", ("0", "0.000010"))
async def test_safe_rejection_releases_scope_without_recording_local_effects(tmp_path, budget):
    host = PaidHost()
    with pytest.raises(ValueError, match="budget"):
        await execute(host, tmp_path / "cap", dict(PROJECT, maxChargeUsd=budget))
    assert not host.storages["output"].writes
    host.next_run("retry")
    result = await execute(host, tmp_path / "again", PROJECT)
    assert result["delivered"] == result["generation"] == 1


async def test_unconfirmed_append_cannot_redeliver(tmp_path, monkeypatch):
    host = PaidHost()
    publish = host.storages["output"].push_items

    async def lost(items):
        await publish(items)
        raise TimeoutError

    monkeypatch.setattr(host.storages["output"], "push_items", lost)
    with pytest.raises(TimeoutError):
        await execute(host, tmp_path / "lost", PROJECT)
    assert host.storages["report"].records["SUMMARY"]["status"] == "HELD"
    host.next_run("retry")
    with pytest.raises(ValueError, match="Writer active"):
        await execute(host, tmp_path / "retry", PROJECT)
    assert not host.counts and not host.storages["output"].writes


async def test_sdk_named_store_and_empty_queue_contract(monkeypatch):
    """Exercise SDK model validation, aliases and private named storage without network."""
    client = ApifyClientAsync(max_retries=0)
    name = "lead-audit-private-" + "a" * 32
    timestamp = NOW.isoformat()
    common = {
        "userId": "user",
        "name": name,
        "generalAccess": "RESTRICTED",
        "createdAt": timestamp,
        "modifiedAt": timestamp,
        "accessedAt": timestamp,
    }
    store = dict(common, id="state")
    queue = dict(
        common,
        id="queue",
        totalRequestCount=0,
        pendingRequestCount=0,
        handledRequestCount=0,
        hadMultipleClients=False,
        consoleUrl="https://console.apify.com/storage/request-queues/queue",
    )
    empty = {"items": [], "limit": 1}
    routes = {
        ("POST", "key-value-stores"): store,
        ("POST", "request-queues"): queue,
        ("GET", "request-queues/queue"): queue,
        ("GET", "key-value-stores/state/keys"): dict(empty, count=0, isTruncated=False),
        ("GET", "request-queues/queue/requests"): empty,
    }

    async def intercepted(**request):
        method, path = request["method"], request["url"].split("/v2/")[1]
        if method == "POST":
            assert request["params"]["name"] == name
        data = routes.pop((method, path))
        return Obj(json=lambda: {"data": data})

    monkeypatch.setattr(client.http_client, "call", intercepted)
    s = await client.key_value_stores().get_or_create(name=name)
    q = await client.request_queues().get_or_create(name=name)
    assert s.name == q.name == name and s.user_id == q.user_id == "user"
    assert s.act_id is s.act_run_id is q.act_id is q.act_run_id is None
    assert s.general_access == q.general_access == "RESTRICTED"
    await sdk._empty_history(client.key_value_store(s.id), client.request_queue(q.id))
    assert not routes


@pytest.mark.parametrize(
    "entity, row, options",
    [
        ("company", {"domain": "trading.example.test"}, {"confirmEntity": True}),
        ("location", {"placeId": "UniquePlace123"}, {"confirmEntity": True}),
        ("contact", {"customId": "Person-7654"}, {"matchBy": ["customId"]}),
    ],
)
async def test_project_uses_configured_identity(tmp_path, entity, row, options):
    host = PaidHost()
    host.storages["incoming"].rows = [row]
    request = dict(PROJECT, entity=entity, **options)
    seed = await execute(host, tmp_path / "seed", request)
    assert seed["delivered"] == 1
    host.next_run("repeat")
    repeat = await execute(host, tmp_path / "repeat", request)
    assert repeat["delivered"] == 0 and repeat["dispositions"]["history"] == 1


async def test_edited_inputs_deliver_previously_filtered_rows(tmp_path):
    host = PaidHost()
    request = {
        "historyScope": "filtered",
        "csvText": "email,name\nada@example.test,Ada\nlee@example.test,\n",
    }
    first = await execute(
        host, tmp_path / "seed", dict(request, filters=[{"field": "name", "op": "notEmpty"}])
    )
    assert first["dispositions"]["filtered"] == first["delivered"] == 1
    host.next_run("include")
    result = await execute(host, tmp_path / "include", request)
    assert result["dispositions"]["history"] == result["delivered"] == 1
    assert [row["email"] for row in host.storages["output"].rows] == ["lee@example.test"]


async def test_history_access_changed_after_scan_stops_before_append(tmp_path, monkeypatch):
    host = PaidHost()
    charge = host.charge

    async def revoke(event_name, **kw):
        receipt = await charge(event_name, **kw)
        host.storages["state"].meta.general_access = "ANYONE_WITH_ID_CAN_READ"
        return receipt

    monkeypatch.setattr(host, "charge", revoke)
    with pytest.raises(ValueError):
        await execute(host, tmp_path, PROJECT)
    assert not host.storages["output"].writes
    assert host.counts == {"source-row": 1}
    assert host.storages["report"].records["SUMMARY"]["status"] == "HELD"
    assert "HEAD" not in host.storages["state"].records


@pytest.mark.parametrize("issue", ("unknown", "lost"))
async def test_unconfirmed_scan_keeps_history_held(tmp_path, issue):
    host = PaidHost()
    host.issue = issue
    with pytest.raises(ValueError):
        await execute(host, tmp_path / "charge", PROJECT)
    assert host.storages["report"].records["SUMMARY"]["billingUncertain"]
    assert not host.storages["output"].writes
    host.issue = None
    host.next_run("retry")
    with pytest.raises(ValueError, match="Writer active"):
        await execute(host, tmp_path / "retry", PROJECT)
    assert not host.counts and not host.storages["output"].writes


async def test_budget_rejection_preserves_prior_history_and_scan_receipt(tmp_path):
    host = PaidHost()
    await execute(host, tmp_path / "first", PROJECT)
    before = deepcopy(host.storages["state"].records["HEAD"]["files"])
    host.next_run("short")
    host.storages["incoming"].rows.append({"email": "new@example.test"})
    with pytest.raises(ValueError, match="budget"):
        await execute(host, tmp_path / "cap", dict(PROJECT, maxChargeUsd="0.000020"))
    assert not host.storages["output"].writes
    records = host.storages["report"].records
    assert records["SUMMARY"]["confirmedCharges"] == charges(2, 0)
    assert records["BILLING-source-row-0"]["phase"] == "CONFIRMED"
    assert host.storages["state"].records["HEAD"]["files"] == before
    host.next_run("retry")
    result = await execute(host, tmp_path / "retry", PROJECT)
    assert result["delivered"] == result["dispositions"]["history"] == 1


@pytest.mark.parametrize("value", ("v" * 50_000, "€" * 20_000), ids=["export-limit", "csv-limit"])
async def test_rejected_export_after_scan_can_be_corrected(tmp_path, value):
    host = PaidHost()
    request = {"historyScope": "scope", "csvText": f"email,notes\nava@example.test,{value}\n"}
    oversized = {"columns": [{"field": "custom.notes", "as": str(i)} for i in range(90)]}
    with pytest.raises(ValueError, match="safe output size"):
        await execute(host, tmp_path / "large", dict(request, export=oversized))
    assert host.counts == {"source-row": 1}
    assert not host.storages["output"].writes
    host.next_run("corrected")
    result = await execute(host, tmp_path / "ok", dict(request, export={"columns": ["email"]}))
    assert result["delivered"] == 1 and result["dispositions"]["history"] == 0


async def test_changed_live_counts_block_history_release(tmp_path, monkeypatch):
    host = PaidHost()
    report = host.storages["report"]
    write = report.set_record

    async def drift(key, value, **kwargs):
        await write(key, value, **kwargs)
        if key == "BILLING-source-row-0" and report.records[key]["phase"] == "CONFIRMED":
            host.counts["source-row"] += 1

    monkeypatch.setattr(report, "set_record", drift)
    with pytest.raises(ValueError):
        await execute(host, tmp_path / "cap", dict(PROJECT, maxChargeUsd="0.000010"))
    assert report.records["SUMMARY"]["billingUncertain"]
    assert not host.storages["output"].writes
    host.next_run("retry")
    with pytest.raises(ValueError, match="Writer active"):
        await execute(host, tmp_path / "retry", PROJECT)
    assert not host.counts and not host.storages["output"].writes
