"""Apify adapter for the private, unmetered build.

Use only the scoped client supplied by the runtime. Failed or migrated publication
stops on a durable hold. Never replay an unacknowledged dataset POST.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import tempfile
import zlib
from collections.abc import Awaitable, Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .contracts import Spec, UnknownInputField, parse_spec, validate_field_names
from .delivery import Ports, verify_manifest
from .delivery import digest as _hash
from .delivery import encoded as _json
from .sources import require_space as _space

if TYPE_CHECKING:
    from apify import Configuration
    from apify_client import ApifyClientAsync
    from apify_client._resource_clients import DatasetClientAsync as Dataset
    from apify_client._resource_clients import KeyValueStoreClientAsync as Store
    from apify_client._resource_clients import RequestQueueClientAsync as Queue

LIMIT = 4_000_000
CHUNK = 3_900_000
ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
Guard = Callable[[], Awaitable[None]]


@dataclass
class _Progress:
    """Use static stages and safe diagnostics. Never log input values or raw errors."""

    step: str = "starting the Actor"
    summary_attempted: bool = False
    overview_warning: str = ""

    def failure(self, exc: Exception) -> str:
        if isinstance(exc, UnknownInputField) and self.step == "validating input":
            return f"{exc} No leads delivered."
        status = getattr(exc, "status_code", None)
        reason = type(exc).__name__
        if type(status) is int and 400 <= status <= 599:
            reason = f"HTTP {status}"
        elif isinstance(exc, ValueError) and len(exc.args) == 1 and isinstance(exc.args[0], str):
            reason = {
                "Restricted storage is required.": "storage is not restricted",
                "Insufficient budget for the remaining events": "simulated budget exceeded",
                "Nonempty output held for reconciliation.": "output already contains rows",
                "Unconfirmed append. Hold this run.": "unexpected dataset contents",
                "Dataset counts did not settle.": "row count still unconfirmed",
                "Record write unconfirmed.": "record write unconfirmed",
                "History identity mismatch.": "check the owner and private storage names",
                "History binding mismatch.": "history store and queue do not match",
                "History initialization required.": "first use requires history.initialize",
                "History storage is not empty.": "unverified existing history",
                "State is incomplete. Review the last writer.": "incomplete history",
                "Writer active or interrupted. Inspect the claim.": "writer already claimed",
                "State ownership uncertain.": "could not verify the history writer",
            }.get(exc.args[0], reason)
        return f"Delivery held while {self.step} ({reason}). Do not reuse this run's output."


def _check(
    ok: object, message: str = "Resource changed, is unavailable or needs READ permission."
) -> None:
    if not ok:
        raise ValueError(message)


def normalize_event(raw: dict, actor_id: str) -> dict:
    """Validate the implicit integration envelope before selecting a resource.

    A payload is a reference, never an authorization. The restricted dataset
    request must still succeed, even when an explicit picker ID is absent.
    """
    _check(isinstance(raw, dict), "Expected an Actor input object.")
    if "payload" not in raw:
        return raw
    # A misspelled history setting must surface before the callback's other
    # checks can misreport it as an uninitialized scope.
    validate_field_names(raw, integration=True)
    error = "Use an upstream ACTOR.RUN.SUCCEEDED event with matching run and dataset IDs."
    payload = raw["payload"]
    _check(isinstance(payload, dict) and payload.get("eventType") == "ACTOR.RUN.SUCCEEDED", error)
    resource = payload.get("resource")
    data = payload.get("eventData", {})
    _check(isinstance(resource, dict) and isinstance(data, dict), error)
    upstream = resource.get("actId", data.get("actorId"))
    run = resource.get("id")
    dataset = resource.get("defaultDatasetId")
    _check(all(isinstance(i, str) and ID.fullmatch(i) for i in (run, upstream, dataset)), error)
    _check(
        resource.get("status") == "SUCCEEDED"
        and upstream != actor_id
        and data.get("actorId", upstream) == upstream
        and data.get("actorRunId", run) == run
        and raw.get("upstreamRunId", run) == run
        and raw.get("datasetId", dataset) == dataset,
        error,
    )
    try:
        finished = datetime.fromisoformat(resource["finishedAt"])
    except (KeyError, TypeError, ValueError):
        raise ValueError(error) from None
    _check(finished.tzinfo is not None, error)
    history = raw.get("history")
    _check(
        isinstance(history, dict) and history.get("scope") and not history.get("initialize"),
        "Initialize history manually before enabling integrations.",
    )
    suppliers = raw.get("suppliers", [{"id": "source"}])
    _check(
        raw.get("action", "compare") in ("compare", "stage")
        and isinstance(suppliers, list)
        and len(suppliers) == 1
        and isinstance(suppliers[0], dict)
        and not raw.get("sourceStores")
        and not raw.get("sourceDatasets"),
        "Connect a single upstream source to compare or stage.",
    )
    refs = suppliers[0].get("sources", [{"id": dataset}])
    _check(
        isinstance(refs, list)
        and len(refs) == 1
        and isinstance(refs[0], dict)
        and refs[0].get("id") == dataset,
        error,
    )
    key = [run, dataset, suppliers[0].get("id"), raw["history"]["scope"]]
    result = dict(raw)
    del result["payload"]
    result.update(
        datasetId=dataset,
        upstreamRunId=run,
        batchId="event-" + _hash(_json(key)),
        finishedAt=finished.astimezone(UTC).isoformat(),
    )
    return result


@dataclass(frozen=True)
class _Version:
    resource: Dataset | Store
    id: str
    modified: datetime
    count: int | None = None

    async def verify(self) -> None:
        latest = await self.resource.get()
        _check(
            latest
            and latest.id == self.id
            and latest.modified_at == self.modified
            and (self.count is None or getattr(latest, "item_count", None) == self.count)
        )


async def download_dataset(
    dataset: Dataset, path: Path, *, preview: bool, upstream_run: str | None = None
) -> _Version:
    meta = await dataset.get()
    if meta is None:
        raise ValueError("Select a readable dataset.")
    if upstream_run is not None:
        _check(meta.act_run_id == upstream_run, "Dataset does not belong to this run.")
    limit = min(meta.item_count, 100) if preview else meta.item_count
    with path.open("wb") as out:
        for offset in range(0, limit, 2000):
            count = min(2000, limit - offset)
            page = await dataset.list_items(offset=offset, limit=count, clean=False, desc=False)
            _check(
                page.total == meta.item_count
                and page.offset == offset
                and page.count == len(page.items) == count
            )
            for row in page.items:
                _check(isinstance(row, dict))
                value = _json(row) + b"\n"
                _space(path.parent, len(value))
                out.write(value)
    version = _Version(dataset, meta.id, meta.modified_at, meta.item_count)
    await version.verify()
    stamp = meta.modified_at.timestamp()
    os.utime(path, (stamp, stamp))
    return version


async def download_csv(store: Store, key: str, path: Path) -> _Version:
    meta = await store.get()
    if meta is None:
        raise ValueError("Select a readable CSV store.")
    _check(not (getattr(meta, "name", None) or "").startswith("lead-audit-private-"))
    async with store.stream_record(key) as record:
        if record is None:
            raise ValueError("Check the selected CSV record key and READ permission.")
        with path.open("wb") as out:
            async for block in record["value"].aiter_bytes():
                _space(path.parent, len(block))
                out.write(block)
    version = _Version(store, meta.id, meta.modified_at)
    await version.verify()
    # A change to another record can refresh modifiedAt on a shared store.
    # Creation is a conservative lower bound for the selected record's age check.
    stamp = meta.created_at.timestamp()
    os.utime(path, (stamp, stamp))
    return version


async def _resources(client: ApifyClientAsync, spec: Spec, ports: Ports) -> list[_Version]:
    refs = [src for supplier in spec.suppliers for src in supplier.get("sources", [])]
    versions = []
    for index, ref in enumerate(refs + spec.exclusions):
        id = ref["id"]
        if id in ports.resources and ports.resources[id] in ports.temporary_inputs:
            continue
        storage, separator, key = id.partition("/")
        if separator:
            path = ports.root / f"{index}.csv"
            version = await download_csv(client.key_value_store(storage), key, path)
        else:
            path = ports.root / f"{index}.jsonl"
            upstream = (
                spec.raw.get("upstreamRunId") if storage == spec.raw.get("datasetId") else None
            )
            version = await download_dataset(
                client.dataset(storage),
                path,
                preview=spec.action == "preview",
                upstream_run=upstream,
            )
        _check(version.id == storage, "Resource ID mismatch.")
        ports.resources[id] = path
        if version.count is not None and ports.preview_counts is not None:
            ports.preview_counts[id] = version.count
        versions.append(version)
    return versions


def _pages(path: Path) -> Iterator[tuple[str, int]]:
    rows: list[bytes] = []
    size = 2
    with path.open("rb") as stream:
        while line := stream.readline(LIMIT):
            row = line.strip()
            _check(
                line.endswith(b"\n") and row and len(row) + 2 < LIMIT, "Invalid or oversized row."
            )
            if len(rows) == 1000 or size + len(row) + 1 >= LIMIT:
                yield (b"[" + b",".join(rows) + b"]").decode(), len(rows)
                rows = []
                size = 2
            size += len(row) + int(bool(rows))
            rows.append(row)
    if rows:
        yield (b"[" + b",".join(rows) + b"]").decode(), len(rows)


async def _restricted(resource: Store | Queue | Dataset) -> None:
    meta = await resource.get()
    _check(meta and meta.general_access == "RESTRICTED", "Restricted storage is required.")


async def _verify_append(dataset: Dataset, offset: int, body: str, *, final: bool) -> None:
    """Read back the exact rows once visible. Never retry an append.

    Apify documents a counter lag of up to five seconds after a push. Require
    complete rows before advancing and reconcile both totals on the last page.
    https://docs.apify.com/api/v2/dataset-get
    """
    rows = json.loads(body)
    end = offset + len(rows)
    # The extra row detects an unexpected append even with a stale total.
    for delay in (0, 0.25, 0.5, 1, 2, 2):
        if delay:
            await asyncio.sleep(delay)
        meta = await dataset.get()
        if meta is None or meta.general_access != "RESTRICTED":
            raise ValueError("Restricted storage is required.")
        page = await dataset.list_items(offset=offset, limit=len(rows) + 1, clean=False, desc=False)
        _check(
            0 <= meta.item_count <= end
            and 0 <= page.total <= end
            and page.offset == offset
            and page.count == len(page.items) <= len(rows)
            and _json(page.items) == _json(rows[: page.count]),
            "Unconfirmed append. Hold this run.",
        )
        if page.count == len(rows) and (not final or page.total == meta.item_count == end):
            return
    raise ValueError("Dataset counts did not settle.")


async def publish_rows(
    dataset: Dataset,
    path: Path,
    expected: int,
    guard: Guard | None = None,
    *,
    progress: _Progress | None = None,
) -> None:
    # Preflight every row before the first externally visible append.
    progress = progress or _Progress()
    progress.step = "checking the output dataset"
    _check(sum(n for _, n in _pages(path)) == expected, "Output count mismatch.")
    current = await dataset.get()
    _check(current and current.general_access == "RESTRICTED", "Restricted storage is required.")
    first = await dataset.list_items(offset=0, limit=1, clean=False, desc=False)
    _check(
        current and current.item_count == first.total == first.count == 0 and not first.items,
        "Nonempty output held for reconciliation.",
    )
    offset = 0
    for body, n in _pages(path):
        progress.step = "checking write access"
        if guard:
            await guard()
        await _restricted(dataset)
        progress.step = "writing leads"
        await dataset.push_items(body)
        progress.step = "verifying the saved leads"
        await _verify_append(dataset, offset, body, final=offset + n == expected)
        offset += n
    _check(offset == expected, "Output count mismatch.")


async def _read(store: Store, key: str) -> Any:
    record = await store.get_record(key)
    return None if record is None else record["value"]


async def _put(store: Store, key: str, value: dict) -> None:
    encoded = _json(value)
    _check(len(encoded) < LIMIT, "Manifest exceeds the permitted size.")
    await _restricted(store)
    await store.set_record(key, encoded, content_type="application/json; charset=utf-8")
    _check(await _read(store, key) == value, "Record write unconfirmed.")


async def _binary(store: Store, key: str, value: bytes, content_type: str) -> None:
    _check(len(value) < LIMIT, "Split large report or state records before writing.")
    await _restricted(store)
    await store.set_record(key, value, content_type=content_type)
    record = await store.get_record_as_bytes(key)
    _check(record is not None and record["value"] == value, "Record write unconfirmed.")


@dataclass
class Generation:
    """Private pilot. Serialize the account’s workflows under one actor-wide claim.

    Keep request claims permanently. Each process gets a new nonce, including
    during migration. A stale read of HEAD cannot win an already claimed key.
    """

    store: Store
    queue: Queue
    previous: dict | None
    request_id: str
    nonce: str
    number: int
    binding: str | None = None

    @classmethod
    async def claim(
        cls,
        store: Store,
        queue: Queue,
        run_id: str,
        *,
        binding: str | None = None,
        allow_legacy: bool = True,
        initialize: bool = False,
    ) -> Generation:
        await _restricted(store)
        await _restricted(queue)
        head = await _read(store, "HEAD")
        q = await queue.get()
        if q is None:
            raise ValueError("State queue unavailable.")
        if head is not None:
            _check(
                isinstance(head, dict)
                and (head.get("binding") == binding or (allow_legacy and "binding" not in head)),
                "History binding mismatch.",
            )
            _check(
                head.get("ready") is True
                and head.get("queue") == q.id
                and head.get("digest") == _hash(_json(head["files"])),
                "State is incomplete. Review the last writer.",
            )
        elif not allow_legacy:
            _check(initialize, "History initialization required.")
            await _empty_history(store, queue)
        n = head["generation"] + 1 if head else 1
        nonce = f"{run_id}-{secrets.token_hex(16)}"
        # A queue is used only as a uniqueness primitive. Never fetch the URL.
        registration = await queue.add_request(
            {"unique_key": f"generation-{n}", "url": "https://claim.invalid/", "payload": nonce}
        )
        _check(
            not registration.was_already_present, "Writer active or interrupted. Inspect the claim."
        )
        generation = cls(store, queue, head, registration.request_id, nonce, n, binding)
        await generation.guard()
        return generation

    async def guard(self) -> None:
        await _restricted(self.store)
        await _restricted(self.queue)
        owner = await self.queue.get_request(self.request_id)
        _check(
            owner
            and owner.payload == self.nonce
            and owner.unique_key == f"generation-{self.number}"
            and await _read(self.store, "HEAD") == self.previous,
            "State ownership uncertain.",
        )

    async def restore(self, root: Path) -> None:
        root.mkdir(mode=0o700)
        await self.guard()
        for name, keys in (self.previous or {}).get("files", {}).items():
            path = root / name
            _check(not Path(name).is_absolute() and ".." not in Path(name).parts)
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as out:
                for key in keys:
                    _check(re.fullmatch("block-[a-f0-9]{64}", key))
                    record = await self.store.get_record_as_bytes(key)
                    if record is None:
                        raise ValueError("Restricted state block is missing.")
                    packed = record["value"]
                    _check(len(packed) < LIMIT and key == "block-" + _hash(packed))
                    decoder = zlib.decompressobj()
                    block = decoder.decompress(packed, CHUNK + 1)
                    _check(decoder.eof and not decoder.unused_data and len(block) <= CHUNK)
                    _space(root, len(block))
                    out.write(block)

    async def _head(self, files: dict, *, ready: bool) -> dict:
        queue = await self.queue.get()
        if queue is None:
            raise ValueError("State queue unavailable.")
        return {
            "generation": self.number,
            **({"binding": self.binding} if self.binding is not None else {}),
            "queue": queue.id,
            "files": files,
            "digest": _hash(_json(files)),
            "ready": ready,
        }

    async def discard_local(self) -> None:
        """Close a rejected local attempt without publishing its scratch changes."""
        _check(self.previous is None or self.previous.get("ready") is True)
        head = await self._head((self.previous or {}).get("files", {}), ready=True)
        await self.guard()
        await _put(self.store, "HEAD", head)

    async def commit(self, root: Path, finish: Guard | None = None) -> None:
        await self.guard()
        files: dict[str, list[str]] = {}
        old = {k for keys in (self.previous or {}).get("files", {}).values() for k in keys}
        live: set[str] = set()
        for path in sorted(root.rglob("*")):
            _check(not path.is_symlink() and path.resolve().is_relative_to(root.resolve()))
            if path.is_dir():
                continue
            keys = files[str(path.relative_to(root))] = []
            with path.open("rb") as source:
                while block := source.read(CHUNK):
                    packed = zlib.compress(block, 1)
                    key = "block-" + _hash(packed)
                    if key not in live and key not in old:
                        await self.guard()
                        await _binary(self.store, key, packed, "application/octet-stream")
                    keys.append(key)
                    live.add(key)
        head = await self._head(files, ready=False)
        await self.guard()
        await _put(self.store, "HEAD", head)
        self.previous = head
        for key in sorted(old - live):
            await self.guard()
            await self.store.delete_record(key)
        if finish:
            await self.guard()
            await finish()
        await self.guard()
        await _put(self.store, "HEAD", {**head, "ready": True})


async def _secure_run(resource: Dataset | Store | Queue, ports: Ports) -> None:
    meta = await resource.get()
    _check(
        meta
        and meta.user_id == ports.account
        and meta.act_id == ports.actor_id
        and meta.act_run_id == ports.run_id,
        "Use only restricted storage created by this Actor.",
    )
    if meta is not None and meta.general_access != "RESTRICTED":
        await resource.update(general_access="RESTRICTED")
    await _restricted(resource)


async def _empty_history(store: Store, queue: Queue) -> None:
    """Prove both storages are unused before accepting a pair without creator IDs."""
    meta = await queue.get()
    keys = await store.list_keys(limit=1)
    requests = await queue.list_requests(limit=1)
    _check(
        meta
        and meta.total_request_count
        == meta.pending_request_count
        == meta.handled_request_count
        == 0
        and not requests.items
        and not requests.next_cursor
        and keys.count == 0
        and not keys.items
        and not keys.is_truncated,
        "History storage is not empty.",
    )


async def _state(
    client: ApifyClientAsync, ports: Ports, spec: Spec, cfg: Configuration, progress: _Progress
) -> Generation:
    # Limited credentials retain access to named storage across runs. Both
    # creator fields can be null even when the Actor created the resource.
    # https://docs.apify.com/actors/development/permissions/migration-guide
    name = "lead-audit-private-" + _hash(_json([ports.account, ports.actor_id]))[:32]
    progress.step = "opening the history store"
    s = await client.key_value_stores().get_or_create(name=name)
    progress.step = "opening the history queue"
    q = await client.request_queues().get_or_create(name=name)
    state, queue = client.key_value_store(s.id), client.request_queue(q.id)
    progress.step = "checking private history ownership"
    inputs = set(spec.raw.get("sourceStores", [])) | set(spec.raw.get("crmStores", []))
    _check(
        s.id != cfg.default_key_value_store_id
        and q.id != cfg.default_request_queue_id
        and not inputs.intersection({name, s.id}),
        "History identity mismatch.",
    )

    async def verify() -> tuple[bool, bool]:
        linked = restricted = True
        for resource, selected in ((state, s), (queue, q)):
            meta = await resource.get()
            if meta is None:
                raise ValueError("History identity mismatch.")
            for item in (selected, meta):
                _check(
                    item.id == selected.id
                    and item.user_id == ports.account
                    and item.name == name
                    and (
                        item.act_id == ports.actor_id
                        or (item.act_id is None and item.act_run_id is None)
                    ),
                    "History identity mismatch.",
                )
                linked = linked and item.act_id == ports.actor_id
            restricted = restricted and meta.general_access == "RESTRICTED"
        return linked, restricted

    linked, restricted = await verify()
    initialize = spec.raw.get("history", {}).get("initialize") is True
    if not restricted:
        # Never adopt existing shared data. Check the entire pair before changing access.
        progress.step = "securing empty history storage"
        _check(initialize, "Restricted storage is required.")
        await _empty_history(state, queue)
        for resource in (state, queue):
            await resource.update(general_access="RESTRICTED")
        linked, restricted = await verify()
        _check(restricted, "Restricted storage is required.")

    progress.step = "claiming private history"
    binding = _hash(_json([ports.account, ports.actor_id, s.id, q.id]))
    generation = await Generation.claim(
        state, queue, ports.run_id, binding=binding, allow_legacy=linked, initialize=initialize
    )
    progress.step = "restoring private history"
    await generation.restore(ports.root / "state")
    return generation


async def _publish(
    ports: Ports,
    result: dict,
    dataset: Dataset,
    store: Store,
    generation: Generation | None,
    *,
    progress: _Progress | None = None,
) -> None:
    progress = progress or _Progress()

    async def finish() -> None:
        progress.step = "saving the final summary"
        await _restricted(dataset)
        # A lost acknowledgement must never cause a second, contradictory PUT.
        progress.summary_attempted = True
        await _put(store, "SUMMARY", result)
        progress.step = "confirming the saved state"

    if result["status"] == "COMPLETE":
        progress.step = "checking the delivery files"
        files = result["manifest"]
        verify_manifest(ports.output, files)
        progress.step = "saving the reports"
        for item in files:
            if item["name"] == "dataset.jsonl":
                continue
            workbook = item["name"] == "REPORT.xlsx"
            _check((workbook or item["name"].endswith(".csv")) and item["bytes"] < LIMIT)
            if generation:
                await generation.guard()
            await _binary(
                store,
                item["name"],
                (ports.output / item["name"]).read_bytes(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                if workbook
                else "text/csv; charset=utf-8",
            )
        await publish_rows(
            dataset,
            ports.output / "dataset.jsonl",
            result["delivered"],
            generation.guard if generation else None,
            progress=progress,
        )
    else:
        _check(result["delivered"] == 0)
    if generation:
        progress.step = "saving private history"
        await generation.commit(ports.root / "state", finish)
    else:
        await finish()


def _banner(result: dict) -> str:
    """Make the primary counts visible in the Console's terminal status message."""
    status = result["status"]
    if status == "COMPLETE":
        counts = result["dispositions"]
        duplicates = counts["duplicateAcross"] + counts["duplicateWithin"]
        label = "duplicate" if duplicates == 1 else "duplicates"
        return (
            f"COMPLETE · {result['delivered']} delivered · {result['scanned']} scanned"
            f" · {duplicates} {label} · {counts['review']} for review"
        )
    if status == "PREVIEW":
        return f"PREVIEW · {result['supplierRows']} supplier rows · No leads delivered"
    return f"Lead comparison · {status}"


