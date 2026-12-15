"""Run the pinned SDK's buyer charging path offline. No real accounts or settlement."""

import json
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from apify._charging import CHARGING_STATE_KEY, ChargingManagerImplementation

from lead_audit import platform
from tests.test_hosted_pilot import ACTOR, FIRST, PIN, SECOND, sample
from tests.test_meter import PaidHost
from tools import hosted_pilot as pilot


class OfflineBuyer(PaidHost):
    """The SDK sends its charge requests to the same fake service the Actor reads."""

    def run(self, run_id):
        assert run_id == self.cfg.actor_run_id

        async def charge(event_name, *, count, idempotency_key, request_id):
            assert request_id is None
            await self.charge(event_name, count=count, idempotency_key=idempotency_key)

        run = super().run(run_id)
        run.charge = charge
        return run


async def exercise(monkeypatch, folder, record, request, platform_cap):
    run = record["run"]
    host: Any = OfflineBuyer(cap=platform_cap)
    host.next_run(run["id"])
    cfg = host.cfg
    cfg.actor_id, cfg.user_id = ACTOR, run["userId"]
    cfg.test_pay_per_event, cfg.purge_on_start, cfg.charged_event_counts = False, False, {}
    cfg.default_dataset_id = run["defaultDatasetId"]
    cfg.default_key_value_store_id = run["defaultKeyValueStoreId"]
    for name, resource_id in (
        ("output", cfg.default_dataset_id),
        ("report", cfg.default_key_value_store_id),
        ("runlock", cfg.default_request_queue_id),
    ):
        storage = host.storages[name]
        host.storages[resource_id] = storage
        storage.id = storage.meta.id = resource_id
        storage.meta.user_id, storage.meta.act_id = cfg.user_id, cfg.actor_id

    records = host.storages["report"].records
    output = host.storages["output"]

    async def open_store():
        async def read(key):
            return records.get(key)

        async def write(key, value, content_type):
            records[key] = value

        return SimpleNamespace(get_value=read, set_value=write)

    monkeypatch.setattr("apify._charging.KeyValueStore.open", open_store)
    manager = ChargingManagerImplementation(cfg, host)
    actor = SimpleNamespace(
        configuration=cfg, get_charging_manager=lambda: manager, charge=manager.charge
    )
    async with manager:
        send = platform._guarded_charge(actor)
        try:
            await platform.execute(host, cfg, request, folder, charge=send)
        except ValueError as exc:
            assert "Insufficient budget" in str(exc)
            run["status"] = "FAILED"
            assert not output.writes and "REPORT.xlsx" not in records
        else:
            run["status"] = "SUCCEEDED"
            assert "REPORT.xlsx" in records
        prices = manager.get_pricing_info().per_event_prices
        total = manager.calculate_total_charged_amount()
    assert records[CHARGING_STATE_KEY]["chargedEventCounts"] == host.counts
    # Build the synthetic export from the observed endpoint calls, SDK state and
    # Actor output. The sample fixture supplies synthetic metadata.
    counts = dict.fromkeys(prices, 0)
    for name, count, key in host.calls:
        entry = records[f"BILLING-{name}-{counts[name]}"]
        assert entry["phase"] == "CONFIRMED" and entry["key"] == key
        assert entry["account"] == cfg.user_id and entry["runId"] == cfg.actor_run_id
        counts[name] += count
    run.update(
        options={"maxTotalChargeUsd": str(cfg.max_total_charge_usd)},
        pricingInfo=cfg.actor_pricing_info.model_dump(
            mode="json", by_alias=True, exclude_none=True
        ),
        chargedEventCounts={name: host.counts.get(name, 0) for name in prices},
        accountedChargedEventCounts=counts,
        eventUsage={
            name: {"eventTotalUsd": str(price * counts[name])} for name, price in prices.items()
        },
        usageTotalUsd=str(total),
    )
    record["summary"] = records["SUMMARY"]
    record["items"] = output.rows
    record["dataset"]["itemCount"] = (await output.get()).item_count
    return record


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("APIFY_TOKEN", raising=False)
    monkeypatch.setattr("socket.getaddrinfo", lambda *_: pytest.fail("network request"))


async def test_six_sdk_runs_reconcile_as_one_buyer_export(tmp_path, monkeypatch, capsys):
    records: list[dict] = []
    for user, profile in ((FIRST, "alpha"), (SECOND, "beta")):
        for case in ("compare", "zero-cap", "scan-cap"):
            request = pilot.scenarios(profile)[case]
            record = sample(case, user, profile, len(records) + 1)
            folder = tmp_path / profile / case
            records.append(
                await exercise(monkeypatch, folder, record, request, request["maxChargeUsd"])
            )

    path = tmp_path / "synthetic.json"
    path.write_text(json.dumps(records))
    args = [*PIN, "--verify", str(path), "--buyers", FIRST, SECOND]
    assert pilot.main(args) == 0
    verified = json.loads(capsys.readouterr().out)["verified"]
    assert len(verified) == 6
    assert sum(r["delivered"] for r in verified) == 6
    assert sum(r["charges"]["source-row"] for r in verified) == 20
    assert sum(Decimal(r["usageTotalUsd"]) for r in verified) == Decimal("0.001520")

    # A complete but mismatched pair of buyer exports must fail as a whole.
    records[0]["items"], records[3]["items"] = records[3]["items"], records[0]["items"]
    path.write_text(json.dumps(records))
    assert pilot.main(args) == 1
    assert not capsys.readouterr().out


@pytest.mark.parametrize(
    "customer,platform_cap,expected",
    [
        ("0.000710", "0.000711", 3),
        ("0.000711", "0.000710", 3),
        ("0.000709", "0.000710", 0),
        ("0.000710", "0.000709", 0),
        ("0.000709", "0.000709", 0),
    ],
)
async def test_one_microdollar_boundary(tmp_path, monkeypatch, customer, platform_cap, expected):
    request = dict(pilot.scenarios("beta")["compare"], maxChargeUsd=customer)
    record = sample("compare", SECOND, "beta")
    await exercise(monkeypatch, tmp_path, record, request, platform_cap)
    run, summary = record["run"], record["summary"]
    assert summary["delivered"] == len(record["items"]) == expected
    counts = {"source-row": 5, "new-lead": expected}
    assert run["accountedChargedEventCounts"] == run["chargedEventCounts"] == counts
    assert Decimal(run["usageTotalUsd"]) == Decimal("0.000710" if expected else "0.000050")
    if not expected:
        assert summary["status"] == "HELD" and summary["reasonCode"] == "BUDGET_EXCEEDED"
        assert summary["billingUncertain"] is False
        assert summary["observedEvents"] == counts
        assert summary["confirmedCharges"] == summary["charges"]
