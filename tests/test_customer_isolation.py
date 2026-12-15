"""Local synthetic account and resource boundary tests for the Apify adapter."""

from copy import deepcopy
from unittest.mock import AsyncMock, Mock
from zlib import decompress

import pytest

from lead_audit import app
from lead_audit import platform as sdk
from lead_audit.delivery import Ports
from tests.test_platform import EVENT, Host


async def test_sdk_resource_metadata_for_customer_upload(tmp_path):
    from apify_client._models import DatasetResource

    stamp = "2026-12-14T00:00:00.000Z"
    meta = DatasetResource.model_validate(
        {
            "id": "uploaded",
            "userId": "customer",
            "createdAt": stamp,
            "modifiedAt": stamp,
            "accessedAt": stamp,
            "generalAccess": "RESTRICTED",
            "itemCount": 0,
            "cleanItemCount": 0,
            "consoleUrl": "https://console.apify.com/storage/datasets/uploaded",
        }
    )
    dataset = Mock(get=AsyncMock(return_value=meta))
    dataset.list_items = AsyncMock(return_value=Mock(offset=0, total=0, count=0, items=[]))
    version = await sdk.download_dataset(
        dataset,
        tmp_path / "selected.jsonl",
        preview=True,
        ports=Ports(tmp_path, {}, account="customer"),
        expected_id="uploaded",
    )
    assert version.count == 0
    dataset.get.return_value = None
    with pytest.raises(ValueError):
        await version.verify()


def selection(role, kind):
    ref = {"id": "incoming" if kind == "Datasets" else "incoming/contacts.csv"}
    raw = {role + kind: ["incoming"]}
    if role == "crm":
        raw.update(csvText="email\ncustomer@example.test\n", exclusions=[ref])
    else:
        raw.update(suppliers=[{"id": "north", "sources": [ref]}])
    return raw


@pytest.mark.parametrize("role", ["source", "crm"])
@pytest.mark.parametrize("kind", ["Datasets", "Stores"])
async def test_selected_upload_works_only_in_the_requested_role(tmp_path, role, kind):
    host = Host()
    source = host.storages["incoming"]
    source.meta.act_id = source.meta.act_run_id = None
    source.rows = [{"email": "customer@example.test"}]
    source.records["contacts.csv"] = b"email\ncustomer@example.test\n"
    result = await sdk.execute(host, host.cfg, selection(role, kind), tmp_path)
    assert result["status"] == "COMPLETE"
    assert result["delivered"] == int(role == "source")
    assert result["dispositions"]["crm"] == int(role == "crm")
    assert not list(tmp_path.glob("*.csv"))
    assert not list(tmp_path.glob("*.jsonl"))


@pytest.mark.parametrize("role", ["source", "crm"])
@pytest.mark.parametrize("kind", ["Datasets", "Stores"])
@pytest.mark.parametrize(
    "change",
    [
        {"id": "redirect"},
        {"name": "lead-audit-private-other"},
        {"act_run_id": "run"},
    ],
)
async def test_untrusted_resource_never_read(tmp_path, role, kind, change):
    host = Host()
    source = host.storages["incoming"]
    vars(source.meta).update(change)
    source.stream_record = Mock(side_effect=AssertionError("read unauthorized CSV"))
    source.list_items = Mock(side_effect=AssertionError("read unauthorized dataset"))
    with pytest.raises(ValueError):
        await sdk.execute(host, host.cfg, selection(role, kind), tmp_path)
    assert not host.storages["output"].rows
    assert "foreign" not in str(host.storages["report"].records)
    assert not list(tmp_path.glob("*.csv"))
    assert not list(tmp_path.glob("*.jsonl"))


async def test_previous_run_store_cannot_supply_input(tmp_path):
    host = Host()
    source = host.storages["incoming"]
    source.meta.act_id = host.cfg.actor_id
    source.stream_record = Mock(side_effect=AssertionError("read internal state"))
    with pytest.raises(ValueError):
        await sdk.execute(host, host.cfg, selection("source", "Stores"), tmp_path)


@pytest.mark.parametrize("kind", ["Datasets", "Stores"])
@pytest.mark.parametrize("role", ["source", "crm"])
async def test_reference_without_read_selection_cannot_be_opened(tmp_path, kind, role):
    host = Host()
    raw = selection(role, kind)
    del raw[role + kind]
    host.storages["incoming"].get = Mock(side_effect=AssertionError("no READ selection"))
    with pytest.raises(ValueError, match="READ permission"):
        await sdk.execute(host, host.cfg, raw, tmp_path)