def _totals(result: dict) -> list[dict[str, str]]:
    """A narrow, aggregate-only table. Never copy input rows or links into it."""
    values = {"Status": str(result["status"])}
    if result["status"] == "COMPLETE":
        counts = result["dispositions"]
        values.update(
            {
                "Leads delivered": str(result["delivered"]),
                "Rows scanned": str(result["scanned"]),
                "Duplicates within suppliers": str(counts["duplicateWithin"]),
                "Duplicates across suppliers": str(counts["duplicateAcross"]),
                "Held for review": str(counts["review"]),
                "Shared leads": str(result["shared"]),
            }
        )
        for field, label in (
            ("crm", "CRM exclusions"),
            ("history", "Previously delivered"),
            ("unusable", "Unusable"),
            ("diagnostic", "Diagnostic rows"),
        ):
            if counts[field]:
                values[label] = str(counts[field])
        if counts.get("filtered"):
            values["Filtered out"] = str(counts["filtered"])
        if result.get("combinedSpendUsd") is not None:
            values["Supplier spend"] = f"${Decimal(result['combinedSpendUsd']):,.2f}"
        if result.get("combinedCostPerLeadUsd") is not None:
            values["Cost per lead"] = f"${Decimal(result['combinedCostPerLeadUsd']):,.2f}"
    elif result["status"] == "PREVIEW":
        values["Supplier rows"] = str(result["supplierRows"])
        values["Sampled rows missing a key"] = str(
            sum(source["missingKeyRows"] for source in result["sources"])
        )
    return [{"metric": key, "value": val} for key, val in values.items()]


