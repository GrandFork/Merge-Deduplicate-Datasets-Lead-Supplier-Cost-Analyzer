"""UTC supplier windows. Persistent data stays under the restricted state directory.

A local advisory lock serializes short slot updates and protects frozen data throughout
delivery. A persisted freeze survives process loss. Remote writers must also claim the
restricted storage generation before restoring this local adapter.
"""

from __future__ import annotations

import fcntl
import json
import re
import secrets
import sqlite3
import zlib
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from . import state
from .contracts import Snapshot, Spec, processing_options
from .delivery import Ports, charges, write_json
from .index import Index
from .sources import require_space
from .state import RULES, Scope

_DAY = 86_400
_CHUNK = 3_900_000
_ID = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,255}")
_SCHEMA = """
PRAGMA auto_vacuum = FULL;
PRAGMA secure_delete = ON;
CREATE TABLE IF NOT EXISTS config(id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS periods(
    day TEXT PRIMARY KEY, status TEXT, fingerprint TEXT, run TEXT, changed INTEGER
);
CREATE TABLE IF NOT EXISTS deliveries(
    op TEXT PRIMARY KEY, supplier TEXT, delivery TEXT, day TEXT, created INTEGER,
    fingerprint TEXT, manifest TEXT, checksum TEXT, status TEXT, selected INTEGER, scanned INTEGER
);
CREATE INDEX IF NOT EXISTS by_day ON deliveries(day, supplier, delivery);
CREATE TABLE IF NOT EXISTS chunks(
    op TEXT, seq INTEGER, body BLOB, PRIMARY KEY(op,seq)
);
CREATE TABLE IF NOT EXISTS audit(
    day TEXT, action TEXT, supplier TEXT, delivery TEXT, run TEXT, at INTEGER
);
"""


class _Corrupt(ValueError):
    """A supplier receipt no longer agrees with the stored rows."""


def _digest(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ValueError("Use a stable group, supplier or delivery ID.")
    return value


def _date(value: object) -> date:
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return date.fromisoformat(value)
    except ValueError:
        pass
    raise ValueError("Use an explicit UTC window in YYYY-MM-DD format.")


def validate_group(spec: Spec) -> dict:
    group = spec.raw.get("group")
    if not isinstance(group, dict) or not spec.raw.get("history", {}).get("scope"):
        raise ValueError("Grouped delivery requires a group and an initialized history scope.")
    _identifier(group.get("id"))
    if spec.action == "purge":
        return group
    ids = group.get("expected")
    if not isinstance(ids, list) or not 1 <= len(ids) <= 20:
        raise ValueError("Name one to twenty expected suppliers.")
    expected = sorted(_identifier(i) for i in ids)
    if len(set(expected)) != len(ids) or any(s["id"] not in ids for s in spec.suppliers):
        raise ValueError("Expected supplier IDs must be unique and include all suppliers.")
    first = _date(group.get("firstWindow"))
    if "window" in group and _date(group["window"]) < first:
        raise ValueError("A window cannot precede the first scheduled day.")
    return {**group, "expected": expected}


def _stage_day(group: dict, spec: Spec, ports: Ports) -> str:
    if "resolution" in group:
        raise ValueError("Use finalize for manual resolution.")
    if "window" in group:
        day = _date(group["window"])
    else:
        try:
            completed = datetime.fromisoformat(spec.raw.get("finishedAt", ""))
            if completed.utcoffset() is None:
                raise ValueError
            day = completed.astimezone(UTC).date()
        except (TypeError, ValueError, OverflowError):
            raise ValueError("Provide a completion timestamp with timezone or a window.") from None
    if not _date(group["firstWindow"]) <= day <= ports.now.astimezone(UTC).date():
        raise ValueError("Stage only days from the first scheduled day through today UTC.")
    return day.isoformat()


def _summary(status: str, day: str, *, scanned: int = 0, **details: object) -> dict:
    return {
        "status": status,
        "window": day,
        "delivered": 0,
        "scanned": scanned,
        "charges": charges(scanned),
        **details,
    }


@contextmanager
def _store(spec: Spec, ports: Ports, group: dict) -> Iterator[tuple[sqlite3.Connection, Scope]]:
    scope = Scope.from_raw(ports.root / "state", spec.raw, ports.account, ports.now)
    folder = ports.root / "state" / "windows" / scope.path.name
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = folder / "staging.db"
    marker = folder / "owner.lock"
    if (
        folder.is_symlink()
        or folder.stat().st_mode & 0o077
        or path.is_symlink()
        or marker.is_symlink()
    ):
        raise ValueError("Use a restricted staging directory.")
    with marker.open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("This group is busy. Retry after the active run.") from None
        if lock.tell() and (not path.is_file() or not path.stat().st_size):
            raise ValueError("Missing staged state. Restore the group before retrying.")
        path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(path)) as db:
            db.row_factory = sqlite3.Row
            if not lock.tell():
                db.executescript(_SCHEMA)
            else:
                db.execute("PRAGMA secure_delete=ON")
            if spec.action != "purge":
                config = {k: v for k, v in group.items() if k not in {"window", "resolution"}}
                # Source rules affect the stored snapshot. A later finalize must
                # not silently consume rows prepared with different settings.
                features = processing_options(spec.raw)
                if features:
                    config["processing"] = features
                fingerprint = _digest([RULES, scope.retention_days, config])
                with db:
                    db.execute("INSERT OR IGNORE INTO config VALUES (1,?)", (fingerprint,))
                    if (
                        db.execute("SELECT fingerprint FROM config WHERE id=1").fetchone()[0]
                        != fingerprint
                    ):
                        raise ValueError(
                            "Group configuration changed. Use a new group or restore settings."
                        )
            if not lock.tell():
                lock.write(b"1")
                lock.flush()
            yield db, scope


