"""Synthetic platform contract tests. No credentials, remote calls or charges."""

import json
import os
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace as Obj

import pytest

from lead_audit import platform as sdk

EVENT = {
    "action": "compare",
    "datasetId": "incoming",
    "suppliers": [{"id": "one", "label": "Supplier 1"}],
    "history": {"scope": "contactList"},
    "payload": {
        "eventType": "ACTOR.RUN.SUCCEEDED",
        "eventData": {"actorId": "source", "actorRunId": "production"},
        "resource": {
            "actId": "source",
            "id": "production",
            "defaultDatasetId": "incoming",
            "finishedAt": "2026-12-11T23:59:58-05:00",
            "status": "SUCCEEDED",
        },
    },
}


def test_success_and_fallback_are_stable():
    copy = deepcopy(EVENT)
    expected = sdk.normalize_event(copy, "analyzer")
    assert copy == EVENT
    assert expected["datasetId"] == "incoming"
    assert expected["upstreamRunId"] == "production"
    assert expected["finishedAt"] == "2026-12-12T04:59:58+00:00"
    assert "payload" not in expected
    del copy["datasetId"]
    assert sdk.normalize_event(copy, "analyzer") == expected
    copy["suppliers"][0]["id"] = "two"
    assert sdk.normalize_event(copy, "analyzer")["batchId"] != expected["batchId"]


@pytest.mark.parametrize(
    "path,value",
    [
        ("payload.eventType", "ACTOR.RUN.ABORTED"),
        ("payload.resource.status", "FAILED"),
        ("payload.resource.actId", "analyzer"),
        ("payload.eventData.actorRunId", "conflict"),
        ("payload.resource.finishedAt", "2026-12-11"),
        ("payload.resource.defaultDatasetId", "different"),
        ("payload", None),
        ("datasetId", ""),
        ("history", None),
        ("history.initialize", True),
        ("action", "purge"),
        ("sourceDatasets", ["other"]),
        ("suppliers", [{"id": "a"}, {"id": "b"}]),
        ("suppliers", [{"id": "a", "sources": [{"id": "other"}]}]),
    ],
)
def test_unsafe_events(path, value):
    raw = deepcopy(EVENT)
    node = raw
    *path, key = path.split(".")
    for field in path:
        node = node[field]
    node[key] = value
    with pytest.raises(ValueError):
        sdk.normalize_event(raw, "analyzer")


def test_metadata():
    base = Path(".actor")
    actor = json.loads((base / "actor.json").read_text())
    assert actor["actorSpecification"] == 1
    schema = json.loads((base / actor["input"]).read_text())
    for key in ("datasetId", "sourceDatasets", "sourceStores", "crmDatasets", "crmStores"):
        item = schema["properties"][key]
        assert item["type"] == ("string" if key == "datasetId" else "array")
        assert item["resourceType"] == ("keyValueStore" if key.endswith("Stores") else "dataset")
        assert item["resourcePermissions"] == ["READ"]
        assert item["editor"] == "resourcePicker"
    datasets = actor["storages"]["datasets"]
    assert "dataset" not in actor["storages"]
    assert datasets["overview"]["views"]["totals"]["display"]["component"] == "table"
    views = json.loads((base / datasets["default"]).read_text())["views"]
    assert "leadId" in views["clean"]["transformation"]["fields"]
    outputs = json.loads((base / actor["output"]).read_text())["properties"]
    assert next(iter(outputs)) == "overview"
    assert outputs["overview"]["template"] == "{{storages.datasets.overview.apiUrl}}/items"
    assert outputs["summary"]["template"].endswith("/records/SUMMARY")
    assert outputs["dataset"]["template"].endswith("/items")


NOW = datetime(2026, 12, 11, tzinfo=UTC)


