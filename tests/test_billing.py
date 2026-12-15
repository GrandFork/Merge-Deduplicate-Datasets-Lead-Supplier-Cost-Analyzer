import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from lead_audit import billing

NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(("new", "cost"), [(80000, "18.60"), (500, "1.11"), (0, "1.00")])
def test_quote(new, cost):
    assert billing.quote(100000, new) == Decimal(cost)


def test_savings_only_with_full_evidence():
    fee = Decimal("18.60")
    assert billing.savings(20000, "2", fee) == Decimal("21.40")
    assert billing.savings(20000, None, fee) is None
    assert billing.savings(None, "2", fee) is None
    assert billing.savings(20000, "2", None) is None


@pytest.mark.parametrize(("scanned", "new"), [(-1, 1), (False, 1), (0, -1), (1, 2.1)])
def test_invalid_counts(scanned, new):
    with pytest.raises(ValueError):
        billing.quote(scanned, new)


def test_simulated_only_and_price_verification(tmp_path):
    rates = {"source-row": "0.000010", "new-lead": "0.00022"}
    billing.check_prices(rates, synthetic=False)
    with pytest.raises(ValueError):
        billing.check_prices({**rates, "source-row": "0.000002"}, synthetic=False)
    with pytest.raises(ValueError):
        billing.check_prices({"source-row": "0.000010"}, synthetic=False)
    with pytest.raises(ValueError):
        billing.check_prices({"source-row": "0.000010", "new-lead": "0.0002"}, synthetic=False)
    with pytest.raises(ValueError):
        billing.check_prices(rates, synthetic=True)
    with pytest.raises(ValueError):
        billing.Ledger(tmp_path, "test", commercial=True)


@pytest.mark.parametrize("cap", ["0.0000004", "NaN", "-1", False, 1.2])
def test_invalid_caps(tmp_path, cap):
    with pytest.raises(ValueError):
        billing.Ledger(tmp_path, "test", cap=cap)


async def test_exact_cap_and_scan_only_restart(tmp_path):
    scan = billing.EventBatch("source-row", 100_000, "scan-1")
    delivery = billing.EventBatch("new-lead", 80_000, "out-1")
    small = billing.Ledger(tmp_path, "operation", cap="2", ceiling="1.00")
    assert small.total() == 0
    assert (await billing.reconcile_charge(small, scan)).charged == 100000
    with pytest.raises(ValueError):
        await billing.require_budget(small, "new-lead", 1)
    with pytest.raises(ValueError):
        await billing.reconcile_charge(small, delivery)
    assert small.counts() == {"source-row": 100_000, "new-lead": 0}
    larger = billing.Ledger(tmp_path, "operation", cap="18.60", ceiling="100")
    await billing.require_budget(larger, "new-lead", 80_000)
    await billing.reconcile_charge(larger, delivery)
    assert larger.total() == Decimal("18.60")
    assert (await billing.reconcile_charge(larger, delivery)).replayed
    with pytest.raises(ValueError):
        await billing.require_budget(larger, "source-row", 1)
    with pytest.raises(ValueError):
        await billing.reconcile_charge(larger, billing.EventBatch("source-row", 1, "scan-1"))


async def test_stage_ack_isolated_and_expires(tmp_path):
    event = billing.EventBatch("source-row", 3, "one")
    stage = billing.Ledger(tmp_path, "stage", now=NOW)
    result = await billing.reconcile_charge(stage, event)
    stage.finish()
    retry = billing.Ledger(tmp_path, "stage", now=NOW + timedelta(days=1))
    assert (await billing.reconcile_charge(retry, event)).key == result.key
    assert retry.total() == Decimal("0.000030")
    with pytest.raises(ValueError):
        await billing.reconcile_charge(retry, billing.EventBatch("new-lead", 1, "output"))
    other = billing.Ledger(tmp_path, "stage", account="second")
    assert other.total() == 0
    finalize = billing.Ledger(tmp_path, "final", now=NOW)
    await billing.reconcile_charge(finalize, billing.EventBatch("new-lead", 1, "output"))
    assert finalize.counts() == {"source-row": 0, "new-lead": 1}
    assert billing.sweep(tmp_path, "local", NOW + timedelta(days=179)) == 0
    assert billing.sweep(tmp_path, "local", NOW + timedelta(days=180)) == 1
    assert finalize.total() == Decimal("0.00022")