def _sweep(db: sqlite3.Connection, now: int) -> int:
    with db:
        # Unresolved delivery can outlive staging TTL. Only its verified operation
        # can release the frozen inputs needed to rebuild and reconcile the output.
        removed = db.execute(
            """UPDATE deliveries SET selected=0,
                   status=CASE WHEN status='PENDING' THEN 'UNCONFIRMED' ELSE 'EXPIRED' END
               WHERE created<=? AND status IN ('READY','PENDING')
                 AND day NOT IN (SELECT day FROM periods WHERE status='FROZEN')""",
            (now - 7 * _DAY,),
        ).rowcount
        if removed:
            db.execute("""DELETE FROM chunks WHERE op IN (
                SELECT op FROM deliveries WHERE status IN ('EXPIRED','UNCONFIRMED'))""")
        # Retain permanent tombstones for closed days, but age out individual receipts.
        db.execute(
            "DELETE FROM deliveries WHERE day IN (SELECT day FROM periods WHERE status!='FROZEN' AND changed<=?)",
            (now - 180 * _DAY,),
        )
    return removed


async def purge_group(spec: Spec, ports: Ports) -> dict:
    """Use the same lock order for maintenance, history initialization and delivery."""
    group = validate_group(spec)
    confirmation = spec.raw.get("confirmation")
    if confirmation is not None and confirmation != spec.raw["history"]["scope"]:
        raise ValueError("Confirm the exact history scope to remove this group's staged data.")
    with _store(spec, ports, group) as (db, scope):
        if (
            confirmation is not None
            and db.execute("SELECT 1 FROM periods WHERE status='FROZEN'").fetchone()
        ):
            raise ValueError("Recover the frozen delivery before resetting this group.")
        summary: dict = await state.purge(scope, ports.now, confirmation)
        if confirmation is None:
            removed = _sweep(db, int(ports.now.timestamp()))
        else:
            with db:
                removed = db.execute(
                    "SELECT count(*) FROM deliveries WHERE status IN ('READY','PENDING')"
                ).fetchone()[0]
                db.execute("DELETE FROM chunks")
                db.execute("DELETE FROM deliveries")
                db.execute("DELETE FROM periods")
                db.execute("DELETE FROM audit")
                db.execute("DELETE FROM config")
        return {**summary, "staged": {"stagedRemoved": removed}}