class Storage:
    def __init__(self, id="incoming"):
        self.id = id
        self.meta = Obj(
            id=id,
            user_id="user",
            act_id="analyzer",
            act_run_id="run",
            created_at=NOW,
            modified_at=NOW,
            general_access="RESTRICTED",
        )
        self.records = {}
        self.requests = {}
        self.rows = []
        self.reads = []
        self.writes = []

    async def get(self):
        return Obj(
            **vars(self.meta),
            item_count=len(self.rows),
            total_request_count=len(self.requests),
            pending_request_count=len(self.requests),
            handled_request_count=0,
        )

    async def update(self, *, general_access):
        self.meta.general_access = general_access
        return await self.get()

    async def list_items(self, *, offset, limit, **opts):
        assert 0 < limit <= 2000
        self.reads.append((offset, limit))
        items = self.rows[offset : offset + limit]
        return Obj(offset=offset, total=len(self.rows), count=len(items), items=items)

    async def push_items(self, items):
        assert isinstance(items, str)
        assert len(items.encode()) < 4_000_000
        page = json.loads(items)
        assert 0 < len(page) <= 1000
        self.writes.append(len(page))
        self.rows.extend(page)

    async def add_request(self, request):
        key = request["unique_key"]
        exists = key in self.requests
        self.requests.setdefault(key, Obj(**request))
        return Obj(request_id=key, was_already_present=exists)

    async def get_request(self, id):
        return self.requests[id]

    async def list_requests(self, *, limit):
        items = list(self.requests.values())[:limit]
        return Obj(items=items, next_cursor="more" if len(self.requests) > limit else None)

    async def list_keys(self, *, limit):
        items = [Obj(key=k) for k in list(self.records)[:limit]]
        return Obj(count=len(items), items=items, is_truncated=len(self.records) > limit)

    async def get_record(self, key):
        value = self.records.get(key)
        return None if value is None else {"value": value}

    async def get_record_as_bytes(self, key):
        return await self.get_record(key)

    async def set_record(self, key, value, **kwargs):
        if kwargs.get("content_type", "").startswith("application/json"):
            value = json.loads(value)
        self.records[key] = value

    async def delete_record(self, key):
        del self.records[key]

    @asynccontextmanager
    async def stream_record(self, key):
        async def chunks():
            value = self.records[key]
            yield value[:4]
            yield value[4:]

        if key not in self.records:
            yield None
        else:
            yield {"value": Obj(aiter_bytes=chunks, headers={})}


async def test_selected_dataset_is_paged_and_fixed(tmp_path):
    dataset = Storage()
    dataset.rows = [{"email": str(i)} for i in range(4001)]
    path = tmp_path / "in.jsonl"
    await sdk.download_dataset(dataset, path, preview=False)
    assert len(dataset.reads) >= 3
    assert len(path.read_bytes().splitlines()) == 4001
    dataset.reads.clear()
    await sdk.download_dataset(dataset, path, preview=True)
    assert dataset.reads == [(4001, 1), (0, 100)]
    assert len(path.read_bytes().splitlines()) == 100

    original = dataset.list_items

    async def changed(**kwargs):
        page = await original(**kwargs)
        dataset.rows.append({})
        return page

    dataset.list_items = changed
    with pytest.raises(ValueError):
        await sdk.download_dataset(dataset, path, preview=False)


async def test_missing_page_or_resource_is_not_empty(tmp_path):
    dataset = Storage()
    dataset.rows = [{"sensitive": True}]

    async def missing(**kwargs):
        return Obj(items=[], total=1, count=0, offset=0)

    dataset.list_items = missing
    with pytest.raises(ValueError):
        await sdk.download_dataset(dataset, tmp_path / "in", preview=False)
    with pytest.raises(ValueError):
        await sdk.download_csv(dataset, "gone", tmp_path / "in")
    dataset.records["list.csv"] = b"email\na@example.test\n"
    await sdk.download_csv(dataset, "list.csv", tmp_path / "in")
    assert (tmp_path / "in").read_bytes() == dataset.records["list.csv"]
    assert (tmp_path / "in").stat().st_mtime == NOW.timestamp()


async def test_publish_limits_verify_actual_tail(tmp_path):
    dataset = Storage()
    path = tmp_path / "dataset.jsonl"
    record = json.dumps({"leadId": "x", "value": "€" * 1800}, ensure_ascii=False) + "\n"
    path.write_text(record * 1001)
    await sdk.publish_rows(dataset, path, 1001)
    assert len(dataset.rows) == 1001
    assert len(dataset.writes) >= 2
    assert dataset.reads
    with pytest.raises(ValueError):
        await sdk.publish_rows(dataset, path, 1001)
    assert len(dataset.rows) == 1001
    path.write_text(json.dumps({"x": "a" * 4_000_000}) + "\n")
    with pytest.raises(ValueError):
        await sdk.publish_rows(Storage(), path, 1)


async def test_lost_append_ack_is_held(tmp_path):
    dataset = Storage()
    path = tmp_path / "dataset.jsonl"
    path.write_text('{"leadId":"one"}\n')
    push = dataset.push_items

    async def lost(items):
        await push(items)
        raise TimeoutError

    dataset.push_items = lost
    with pytest.raises((TimeoutError, ValueError)):
        await sdk.publish_rows(dataset, path, 1)
    assert len(dataset.rows) == 1


