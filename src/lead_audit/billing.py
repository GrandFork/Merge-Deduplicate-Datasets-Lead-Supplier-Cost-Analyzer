"""Simulation only. The event journal and simulated provider commit independently.

A missing acknowledgment is reconciled against both the provider receipt and
the event totals. Neither elapsed time nor an idempotency key authorizes resending.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

_RATES = {"source-row": 10, "new-lead": 220}
_MILLION = Decimal(1_000_000)


class Held(ValueError):
    """Unresolved event. Stop work pending reconciliation."""


def _units(count: int) -> int:
    if type(count) is not int or not 0 <= count < 2**63:
        raise ValueError("Use nonnegative whole event counts")
    return count


def _price(amount: str | int | Decimal) -> Decimal:
    if not isinstance(amount, (str, int, Decimal)) or not re.fullmatch(
        r"[0-9]+(?:\.[0-9]{1,6})?", str(amount)
    ):
        raise ValueError("Use a nonnegative USD amount with up to six decimal places")
    return Decimal(amount)


def _fee(event: str, count: int) -> Decimal:
    if event not in _RATES:
        raise ValueError("Unknown billable event")
    return _RATES[event] * _units(count) / _MILLION


def quote(scanned: int, delivered: int) -> Decimal:
    return _fee("source-row", scanned) + _fee("new-lead", delivered)


def savings(
    avoidable_count: int | None, price_per_thousand: str | Decimal | None, actor_fee: Decimal | None
) -> Decimal | None:
    if avoidable_count is None or price_per_thousand is None or actor_fee is None:
        return None
    return _units(avoidable_count) * _price(price_per_thousand) / 1000 - actor_fee


def check_prices(prices: Mapping[str, str | Decimal], *, synthetic: bool) -> None:
    if (
        synthetic is not False
        or prices.keys() != _RATES.keys()
        or any(_price(prices[k]) != _fee(k, 1) for k in _RATES)
    ):
        raise ValueError("Verify event rates and disable default charges before processing")


@dataclass(frozen=True)
class EventBatch:
    event: str
    count: int
    key: str


@dataclass(frozen=True)
class Receipt:
    key: str
    charged: int
    replayed: bool


@dataclass
class Simulated:
    """Local stand-in for independently reported payment receipts, with optional per-batch limits."""

    limit: dict[str, int] = field(default_factory=dict)

    def charge(self, db: sqlite3.Connection, run: str, key: str, batch: EventBatch) -> int:
        charged = min(batch.count, _units(self.limit.get(batch.event, batch.count)))
        with db:
            db.execute("INSERT INTO simulated VALUES(?,?,?,?)", (run, key, batch.event, charged))
        return charged


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
    run TEXT PRIMARY KEY, finished INTEGER
);
CREATE TABLE IF NOT EXISTS attempts(
    run TEXT REFERENCES runs(run) ON DELETE CASCADE,
    key TEXT, event TEXT, requested INTEGER, created INTEGER, acknowledged INTEGER,
    PRIMARY KEY(run,key)
);
CREATE TABLE IF NOT EXISTS simulated(
    run TEXT REFERENCES runs(run) ON DELETE CASCADE,
    key TEXT, event TEXT, charged INTEGER,
    PRIMARY KEY(run,key)
);
"""
_HOLD = "Charge evidence does not reconcile. Hold delivery for review."


def _id(*fields: str) -> str:
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


@contextmanager
def _storage(root: Path, account: str) -> Iterator[sqlite3.Connection]:
    folder = root / "billing"
    path = folder / (_id(account) + ".db")
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if lock.tell() and not path.is_file():
                raise Held(_HOLD)
            with closing(sqlite3.connect(path)) as db:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA secure_delete=ON")
                if not lock.tell():
                    db.executescript(_SCHEMA)
                    lock.write(b"initialized")
                    lock.flush()
                yield db
    except (OSError, sqlite3.Error):
        raise Held("Event journal unavailable. Restore the restricted ledger.") from None


def sweep(root: Path, account: str, now: datetime) -> int:
    """Purge only completed operations. A held journal must survive a maintenance pass."""
    with _storage(root, account) as db, db:
        return db.execute(
            "DELETE FROM runs WHERE finished<=?", (int(now.timestamp()) - 180 * 86400,)
        ).rowcount