def _write_chunks(db: sqlite3.Connection, op: str, snap: Snapshot) -> list[str]:
    checksums: list[str] = []
    digest = sha256()
    count = 0
    with snap.path.open("rb") as stream:
        while data := stream.read(_CHUNK):
            digest.update(data)
            count += data.count(b"\n")
            chunk = zlib.compress(data, 1)
            require_space(snap.path.parent, len(chunk))
            db.execute("INSERT INTO chunks VALUES (?,?,?)", (op, len(checksums), chunk))
            checksums.append(sha256(chunk).hexdigest())
    if digest.hexdigest() != snap.digest or count != snap.count:
        raise ValueError("Supplier snapshot changed during staging.")
    return checksums


async def stage(spec: Spec, snapshot: Snapshot, ports: Ports) -> dict:
    """Store a verified candidate before metering. Only confirmed scans become ready."""
    from . import billing

    group = validate_group(spec)
    day = _stage_day(group, spec, ports)
    supplier = snapshot.supplier_id
    delivery = _identifier(spec.raw.get("upstreamRunId", spec.batch_id))
    if (
        snapshot.role != "supplier"
        or len(spec.suppliers) != 1
        or spec.suppliers[0]["id"] != supplier
        or len(spec.suppliers[0].get("sources", [])) != 1
        or spec.suppliers[0]["sources"][0]["id"] != snapshot.source_id
    ):
        raise ValueError("Stage exactly one selected source for one supplier.")
    now = int(ports.now.timestamp())
    receipt: dict = {"supplierId": supplier, "deliveryId": delivery}
    meta = {
        "schema": 1,
        "day": day,
        "supplier": spec.suppliers[0],
        "delivery": delivery,
        "source": snapshot.source_id,
        "count": snapshot.count,
        "digest": snapshot.digest,
        "version": snapshot.version,
        "mapping": snapshot.mapping,
        "exclusions": _digest(spec.exclusions) if spec.exclusions else None,
    }
    with _store(spec, ports, group) as (db, scope):
        await state.ensure(scope)
        _sweep(db, now)
        op = _digest(["stage", scope.path.name, supplier, delivery])
        existing = db.execute("SELECT * FROM deliveries WHERE op=?", (op,)).fetchone()
        if existing and existing["fingerprint"] != _digest(meta):
            raise ValueError("Delivery ID already used with different inputs.")
        if existing and existing["status"] in ("READY", "CLOSED"):
            return _summary("REPLAY", day, **receipt)
        if existing and existing["status"] in ("EXPIRED", "UNCONFIRMED"):
            return _summary("HELD", day, reason="expired", **receipt)
        if db.execute("SELECT 1 FROM periods WHERE day=?", (day,)).fetchone():
            return _summary("HELD", day, reason="frozen_or_closed", **receipt)

        ledger = billing.Ledger(
            ports.root / "state",
            op,
            cap=spec.raw.get("maxChargeUsd"),
            ceiling=ports.ceiling,
            adapter=ports.adapter,
            now=ports.now,
            account=ports.account,
        )
        paid = ledger.counts()["source-row"]
        try:
            ledger.reconcile_pending()
            if snapshot.count > paid:
                await billing.require_budget(ledger, "source-row", snapshot.count - paid)
            with db:
                if existing:
                    # A retry may restore the same verified bytes after a lost acknowledgment.
                    db.execute("DELETE FROM chunks WHERE op=?", (op,))
                manifest = {**meta, "chunks": _write_chunks(db, op, snapshot)}
                db.execute(
                    "INSERT OR REPLACE INTO deliveries VALUES (?,?,?,?,?,?,?,?,'PENDING',0,0)",
                    (
                        op,
                        supplier,
                        delivery,
                        day,
                        existing["created"] if existing else now,
                        _digest(meta),
                        json.dumps(manifest),
                        _digest(manifest),
                    ),
                )
            for start in range(0, snapshot.count, 2000):
                batch = billing.EventBatch(
                    "source-row", min(2000, snapshot.count - start), str(start)
                )
                await billing.reconcile_charge(ledger, batch)
            if ledger.counts()["source-row"] != snapshot.count:
                raise billing.Held("The staged scan is unconfirmed. Reconcile before retrying.")
            ledger.finish()
            if ports.meter:
                await ports.meter.scanned(snapshot.count - paid, _digest(meta))
        except ValueError:
            charged = ledger.counts()["source-row"] - paid
            held = _summary("HELD", day, scanned=charged, **receipt)
            held.update(action="stage", runId=ports.run_id, simulated=True)
            write_json(ports.output / "SUMMARY.json", held)
            raise
        with db:
            db.execute(
                "UPDATE deliveries SET status='READY',scanned=? WHERE op=?", (snapshot.count, op)
            )
            active = [
                r[0]
                for r in db.execute(
                    "SELECT delivery FROM deliveries WHERE day=? AND supplier=? AND status='READY' ORDER BY delivery",
                    (day, supplier),
                )
            ]
            db.execute(
                "UPDATE deliveries SET selected=? WHERE day=? AND supplier=? AND status='READY'",
                (len(active) == 1, day, supplier),
            )
        if len(active) > 1:
            return _summary(
                "HELD", day, scanned=snapshot.count - paid, conflicts={supplier: active}, **receipt
            )
        return _summary("STAGED", day, scanned=snapshot.count - paid, **receipt)