async def test_remote_generation_claim_roundtrip_and_sweep(tmp_path):
    state, queue = Storage("state"), Storage("queue")
    first = await sdk.Generation.claim(state, queue, "run")
    with pytest.raises(ValueError):
        await sdk.Generation.claim(state, queue, "run2")
    root = tmp_path / "state"
    root.mkdir()
    (root / "windows").mkdir()
    path = root / "windows" / "stage.jsonl"
    payload = os.urandom(4_100_000)
    path.write_bytes(payload)
    await first.commit(root)
    remote_chunks = {k for k, v in state.records.items() if isinstance(v, bytes)}
    assert len(remote_chunks) >= 2
    assert all(len(state.records[k]) < 4_000_000 for k in remote_chunks)
    second = await sdk.Generation.claim(state, queue, "run2")
    restored = tmp_path / "other"
    await second.restore(restored)
    assert (restored / "windows" / "stage.jsonl").read_bytes() == payload
    (restored / "windows" / "stage.jsonl").unlink()
    await second.commit(restored)
    assert remote_chunks.isdisjoint(state.records)
    with pytest.raises(ValueError):
        await first.commit(root)


async def test_restricted_generation_guard(tmp_path):
    state, queue = Storage("state"), Storage("queue")
    first = await sdk.Generation.claim(state, queue, "run")
    queue.meta.general_access = "ANYONE_WITH_ID_CAN_READ"
    with pytest.raises(ValueError):
        await first.commit(tmp_path)
    assert not state.records


class Host:
    """Mimic only the Apify methods used by the adapter."""

    def __init__(self):
        self.cfg = Obj(
            user_id="user",
            actor_id="analyzer",
            actor_run_id="run",
            is_at_home=True,
            actor_permission_level="LIMITED_PERMISSIONS",
            actor_pricing_info=None,
            default_dataset_id="output",
            default_key_value_store_id="report",
            default_request_queue_id="runlock",
            max_total_charge_usd=None,
        )
        self.storages = {
            name: Storage(name)
            for name in ("incoming", "output", "report", "state", "runlock", "queue")
        }
        self.storages["incoming"].rows = [{"email": "a@example.test"}]
        self.storages["incoming"].meta.act_id = "source"
        self.storages["incoming"].meta.act_run_id = "production"

    def dataset(self, id):
        return self.storages[id]

    def run(self, run_id):
        async def read():
            return Obj(
                id=run_id,
                user_id=self.cfg.user_id,
                act_id=self.cfg.actor_id,
                default_dataset_id=self.cfg.default_dataset_id,
                default_key_value_store_id=self.cfg.default_key_value_store_id,
                default_request_queue_id=self.cfg.default_request_queue_id,
                general_access="RESTRICTED",
                status="RUNNING",
                standby=None,
                pricing_info=self.cfg.actor_pricing_info,
                charged_event_counts={},
            )

        return Obj(get=read)

    key_value_store = request_queue = dataset

    def key_value_stores(self):
        async def get_or_create(*, name):
            vars(self.storages["state"].meta).setdefault("name", name)
            return await self.storages["state"].get()

        return Obj(get_or_create=get_or_create)

    def request_queues(self):
        async def get_or_create(*, name):
            vars(self.storages["queue"].meta).setdefault("name", name)
            return await self.storages["queue"].get()

        return Obj(get_or_create=get_or_create)

    def next_run(self, id):
        self.cfg.actor_run_id = id
        for key in ("output", "report", "runlock"):
            self.storages[key] = Storage(key)
            self.storages[key].meta.act_run_id = id


async def test_sdk_dispatch_disabled_state_and_billing(tmp_path, monkeypatch):
    host = Host()
    monkeypatch.delenv("LEAD_AUDIT_PRIVATE_STATE", raising=False)
    with pytest.raises(ValueError):
        await sdk.execute(host, host.cfg, EVENT, tmp_path)
    assert not host.storages["incoming"].reads
    assert not host.storages["output"].rows
    host.cfg.actor_pricing_info = Obj(pricing_model="PAY_PER_EVENT")
    with pytest.raises(ValueError):
        await sdk.execute(host, host.cfg, {"datasetId": "incoming"}, tmp_path)
    assert not host.storages["incoming"].reads


