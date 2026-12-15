"""Apify adapter for private simulations and metered pilot runs.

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

from . import auto_history, connections, google_connector, sheets, workbook_input
from .contracts import ColumnMappingError, Spec, UnknownInputField, parse_spec, validate_field_names
from .delivery import Ports, verify_manifest
from .delivery import digest as _hash
from .delivery import encoded as _json
from .meter import Charge, Meter, RunCheckFailed, secure_current_run
from .sources import require_space as _space
from .state import Scope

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
    sheets_warning: bool = False
    verified_dataset_rows: int = 0

    def failure(self, exc: Exception) -> str:
        if isinstance(exc, RunCheckFailed):
            if self.step == "checking live run identity and pricing":
                return f"Startup stopped ({exc.issue.value}). No rows processed."
            return f"Delivery held ({exc.issue.value}). Do not reuse this run's output."
        if isinstance(exc, UnknownInputField) and self.step == "validating input":
            return f"{exc} No leads delivered."
        if isinstance(exc, ColumnMappingError) and self.step in (
            "validating input",
            "processing source rows",
            "reading selected sources",
        ):
            return f"{exc} No leads delivered."
        if isinstance(exc, google_connector.ConnectorError) and exc.reason in {
            "file not found or unavailable",
            "file unavailable",
            "document not found",
            "unsupported document",
        }:
            return f"{google_connector.FILE_HELP} No leads delivered."
        status = getattr(exc, "status_code", None)
        reason = type(exc).__name__
        if type(status) is int and 400 <= status <= 599:
            reason = f"HTTP {status}"
        elif isinstance(exc, ValueError) and len(exc.args) == 1 and isinstance(exc.args[0], str):
            from . import custom_export, sheet_export

            if (
                exc.args[0] in google_connector.MESSAGES
                or exc.args[0] in sheets.INPUT_MESSAGES
                or exc.args[0] in auto_history.INPUT_MESSAGES
                or exc.args[0] in workbook_input.messages()
                or exc.args[0] in custom_export.INPUT_MESSAGES
                or exc.args[0] == sheet_export.INVALID
            ):
                return f"{exc.args[0]} No leads delivered."
            reason = {
                "Restricted storage is required.": "storage is not restricted",
                "Insufficient budget for the remaining events": "budget exceeded, check charges in SUMMARY",
                "Reconcile the restricted billing records and Apify event counts before continuing.": "compare BILLING records with run event counts",
                "Check the effective Apify event rates, pricing model and platform cost settings.": "check Apify event rates and platform cost settings",
                "Nonempty output held for reconciliation.": "output already contains rows",
                "Unconfirmed append. Hold this run.": "unexpected dataset contents",
                "Dataset counts did not settle.": "row count still unconfirmed",
                "Input dataset counts did not settle.": "wait for the source dataset to finish updating",
                "Run the demo on its own with the default options.": "clear other inputs or switch from demo to Preview",
                "Use one quick source or assign each source inside its supplier.": "use one source or move each list into Suppliers",
                "Choose exactly one source. Use sheetRange with googleSheet only.": "use one source at a time and specify a range only with Google Sheets",
                "Required CRM input unavailable, malformed or ambiguous. Check mappings and permissions.": "check CRM access, mappings and every populated match key",
                "Required CRM input is ambiguous. Check its identity mappings.": "resolve conflicting CRM identifiers",
                "A required exclusion list is empty. Verify it or set allowEmpty.": "required CRM list is empty, check the selected export",
                "Required CRM list is empty. Check the source or allow a known empty list.": "required CRM list is empty, check the selected export",
                "A required exclusion list is stale. Select a fresh export.": "select a fresher CRM export or check maxAgeHours",
                "Select a timestamped CRM resource for freshness checks.": "select a timestamped CRM export in Apify storage",
                "A merged lead exceeds the single-record byte limit.": "reduce custom fields or turn off Preserve original custom fields, then check scan charges",
                "Select a readable dataset.": "check the dataset ID and READ access",
                "Select a readable CSV store.": "check the CSV or Excel store ID and READ access",
                "Select the referenced key-value store with READ permission.": "select the matching supplier or CRM store for READ access",
                "Check the selected CSV record key and READ permission.": "check the CSV or Excel record key and READ access",
                "Record write unconfirmed.": "record write unconfirmed",
                "History settings changed.": "reuse the same entity, matchBy order, smartMatching and historyDays, or choose a new historyScope",
                "History identity mismatch.": "check the owner and private storage names",
                "History binding mismatch.": "history store and queue do not match",
                "History initialization required.": "first use requires history.initialize",
                "History storage is not empty.": "unverified existing history",
                "State is incomplete. Review the last writer.": "incomplete history",
                "Writer active or interrupted. Inspect the claim.": "writer already claimed",
                "State ownership uncertain.": "could not verify the active writer",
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
    actor: str | None
    run: str | None
    name: str | None
    created: datetime
    modified: datetime
    count: int | None = None

    @classmethod
    def capture(
        cls,
        resource: Dataset | Store,
        meta: Any,
        ports: Ports | None,
        expected_id: str | None,
        count: int | None = None,
    ) -> _Version:
        """The scoped Apify client authorizes reads. Pin the actual source and version."""
        name = getattr(meta, "name", None)
        _check(
            (expected_id is None or meta.id == expected_id)
            and not (name or "").startswith("lead-audit-private-")
        )
        if ports is not None:
            _check(
                meta.act_run_id != ports.run_id
                # A prior clean dataset can be selected. The Actor's stores
                # hold run inputs, billing journals and private history.
                and (count is not None or meta.act_id != ports.actor_id)
            )
        return cls(
            resource,
            meta.id,
            meta.act_id,
            meta.act_run_id,
            name,
            meta.created_at,
            meta.modified_at,
            count,
        )

    async def verify(self) -> None:
        latest = await self.resource.get()
        _check(
            latest
            and latest.id == self.id
            and latest.act_id == self.actor
            and latest.act_run_id == self.run
            and getattr(latest, "name", None) == self.name
            and latest.created_at == self.created
            and latest.modified_at == self.modified
            and (self.count is None or getattr(latest, "item_count", None) == self.count)
        )


async def download_dataset(
    dataset: Dataset,
    path: Path,
    *,
    preview: bool,
    upstream_run: str | None = None,
    upstream_actor: str | None = None,
    ports: Ports | None = None,
    expected_id: str | None = None,
) -> _Version:
    # Apify's itemCount and the list endpoint total can lag together. Probe
    # the first row outside the advertised range, even for an empty dataset.
    # No rows are consumed or charged until a stable length is available.
    for delay in (0, 0.25, 0.5, 1, 2, 2):
        if delay:
            await asyncio.sleep(delay)
        meta = await dataset.get()
        if meta is None:
            raise ValueError("Select a readable dataset.")
        version = _Version.capture(dataset, meta, ports, expected_id, meta.item_count)
        if upstream_run is not None:
            _check(
                meta.act_run_id == upstream_run
                and (upstream_actor is None or meta.act_id == upstream_actor),
                "Dataset does not belong to this run.",
            )
        tail = await dataset.list_items(offset=meta.item_count, limit=1, clean=False, desc=False)
        if tail.offset == tail.total == meta.item_count and tail.count == 0 and not tail.items:
            break
    else:
        raise ValueError("Input dataset counts did not settle.")
    limit = min(meta.item_count, 100) if preview else meta.item_count
    with path.open("wb") as out:
        for offset in range(0, limit, 2000):
            if offset:
                await version.verify()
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
    await version.verify()
    stamp = meta.modified_at.timestamp()
    os.utime(path, (stamp, stamp))
    return version


async def download_csv(
    store: Store,
    key: str,
    path: Path,
    *,
    ports: Ports | None = None,
    expected_id: str | None = None,
    max_bytes: int | None = None,
) -> _Version:
    meta = await store.get()
    if meta is None:
        raise ValueError("Select a readable CSV store.")
    version = _Version.capture(store, meta, ports, expected_id)
    async with store.stream_record(key) as record:
        if record is None:
            raise ValueError("Check the selected CSV record key and READ permission.")
        with path.open("wb") as out:
            async for block in record["value"].aiter_bytes():
                if max_bytes is not None and out.tell() + len(block) > max_bytes:
                    raise ValueError(workbook_input.LIMIT)
                _space(path.parent, len(block))
                out.write(block)
    await version.verify()
    # A change to another record can refresh modifiedAt on a shared store.
    # Creation is a conservative lower bound for the selected record's age check.
    stamp = meta.created_at.timestamp()
    os.utime(path, (stamp, stamp))
    return version


async def _resources(
    client: ApifyClientAsync,
    spec: Spec,
    ports: Ports,
    *,
    callback: dict | None = None,
) -> list[_Version]:
    # normalize_event has already checked the envelope. Bind its claims to
    # the scoped READ and platform metadata, including implicit integrations.
    upstream_actor = None
    if callback is not None:
        run, data = callback["resource"], callback.get("eventData", {})
        _check(
            all(
                item.get("userId", ports.account) == ports.account for item in (callback, run, data)
            )
        )
        upstream_actor = run.get("actId", data.get("actorId"))
    refs = [src for supplier in spec.suppliers for src in supplier.get("sources", [])]
    versions = []
    for ref in refs + spec.exclusions:
        id = ref["id"]
        if id in ports.resources and ports.resources[id] in ports.temporary_inputs:
            continue
        storage, separator, key = id.partition("/")
        suffix = ".csv" if separator else ".jsonl"
        with tempfile.NamedTemporaryFile(dir=ports.root, suffix=suffix, delete=False) as file:
            path = Path(file.name)
            ports.temporary_inputs.append(path)
        if id in ports.workbooks:
            from .excel_import import MAX_BYTES

            record, tab = ports.workbooks[id]
            version = await download_csv(
                client.key_value_store(storage),
                record,
                path,
                ports=ports,
                expected_id=storage,
                max_bytes=MAX_BYTES,
            )
            count = await asyncio.to_thread(
                workbook_input.materialize, path, path, tab, spec.source_paths[id]
            )
            if ports.preview_counts is not None:
                ports.preview_counts[id] = count
        elif separator:
            version = await download_csv(
                client.key_value_store(storage), key, path, ports=ports, expected_id=storage
            )
        else:
            upstream = (
                spec.raw.get("upstreamRunId") if storage == spec.raw.get("datasetId") else None
            )
            version = await download_dataset(
                client.dataset(storage),
                path,
                preview=spec.action == "preview",
                upstream_run=upstream,
                upstream_actor=upstream_actor,
                ports=ports,
                expected_id=storage,
            )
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
    meter: Meter | None = None,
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
        if meter:
            fingerprint = _hash(_json(json.loads(body)))
            await meter.before_append(offset, n, fingerprint)
        if guard:
            await guard()
        await _restricted(dataset)
        progress.step = "writing leads"
        await dataset.push_items(body)
        progress.step = "verifying the saved leads"
        await _verify_append(dataset, offset, body, final=offset + n == expected)
        progress.verified_dataset_rows = offset + n
        if meter:
            progress.step = "confirming delivery charges"
            await meter.delivered(offset, n, fingerprint)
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
    """Serialize a project, or all legacy workflows in the private pilot.

    Keep request claims permanently. Each process gets a new nonce, including
    during migration. A stale read of HEAD cannot win an already claimed key.
    """

    store: Store
    queue: Queue
    previous: dict | None
    request_id: str
    nonce: str
    number: int
    check_access: Guard
    binding: str | None = None
    project: Scope | None = None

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
        verify_identity: Guard | None = None,
        project: Scope | None = None,
    ) -> Generation:
        async def restricted() -> None:
            await _restricted(store)
            await _restricted(queue)

        # Hosted claims verify identity and restricted access together on
        # every guard. Standalone callers have no configured storage pair.
        check_access = verify_identity or restricted
        await check_access()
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
                and type(head.get("generation")) is int
                and head["generation"] > 0
                and isinstance(head.get("files"), dict)
                and head.get("digest") == _hash(_json(head["files"])),
                "State is incomplete. Review the last writer.",
            )
            if project:
                # A rejected first run has no data or fixed settings yet. Check before
                # claiming so a settings mistake never blocks a healthy project.
                _check(
                    "settings" in head
                    and head["settings"] == (project.settings_digest if head["files"] else None),
                    "History settings changed.",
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
        generation = cls(
            store, queue, head, registration.request_id, nonce, n, check_access, binding, project
        )
        await generation.guard()
        return generation

    async def guard(self) -> None:
        await self.check_access()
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
        files = (self.previous or {}).get("files", {})
        for name, keys in files.items():
            path = root / name
            _check(not Path(name).is_absolute() and ".." not in Path(name).parts)
            if self.project:
                _check(
                    path.parent == self.project.path
                    or path == self.project.path.with_suffix(".lock"),
                    "State is incomplete. Review the last writer.",
                )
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
        if self.project and files:
            # Do not let initialize=True silently replace a partial existing snapshot.
            _check(
                {str(path.relative_to(root)) for path in self.project.snapshot_files()}
                == files.keys(),
                "State is incomplete. Review the last writer.",
            )

    async def _head(self, files: dict, *, ready: bool) -> dict:
        queue = await self.queue.get()
        if queue is None:
            raise ValueError("State queue unavailable.")
        head = {
            "generation": self.number,
            **({"binding": self.binding} if self.binding is not None else {}),
            "queue": queue.id,
            "files": files,
            "digest": _hash(_json(files)),
            "ready": ready,
        }
        if self.project:
            head["settings"] = self.project.settings_digest if files else None
        return head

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
        paths = self.project.snapshot_files() if self.project else root.rglob("*")
        for path in sorted(paths):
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


def _run_target(item: Any, ports: Ports, expected_id: str) -> None:
    _check(
        item
        and item.id == expected_id
        and item.user_id == ports.account
        and item.act_id == ports.actor_id
        and item.act_run_id == ports.run_id,
        "Use only restricted storage created by this Actor.",
    )


async def _secure_run(
    resource: Dataset | Store | Queue,
    ports: Ports,
    expected_id: str,
    *,
    initialize: bool = True,
) -> None:
    """Bind a write target to the live run. Only startup can restrict an inherited target."""

    meta = await resource.get()
    _run_target(meta, ports, expected_id)
    if initialize and meta is not None and meta.general_access != "RESTRICTED":
        await resource.update(general_access="RESTRICTED")
        meta = await resource.get()
        _run_target(meta, ports, expected_id)
    _check(meta and meta.general_access == "RESTRICTED", "Restricted storage is required.")


async def _empty_history(store: Store, queue: Queue) -> None:
    """Prove both storages are unused before accepting a pair without creator IDs."""
    meta = await queue.get()
    keys = await store.list_keys(limit=1)
    requests = await queue.list_requests(limit=1)
    _check(
        not any(getattr(item, "unique_key", None) == "generation-1" for item in requests.items),
        "Writer active or interrupted. Inspect the claim.",
    )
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
    client: ApifyClientAsync,
    ports: Ports,
    spec: Spec,
    cfg: Configuration,
    progress: _Progress,
    *,
    automatic: bool = False,
) -> Generation:
    # Limited credentials retain access to named storage across runs. Both
    # creator fields can be null even when the Actor created the resource.
    # https://docs.apify.com/actors/development/permissions/migration-guide
    namespace = [ports.account, ports.actor_id]
    project = None
    if automatic:
        _check(
            spec.action == "compare" and spec.batch_id == ports.run_id, "History identity mismatch."
        )
        project = Scope.from_raw(ports.root / "state", spec.raw, ports.account, ports.now)
        # Keep a stable pair when settings change. Such changes require explicit
        # action, never silently switching to a new, empty project.
        namespace.extend(["compare", project.name])
    name = "lead-audit-private-" + _hash(_json(namespace))[:32]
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

    async def verify() -> bool:
        restricted = True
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
            restricted = restricted and meta.general_access == "RESTRICTED"
        return restricted

    restricted = await verify()
    initialize = spec.raw.get("history", {}).get("initialize") is True
    if not restricted:
        # Never adopt existing shared data. Check the entire pair before changing access.
        progress.step = "securing empty history storage"
        _check(initialize, "Restricted storage is required.")
        await _empty_history(state, queue)
        for resource in (state, queue):
            await resource.update(general_access="RESTRICTED")

    async def verify_identity() -> None:
        _check(await verify(), "Restricted storage is required.")

    progress.step = "claiming private history"
    mode = "PPE" if ports.meter else "SIMULATION"
    binding = _hash(_json(["0.3", mode, *namespace, s.id, q.id]))
    generation = await Generation.claim(
        state,
        queue,
        ports.run_id,
        binding=binding,
        allow_legacy=False,
        initialize=initialize,
        verify_identity=verify_identity,
        project=project,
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
    dataset_id: str,
    guard: Guard,
    progress: _Progress | None = None,
) -> None:
    progress = progress or _Progress()

    async def reconcile() -> None:
        await guard()
        end = result["delivered"]
        current = await dataset.get()
        _run_target(current, ports, dataset_id)
        _check(
            current and current.general_access == "RESTRICTED", "Restricted storage is required."
        )
        tail = await dataset.list_items(offset=end, limit=1, clean=False, desc=False)
        _check(
            current
            and current.item_count == tail.total == tail.offset == end
            and tail.count == 0
            and not tail.items,
            "Unconfirmed append. Hold this run.",
        )
        if ports.meter:
            await ports.meter.reconcile()
            _check(ports.meter.receipt() == result["charges"], "Event counts disagree.")

    async def finish() -> None:
        progress.step = "saving the final summary"
        await reconcile()
        # A lost acknowledgement must never cause a second, contradictory PUT.
        progress.summary_attempted = True
        await _put(store, "SUMMARY", result)
        progress.step = "confirming the saved state"

    async def rows() -> None:
        await publish_rows(
            dataset,
            ports.output / "dataset.jsonl",
            result["delivered"],
            guard,
            progress=progress,
            meter=None if ports.demo else ports.meter,
        )

    if result["status"] == "COMPLETE":
        progress.step = "checking the delivery files"
        files = result["manifest"]
        verify_manifest(ports.output, files)
        for item in files:
            if item["name"] == "dataset.jsonl":
                continue
            workbook = item["name"] == "REPORT.xlsx"
            _check((workbook or item["name"].endswith(".csv")) and item["bytes"] < LIMIT)
        if ports.meter:
            if not ports.demo:
                await ports.meter.reconcile()
                ports.meter.require("new-lead", result["delivered"])
            await rows()
            await reconcile()
        progress.step = "saving the reports"
        for item in files:
            if item["name"] == "dataset.jsonl":
                continue
            workbook = item["name"] == "REPORT.xlsx"
            await guard()
            await _binary(
                store,
                item["name"],
                (ports.output / item["name"]).read_bytes(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                if workbook
                else "text/csv; charset=utf-8",
            )
        if not ports.meter:
            await rows()
    else:
        _check(result["delivered"] == 0)
    if generation:
        progress.step = "saving private history"
        await reconcile()
        await generation.commit(ports.root / "state", finish)
    else:
        await finish()


def _supplier_sample(result: dict) -> int:
    return sum(s["sampledRows"] for s in result["sources"] if s["role"] == "supplier")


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
        if result["supplierRows"] is None:
            return (
                f"PREVIEW · {_supplier_sample(result)} supplier rows sampled · No leads delivered"
            )
        return f"PREVIEW · {result['supplierRows']} supplier rows · No leads delivered"
    return f"Lead comparison · {status}"


def _display_usd(amount: str, *, event_fee: bool = False) -> str:
    """Distinguish free runs from fractional-cent fees without rounding the receipt."""
    value = Decimal(amount)
    if value == 0:
        return "$0.00"
    if value.copy_abs() < Decimal("0.000001"):
        return "<$0.000001"
    if event_fee or value.copy_abs() < Decimal("0.01"):
        return f"${value:,.6f}"
    return f"${value:,.2f}"


def _totals(result: dict) -> list[dict[str, str]]:
    """A narrow, aggregate-only table. Never copy input rows or links into it."""
    values = {"Status": str(result["status"])}
    if result["status"] == "COMPLETE":
        counts = result["dispositions"]
        scanned, delivered = result["scanned"], result["delivered"]
        values.update(
            {
                "Leads delivered": f"{delivered:,}",
                "Rows scanned": f"{scanned:,}",
                "Delivery rate": f"{delivered / scanned:.2%}" if scanned else "No rows scanned",
            }
        )
        if len(result["suppliers"]) > 1:
            values["Exclusive leads"] = f"{delivered - result['shared']:,}"
        values["Shared leads"] = f"{result['shared']:,}"
        if result.get("combinedSpendUsd") is not None:
            values["Supplier spend"] = _display_usd(result["combinedSpendUsd"])
        if result.get("combinedCostPerLeadUsd") is not None:
            values["Cost per lead"] = _display_usd(result["combinedCostPerLeadUsd"])
        else:
            values["Cost per lead"] = {
                "MISSING_SPEND": "Missing supplier spend",
                "ZERO_DENOMINATOR": "No leads delivered",
                "INCOMPATIBLE_SCOPE": "Different markets",
                "INCOMPATIBLE_PERIOD": "Different periods",
            }.get(result.get("combinedCostReason") or "", "Unavailable")
        if result.get("demo"):
            label = "Actor fee (demo)"
        elif result["simulated"]:
            label = "Simulated Actor fee"
        else:
            label = "Actor fee this run"
        values[label] = _display_usd(result["charges"]["totalUsd"], event_fee=True)
        if result.get("action") == "finalize":
            label = "Simulated group fee" if result["simulated"] else "Group fee incl. stages"
            values[label] = _display_usd(result["combinedCharges"]["totalUsd"], event_fee=True)
        values.update(
            {
                "Duplicates within suppliers": f"{counts['duplicateWithin']:,}",
                "Duplicates across suppliers": f"{counts['duplicateAcross']:,}",
                "Held for review": f"{counts['review']:,}",
            }
        )
        for field, label in (
            ("crm", "CRM exclusions"),
            ("history", "Previously delivered"),
            ("unusable", "Unusable"),
            ("diagnostic", "Diagnostic rows"),
            ("filtered", "Filtered out"),
        ):
            if counts.get(field):
                values[label] = f"{counts[field]:,}"
        if any(item["name"] == "REPORT.xlsx" for item in result["manifest"]):
            values["Excel report"] = "REPORT.xlsx"
    elif result["status"] == "PREVIEW":
        total = result["supplierRows"]
        values["Preview fee"] = "$0.00"
        values["Supplier rows"] = f"{total:,}" if total is not None else "Unknown"
        values["Supplier rows sampled"] = str(_supplier_sample(result))
        suppliers = [s for s in result["sources"] if s["role"] == "supplier"]
        values["Sampled rows filtered out"] = str(sum(s["filteredRows"] for s in suppliers))
        values["Sampled rows missing a key"] = str(sum(s["missingKeyRows"] for s in suppliers))
        crm = [s for s in result["sources"] if s["role"] == "crm"]
        if crm:
            values["CRM rows sampled"] = str(sum(s["sampledRows"] for s in crm))
            values["Sampled CRM rows missing a key"] = str(sum(s["missingKeyRows"] for s in crm))
        for key, label in (
            ("minimumScanUsd", "Estimated scan fee"),
            ("maximumChargeUsd", "Maximum comparison fee"),
        ):
            amount = result[key]
            values[label] = f"${amount}" if amount is not None else "Full count needed"
    warnings = len(result.get("warnings", []))
    if result["status"] == "PREVIEW":
        warnings += sum(len(source.get("warnings", [])) for source in result["sources"])
    if warnings:
        values["Warnings in SUMMARY"] = str(warnings)
    return [{"metric": key, "value": val} for key, val in values.items()]


async def _overview(
    client: ApifyClientAsync, cfg: Configuration, ports: Ports, result: dict
) -> None:
    """Use the run-scoped alias for live Console updates. Never append to clean leads."""
    aliases = getattr(cfg, "actor_storages", None) or {}
    target = aliases.get("datasets", {}).get("overview")
    _check(target and target != cfg.default_dataset_id, "Missing run results dataset.")
    overview = client.dataset(target)
    await _secure_run(overview, ports, expected_id=target)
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
    charge: Charge | None = None,
) -> dict:
    """Process a single run. Only the platform can select the effective pricing mode."""
    progress = progress or _Progress()
    progress.step = "checking the Actor configuration"
    model = cfg.actor_pricing_info.pricing_model if cfg.actor_pricing_info is not None else "FREE"
    if not (
        cfg.is_at_home
        and cfg.actor_permission_level == "LIMITED_PERMISSIONS"
        and model in ("FREE", "PAY_PER_EVENT")
        and cfg.user_id
        and cfg.actor_id
        and cfg.actor_run_id
        and cfg.default_dataset_id
        and cfg.default_key_value_store_id
        and cfg.default_request_queue_id
    ):
        raise ValueError("Verify the Actor configuration, pricing and Limited permissions.")
    progress.step = "checking live run identity and pricing"
    await secure_current_run(client.run(cfg.actor_run_id), cfg)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    ports = Ports(
        root,
        {},
        account=cfg.user_id,
        actor_id=cfg.actor_id,
        run_id=cfg.actor_run_id,
        preview_counts={},
    )
    progress.step = "securing run storage"
    dataset = client.dataset(cfg.default_dataset_id)
    store = client.key_value_store(cfg.default_key_value_store_id)
    queue = client.request_queue(cfg.default_request_queue_id)
    bindings = (
        (dataset, cfg.default_dataset_id),
        (store, cfg.default_key_value_store_id),
        (queue, cfg.default_request_queue_id),
    )
    for output, expected_id in bindings:
        await _secure_run(output, ports, expected_id=expected_id)
    # Migration can overlap the original process. Never restart publication
    # against the same default storages, even for a stateless comparison.
    nonce = secrets.token_hex(16)
    lock = await queue.add_request(
        {"unique_key": "single-writer", "url": "https://claim.invalid/", "payload": nonce}
    )
    current = await dataset.get()
    _check(
        not lock.was_already_present
        and await _read(store, "SUMMARY") is None
        and current
        and current.item_count == 0,
        "Existing publication requires reconciliation.",
    )

    async def writer() -> None:
        # Run storage is bound at startup. Check the writer claim here
        # before each batch and report. Writes still verify output privacy.
        claim = await queue.get_request(lock.request_id)
        _check(
            claim and claim.unique_key == "single-writer" and claim.payload == nonce,
            "State ownership uncertain.",
        )

    await writer()
    # Keep work in progress in the private local journal. An open record viewer
    # can retain the first value it sees, so SUMMARY only gets a terminal result.
    progress.summary_attempted = False
    try:
        if model == "PAY_PER_EVENT":
            progress.step = "verifying live pricing and run totals"
            ports.meter = await Meter.open(client, cfg, store, charge)
        progress.step = "validating input"
        raw, settings = connections.extract(
            raw,
            proxy_base=google_connector.hosted_base(),
            run_token=getattr(cfg, "token", None),
            hosted=True,
        )
        result, generation, guard = await _process(
            client, ports, raw, progress, cfg, settings, writer
        )
        # Scanning may outlive a run migration. Validate the output destinations
        # once before publication.
        await asyncio.gather(
            *(_secure_run(obj, ports, key, initialize=False) for obj, key in bindings)
        )
        await _publish(
            ports,
            result,
            dataset,
            store,
            generation,
            dataset_id=cfg.default_dataset_id,
            progress=progress,
            guard=guard,
        )
    except Exception as exc:
        if not progress.summary_attempted:
            # Fail closed even when a remote append was only partially observed.
            # Do not turn an error reporting failure into a new delivery attempt.
            with suppress(Exception):
                await _secure_run(store, ports, cfg.default_key_value_store_id, initialize=False)
                await writer()
                if await _read(store, "SUMMARY") is None:
                    await _put(
                        store,
                        "SUMMARY",
                        {
                            "status": "HELD",
                            "delivered": 0,
                            "verifiedDatasetRows": progress.verified_dataset_rows,
                            "runId": ports.run_id,
                            "message": progress.failure(exc),
                            **(ports.meter.evidence() if ports.meter else {}),
                            **(
                                {"reasonCode": "BUDGET_EXCEEDED"}
                                if isinstance(exc, ValueError)
                                and exc.args == ("Insufficient budget for the remaining events",)
                                else {}
                            ),
                        },
                    )
        raise
    finally:
        ports.cleanup_inputs()

    # Record the receipt separately. Never revise the authoritative summary
    # or retry delivery because the external notification failed.
    if settings.sheet_export is not None and result["status"] == "COMPLETE" and not ports.demo:
        from . import sheet_export

        try:
            await writer()
            await _secure_run(store, ports, cfg.default_key_value_store_id, initialize=False)
            sheet_receipt = await sheet_export.publish(
                settings.sheet_export, ports.output, result, export=raw.get("export")
            )
        except Exception:  # noqa: BLE001
            sheet_receipt = {"status": "FAILED", "reason": "UNCONFIRMED"}
        progress.sheets_warning = sheet_receipt.get("status") == "FAILED"
        try:
            await _secure_run(store, ports, cfg.default_key_value_store_id, initialize=False)
            await _put(store, "SHEETS_EXPORT", sheet_receipt)
        except Exception:  # noqa: BLE001
            progress.sheets_warning = True
    if raw.get("webhook") and result["status"] == "COMPLETE" and not ports.demo:
        from .notifications import notify

        receipt = await notify(
            raw,
            dict(
                result,
                datasetId=cfg.default_dataset_id,
                keyValueStoreId=cfg.default_key_value_store_id,
            ),
            connections=settings,
        )
        if receipt:
            with suppress(Exception):
                await _secure_run(store, ports, cfg.default_key_value_store_id, initialize=False)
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
    client: ApifyClientAsync,
    ports: Ports,
    raw: dict,
    progress: _Progress,
    cfg: Configuration,
    settings: connections.Settings,
    writer: Guard,
) -> tuple[dict, Generation | None, Guard]:
    from . import intake
    from .app import run

    progress.step = "validating input"
    normalized = await intake.prepare(
        normalize_event(raw, ports.actor_id), ports, connections=settings
    )
    spec = parse_spec(normalized)
    if ports.meter and not ports.demo:
        ports.meter.tighten(spec.raw.get("maxChargeUsd"))
        if ports.meter.limit is not None:
            ports.ceiling = format(ports.meter.limit, "f")
    automatic = "historyScope" in raw and spec.action == "compare"
    persistent = spec.action != "preview" and ("history" in spec.raw or spec.action != "compare")
    if persistent and not automatic:
        _check(os.getenv("LEAD_AUDIT_PRIVATE_STATE") == "1", "Restricted state pilot is disabled.")
    progress.step = "reading selected sources"
    versions = await _resources(client, spec, ports, callback=raw.get("payload"))
    generation = (
        await _state(client, ports, spec, cfg, progress, automatic=automatic)
        if persistent
        else None
    )

    async def guard() -> None:
        await writer()
        if generation:
            await generation.guard()
        await asyncio.gather(*(version.verify() for version in versions))

    if ports.meter:
        ports.meter.guard = guard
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
        if generation and type(exc) in (ValueError, ColumnMappingError):
            if ports.meter and ports.meter.outstanding:
                # Budget checks and report validation can fail after a settled
                # scan. Its fee stays in the run receipts. Automatic comparisons
                # cannot publish leads or reports until _process returns.
                if not automatic or ports.meter.uncertain:
                    raise
                await writer()
                await ports.meter.reconcile()
                if ports.meter.receipt()["new-lead"]:
                    raise
            await generation.discard_local()
        raise
    result["simulated"] = ports.meter is None
    return result, generation, guard


def _bind_client(actor: Any) -> ApifyClientAsync:
    """SDK 4.3 caches a separate client for charging at context entry."""
    client = actor.new_client(max_retries=0)
    # Pinned SDK exposes no setter. Refuse a changed or already cached transport.
    actor._apify_client = client
    _check(
        actor.apify_client is client and actor._charging_manager_implementation._client is client
    )
    return client


def _verify_manager(
    manager: Any, cfg: Any, expected: dict[str, int], event: str | None = None, count: int = 0
) -> None:
    """An SDK over-limit charge may include one extra event. Never let it truncate."""
    from .billing import check_prices

    info = manager.get_pricing_info()
    model = getattr(cfg.actor_pricing_info, "pricing_model", "FREE")
    _check(
        not getattr(cfg, "test_pay_per_event", False) and (info.pricing_model or "FREE") == model
    )
    if model != "PAY_PER_EVENT":
        _check(event is None and model == "FREE")
        return
    check_prices(info.per_event_prices, synthetic=False)
    _check(all(manager.get_charged_event_count(name) == n for name, n in expected.items()))
    if event is not None:
        available = manager.calculate_max_event_charge_count_within_limit(event)
        _check(
            available is None or available >= count, "Insufficient budget for the remaining events"
        )


def _guarded_charge(actor: Any) -> Charge:
    manager = actor.get_charging_manager()
    expected = {"source-row": 0, "new-lead": 0}
    _verify_manager(manager, actor.configuration, expected)

    async def send(event_name: str, *, count: int, idempotency_key: str) -> Any:
        _verify_manager(manager, actor.configuration, expected, event_name, count)
        response = await actor.charge(event_name, count=count, idempotency_key=idempotency_key)
        expected[event_name] += count
        _verify_manager(manager, actor.configuration, expected)
        return response

    return send


async def main() -> None:
    """Apify entry point. SDK retries must be off for append-only writes."""
    from apify import Actor

    client = _bind_client(Actor)
    async with Actor:
        progress = _Progress()
        try:
            with tempfile.TemporaryDirectory(prefix="lead-audit-") as folder:
                result = await execute(
                    client,
                    Actor.configuration,
                    await Actor.get_input(),
                    Path(folder),
                    progress=progress,
                    charge=_guarded_charge(Actor),
                )
            message = _banner(result)
            if progress.sheets_warning:
                message += " · Check Google Sheets export"
                Actor.log.warning(
                    "Sheets export or receipt unconfirmed. Check SHEETS_EXPORT and the destination before retrying."
                )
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
            Actor.log.error(exc.log_message if isinstance(exc, ColumnMappingError) else message)
