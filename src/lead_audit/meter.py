"""Live Apify event receipts. The local ledger only estimates work and budgets.

A run has one writer and at most one unsettled charge. A fresh run counter is
required in addition to the SDK result. No exception path reissues an event.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from decimal import Decimal
from enum import StrEnum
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


class RunIssue(StrEnum):
    """Only these static explanations may be shown in Console."""

    MODEL = "pricing model mismatch between the Actor and run"
    COST = "check whether platform usage is charged to the buyer"
    EVENTS = "expected only the source-row and new-lead events"
    PRIMARY = "expected new-lead as the primary event"
    ONCE = "remove the one-time event setting"
    TIERS = "unexpected tier pricing on a flat event"
    PRICE = "event price does not match the published rate"
    COUNTS = "Apify did not return the run's event counts"
    MISSING = "Apify did not return this run"
    RUN = "run ID mismatch"
    ACCOUNT = "run account mismatch"
    ACTOR = "Actor ID mismatch"
    STATUS = "run is not RUNNING"
    STANDBY = "use a standard Actor run without Standby"
    DATASET = "default dataset mismatch"
    STORE = "default key-value store mismatch"
    QUEUE = "default request queue mismatch"
    PUBLIC = "set General resource access to Restricted before starting a new run"
    UNKNOWN = "unrecognized run access setting"
    UPDATE = "Apify did not confirm the request to set this run to Restricted"
    UNCONFIRMED = "run access did not resolve to Restricted"


class RunCheckFailed(billing.Held):
    def __init__(self, issue: RunIssue):
        self.issue = issue
        super().__init__(issue.value)


def _binding(run: Any, cfg: Any) -> None:
    if run is None:
        raise RunCheckFailed(RunIssue.MISSING)
    for field, expected, issue in (
        ("id", cfg.actor_run_id, RunIssue.RUN),
        ("user_id", cfg.user_id, RunIssue.ACCOUNT),
        ("act_id", cfg.actor_id, RunIssue.ACTOR),
        ("default_dataset_id", cfg.default_dataset_id, RunIssue.DATASET),
        ("default_key_value_store_id", cfg.default_key_value_store_id, RunIssue.STORE),
        ("default_request_queue_id", cfg.default_request_queue_id, RunIssue.QUEUE),
    ):
        if not expected or getattr(run, field, None) != expected:
            raise RunCheckFailed(issue)
    if run.standby is not None:
        raise RunCheckFailed(RunIssue.STANDBY)
    if run.general_access in ("ANYONE_WITH_ID_CAN_READ", "ANYONE_WITH_NAME_CAN_READ"):
        raise RunCheckFailed(RunIssue.PUBLIC)
    if run.general_access not in (None, "FOLLOW_USER_SETTING", "RESTRICTED"):
        raise RunCheckFailed(RunIssue.UNKNOWN)


def _pricing(run: Any, cfg: Any) -> None:
    model = getattr(cfg.actor_pricing_info, "pricing_model", "FREE")
    if model != getattr(run.pricing_info, "pricing_model", "FREE"):
        raise RunCheckFailed(RunIssue.MODEL)
    if model == "PAY_PER_EVENT":
        check_pricing(cfg.actor_pricing_info)
        check_pricing(run.pricing_info)
    elif model != "FREE" or run.charged_event_counts:
        raise ValueError(_INVALID)


def verify_run(run: Any, cfg: Any) -> None:
    """Only a live, explicitly restricted run can proceed to the next step."""
    _binding(run, cfg)
    if run.status != "RUNNING":
        raise RunCheckFailed(RunIssue.STATUS)
    if run.general_access != "RESTRICTED":
        raise RunCheckFailed(RunIssue.UNCONFIRMED)
    _pricing(run, cfg)


async def secure_current_run(api: Any, cfg: Any) -> None:
    """At startup only, pin inherited access on the verified run and read it back."""
    run = await api.get()
    for delay in (0.25, 0.75, 1.5):
        if run is not None and run.status != "READY":
            break
        if run is not None:
            _binding(run, cfg)
        await asyncio.sleep(delay)
        run = await api.get()
    _binding(run, cfg)
    if getattr(cfg.actor_pricing_info, "pricing_model", None) == "PAY_PER_EVENT":
        # Only identify the missing metadata source. Never log run or input values.
        absent = [
            source
            for source, info in (
                ("configuration", cfg.actor_pricing_info),
                ("run", run.pricing_info),
            )
            if getattr(info, "is_ppe_platform_usage_paid_by_user", None) is None
        ]
        if absent:
            logging.getLogger("apify.lead_audit").info(
                "Optional platform usage flag absent in %s.",
                "both" if len(absent) == 2 else absent[0],
            )
    if run.status == "RUNNING" and run.general_access in (None, "FOLLOW_USER_SETTING"):
        _pricing(run, cfg)
        # Never infer privacy from an account default or retry a write. Require
        # an independent GET, including identity and pricing, before publishing.
        try:
            await api.update(general_access="RESTRICTED")
        except Exception:  # noqa: BLE001 - platform errors may include sensitive metadata
            raise RunCheckFailed(RunIssue.UPDATE) from None
        for delay in (0, 0.25, 0.75, 1.5):
            if delay:
                await asyncio.sleep(delay)
            run = await api.get()
            _binding(run, cfg)
            if run.status != "RUNNING" or run.general_access not in (None, "FOLLOW_USER_SETTING"):
                break
            _pricing(run, cfg)
    verify_run(run, cfg)


def check_pricing(info: Any) -> None:
    """Accept only the two repeatable, flat, all-inclusive events."""
    events = getattr(getattr(info, "pricing_per_event", None), "actor_charge_events", None)
    if getattr(info, "pricing_model", None) != "PAY_PER_EVENT":
        raise RunCheckFailed(RunIssue.MODEL)
    # Apify's run schema makes the platform surcharge opt-in and nullable.
    # Also reject conflicting camel-case extras retained by the pinned SDK.
    for field in (
        "is_ppe_platform_usage_paid_by_user",
        "isPpePlatformUsagePaidByUser",
        "isPPEPlatformUsagePaidByUser",
    ):
        flag = getattr(info, field, None)
        if flag is not False and flag is not None:
            raise RunCheckFailed(RunIssue.COST)
    if not isinstance(events, dict) or events.keys() != _ZERO.keys():
        raise RunCheckFailed(RunIssue.EVENTS)
    if events[_LEAD].is_primary_event is not True or events[_SCAN].is_primary_event:
        raise RunCheckFailed(RunIssue.PRIMARY)
    if any(e.is_one_time_event for e in events.values()):
        raise RunCheckFailed(RunIssue.ONCE)
    if any(e.event_tiered_pricing_usd is not None for e in events.values()):
        raise RunCheckFailed(RunIssue.TIERS)
    try:
        prices = {k: Decimal(str(e.event_price_usd)) for k, e in events.items()}
        billing.check_prices(prices, synthetic=False)
    except (ArithmeticError, TypeError, ValueError):
        raise RunCheckFailed(RunIssue.PRICE) from None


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
        if counts is None:
            raise RunCheckFailed(RunIssue.COUNTS)
        _verify(
            isinstance(counts, dict)
            and counts.keys() <= _ZERO.keys()
            and all(type(n) is int and n >= 0 for n in counts.values())
        )
        return {**_ZERO, **counts}

    async def _check_journal(self) -> None:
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
        self._observed = await self._totals()
        _verify(self._observed == self._confirmed)
        self._uncertain = False

    def _record(self, event: str, offset: int, count: int, fingerprint: str) -> dict:
        _verify(offset == self._confirmed[event] and count > 0 and len(fingerprint) == 64)
        record = dict(self.identity, event=event, offset=offset, count=count, sha256=fingerprint)
        return {**record, "key": digest(encoded(record))}

    async def _write(self, record: dict, phase: str, previous: str | None) -> None:
        key = f"BILLING-{record['event']}-{record['offset']}"
        await self._check_journal()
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