async def _overview(
    client: ApifyClientAsync, cfg: Configuration, ports: Ports, result: dict
) -> None:
    """Use the run-scoped alias for live Console updates. Never append to clean leads."""
    aliases = getattr(cfg, "actor_storages", None) or {}
    target = aliases.get("datasets", {}).get("overview")
    _check(target and target != cfg.default_dataset_id, "Missing run results dataset.")
    overview = client.dataset(target)
    await _secure_run(overview, ports)
    meta = await overview.get()
    _check(meta and meta.id == target and meta.item_count == 0)
    page = await overview.list_items(offset=0, limit=1, clean=False, desc=False)
    _check(page.total == page.count == 0 and not page.items)
    body = _json(_totals(result)).decode()
    await _restricted(overview)
    await overview.push_items(body)
    await _verify_append(overview, 0, body, final=True)


async def execute(
    client: ApifyClientAsync,
    cfg: Configuration,
    raw: dict,
    root: Path,
    *,
    progress: _Progress | None = None,
) -> dict:
    """Process one restricted, unmetered platform run. Inject the SDK client in tests."""
    progress = progress or _Progress()
    progress.step = "checking the Actor configuration"
    if not (
        cfg.is_at_home
        and cfg.actor_permission_level == "LIMITED_PERMISSIONS"
        and (cfg.actor_pricing_info is None or cfg.actor_pricing_info.pricing_model == "FREE")
        and cfg.user_id
        and cfg.actor_id
        and cfg.actor_run_id
        and cfg.default_dataset_id
        and cfg.default_key_value_store_id
        and cfg.default_request_queue_id
    ):
        raise ValueError("Use an unmetered private Actor with Limited permissions.")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    ports = Ports(
        root,
        {},
        account=cfg.user_id,
        actor_id=cfg.actor_id,
        run_id=cfg.actor_run_id,
        preview_counts={},
        ceiling=str(cfg.max_total_charge_usd) if cfg.max_total_charge_usd is not None else None,
    )
    progress.step = "securing run storage"
    dataset = client.dataset(cfg.default_dataset_id)
    store = client.key_value_store(cfg.default_key_value_store_id)
    queue = client.request_queue(cfg.default_request_queue_id)
    for output in (dataset, store, queue):
        await _secure_run(output, ports)
    # Migration can overlap the original process. Never restart publication
    # against the same default storages, even for a stateless comparison.
    lock = await queue.add_request({"unique_key": "single-writer", "url": "https://claim.invalid/"})
    current = await dataset.get()
    _check(
        not lock.was_already_present
        and await _read(store, "SUMMARY") is None
        and current
        and current.item_count == 0,
        "Existing publication requires reconciliation.",
    )
    # Keep work in progress in the private local journal. An open record viewer
    # can retain the first value it sees, so SUMMARY only gets a terminal result.
    progress.summary_attempted = False
    try:
        result, generation = await _process(client, ports, raw, progress, cfg)
        await _publish(ports, result, dataset, store, generation, progress=progress)
    except Exception as exc:
        if not progress.summary_attempted:
            # Fail closed even when a remote append was only partially observed.
            # Do not turn an error reporting failure into a new delivery attempt.
            with suppress(Exception):
                if await _read(store, "SUMMARY") is None:
                    await _put(
                        store,
                        "SUMMARY",
                        {
                            "status": "HELD",
                            "delivered": 0,
                            "runId": ports.run_id,
                            "message": progress.failure(exc),
                        },
                    )
        raise
    finally:
        ports.cleanup_inputs()

    # Record the receipt separately. Never revise the authoritative summary
    # or retry delivery because the external notification failed.
    if raw.get("webhook") and result["status"] == "COMPLETE" and not ports.demo:
        from .notifications import notify

        receipt = await notify(
            raw,
            dict(
                result,
                datasetId=cfg.default_dataset_id,
                keyValueStoreId=cfg.default_key_value_store_id,
            ),
        )
        if receipt:
            with suppress(Exception):
                await _put(store, "WEBHOOK", receipt)

    # A display issue must never invalidate a verified delivery or trigger a repost.
    progress.overview_warning = ""
    try:
        async with asyncio.timeout(15):
            await _overview(client, cfg, ports, result)
    except Exception as exc:  # noqa: BLE001
        progress.overview_warning = type(exc).__name__
    return result