class Ledger:
    def __init__(
        self,
        root: Path,
        operation_id: str,
        *,
        account: str = "local",
        now: datetime | None = None,
        cap: str | int | Decimal | None = None,
        ceiling: str | int | Decimal | None = None,
        adapter: Simulated | None = None,
        commercial: bool = False,
    ):
        if commercial or (adapter is not None and not isinstance(adapter, Simulated)):
            raise ValueError("This build only supports simulated charges")
        self.root = root
        self.account = account
        self.run = _id(account, operation_id)
        self.at = int((now or datetime.now(UTC)).timestamp())
        self.limit = min((_price(v) for v in (cap, ceiling) if v is not None), default=None)
        self.provider = adapter if adapter is not None else Simulated()
        with _storage(root, account) as db, db:
            db.execute("INSERT OR IGNORE INTO runs(run) VALUES(?)", (self.run,))

    def _counts(self, db: sqlite3.Connection) -> dict[str, int]:
        result = dict.fromkeys(_RATES, 0)
        result.update(
            db.execute(
                "SELECT event,sum(charged) FROM simulated WHERE run=? GROUP BY event", (self.run,)
            )
        )
        return result

    def counts(self) -> dict[str, int]:
        with _storage(self.root, self.account) as db:
            return self._counts(db)

    def total(self) -> Decimal:
        return sum((_fee(k, v) for k, v in self.counts().items()), Decimal(0))

    def _reconcile(self, db: sqlite3.Connection) -> dict[str, int]:
        # A run has at most one unsettled attempt. Match its key, event, count
        # and aggregate totals even if the retry window has already elapsed.
        pending = db.execute(
            """
            SELECT a.key,a.event,a.requested,s.charged
            FROM attempts a LEFT JOIN simulated s
            ON s.run=a.run AND s.key=a.key AND s.event=a.event
            WHERE a.run=? AND a.acknowledged IS NULL
        """,
            (self.run,),
        ).fetchall()
        totals = self._counts(db)
        expected = dict.fromkeys(_RATES, 0)
        expected.update(
            db.execute(
                """
            SELECT event,sum(acknowledged) FROM attempts
            WHERE run=? AND acknowledged IS NOT NULL GROUP BY event
        """,
                (self.run,),
            )
        )
        if pending:
            key, event, requested, actual = pending[0]
            if len(pending) != 1 or actual != requested:
                raise Held(_HOLD)
            expected[event] += actual
        if expected != totals:
            raise Held(_HOLD)
        if pending:
            with db:
                db.execute(
                    "UPDATE attempts SET acknowledged=? WHERE run=? AND key=?",
                    (actual, self.run, key),
                )
        return totals

    def reconcile_pending(self) -> None:
        with _storage(self.root, self.account) as db:
            self._reconcile(db)

    def _budget(
        self, db: sqlite3.Connection, totals: dict[str, int], event: str, count: int
    ) -> None:
        cost = _fee(event, count)
        run = db.execute("SELECT finished FROM runs WHERE run=?", (self.run,)).fetchone()
        if not run or (run[0] is not None and count):
            raise Held("The event journal is closed")
        if (
            self.limit is not None
            and cost + quote(totals["source-row"], totals["new-lead"]) > self.limit
        ):
            raise ValueError("Insufficient budget for the remaining events")

    def finish(self) -> None:
        with _storage(self.root, self.account) as db, db:
            self._reconcile(db)
            db.execute(
                "UPDATE runs SET finished=coalesce(finished,?) WHERE run=?", (self.at, self.run)
            )


async def require_budget(ledger: Ledger, event: str, count: int) -> None:
    with _storage(ledger.root, ledger.account) as db:
        ledger._budget(db, ledger._reconcile(db), event, count)


async def reconcile_charge(ledger: Ledger, batch: EventBatch) -> Receipt:
    _fee(batch.event, batch.count)
    if not batch.key:
        raise ValueError("A stable event batch key is required")
    key = _id(ledger.run, batch.event, batch.key)
    with _storage(ledger.root, ledger.account) as db:
        totals = ledger._reconcile(db)
        prior = db.execute(
            "SELECT requested,acknowledged FROM attempts WHERE run=? AND key=?", (ledger.run, key)
        ).fetchone()
        if prior:
            if prior != (batch.count, batch.count):
                raise Held(_HOLD)
            return Receipt(key, batch.count, True)
        ledger._budget(db, totals, batch.event, batch.count)
        if not batch.count:
            return Receipt(key, 0, False)
        with db:
            db.execute(
                "INSERT INTO attempts VALUES(?,?,?,?,?,NULL)",
                (ledger.run, key, batch.event, batch.count, ledger.at),
            )
        try:
            actual = ledger.provider.charge(db, ledger.run, key, batch)
        except OSError:
            raise Held("Charge acknowledgment lost. Reconcile before continuing.") from None
        if actual != batch.count:
            raise Held(_HOLD)
        ledger._reconcile(db)
        return Receipt(key, actual, False)
