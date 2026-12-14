"""Live Apify event receipts. The local ledger only estimates work and budgets.

A run has one writer and at most one unsettled charge. A fresh run counter is
required in addition to the SDK result. No exception path reissues an event.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from decimal import Decimal
from typing import Any

from . import billing
from .delivery import charges, digest, encoded

Charge = Callable[..., Awaitable[Any]]
Guard = Callable[[], Awaitable[None]]
_SCAN = "source-row"
_LEAD = "new-lead"
_ZERO = {_SCAN: 0, _LEAD: 0}
_HOLD = "Reconcile the restricted billing records and Apify event counts before continuing."
_INVALID = "Check the effective Apify event rates, pricing model and platform cost settings."


def _verify(condition: object) -> None:
    if not condition:
        raise billing.Held(_HOLD)


def verify_run(run: Any, cfg: Any) -> None:
    """Bind the effective platform run to these exact output resources."""
    _verify(
        run
        and run.id == cfg.actor_run_id
        and run.user_id == cfg.user_id
        and run.act_id == cfg.actor_id
        and run.status == "RUNNING"
        and run.general_access == "RESTRICTED"
        and run.standby is None
        and run.default_dataset_id == cfg.default_dataset_id
        and run.default_key_value_store_id == cfg.default_key_value_store_id
        and run.default_request_queue_id == cfg.default_request_queue_id
    )
    model = getattr(cfg.actor_pricing_info, "pricing_model", "FREE")
    if model != getattr(run.pricing_info, "pricing_model", "FREE"):
        raise ValueError(_INVALID)
    if model == "PAY_PER_EVENT":
        check_pricing(run.pricing_info)
    elif model != "FREE" or run.charged_event_counts:
        raise ValueError(_INVALID)


def check_pricing(info: Any) -> None:
    """Accept only the two repeatable, flat, all-inclusive events."""
    events = getattr(getattr(info, "pricing_per_event", None), "actor_charge_events", None)
    if (
        getattr(info, "pricing_model", None) != "PAY_PER_EVENT"
        or getattr(info, "is_ppe_platform_usage_paid_by_user", None) is not False
        or not isinstance(events, dict)
        or events.keys() != _ZERO.keys()
        or events[_LEAD].is_primary_event is not True
        or events[_SCAN].is_primary_event
        or any(
            e.is_one_time_event or e.event_tiered_pricing_usd is not None for e in events.values()
        )
    ):
        raise ValueError(_INVALID)
    try:
        prices = {k: Decimal(str(e.event_price_usd)) for k, e in events.items()}
        billing.check_prices(prices, synthetic=False)
    except (ArithmeticError, TypeError, ValueError):
        raise ValueError(_INVALID) from None


class Meter:
    """Side effects are restricted to the current run's store and SDK charge method."""

    def __init__(self, client: Any, cfg: Any, store: Any, charge: Charge):
        self.run = client.run(cfg.actor_run_id)
        self.cfg = cfg
        self.store = store
        self.store_id = cfg.default_key_value_store_id
        self.identity = {
            "account": cfg.user_id,
            "actorId": cfg.actor_id,
            "runId": cfg.actor_run_id,
            "operationId": cfg.actor_run_id,
        }
        self._send = charge
        self._lock = asyncio.Lock()
        self._confirmed = _ZERO.copy()
        self._observed = _ZERO.copy()
        self._uncertain = False
        self.guard: Guard | None = None
        self.limit: Decimal | None = None
        self.tighten(cfg.max_total_charge_usd)

    @classmethod
    async def open(cls, client: Any, cfg: Any, store: Any, charge: Charge | None) -> Meter:
        check_pricing(cfg.actor_pricing_info)
        if charge is None or getattr(cfg, "test_pay_per_event", False):
            raise ValueError(_INVALID)
        meter = cls(client, cfg, store, charge)
        await meter.reconcile()
        # Never restart an already attempted charge even when the run API has
        # yet to count it or the SDK's short retry-key window has elapsed.
        for event in _ZERO:
            _verify(await store.get_record(f"BILLING-{event}-0") is None)
        return meter

    def tighten(self, cap: Any) -> None:
        if cap is not None:
            value = billing._price(cap if isinstance(cap, str) else Decimal(str(cap)))
            self.limit = value if self.limit is None else min(self.limit, value)

    def require(self, event: str, count: int) -> None:
        _verify(not self._uncertain)
        current = billing.quote(self._confirmed[_SCAN], self._confirmed[_LEAD])
        cost = billing._fee(event, count)
        if self.limit is not None and current + cost > self.limit:
            raise ValueError("Insufficient budget for the remaining events")

    def receipt(self) -> dict:
        # A stale read can never erase a durable acknowledgement.
        return charges(*(max(self._confirmed[k], self._observed[k]) for k in (_SCAN, _LEAD)))

    def evidence(self) -> dict:
        return {
            "charges": self.receipt(),
            "confirmedCharges": charges(self._confirmed[_SCAN], self._confirmed[_LEAD]),
            "observedEvents": self._observed.copy(),
            "simulated": False,
            "billingUncertain": self.uncertain,
        }

    @property
    def outstanding(self) -> bool:
        return self._uncertain or any(self._confirmed.values())

    @property
    def uncertain(self) -> bool:
        return self._uncertain

    async def _totals(self) -> dict[str, int]:
        run = await self.run.get()
        verify_run(run, self.cfg)
        self.tighten(run.options.max_total_charge_usd)
        counts = run.charged_event_counts
        _verify(
            isinstance(counts, dict)
            and counts.keys() <= _ZERO.keys()
            and all(type(n) is int and n >= 0 for n in counts.values())
        )
        return {**_ZERO, **counts}

    async def _owner(self) -> None:
        meta = await self.store.get()
        _verify(
            meta
            and meta.id == self.store_id
            and meta.general_access == "RESTRICTED"
            and meta.user_id == self.identity["account"]
            and meta.act_id == self.identity["actorId"]
            and meta.act_run_id == self.identity["runId"]
        )

    async def reconcile(self) -> None:
        _verify(not self._uncertain)
        self._uncertain = True
        await self._owner()
        self._observed = await self._totals()
        _verify(self._observed == self._confirmed)
        self._uncertain = False

    def _record(self, event: str, offset: int, count: int, fingerprint: str) -> dict:
        _verify(offset == self._confirmed[event] and count > 0 and len(fingerprint) == 64)
        record = dict(self.identity, event=event, offset=offset, count=count, sha256=fingerprint)
        return {**record, "key": digest(encoded(record))}

    async def _write(self, record: dict, phase: str, previous: str | None) -> None:
        key = f"BILLING-{record['event']}-{record['offset']}"
        await self._owner()
        prior = await self.store.get_record(key)
        if previous is None:
            _verify(prior is None)
        else:
            _verify(prior and prior["value"] == dict(record, phase=previous))
        body = dict(record, phase=phase)
        await self.store.set_record(
            key, encoded(body), content_type="application/json; charset=utf-8"
        )
        saved = await self.store.get_record(key)
        _verify(saved and saved["value"] == body)

    async def before_append(self, offset: int, count: int, fingerprint: str) -> None:
        async with self._lock:
            await self.reconcile()
            self.require(_LEAD, count)
            record = self._record(_LEAD, offset, count, fingerprint)
            await self._write(record, "APPENDING", None)

    async def scanned(self, count: int, fingerprint: str) -> None:
        if count:
            await self._charge(_SCAN, 0, count, fingerprint)

    async def delivered(self, offset: int, count: int, fingerprint: str) -> None:
        await self._charge(_LEAD, offset, count, fingerprint)

    async def _charge(self, event: str, offset: int, count: int, fingerprint: str) -> None:
        async with self._lock:
            await self.reconcile()
            self.require(event, count)
            record = self._record(event, offset, count, fingerprint)
            if self.guard:
                await self.guard()
            self._uncertain = True
            await self._write(record, "CHARGING", "APPENDING" if event == _LEAD else None)
            if self.guard:
                await self.guard()
            expected = {**self._confirmed, event: offset + count}
            try:
                receipt = await self._send(event, count=count, idempotency_key=record["key"])
            except Exception:  # noqa: BLE001 - any transport failure leaves the intent unresolved
                # Never resend, even when totals show a likely lost acknowledgement.
                with suppress(Exception):
                    self._observed = await self._totals()
                raise billing.Held(_HOLD) from None
            for pause in (0, 0.25, 0.75, 1.5, 3):
                if pause:
                    await asyncio.sleep(pause)
                self._observed = await self._totals()
                if self._observed != self._confirmed:
                    break
            _verify(
                type(receipt.charged_count) is int
                and receipt.charged_count == count
                and self._observed == expected
            )
            await self._write(record, "CONFIRMED", "CHARGING")
            self._confirmed = expected
            self._uncertain = False
