"""Transactional delivery. Only a reconciled result may cross the enrichment boundary."""

from __future__ import annotations

import fcntl
import gzip
import hashlib
import json
import os
import re
import secrets
import shutil
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from .contracts import Row, Snapshot, Spec, processing_options

if TYPE_CHECKING:
    from .meter import Meter


def encoded(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    tmp = path.with_suffix("." + uuid4().hex + ".tmp")
    with tmp.open("xb") as fh:
        fh.write(encoded(value))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_json(path: Path) -> dict:
    return json.loads(path.read_bytes())


def safe_id(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,180}", value):
        raise ValueError("Use a safe run identifier.")
    return value


@dataclass
class Ports:
    root: Path
    resources: dict[str, Path]
    account: str = "local"
    run_id: str = field(default_factory=lambda: uuid4().hex)
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    actor_id: str = "local-actor"
    preview_counts: dict[str, int] | None = None
    ceiling: str | None = None
    adapter: Any = None
    hook: Callable[[str], None] | None = None

    @property
    def output(self) -> Path:
        return self.root / "runs" / safe_id(self.run_id)

    workbooks: dict[str, tuple[str, str]] = field(default_factory=dict)
    temporary_inputs: list[Path] = field(default_factory=list)
    demo: bool = False
    meter: Meter | None = None

    def cleanup_inputs(self) -> None:
        for key, path in list(self.resources.items()):
            if path in self.temporary_inputs:
                del self.resources[key]
                if self.preview_counts is not None:
                    self.preview_counts.pop(key, None)
        for path in self.temporary_inputs:
            path.unlink(missing_ok=True)
        self.temporary_inputs.clear()
        self.workbooks.clear()

    def event(self, event: str) -> None:
        if self.hook is not None:
            self.hook(event)

    def journal(self, op: str) -> Path:
        return self.root / "state" / "operations" / digest(encoded([self.account, safe_id(op)]))


def may_enrich(summary: dict, run_succeeded: bool) -> bool:
    return (
        run_succeeded is True
        and summary.get("action") in ("compare", "finalize")
        and summary.get("status") == "COMPLETE"
        and type(summary.get("delivered")) is int
        and summary["delivered"] > 0
    )


def charges(scan: int = 0, delivery: int = 0) -> dict:
    from .billing import quote

    return {
        "source-row": scan,
        "new-lead": delivery,
        "totalUsd": format(quote(scan, delivery), "f"),
    }


def output_batches(rows: Iterable[dict]) -> Iterator[tuple[int, bytes]]:
    """JSONL newlines cover separators. Reserve two extra bytes for an API array."""
    chunk = bytearray()
    count = 0
    for row in rows:
        line = encoded(row) + b"\n"
        if len(line) + 2 >= 4_000_000:
            raise ValueError("A merged lead exceeds the single-record byte limit.")
        if count == 1000 or len(chunk) + len(line) + 2 >= 4_000_000:
            yield count, bytes(chunk)
            chunk.clear()
            count = 0
        chunk.extend(line)
        count += 1
    if count:
        yield count, bytes(chunk)


def fingerprint(spec: Spec, snapshots: list[Snapshot]) -> str:
    # Operational settings (cap, initialize) may change on a retry. Content cannot.
    settings = {
        k: v
        for k, v in spec.raw.items()
        if k
        not in {
            "maxChargeUsd",
            "history",
            "finishedAt",
            "webhook",
            "excelReport",
            "matchBy",
            "smartMatching",
            "filters",
            "filterMode",
            "preserveCustomFields",
        }
    }
    settings.update(processing_options(spec.raw))
    settings["history"] = {
        k: v for k, v in spec.raw.get("history", {}).items() if k != "initialize"
    }
    fixed = sorted(
        (s.role, s.source_id, s.supplier_id, s.count, s.version, s.digest, s.mapping)
        for s in snapshots
    )
    return digest(encoded([settings, fixed]))


def _size(root: Path) -> int:
    n = 0
    for parent, _, files in os.walk(root):
        for file in files:
            try:
                n += (Path(parent) / file).stat().st_size
            except FileNotFoundError:
                pass
    return n


def checkpoint(root: Path, diag: dict, estimated: int = 0) -> None:
    fs = shutil.disk_usage(root)
    if fs.used + estimated >= fs.total * 0.75:
        raise ValueError("Insufficient disk headroom. Increase run memory and available disk.")
    diag["peakDiskBytes"] = max(diag.get("peakDiskBytes", 0), _size(root))


def _file(path: Path, rows: int) -> dict:
    with path.open("rb") as fh:
        sha = hashlib.file_digest(fh, "sha256").hexdigest()
    return {"name": path.name, "bytes": path.stat().st_size, "sha256": sha, "rows": rows}


def verify_manifest(output: Path, files: list[dict]) -> None:
    for f in files:
        name = f["name"]
        path = output / name
        if (
            name != Path(name).name
            or not path.is_file()
            or _file(path, f["rows"])["sha256"] != f["sha256"]
        ):
            raise ValueError("A delivery file failed integrity checks. Keep this run on hold.")


@contextmanager
def _lock(journal: Path):
    journal.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (journal / "lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("This operation is already active.") from None
        yield


def _record(path: Path, entry: dict, *, existing_required=False) -> None:
    if path.exists():
        if read_json(path) != entry:
            raise ValueError("Journal and rebuilt inputs disagree.")
    elif existing_required:
        raise ValueError("An existing range lacks a journal entry.")
    else:
        write_json(path, entry)


async def _pages(source: Snapshot):
    from .sources import read_rows

    rows: list[Row] = []
    async for row in read_rows(source):
        rows.append(row)
        if len(rows) == 2000:
            yield rows
            rows = []
    if rows:
        yield rows


async def validate_crm(db, snapshots: list[Snapshot], spec: Spec) -> None:
    from . import eligibility

    for source in snapshots:
        if source.role == "crm":
            async for page in _pages(source):
                eligibility.load_exclusions(db, page, spec)
    eligibility.validate_exclusions(db, spec)


async def _scan(db, snapshots, spec, ledger, owner, ports, journal, staged, diag):
    from . import billing, index

    await validate_crm(db, snapshots, spec)
    expected = sum(s.count for s in snapshots if s.role == "supplier")
    paid = ledger.counts()["source-row"]
    if paid > (0 if staged else expected):
        raise ValueError("Unexpected scan receipts.")
    if not staged:
        await billing.require_budget(ledger, "source-row", expected - paid)
    offset = 0
    for source in sorted(snapshots, key=lambda s: s.source_id):
        if source.role != "supplier":
            continue
        async for page in _pages(source):
            index.ingest(db, page)
            n = len(page)
            event_key = f"scan-{offset}"
            item = {
                "offset": offset,
                "rows": n,
                "first": page[0].number,
                "sourceDigest": source.digest,
                "key": event_key,
            }
            _record(journal / (event_key + ".json"), item, existing_required=paid > offset)
            if not staged:
                if owner:
                    owner.check()
                await billing.reconcile_charge(
                    ledger, billing.EventBatch("source-row", n, event_key)
                )
            offset += n
            diag["inputPages"] += 1
            diag["maxInputRowsPerPage"] = max(diag["maxInputRowsPerPage"], n)
            if diag["inputPages"] % 50 == 0:
                checkpoint(ports.root, diag)
            ports.event("after_scan")
    if offset != expected or ledger.counts()["source-row"] != (0 if staged else expected):
        raise ValueError("Input counts and receipts did not reconcile.")
    if ports.meter and not staged and not ports.demo:
        await ports.meter.scanned(offset, fingerprint(spec, snapshots))


async def _write(db, spec, ledger, owner, ports, journal, diag, expected, partial, replacement):
    from . import billing, reports

    file = ports.output / "dataset.jsonl"
    initial = file.stat().st_size if file.exists() else 0
    paid = ledger.counts()["new-lead"]
    if paid > expected or (partial and not 0 < paid < expected):
        raise ValueError("Partial closure requires a verified, nonempty prefix.")
    if not partial:
        await billing.require_budget(ledger, "new-lead", expected - paid)
    # Validate the *whole* output before the first append, even the last record.
    batches = list_preflight(db, spec)
    if sum(n for n, _, _ in batches) != expected:
        raise ValueError("Output preflight failed.")
    checkpoint(ports.root, diag, max(0, sum(size for _, size, _ in batches) - initial))
    cursor = 0
    rows = 0
    if owner:
        owner.check()
    ports.event("before_write")
    with file.open("a+b") as fh:
        for i, (n, block) in enumerate(output_batches(reports.iter_leads(db, spec))):
            key = f"delivery-{rows}"
            if partial and rows == paid:
                break
            if partial and rows + n > paid:
                raise ValueError("Partial receipts do not align with a verified range.")
            if i >= len(batches) or (n, len(block), digest(block)) != batches[i]:
                raise ValueError("Output changed after preflight.")
            entry = {
                "key": key,
                "offset": rows,
                "rows": n,
                "byteOffset": cursor,
                "bytes": len(block),
                "sha256": batches[i][2],
            }
            if owner:
                owner.check()
            _record(
                journal / (key + ".json"), entry, existing_required=cursor < initial or rows < paid
            )
            if cursor >= initial:
                if partial or (rows < paid and not replacement):
                    raise ValueError("Previously confirmed output is missing.")
                fh.write(block)
                fh.flush()
                os.fsync(fh.fileno())
                ports.event("after_append")
            else:
                diag["recoveredRows"] += n
            fh.seek(cursor)
            if fh.read(len(block)) != block:
                raise ValueError("Output tail does not match its receipt.")
            if owner:
                owner.check()
            await billing.reconcile_charge(ledger, billing.EventBatch("new-lead", n, key))
            ports.event("after_charge")
            cursor += len(block)
            rows += n
            diag["outputWrites"] += 1
            diag["maxOutputRowsPerWrite"] = max(diag["maxOutputRowsPerWrite"], n)
            diag["maxOutputBytesPerWrite"] = max(diag["maxOutputBytesPerWrite"], len(block))
            if i % 100 == 0:
                checkpoint(ports.root, diag)
    if (
        rows != (paid if partial else expected)
        or cursor != file.stat().st_size
        or ledger.counts()["new-lead"] != rows
    ):
        raise ValueError("Output ranges and receipts did not reconcile.")
    return rows


def list_preflight(db, spec):
    from .reports import iter_leads

    return [(n, len(body), digest(body)) for n, body in output_batches(iter_leads(db, spec))]


def _complete(ports, journal, summary, ledger) -> dict:
    verify_manifest(ports.output, summary["manifest"])
    # One compressed range log per completed run keeps hosted state manifests small.
    # Keep every range until the compact copy and the completion marker are durable.
    parts = sorted(journal.glob("scan-*.json")) + sorted(journal.glob("delivery-*.json"))
    pending = journal / "ranges.tmp"
    with pending.open("wb") as dst:
        with gzip.GzipFile(fileobj=dst, mode="wb", mtime=0) as bundle:
            for part in parts:
                bundle.write(part.read_bytes() + b"\n")
        dst.flush()
        os.fsync(dst.fileno())
    os.replace(pending, journal / "ranges.jsonl.gz")
    ledger.finish()
    write_json(ports.output / "SUMMARY.json", summary)
    write_json(
        journal / "done.json",
        {"operationId": summary["operationId"], "runId": ports.run_id, "at": ports.now.isoformat()},
    )
    # Completed operations no longer need the restricted recovery settings or key.
    for stale in [journal / "operation.json", journal / "prepared.json", *parts]:
        # Housekeeping cannot demote a delivered and signed generation to HELD.
        with suppress(OSError):
            stale.unlink(missing_ok=True)
    return summary


async def compare(
    spec: Spec,
    snapshots: list[Snapshot],
    ports: Ports,
    *,
    staged: bool = False,
    _op: str | None = None,
    _partial: bool = False,
    _replace: bool = False,
) -> dict:
    from . import billing, eligibility, index, reports, state

    op = _op or ports.run_id
    journal = ports.journal(op)
    output = ports.output
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    summary_file = output / "SUMMARY.json"
    fingerprint_id = fingerprint(spec, snapshots)
    cfg = spec.raw
    root = ports.root / "state"
    status = {
        "action": spec.action,
        "operationId": op,
        "runId": ports.run_id,
        "delivered": 0,
        "status": "INCOMPLETE",
        "charges": charges(),
    }
    diag = dict.fromkeys(
        [
            "peakDiskBytes",
            "recoveredRows",
            "inputPages",
            "outputWrites",
            "maxInputRowsPerPage",
            "maxOutputRowsPerWrite",
            "maxOutputBytesPerWrite",
        ],
        0,
    )
    with _lock(journal):
        meta = journal / "operation.json"
        if (journal / "done.json").exists() or (meta.exists() and not _op):
            raise ValueError(
                "Run identifier already used. Recover the original or start a new run."
            )
        write_json(summary_file, status)
        scope = (
            state.Scope.from_raw(root, cfg, ports.account, ports.now)
            if cfg.get("history")
            else None
        )
        ledger = billing.Ledger(
            root,
            op,
            cap=cfg.get("maxChargeUsd"),
            ceiling=ports.ceiling,
            account=ports.account,
            now=ports.now,
            adapter=ports.adapter,
        )
        owner = None
        try:
            prev = await state.replay(scope, spec.batch_id, fingerprint_id) if scope else None
            if prev and not _op:
                ledger.finish()
                result = {**status, "status": "REPLAY", "previous": prev}
                write_json(summary_file, result)
                write_json(
                    journal / "done.json", {"at": ports.now.isoformat(), "runId": ports.run_id}
                )
                return result
            if _op:
                info = read_json(meta)
                if info["digest"] != fingerprint_id:
                    raise ValueError("Recovery input differs from the original.")
                if prev:
                    if prev.get("operationId") != op or prev.get("runId") != ports.run_id:
                        raise ValueError("This batch belongs to a different delivery.")
                    saved = read_json(journal / "prepared.json")
                    if digest(encoded(saved)) != prev["manifestDigest"]:
                        raise ValueError("History and delivery disagree.")
                    saved["generation"] = prev["generation"]
                    return _complete(ports, journal, saved, ledger)
                if _replace:
                    if (output / "dataset.jsonl").exists():
                        raise ValueError("A replacement requires an empty destination.")
                    info.update(runId=ports.run_id, replacement=True)
                    write_json(meta, info)
                if info["runId"] != ports.run_id:
                    raise ValueError("Use the active recovery destination.")
            else:
                info = {
                    "settings": cfg,
                    "digest": fingerprint_id,
                    "runId": ports.run_id,
                    "staged": staged,
                    "demo": ports.demo,
                    "random": secrets.token_hex(32) if not scope else "",
                }
                write_json(meta, info)
            ledger.reconcile_pending()
            if scope:
                owner = await state.claim(
                    scope, op, spec.batch_id, fingerprint_id, resume=bool(_op)
                )
            secret = owner.secret if owner else bytes.fromhex(info["random"])
            estimate = (
                sum(s.path.stat().st_size for s in snapshots) * 2
                + sum(s.count for s in snapshots) * 512
            )
            checkpoint(ports.root, diag, estimate)
            with (
                TemporaryDirectory(dir=ports.root) as td,
                index.Index(Path(td) / "index.sqlite", spec.entity, secret, config=cfg) as db,
            ):
                view = await state.load_history(owner) if owner else None
                try:
                    await _scan(db, snapshots, spec, ledger, owner, ports, journal, staged, diag)
                    index.resolve(db)
                    counts = eligibility.classify(db, view, spec)
                finally:
                    if view:
                        view.close()
                checkpoint(ports.root, diag)
                report = reports.analyze(db, spec, counts)
                exports: list[dict] = []
                if "export" in cfg and not _partial:
                    from . import custom_export

                    exports = custom_export.write_export(
                        reports.iter_leads(db, spec), cfg["export"], output
                    )
                n = await _write(
                    db,
                    spec,
                    ledger,
                    owner,
                    ports,
                    journal,
                    diag,
                    counts.delivered,
                    _partial,
                    info.get("replacement", False),
                )
                files = [_file(output / "dataset.jsonl", n)]
                if _partial:
                    with (output / "MISSING.csv").open("w") as missing:
                        print("leadId", file=missing)
                        for i, row in enumerate(reports.iter_leads(db, spec)):
                            if i >= n:
                                print(row["leadId"], file=missing)
                    files.append(_file(output / "MISSING.csv", counts.delivered - n))
                else:
                    files.extend(reports.export(report, db, output))
                    files.extend(exports)
                paid = ledger.counts()
                fees = charges(paid["source-row"], paid["new-lead"])
                combined = charges(cfg.get("_stagedRows", 0) if staged else paid["source-row"], n)
                if ports.demo:
                    fees = combined = charges()
                evidence = cfg.get("savings") or {}
                net = (
                    billing.savings(
                        evidence.get("avoidableActions"),
                        evidence.get("pricePerThousandUsd"),
                        Decimal(combined["totalUsd"]),
                    )
                    if not _partial
                    else None
                )
                checkpoint(ports.root, diag)
                result = {
                    **status,
                    **({} if _partial else report.summary),
                    "status": "CLOSED_PARTIAL" if _partial else "COMPLETE",
                    "delivered": n,
                    "batchId": spec.batch_id,
                    "entity": spec.entity,
                    "scanned": counts.scanned,
                    "window": cfg.get("group", {}).get("window"),
                    "charges": fees,
                    "combinedCharges": combined,
                    "simulated": ports.meter is None,
                    "stages": cfg.get("_stageManifest", []),
                    "netSavingsEstimateUsd": format(net, "f") if net is not None else None,
                    "manifest": files,
                    "diagnostics": diag,
                }
                if ports.demo:
                    result["action"] = "demo"
                    result["demo"] = True
                if not _partial and cfg.get("excelReport", True):
                    from .workbook import write_workbook

                    workbook = write_workbook(output, result, files)
                    files.append(_file(workbook, n))
                verify_manifest(output, files)
                write_json(journal / "prepared.json", result)
                ports.event("before_commit")
                if owner:
                    owner.check()
                    receipt = {
                        "operationId": op,
                        "runId": ports.run_id,
                        "status": result["status"],
                        "manifestDigest": digest(encoded(result)),
                    }
                    result["generation"] = await state.commit(
                        owner, eligibility.iter_delta(db, n if _partial else None), receipt
                    )
                ports.event("after_commit")
                return _complete(ports, journal, result, ledger)
        except BaseException:
            paid = ledger.counts()
            status.update(status="HELD", charges=charges(paid["source-row"], paid["new-lead"]))
            write_json(summary_file, status)
            if (
                not _op
                and not any(paid.values())
                and not (output / "dataset.jsonl").exists()
                and not (journal / "scan-0.json").exists()
            ):
                if owner:
                    await state.release(owner)
                meta.unlink(missing_ok=True)
                ledger.finish()
                write_json(
                    journal / "done.json",
                    {"runId": ports.run_id, "at": ports.now.isoformat(), "rejected": True},
                )
            raise


async def recover(
    operation_id: str,
    ports: Ports,
    *,
    replace_output: bool = False,
    close_partial: str | None = None,
    approved_cap: str | None = None,
) -> dict:
    """Only explicit local recovery may select a new target or close a verified prefix."""
    from .contracts import parse_spec
    from .sources import snapshot

    path = ports.journal(operation_id) / "operation.json"
    if not path.is_file():
        raise ValueError("No unresolved operation in this account.")
    info = read_json(path)
    ports.demo = info.get("demo", False)
    cfg = info["settings"]
    if approved_cap is not None:
        cfg["maxChargeUsd"] = approved_cap
    if replace_output:
        if ports.output.exists() or ports.run_id == info["runId"] or close_partial is not None:
            raise ValueError("Choose a new, empty destination for a replacement.")
    elif ports.run_id != info["runId"]:
        raise ValueError("Recover in the original run or authorize a replacement.")
    if close_partial is not None and (close_partial != operation_id or info["staged"]):
        raise ValueError("Name the exact direct operation to close partially.")

    async def resume(spec, inputs, ports, *, staged):
        return await compare(
            spec,
            inputs,
            ports,
            staged=staged,
            _op=operation_id,
            _partial=close_partial is not None,
            _replace=replace_output,
        )

    if info["staged"]:
        from .windows import finalize

        for key in ("_stageManifest", "_stagedRows"):
            cfg.pop(key, None)
        for supplier in cfg["suppliers"]:
            supplier.pop("sources", None)
        return await finalize(Spec(cfg), ports, compare=resume)
    spec = parse_spec(cfg)
    with TemporaryDirectory(dir=ports.root) as td:
        inputs = await snapshot(spec, Path(td), ports.resources, now=ports.now)
        return await resume(spec, inputs, ports, staged=False)


def sweep_journals(ports: Ports) -> int:
    removed = 0
    for done in (ports.root / "state" / "operations").glob("*/done.json"):
        record = read_json(done)
        if (
            done.parent == ports.journal(record.get("operationId", record["runId"]))
            and datetime.fromisoformat(record["at"]) + timedelta(days=180) <= ports.now
        ):
            with _lock(done.parent):
                shutil.rmtree(done.parent)
            removed += 1
    return removed