async def test_access_change_stops_reading_later_pages(tmp_path):
    host = Host()
    source = host.storages["incoming"]
    source.rows *= 2001
    list_items = source.list_items

    async def revoked(**kwargs):
        page = await list_items(**kwargs)
        if kwargs["offset"] == 0:
            source.get = AsyncMock(return_value=None)
        return page

    source.list_items = revoked
    with pytest.raises(ValueError):
        await sdk.execute(host, host.cfg, {"datasetId": "incoming"}, tmp_path)
    assert source.reads == [(2001, 1), (0, 2000)]
    assert not list(tmp_path.glob("*.jsonl"))


@pytest.mark.parametrize("change", ["id", "user_id", "act_id", "act_run_id"])
async def test_recheck_run_ownership_when_restricting_access(tmp_path, change):
    host = Host()
    output = host.storages["output"]
    output.meta.general_access = "FOLLOW_USER_SETTING"
    update = output.update

    async def redirected(**kwargs):
        setattr(output.meta, change, "foreign")
        return await update(**kwargs)

    output.update = redirected
    ports = Ports(tmp_path, {}, account="user", actor_id="analyzer", run_id="run")
    with pytest.raises(ValueError):
        await sdk._secure_run(output, ports, expected_id="output")


@pytest.mark.parametrize("kind", ["Datasets", "Stores"])
@pytest.mark.parametrize(
    "change",
    [
        {"act_id": "other-actor"},
        {"act_run_id": "other-run"},
        {"name": "lead-audit-private-other"},
    ],
)
async def test_changed_source_or_crm_blocks_release(tmp_path, monkeypatch, kind, change):
    host = Host()
    source = host.storages["incoming"]
    source.records["contacts.csv"] = b"email\nbea@example.test\n"
    run = app.run

    async def changed(*args, **kwargs):
        result = await run(*args, **kwargs)
        vars(source.meta).update(change)
        return result

    monkeypatch.setattr(app, "run", changed)
    role = "source" if kind == "Datasets" else "crm"
    with pytest.raises(ValueError):
        await sdk.execute(host, host.cfg, selection(role, kind), tmp_path)
    assert vars(source.meta).items() >= change.items()
    assert not host.storages["output"].rows
    assert set(host.storages["report"].records) == {"SUMMARY"}
    assert host.storages["report"].records["SUMMARY"]["status"] == "HELD"
    assert not list(tmp_path.glob("*.csv"))
    assert not list(tmp_path.glob("*.jsonl"))


@pytest.mark.parametrize("change", ["actor", "owner", "run", "event-owner", "payload-owner"])
async def test_callback_must_match_authorized_source(tmp_path, monkeypatch, change):
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    host = Host()
    request = deepcopy(EVENT)
    del request["datasetId"]
    source = host.storages["incoming"]
    if change == "actor":
        source.meta.act_id = "unrelated"
    elif change == "run":
        source.meta.act_run_id = "unrelated"
    elif change == "owner":
        request["payload"]["resource"]["userId"] = "foreign"
    elif change == "event-owner":
        request["payload"]["eventData"]["userId"] = "foreign"
    else:
        request["payload"]["userId"] = "foreign"
    with pytest.raises(ValueError):
        await sdk.execute(host, host.cfg, request, tmp_path)
    assert not source.reads
    assert not host.storages["queue"].requests


def customer(account):
    host = Host()
    host.cfg.user_id = account
    for storage in host.storages.values():
        storage.meta.user_id = account
    host.storages["incoming"].rows = [
        {"email": "shared@example.test", "customId": "same", "team": account + "-private"}
    ]
    return host


SEED = {
    "datasetId": "incoming",
    "batchId": "initial",
    "history": {"scope": "contactList", "initialize": True},
    "preserveCustomFields": True,
}