class LostAck(billing.Simulated):
    def charge(self, *args, **kwargs):
        super().charge(*args, **kwargs)
        raise TimeoutError("simulated lost acknowledgment")


@pytest.mark.parametrize("seconds", [120, 600])
async def test_lost_ack_exact_match_only(tmp_path, seconds):
    batch = billing.EventBatch("new-lead", 8, "output")
    first = billing.Ledger(tmp_path, "run", now=NOW, adapter=LostAck())
    with pytest.raises(billing.Held):
        await billing.reconcile_charge(first, batch)
    restart = billing.Ledger(tmp_path, "run", now=NOW + timedelta(seconds=seconds))
    restart.reconcile_pending()
    receipt = await billing.reconcile_charge(restart, batch)
    assert receipt.replayed and receipt.charged == 8
    assert restart.counts() == {"source-row": 0, "new-lead": 8}


class UnknownOutcome(billing.Simulated):
    def charge(self, *args, **kwargs):
        raise TimeoutError("no confirmation")


async def test_no_evidence_never_blindly_resends(tmp_path):
    batch = billing.EventBatch("new-lead", 8, "output")
    first = billing.Ledger(tmp_path, "run", now=NOW, adapter=UnknownOutcome())
    with pytest.raises(billing.Held):
        await billing.reconcile_charge(first, batch)
    retry = billing.Ledger(tmp_path, "run", now=NOW + timedelta(minutes=4))
    with pytest.raises(billing.Held):
        await billing.reconcile_charge(retry, batch)
    assert retry.total() == 0


async def test_partial_counts_durable_and_held(tmp_path):
    batch = billing.EventBatch("new-lead", 8, "output")
    first = billing.Ledger(tmp_path, "run", adapter=billing.Simulated(limit={"new-lead": 2}))
    with pytest.raises(billing.Held):
        await billing.reconcile_charge(first, batch)
    retry = billing.Ledger(tmp_path, "run")
    assert retry.counts()["new-lead"] == 2
    with pytest.raises(billing.Held):
        await billing.reconcile_charge(retry, batch)
    with pytest.raises(billing.Held):
        retry.finish()
    with pytest.raises(billing.Held):
        await billing.require_budget(retry, "source-row", 1)


async def test_exclude_unbillable_categories(tmp_path):
    ledger = billing.Ledger(tmp_path, "run")
    for event in ["crm", "history", "preview", "purge", "stage-replay", "report"]:
        with pytest.raises(ValueError):
            await billing.reconcile_charge(ledger, billing.EventBatch(event, 10, "one"))
    assert ledger.total() == 0


def test_concurrent_attempts_only_one_can_charge(tmp_path):
    def attempt(_):
        ledger = billing.Ledger(tmp_path, "run")
        return asyncio.run(
            billing.reconcile_charge(ledger, billing.EventBatch("source-row", 4, "one"))
        )

    with ThreadPoolExecutor(2) as pool:
        receipts = list(pool.map(attempt, range(2)))
    assert sorted(r.replayed for r in receipts) == [False, True]
    assert billing.Ledger(tmp_path, "run").counts()["source-row"] == 4


class Disagrees(billing.Simulated):
    def charge(self, db, run, key, batch):
        actual = super().charge(db, run, key, batch)
        with db:
            db.execute("INSERT INTO simulated VALUES(?,?,?,?)", (run, "extra", "source-row", 1))
        return actual


async def test_total_mismatch_holds_even_with_matching_individual_receipt(tmp_path):
    batch = billing.EventBatch("source-row", 7, "one")
    ledger = billing.Ledger(tmp_path, "run", adapter=Disagrees())
    with pytest.raises(billing.Held):
        await billing.reconcile_charge(ledger, batch)
    retry = billing.Ledger(tmp_path, "run")
    with pytest.raises(billing.Held):
        retry.reconcile_pending()
    assert retry.total() == Decimal("0.000080")
