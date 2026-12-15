"""Exercise effective platform pricing, SDK transport and the writer's live authority."""

from decimal import Decimal
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from apify import Actor, Configuration

from lead_audit import platform as sdk
from tests.test_meter import PaidHost
from tests.test_paid_platform import execute
from tests.test_platform import Host


async def test_ppe_cannot_adopt_simulation_history(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAD_AUDIT_PRIVATE_STATE", "1")
    simulation, paid = Host(), PaidHost()
    request = {
        "datasetId": "incoming",
        "batchId": "trial",
        "history": {"scope": "same", "initialize": True},
    }
    await sdk.execute(simulation, simulation.cfg, request, tmp_path / "trial")
    for key in ("state", "queue"):
        paid.storages[key] = simulation.storages[key]
    paid.next_run("productionRun")
    del request["history"]["initialize"]
    with pytest.raises(ValueError, match="History binding mismatch"):
        await execute(paid, tmp_path / "real", request)
    assert not paid.calls


@pytest.mark.parametrize("drift", ["pricing", "private", "output", "standby", "signature"])
async def test_live_identity_and_pricing_required_even_if_env_is_empty(tmp_path, drift):
    host = PaidHost()
    effective = await host.run("run").get()
    host.cfg.actor_pricing_info = None
    if drift != "pricing":
        effective.pricing_info = None
    if drift == "private":
        effective.general_access = "ANYONE_WITH_ID_CAN_READ"
    if drift == "output":
        effective.default_dataset_id = "other"
    if drift == "standby":
        effective.standby = Obj(deployment="MULTI_TENANT")
    if drift == "signature":
        effective.user_id = "foreign"

    async def read():
        return effective

    host.run = lambda run_id: Obj(get=read)
    with pytest.raises(ValueError):
        await execute(host, tmp_path, {"datasetId": "incoming"})
    assert not host.calls and not host.storages["incoming"].reads
    assert not host.storages["output"].rows


@pytest.mark.parametrize("drift", ["writer", "dataset", "source", "report", "count", "queue"])
async def test_recheck_claim_and_ranges_after_real_side_effects(tmp_path, drift):
    host = PaidHost()
    original = host.charge
    output = host.storages["output"]
    report = host.storages["report"]
    queue = host.storages["runlock"]

    async def charge(event_name, **kwargs):
        result = await original(event_name, **kwargs)
        if event_name == "source-row":
            if drift == "writer":
                queue.requests["single-writer"].payload = "unexpected"
            if drift == "dataset":
                output.meta.user_id = "foreign"
            if drift == "queue":
                queue.meta.act_run_id = "foreign"
        else:
            if drift == "source":
                host.storages["incoming"].get = AsyncMock(return_value=None)
            if drift == "report":
                report.meta.user_id = "foreign"
            if drift == "count":
                output.rows.append({"leadId": "extra"})
        return result

    host.charge = charge
    with pytest.raises(ValueError):
        await execute(host, tmp_path, {"datasetId": "incoming"})
    if drift in ("writer", "dataset", "queue"):
        assert not output.rows
        assert len(host.calls) == 1
    assert "REPORT.xlsx" not in report.records
    assert report.records.get("SUMMARY", {}).get("status") != "COMPLETE"


async def test_real_charging_manager_uses_single_attempt_transport(monkeypatch):
    actor = Actor(configuration=Configuration(), exit_process=False)
    client = sdk._bind_client(actor)
    manager = actor._charging_manager_implementation
    assert manager._client is client
    transport = client.run("synthetic")._http_client
    attempts = []

    async def timeout(*args, **kwargs):
        attempts.append(1)
        raise TimeoutError

    monkeypatch.setattr(transport, "send_request", timeout)
    with pytest.raises(TimeoutError):
        await manager._client.run("synthetic").charge(
            "new-lead", count=1, idempotency_key="fixture"
        )
    assert len(attempts) == 1
    assert transport._max_retries == 0


@pytest.mark.parametrize("observed", [0, 2])
async def test_disappearing_or_extra_charges_preserve_both_receipts(tmp_path, observed):
    host = PaidHost()
    store = host.storages["report"]
    write = store.set_record

    async def drift(key, value, **kwargs):
        await write(key, value, **kwargs)
        if key == "BILLING-source-row-0" and store.records[key]["phase"] == "CONFIRMED":
            host.counts["source-row"] = observed

    store.set_record = drift
    with pytest.raises(ValueError):
        await execute(host, tmp_path, {"datasetId": "incoming"})
    summary = store.records["SUMMARY"]
    assert summary["billingUncertain"] and summary["status"] == "HELD"
    assert summary["confirmedCharges"]["source-row"] == 1
    assert summary["observedEvents"]["source-row"] == observed
    assert summary["charges"]["source-row"] >= 1
    assert not host.storages["output"].rows


async def test_revoked_during_intent_write_stops_sdk_call(tmp_path):
    host = PaidHost()
    store = host.storages["report"]
    write = store.set_record

    async def revoke(key, value, **kwargs):
        await write(key, value, **kwargs)
        if key == "BILLING-source-row-0":
            host.storages["incoming"].get = AsyncMock(return_value=None)

    store.set_record = revoke
    with pytest.raises(ValueError):
        await execute(host, tmp_path, {"datasetId": "incoming"})
    assert not host.calls
    assert store.records["SUMMARY"]["billingUncertain"]


@pytest.mark.parametrize("problem", ["model", "rates", "stale", "overflow", "testMode"])
def test_sdk_manager_disagreement_stops_charging(problem):
    host = PaidHost()
    prices = {"source-row": Decimal("0.000010"), "new-lead": Decimal("0.000220")}
    info = Obj(pricing_model="PAY_PER_EVENT", per_event_prices=prices)
    counts = {"source-row": 0, "new-lead": 0}
    manager = Obj(
        get_pricing_info=lambda: info,
        get_charged_event_count=counts.get,
        calculate_max_event_charge_count_within_limit=lambda event: (
            0 if problem == "overflow" else None
        ),
    )
    if problem == "model":
        info.pricing_model = None
    if problem == "rates":
        prices["source-row"] = Decimal("0.000002")
    if problem == "stale":
        counts["new-lead"] = 1
    if problem == "testMode":
        host.cfg.test_pay_per_event = True
    with pytest.raises(ValueError):
        sdk._verify_manager(manager, host.cfg, {"source-row": 0, "new-lead": 0}, "source-row", 1)


async def test_second_batch_is_billed_after_the_first_is_reconciled(tmp_path):
    host = PaidHost()
    host.storages["incoming"].rows = [{"email": f"user{i}@example.test"} for i in range(1001)]
    out = host.storages["output"]
    append = out.push_items
    records = host.storages["report"].records

    async def publish(items):
        if out.rows:
            assert records["BILLING-new-lead-0"]["phase"] == "CONFIRMED"
            assert host.counts["new-lead"] == 1000
        await append(items)

    out.push_items = publish
    result = await execute(host, tmp_path, {"datasetId": "incoming"})
    assert result["delivered"] == 1001
    assert [call[:2] for call in host.calls] == [
        ("source-row", 1001),
        ("new-lead", 1000),
        ("new-lead", 1),
    ]
    assert records["BILLING-new-lead-1000"]["phase"] == "CONFIRMED"


@pytest.mark.parametrize(
    "field,value",
    [
        ("general_access", "ANYONE_WITH_ID_CAN_READ"),
        ("id", "other"),
        ("act_id", "other"),
        ("act_run_id", "other"),
        ("user_id", "other"),
    ],
)
async def test_changed_output_after_delivery_never_completes(tmp_path, field, value):
    host = PaidHost()
    original = host.charge
    out = host.storages["output"]

    async def change(event_name, **kwargs):
        receipt = await original(event_name, **kwargs)
        if event_name == "new-lead":
            setattr(out.meta, field, value)
        return receipt

    host.charge = change
    with pytest.raises(ValueError):
        await execute(host, tmp_path, {"datasetId": "incoming"})
    record = host.storages["report"].records
    assert record["SUMMARY"]["status"] == "HELD"
    assert record["SUMMARY"]["confirmedCharges"]["new-lead"] == 1
    assert "REPORT.xlsx" not in record
    assert len(host.calls) == 2