def _close(db: sqlite3.Connection, day: str, ports: Ports, status: str, run: str) -> None:
    # Caller commits the tombstone and any manual audit record in one transaction.
    db.execute(
        "INSERT OR REPLACE INTO periods VALUES (?,?,NULL,?,?)",
        (day, status, run, int(ports.now.timestamp())),
    )
    db.execute("DELETE FROM chunks WHERE op IN (SELECT op FROM deliveries WHERE day=?)", (day,))
    db.execute("UPDATE deliveries SET status='CLOSED' WHERE day=?", (day,))


def _resolve(db: sqlite3.Connection, group: dict, ports: Ports, day: str) -> dict | None:
    resolution = group.get("resolution")
    if (
        not isinstance(resolution, dict)
        or resolution.get("groupId") != group["id"]
        or resolution.get("window") != day
        or group.get("window") != day
    ):
        raise ValueError("Confirm the exact group ID and unresolved UTC day.")
    action = resolution.get("action")
    supplier, delivery = resolution.get("supplierId"), resolution.get("deliveryId")
    with db:
        if action == "skip":
            if supplier is not None or delivery is not None:
                raise ValueError("Skip a whole day without supplier or delivery IDs.")
            _close(db, day, ports, "SKIPPED", ports.run_id)
        elif action == "select":
            candidates = db.execute(
                "SELECT delivery,status FROM deliveries WHERE day=? AND supplier=?",
                (day, _identifier(supplier)),
            ).fetchall()
            active = {r["delivery"] for r in candidates if r["status"] == "READY"}
            if len(candidates) < 2 or _identifier(delivery) not in active:
                raise ValueError("Select an available delivery from the disputed supplier slot.")
            db.execute(
                "UPDATE deliveries SET selected=(delivery=?) WHERE supplier=? AND day=? AND status='READY'",
                (delivery, supplier, day),
            )
        else:
            raise ValueError("Use select or skip to resolve a window.")
        db.execute(
            "INSERT INTO audit VALUES (?,?,?,?,?,?)",
            (day, action, supplier, delivery, ports.run_id, int(ports.now.timestamp())),
        )
    if action == "skip":
        return _summary("SKIPPED", day)
    return None