async def test_missing_input_cannot_fall_back_to_an_empty_list(tmp_path, monkeypatch):
    host = Host()
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    event = deepcopy(EVENT)
    del event["datasetId"]

    async def denied():
        return None

    host.storages["incoming"].get = denied
    with pytest.raises(ValueError):
        await sdk.execute(host, host.cfg, event, tmp_path)
    assert not host.storages["output"].rows
    assert host.storages["report"].records["SUMMARY"]["status"] in {"HELD", "INCOMPLETE"}


async def test_private_adapter_delivers_replays_and_holds_restarts(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    host = Host()
    host.storages["incoming"].rows = []
    seed = {
        "action": "compare",
        "datasetId": "incoming",
        "history": {"scope": "contactList", "initialize": True},
        "batchId": "initial",
    }
    await sdk.execute(host, host.cfg, seed, tmp_path / "first")
    host.next_run("second")
    host.storages["incoming"].rows = [{"email": "a@example.test"}]
    result = await sdk.execute(host, host.cfg, EVENT, tmp_path / "second")
    assert result["status"] == "COMPLETE" and result["delivered"] == 1
    assert host.storages["output"].rows[0]["email"] == "a@example.test"
    assert host.storages["report"].records["SUMMARY"] == result
    assert "SUPPLIERS.csv" in host.storages["report"].records
    assert "dataset.jsonl" not in host.storages["report"].records
    with pytest.raises(ValueError):
        await sdk.execute(host, host.cfg, EVENT, tmp_path / "migration")
    assert len(host.storages["output"].rows) == 1
    host.next_run("third")
    replay = await sdk.execute(host, host.cfg, EVENT, tmp_path / "third")
    assert replay["status"] == "REPLAY"
    assert host.storages["output"].rows == []


@pytest.fixture
def named_history(monkeypatch):
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    host = Host()
    for key in ("state", "queue"):
        host.storages[key].meta.act_id = host.storages[key].meta.act_run_id = None
    seed = {
        "datasetId": "incoming",
        "batchId": "seed",
        "history": {"scope": "contactList", "initialize": True},
    }
    return host, seed


@pytest.mark.parametrize(
    "access,attributed",
    [("RESTRICTED", None), ("FOLLOW_USER_SETTING", None), ("RESTRICTED", "state")],
)
async def test_named_history_without_creator_ids(tmp_path, named_history, access, attributed):
    host, seed = named_history
    state, queue = host.storages["state"], host.storages["queue"]
    if attributed:
        host.storages[attributed].meta.act_id = host.cfg.actor_id
    state.meta.general_access = queue.meta.general_access = access
    result = await sdk.execute(host, host.cfg, seed, tmp_path / "seed")
    assert result["delivered"] == 1
    assert state.meta.general_access == queue.meta.general_access == "RESTRICTED"
    assert state.meta.name == queue.meta.name and state.meta.name.startswith("lead-audit-private-")
    assert "generation-1" in queue.requests
    host.next_run("second")
    host.storages["incoming"].rows.append({"email": "new@example.test"})
    result = await sdk.execute(host, host.cfg, EVENT, tmp_path / "second")
    assert result["dispositions"]["history"] == result["delivered"] == 1
    assert host.storages["output"].rows[0]["email"] == "new@example.test"
    host.next_run("third")
    replay = await sdk.execute(host, host.cfg, EVENT, tmp_path / "third")
    assert replay["status"] == "REPLAY" and not host.storages["output"].rows


@pytest.mark.parametrize(
    "problem",
    [
        "owner",
        "name",
        "actor",
        "runOnly",
        "noInit",
        "existing",
        "claim",
        "other",
        "shared",
        "legacy",
        "copied",
        "default",
    ],
)
async def test_unsafe_named_history_is_held(tmp_path, named_history, problem):
    host, seed = named_history
    state, queue = host.storages["state"], host.storages["queue"]
    if problem == "owner":
        state.meta.user_id = "another-user"
    elif problem == "name":
        queue.meta.name = "lead-audit-private-wrong"
    elif problem == "actor":
        queue.meta.act_id = "another-actor"
    elif problem == "runOnly":
        queue.meta.act_run_id = "unattributed-run"
    elif problem == "noInit":
        del seed["history"]["initialize"]
    elif problem == "existing":
        state.records["unrelated"] = b"preserve"
    elif problem in {"claim", "other"}:
        key = "generation-1" if problem == "claim" else "unrelated"
        queue.requests[key] = Obj(payload="another-writer")
    elif problem in {"shared", "legacy", "copied"}:
        await sdk.execute(host, host.cfg, seed, tmp_path / "seed")
        host.next_run("second")
        if problem == "shared":
            state.meta.general_access = "ANYONE_WITH_ID_CAN_READ"
        elif problem == "legacy":
            del state.records["HEAD"]["binding"]
        else:
            # A valid copy of an existing HEAD cannot authorize a different store.
            state.id = state.meta.id = "replacement"
            host.storages[state.id] = state
    else:
        host.storages["output"].meta.act_id = None
    before = deepcopy((state.records, queue.requests, state.meta.general_access))
    with pytest.raises(ValueError):
        await sdk.execute(host, host.cfg, seed, tmp_path / "held")
    assert not host.storages["output"].rows
    assert (state.records, queue.requests, state.meta.general_access) == before


async def test_preview_uses_true_count_and_does_not_store_state(tmp_path):
    host = Host()
    host.storages["incoming"].rows = [{"email": f"x{i}@example.test"} for i in range(263)]
    result = await sdk.execute(
        host, host.cfg, {"action": "preview", "datasetId": "incoming"}, tmp_path
    )
    assert result["status"] == "PREVIEW"
    assert result["supplierRows"] == 263
    assert host.storages["incoming"].reads == [(263, 1), (0, 100)]
    assert not host.storages["state"].records
    assert not host.storages["output"].rows
    assert "@example.test" not in json.dumps(result)


async def test_state_rejects_modified_chunk_and_private_permissions(tmp_path):
    state, queue = Storage("state"), Storage("queue")
    first = await sdk.Generation.claim(state, queue, "run")
    root = tmp_path / "state"
    root.mkdir()
    (root / "history").mkdir()
    (root / "history" / "secret").write_bytes(b"synthetic key")
    await first.commit(root)
    second = await sdk.Generation.claim(state, queue, "run2")
    target = tmp_path / "target"
    await second.restore(target)
    assert (target / "history" / "secret").stat().st_mode & 0o077 == 0
    key = next(k for k in state.records if k.startswith("block-"))
    state.records[key] = b"tampered"
    with pytest.raises(ValueError):
        await second.restore(tmp_path / "broken")


async def test_incomplete_publication_does_not_unlock_generation(tmp_path):
    state, queue = Storage("state"), Storage("queue")
    first = await sdk.Generation.claim(state, queue, "run")

    async def failed():
        raise TimeoutError

    with pytest.raises(TimeoutError):
        await first.commit(tmp_path, failed)
    assert state.records["HEAD"]["ready"] is False
    with pytest.raises(ValueError):
        await sdk.Generation.claim(state, queue, "run2")


async def test_grouped_sdk_restores_to_fresh_disk(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    host = Host()
    host.storages["secondSource"] = Storage("secondSource")
    host.storages["secondSource"].rows = [{"email": "b@example.test"}]
    group = {"id": "daily", "expected": ["one", "two"], "firstWindow": "2026-12-12"}
    common = {"group": group, "history": {"scope": "t1"}}
    incoming = {
        "action": "stage",
        "history": {"scope": "t1", "initialize": True},
        "group": {**group, "window": "2026-12-12"},
        "suppliers": [{"id": "two"}],
        "batchId": "manual",
        "datasetId": "secondSource",
    }
    callbacks = [incoming, {**EVENT, **common, "action": "stage"}, {**common, "action": "finalize"}]
    for index, request in enumerate(callbacks):
        host.next_run(f"run{index}")
        result = await sdk.execute(host, host.cfg, request, tmp_path / f"run{index}")
        if index < 2:
            assert result["status"] == "STAGED"
            assert not host.storages["output"].rows
            assert set(host.storages["report"].records) == {"SUMMARY"}
    assert result["status"] == "COMPLETE" and result["delivered"] == 2
    assert result["charges"]["source-row"] == 0
    assert result["combinedCharges"]["source-row"] == 2


async def test_access_denied_or_changed_before_read(tmp_path):
    host = Host()
    host.storages["report"].meta.user_id = "foreign"
    with pytest.raises(ValueError):
        await sdk.execute(host, host.cfg, {"datasetId": "incoming"}, tmp_path)
    assert not host.storages["incoming"].reads
    assert not host.storages["report"].records


@pytest.mark.parametrize("persistent", [False, True])
async def test_dataset_changed_during_comparison_is_rejected(tmp_path, monkeypatch, persistent):
    from lead_audit import app

    host = Host()
    original = app.run

    async def changed(*args, **kwargs):
        result = await original(*args, **kwargs)
        host.storages["incoming"].rows.append({"email": "late@example.test"})
        return result

    monkeypatch.setattr(app, "run", changed)
    raw: dict = {"datasetId": "incoming"}
    if persistent:
        monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
        raw.update(batchId="one", history={"scope": "first", "initialize": True})
    with pytest.raises(ValueError):
        await sdk.execute(host, host.cfg, raw, tmp_path / "attempt")
    assert not host.storages["output"].rows
    assert set(host.storages["report"].records) == {"SUMMARY"}
    if persistent:
        monkeypatch.setattr(app, "run", original)
        host.next_run("unrelated")
        raw.update(history={"scope": "independent", "initialize": True})
        result = await sdk.execute(host, host.cfg, raw, tmp_path / "unrelated")
        assert result["status"] == "COMPLETE" and result["delivered"] == 2


async def test_sdk_uses_an_authorized_implicit_reference(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    host = Host()
    request = deepcopy(EVENT)
    del request["datasetId"]
    seed = {
        "datasetId": "incoming",
        "history": {"scope": "contactList", "initialize": True},
        "batchId": "init",
    }
    await sdk.execute(host, host.cfg, seed, tmp_path / "seed")
    host.next_run("callback")
    result = await sdk.execute(host, host.cfg, request, tmp_path / "callback")
    assert result["status"] == "COMPLETE" and result["delivered"] == 0
    assert not host.storages["output"].rows


@pytest.mark.parametrize("seeded", [False, True])
async def test_budget_rejection_retains_prior_head_and_releases_writer(
    tmp_path, monkeypatch, seeded
):
    host = Host()
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    seed = {
        "datasetId": "incoming",
        "batchId": "one",
        "history": {"scope": "seed", "initialize": True},
    }
    if seeded:
        await sdk.execute(host, host.cfg, seed, tmp_path / "seed")
        host.next_run("failed")
    records = host.storages["state"].records
    old_files = deepcopy(records.get("HEAD", {}).get("files", {}))
    rejected = {**seed, "history": {"scope": "failed", "initialize": True}, "maxChargeUsd": "0"}
    with pytest.raises(ValueError, match="budget"):
        await sdk.execute(host, host.cfg, rejected, tmp_path / "failed")
    assert not host.storages["output"].rows
    assert records["HEAD"]["ready"] and records["HEAD"]["files"] == old_files
    host.next_run("retry")
    result = await sdk.execute(host, host.cfg, seed, tmp_path / "next")
    assert result["status"] == ("REPLAY" if seeded else "COMPLETE")


async def test_lost_remote_ack_never_releases_writer(tmp_path, monkeypatch):
    host = Host()
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    seed = {
        "datasetId": "incoming",
        "batchId": "one",
        "history": {"scope": "seed", "initialize": True},
    }
    output = host.storages["output"]
    push = output.push_items

    async def lost(items):
        await push(items)
        raise ValueError("acknowledgment lost")

    output.push_items = lost
    with pytest.raises(ValueError, match="acknowledgment lost"):
        await sdk.execute(host, host.cfg, seed, tmp_path / "seed")
    assert len(output.rows) == 1
    host.next_run("retry")
    with pytest.raises(ValueError, match="Writer active"):
        await sdk.execute(host, host.cfg, seed, tmp_path / "retry")


async def test_pinned_sdk_serializes_claim_keys_without_network(monkeypatch):
    from apify import Actor, Configuration

    monkeypatch.setenv("ACTOR_PERMISSION_LEVEL", "LIMITED_PERMISSIONS")
    configuration = Configuration()
    assert configuration.actor_permission_level == "LIMITED_PERMISSIONS"
    client = Actor(configuration=configuration).new_client(max_retries=0)
    registered = {}

    async def intercepted(**kwargs):
        if kwargs["method"] == "POST":
            registered.update(kwargs["json"])
            response = {"requestId": "id", "wasAlreadyHandled": False, "wasAlreadyPresent": False}
        else:
            response = {"id": "id", **registered}
        body = {"data": response}
        return Obj(json=lambda: body, content=json.dumps(body).encode())

    monkeypatch.setattr(client.http_client, "call", intercepted)
    queue = client.request_queue("synthetic")
    result = await queue.add_request(
        {"unique_key": "generation-1", "url": "https://claim.invalid/", "payload": "nonce"}
    )
    assert registered["uniqueKey"] == "generation-1"
    owner = await queue.get_request(result.request_id)
    assert owner.unique_key == "generation-1" and owner.payload == "nonce"