async def test_same_batch_contact_scope_and_storage_ids_are_account_bound(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    first, second = customer("one"), customer("two")
    for host, other in [(first, second), (second, first)]:
        account = host.cfg.user_id
        result = await sdk.execute(host, host.cfg, SEED, tmp_path / account)
        assert result["status"] == "COMPLETE" and result["delivered"] == 1
        assert account + "-private" in str(host.storages["output"].rows)
        for key in ("output", "report", "state", "queue"):
            storage = host.storages[key]
            assert storage.meta.general_access == "RESTRICTED"
            marker = other.cfg.user_id + "-private"
            assert marker not in str((storage.rows, storage.records, storage.requests))
            for name, data in storage.records.items():
                if name.startswith("block-"):
                    assert marker.encode() not in decompress(data)
    assert "-private" not in caplog.text
    assert first.storages["state"].meta.name != second.storages["state"].meta.name
    assert first.storages["output"].rows[0]["leadId"] != second.storages["output"].rows[0]["leadId"]
    # Even a valid HEAD copied onto the other account's same-named IDs cannot authorize it.
    second.storages["state"].records = deepcopy(first.storages["state"].records)
    second.next_run("retry")
    for key in ("output", "report", "runlock"):
        second.storages[key].meta.user_id = second.cfg.user_id
    with pytest.raises(ValueError, match="History binding mismatch"):
        await sdk.execute(second, second.cfg, SEED, tmp_path / "retry")
    assert not second.storages["output"].rows


async def test_creator_attribution_does_not_authorize_legacy_history(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    host = Host()
    await sdk.execute(host, host.cfg, SEED, tmp_path / "seed")
    del host.storages["state"].records["HEAD"]["binding"]
    host.next_run("retry")
    with pytest.raises(ValueError, match="History binding mismatch"):
        await sdk.execute(host, host.cfg, SEED, tmp_path / "retry")
    assert list(host.storages["queue"].requests) == ["generation-1"]


@pytest.mark.parametrize("storage", ["state", "queue"])
@pytest.mark.parametrize("field", ["user_id", "act_id", "name", "id"])
async def test_changed_history_identity_blocks_publication(tmp_path, monkeypatch, storage, field):
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    host = Host()
    run = app.run

    async def changed(*args, **kwargs):
        result = await run(*args, **kwargs)
        setattr(host.storages[storage].meta, field, "foreign")
        return result

    monkeypatch.setattr(app, "run", changed)
    with pytest.raises(ValueError, match="History identity mismatch"):
        await sdk.execute(host, host.cfg, SEED, tmp_path)
    assert not host.storages["output"].rows
    assert not host.storages["state"].records
    assert set(host.storages["report"].records) == {"SUMMARY"}


async def test_demo_is_synthetic_and_restricted_for_each_account(tmp_path):
    for account in ("one", "two"):
        host = customer(account)
        result = await sdk.execute(host, host.cfg, {"action": "demo"}, tmp_path / account)
        assert result["demo"] and result["status"] == "COMPLETE"
        assert not host.storages["incoming"].reads
        assert not host.storages["state"].records
        assert host.storages["output"].meta.general_access == "RESTRICTED"
        assert "-private" not in str(host.storages["output"].rows)


@pytest.mark.parametrize("role", ["source", "crm"])
@pytest.mark.parametrize("kind", ["Datasets", "Stores"])
@pytest.mark.parametrize(
    "access", ["RESTRICTED", "FOLLOW_USER_SETTING", "ANYONE_WITH_ID_CAN_READ", None]
)
async def test_apify_granted_read_is_enough_for_selected_input(tmp_path, role, kind, access):
    host = Host()
    src = host.storages["incoming"]
    src.meta.user_id = "collaborator"
    src.meta.general_access = access
    src.update = AsyncMock(side_effect=AssertionError("never change input permissions"))
    src.rows = [{"email": "customer@example.test"}]
    src.records["contacts.csv"] = b"email\ncustomer@example.test\n"
    result = await sdk.execute(host, host.cfg, selection(role, kind), tmp_path)
    assert result["status"] == "COMPLETE"
    assert result["delivered"] == int(role == "source")
    assert result["dispositions"]["crm"] == int(role == "crm")
    src.update.assert_not_awaited()
    assert src.meta.general_access == access
    assert host.storages["output"].meta.general_access == "RESTRICTED"


@pytest.mark.parametrize("role", ["source", "crm"])
@pytest.mark.parametrize("kind", ["Datasets", "Stores"])
@pytest.mark.parametrize("denied", ["missing", "forbidden"])
async def test_denied_selected_resource_is_never_treated_as_empty(tmp_path, role, kind, denied):
    from tests.test_meter import PaidHost

    host = PaidHost()
    src = host.storages["incoming"]
    src.get = (
        AsyncMock(return_value=None)
        if denied == "missing"
        else AsyncMock(side_effect=PermissionError("private-sentinel"))
    )
    src.list_items = src.stream_record = Mock(side_effect=AssertionError("no row access"))
    with pytest.raises((ValueError, PermissionError)):
        await sdk.execute(host, host.cfg, selection(role, kind), tmp_path, charge=host.charge)
    assert not host.calls and not host.storages["output"].rows
    summary = host.storages["report"].records["SUMMARY"]
    assert summary["status"] == "HELD" and "private-sentinel" not in str(summary)


async def test_writer_does_not_reauthorize_all_three_stores_for_every_report(tmp_path):
    from tests.test_meter import PaidHost
    from tests.test_paid_platform import execute

    host = PaidHost()
    for key in ("runlock", "output", "report"):
        obj = host.storages[key]
        obj.get = AsyncMock(wraps=obj.get)
    summary = await execute(host, tmp_path)
    assert summary["delivered"] == 3
    assert host.counts == {"source-row": 5, "new-lead": 3}
    # Bind once at startup and once when handing off to publication.
    assert host.storages["runlock"].get.await_count == 2
    assert host.storages["output"].get.await_count < 10