def _blocked(rows: list[sqlite3.Row], expected: list[str], day: str) -> dict | None:
    missing, expired, pending, conflicts = [], [], [], {}
    for supplier in expected:
        candidates = [r for r in rows if r["supplier"] == supplier]
        active = [r for r in candidates if r["status"] == "READY"]
        if any(r["status"] in ("PENDING", "UNCONFIRMED") for r in candidates):
            pending.append(supplier)
        elif not candidates:
            missing.append(supplier)
        elif not active:
            expired.append(supplier)
        elif sum(r["selected"] for r in active) != 1:
            conflicts[supplier] = [r["delivery"] for r in active]
    if conflicts or expired or pending or missing:
        status = "HELD" if conflicts or expired or pending else "WAITING"
        return _summary(
            status, day, missing=missing, expired=expired, pending=pending, conflicts=conflicts
        )
    return None


def _restore(db: sqlite3.Connection, row: sqlite3.Row, path: Path) -> tuple[Snapshot, dict]:
    manifest = json.loads(row["manifest"])
    if (
        _digest(manifest) != row["checksum"]
        or manifest["schema"] != 1
        or manifest["supplier"]["id"] != row["supplier"]
        or manifest["day"] != row["day"]
        or manifest["delivery"] != row["delivery"]
        or manifest["count"] != row["scanned"]
    ):
        raise _Corrupt("Invalid slot manifest.")
    digest = sha256()
    count = 0
    chunks = db.execute("SELECT seq,body FROM chunks WHERE op=? ORDER BY seq", (row["op"],))
    seen = 0
    checksums = manifest["chunks"]
    with path.open("xb") as out:
        for seq, blob in chunks:
            if seq != seen or seen >= len(checksums) or sha256(blob).hexdigest() != checksums[seen]:
                raise _Corrupt("Staged chunk changed.")
            seen += 1
            decoder = zlib.decompressobj()
            data = decoder.decompress(blob, _CHUNK + 1)
            if len(data) > _CHUNK or not decoder.eof:
                raise _Corrupt("Invalid staged chunk.")
            require_space(path.parent, len(data))
            count += data.count(b"\n")
            digest.update(data)
            out.write(data)
    if (
        seen != len(checksums)
        or digest.hexdigest() != manifest["digest"]
        or count != manifest["count"]
    ):
        raise _Corrupt("Staged rows changed.")
    return Snapshot(
        manifest["source"],
        row["supplier"],
        count,
        manifest["digest"],
        manifest["version"],
        "supplier",
        manifest["mapping"],
        path,
    ), manifest


async def _prepare(
    spec: Spec,
    ports: Ports,
    db: sqlite3.Connection,
    rows: list[sqlite3.Row],
    group: dict,
    day: str,
    batch: str,
    folder: Path,
) -> tuple[Spec, list[Snapshot]] | dict:
    overrides = {s["id"]: s for s in spec.suppliers}
    stages = []
    suppliers = []
    snapshots: list[Snapshot] = []
    for row in rows:
        stages.append(
            {
                "supplierId": row["supplier"],
                "deliveryId": row["delivery"],
                "scanned": row["scanned"],
                "accepted": bool(row["selected"]),
            }
        )
        if not row["selected"]:
            continue
        try:
            snap, meta = _restore(db, row, folder / f"stage-{len(snapshots)}.jsonl")
        except (_Corrupt, json.JSONDecodeError, KeyError, TypeError, zlib.error):
            return _summary("HELD", day, corrupt=[row["supplier"]])
        if meta["exclusions"] and meta["exclusions"] != _digest(spec.exclusions):
            raise ValueError("Finalization must use the staged exclusion settings.")
        snapshots.append(snap)
        supplier = meta["supplier"]
        pricing = overrides.get(row["supplier"], {})
        for key in ("spendUsd", "period", "scope"):
            if key in pricing:
                supplier[key] = pricing[key]
        suppliers.append(supplier)
    if spec.exclusions:
        from .sources import snapshot

        crm = replace(spec, raw={**spec.raw, "suppliers": []})
        snapshots.extend(await snapshot(crm, folder, ports.resources, now=ports.now))
    if len({s.source_id for s in snapshots}) != len(snapshots):
        raise ValueError("Use a different source ID for every supplier and exclusion list.")
    normalized = {k: v for k, v in group.items() if k != "resolution"}
    settings = Spec(
        {
            **spec.raw,
            "batchId": batch,
            "group": {**normalized, "window": day},
            "suppliers": suppliers,
            "_stagedRows": sum(r["scanned"] for r in rows),
            "_stageManifest": stages,
        }
    )
    return settings, snapshots


