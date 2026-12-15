"""An external charge is irreversible. Verify the SDK contract without contacting Apify."""

from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace as Obj

import pytest
from apify import Configuration

from lead_audit import billing
from lead_audit.delivery import digest, encoded
from tests.test_platform import Host

RATES = {
    "pricingModel": "PAY_PER_EVENT",
    "isPPEPlatformUsagePaidByUser": False,
    "apifyMarginPercentage": 0.2,
    "createdAt": "2026-12-01T00:00:00Z",
    "startedAt": "2026-12-01T00:00:00Z",
    "pricingPerEvent": {
        "actorChargeEvents": {
            "source-row": {"eventTitle": "Scan", "eventPriceUsd": 0.000010},
            "new-lead": {
                "eventTitle": "Delivery",
                "eventPriceUsd": 0.000220,
                "isPrimaryEvent": True,
            },
        }
    },
}


class PaidHost(Host):
    def __init__(self, *, rates=None, cap=None):
        super().__init__()
        self.cfg.actor_pricing_info = Configuration(
            apify_actor_pricing_info=deepcopy(rates or RATES)
        ).actor_pricing_info
        self.cfg.max_total_charge_usd = Decimal(cap) if cap is not None else None
        self.counts = {}
        self.calls = []
        self.issue = None
        self.observed = []

    def next_run(self, id):
        super().next_run(id)
        self.counts = {}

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
                standby=None,
                status="RUNNING",
                pricing_info=self.cfg.actor_pricing_info,
                charged_event_counts=dict(self.counts),
                options=Obj(max_total_charge_usd=self.cfg.max_total_charge_usd),
            )

        return Obj(get=read)

    async def charge(self, event_name, *, count, idempotency_key):
        offset = self.counts.get(event_name, 0)
        record = self.storages["report"].records[f"BILLING-{event_name}-{offset}"]
        assert record["phase"] == "CHARGING" and record["key"] == idempotency_key
        assert record["count"] == count
        assert (
            digest(encoded({k: v for k, v in record.items() if k not in ("key", "phase")}))
            == idempotency_key
        )
        self.calls.append((event_name, count, idempotency_key))
        if self.issue == "unknown":
            raise TimeoutError
        n = count - 1 if self.issue == "partial" else count
        self.counts[event_name] = offset + n
        if self.issue == "lost":
            raise TimeoutError
        if self.issue == "different":
            self.counts[event_name] += 1
        return Obj(charged_count=n)


async def open_meter(host):
    from lead_audit.meter import Meter

    return await Meter.open(host, host.cfg, host.storages["report"], host.charge)


@pytest.mark.parametrize(
    "problem", ["old_rate", "extra", "precision", "tier", "once", "usage", "primary", "stale"]
)
async def test_invalid_ppe_cannot_start(problem):
    rates = deepcopy(RATES)
    events = rates["pricingPerEvent"]["actorChargeEvents"]
    if problem == "extra":
        events["apify-actor-start"] = dict(events["source-row"])
    if problem == "old_rate":
        events["source-row"]["eventPriceUsd"] = 0.000004
    if problem == "precision":
        events["source-row"]["eventPriceUsd"] = 0.00004
    if problem == "tier":
        events["new-lead"]["eventTieredPricingUsd"] = {"FREE": {"tieredEventPriceUsd": 0.1}}
    if problem == "once":
        events["source-row"]["isOneTimeEvent"] = True
    if problem == "primary":
        events["new-lead"]["isPrimaryEvent"] = False
    if problem == "usage":
        rates["isPPEPlatformUsagePaidByUser"] = True
    host = PaidHost(rates=rates)
    if problem == "stale":
        host.counts["new-lead"] = 1
    with pytest.raises(ValueError):
        await open_meter(host)
    assert not host.calls


@pytest.mark.parametrize("issue", ["partial", "unknown", "lost", "different"])
async def test_no_blind_resend_or_false_completion(issue, monkeypatch):
    async def no_pause(seconds):
        pass

    monkeypatch.setattr("asyncio.sleep", no_pause)
    host = PaidHost()
    meter = await open_meter(host)
    host.issue = issue
    with pytest.raises(billing.Held):
        await meter.scanned(5, "a" * 64)
    record = host.storages["report"].records["BILLING-source-row-0"]
    assert record["phase"] == "CHARGING"
    if issue == "partial":
        assert meter.receipt()["source-row"] == 4
    host.issue = None
    with pytest.raises(billing.Held):
        await open_meter(host)
    assert len(host.calls) == 1


async def test_exact_and_lower_ceiling_reconciled_with_real_sdk_types():
    host = PaidHost(cap="0.000710")
    meter = await open_meter(host)
    await meter.scanned(5, "c" * 64)
    meter.require("new-lead", 3)
    with pytest.raises(ValueError, match="budget"):
        meter.require("new-lead", 4)
    await meter.before_append(0, 3, "b" * 64)
    assert len(host.calls) == 1
    await meter.delivered(0, 3, "b" * 64)
    await meter.reconcile()
    result = meter.receipt()
    assert result["source-row"] == 5 and result["new-lead"] == 3
    assert Decimal(result["totalUsd"]) == Decimal("0.000710")
    with pytest.raises(ValueError, match="budget"):
        meter.require("source-row", 1)
    assert len({key for _, _, key in host.calls}) == 2