async def _process(
    client: ApifyClientAsync, ports: Ports, raw: dict, progress: _Progress, cfg: Configuration
) -> tuple[dict, Generation | None]:
    from . import intake, notifications
    from .app import run

    progress.step = "validating input"
    normalized = await intake.prepare(normalize_event(raw, ports.actor_id), ports)
    spec = parse_spec(normalized)
    if spec.raw.get("webhook"):
        notifications.validate_webhook(spec.raw)
    persistent = spec.action != "preview" and ("history" in spec.raw or spec.action != "compare")
    if persistent:
        _check(os.getenv("LEAD_AUDIT_PRIVATE_STATE") == "1", "Restricted state pilot is disabled.")
    progress.step = "reading selected sources"
    versions = await _resources(client, spec, ports)
    generation = await _state(client, ports, spec, cfg, progress) if persistent else None
    # The local engine and final read-only version checks precede publication.
    # A confirmed rejection here leaves the previous generation unchanged.
    try:
        progress.step = "processing source rows"
        result = await run(normalized, ports, normalized=True)
        progress.step = "verifying source versions"
        for version in versions:
            await version.verify()
    except ValueError as exc:
        # A specialized error (e.g. an ambiguous ledger receipt) stays held.
        if generation and type(exc) is ValueError:
            await generation.discard_local()
        raise
    result["simulated"] = True
    return result, generation


async def main() -> None:
    """Apify entry point. SDK retries must be off for append-only writes."""
    from apify import Actor

    async with Actor:
        progress = _Progress()
        try:
            with tempfile.TemporaryDirectory(prefix="lead-audit-") as folder:
                result = await execute(
                    Actor.new_client(max_retries=0),
                    Actor.configuration,
                    await Actor.get_input(),
                    Path(folder),
                    progress=progress,
                )
            message = _banner(result)
            if progress.overview_warning:
                message += " · See full summary (JSON)"
                Actor.log.warning(
                    "Run results table unavailable or unconfirmed (%s). Use SUMMARY.",
                    progress.overview_warning,
                )
            Actor.status_message = message
            if result["status"] == "HELD":
                Actor.exit_code = 1
        except Exception as exc:  # noqa: BLE001
            # The SDK logs unhandled exception values, including URLs and record data.
            Actor.exit_code = 1
            message = progress.failure(exc)
            Actor.status_message = message
            Actor.log.error(message)