async def finalize(spec: Spec, ports: Ports, *, compare: Callable | None = None) -> dict:
    """At 00:15 UTC the scheduler calls this without a window. Never jump a gap."""
    from . import delivery

    group = validate_group(spec)
    with _store(spec, ports, group) as (db, scope):
        now = int(ports.now.timestamp())
        _sweep(db, now)
        last = db.execute(
            "SELECT MAX(day) FROM periods WHERE status IN ('COMPLETE','SKIPPED')"
        ).fetchone()[0]
        day = (_date(last) + timedelta(days=1)).isoformat() if last else group["firstWindow"]
        requested = group.get("window", day)
        if requested < day:
            receipt = db.execute(
                "SELECT run,status FROM periods WHERE day=?", (requested,)
            ).fetchone()
            if not receipt:
                raise ValueError("Missing window receipt. Restore the group before retrying.")
            return _summary(
                "REPLAY", requested, originalRunId=receipt["run"], previous=receipt["status"]
            )
        if requested != day or _date(day) >= ports.now.astimezone(UTC).date():
            return _summary(
                "WAITING", day, reason="oldest_unresolved" if requested != day else "day_open"
            )
        frozen = db.execute("SELECT * FROM periods WHERE day=?", (day,)).fetchone()
        if frozen and compare is None:
            original = ports.journal(frozen["run"])
            if (original / "operation.json").exists() and not (original / "done.json").exists():
                return _summary("HELD", day, reason="recovery_required", operationId=frozen["run"])
        if "resolution" in group:
            if frozen:
                return _summary("HELD", day, reason="frozen")
            if result := _resolve(db, group, ports, day):
                return result
        rows = db.execute(
            "SELECT * FROM deliveries WHERE day=? ORDER BY supplier,delivery", (day,)
        ).fetchall()
        if blocked := _blocked(rows, group["expected"], day):
            return blocked
        with TemporaryDirectory(dir=ports.root) as folder:
            batch = _digest(["group", scope.path.name, day])
            prepared = await _prepare(spec, ports, db, rows, group, day, batch, Path(folder))
            if isinstance(prepared, dict):
                return prepared
            settings, snapshots = prepared
            fingerprint = delivery.fingerprint(settings, snapshots)
            if frozen and frozen["fingerprint"] != fingerprint:
                raise ValueError(
                    "This window is frozen. Restore the original finalization settings."
                )
            if not frozen:
                if spec.exclusions:
                    # A malformed required list must be correctable before freezing.
                    check_path = Path(folder) / "preflight.sqlite"
                    with Index(
                        check_path, spec.entity, secrets.token_bytes(32), config=settings.raw
                    ) as index:
                        await delivery.validate_crm(index, snapshots, settings)
                    check_path.unlink()
                with db:
                    db.execute(
                        "INSERT INTO periods VALUES (?,'FROZEN',?,?,?)",
                        (day, fingerprint, ports.run_id, now),
                    )
            result = await (compare or delivery.compare)(settings, snapshots, ports, staged=True)
            if result["status"] == "REPLAY":
                op = result.get("previous", {}).get("operationId")
                if not op or not (ports.journal(op) / "done.json").is_file():
                    return _summary("HELD", day, reason="recovery_required", operationId=op)
            if result["status"] in ("COMPLETE", "REPLAY"):
                run = result.get("previous", {}).get("runId", ports.run_id)
                with db:
                    _close(db, day, ports, "COMPLETE", run)
            return result
