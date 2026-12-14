"""Bounded source previews and verified disk snapshots of selected resources."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import itertools
import json
import math
import shutil
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO

from .contracts import ColumnMappingError, Row, Snapshot, Spec
from .identity import keys, match_fields
from .presets import _normalized, detect
from .rules import filter_reason

_PAGE = 2_000
_SAMPLE = 100
_LIMIT = 4_000_000
_CHANGED = "A selected resource changed. Wait for the upload to finish and retry."
_READ = "Check the selected resource ID, record key and READ permission."
_BAD_ROW = "Invalid source row. Use UTF-8 CSV or one JSON object per dataset item."
csv.field_size_limit(max(csv.field_size_limit(), _LIMIT))


class _RecordError(ValueError):
    """Static repair advice from the byte reader, safe to associate with a CSV row."""


def _table_rows(
    lines: Iterator[str], path: str, delimiter: str = ",", *, stored: bool = False
) -> Iterator[list[str]]:
    """Report logical records, including the header. Never echo customer cells or parser errors."""
    reader = csv.reader(lines, delimiter=delimiter, strict=True)
    number = 1
    width = 0
    try:
        for row in reader:
            if not stored and any("\x00" in cell for cell in row):
                raise _RecordError("Remove null characters and save as UTF-8.")
            if number == 1:
                width = len(row)
                names = {_normalized(h) for h in row}
                if not width or "" in names or len(names) != width:
                    raise ColumnMappingError(
                        path, "row 1 needs a distinct, nonempty header for each column."
                    )
                if not stored and width > 4096:
                    raise ColumnMappingError(
                        path, f"row 1 has {width} columns. Reduce the header to 4096 or fewer."
                    )
            # A blank record in a stored CSV is an existing, countable empty row.
            elif len(row) != width and (row or not stored):
                separators = "tabs" if delimiter == "\t" else "commas"
                fix = (
                    f"Add missing cells. Keep {separators} around empty cells."
                    if len(row) < width
                    else f"Remove extra {separators} or quote cells containing {separators}."
                )
                if path.endswith("googleSheet"):
                    fix = "Match each cell to a header in the selected range."
                unit = "column" if width == 1 else "columns"
                raise ColumnMappingError(
                    path,
                    f"row {number}. Expected {width} {unit} from the header, found {len(row)}. {fix}",
                )
            yield row
            number += 1
        if number == 1 and not stored:
            raise ColumnMappingError(path, "row 1 needs a header for each column.")
    except (csv.Error, UnicodeError, _RecordError) as exc:
        expected = f"Expected {width} column{'s' if width != 1 else ''}. " if width else ""
        if isinstance(exc, _RecordError):
            fix = str(exc)
        elif isinstance(exc, UnicodeError):
            fix = "Save the file as UTF-8."
        else:
            fix = "Check for unmatched quotes or oversized cells."
        raise ColumnMappingError(path, f"row {number}. {expected}{fix}") from None


def require_space(path: Path, extra: int = 0) -> None:
    total, used, _ = shutil.disk_usage(path)
    if 4 * (used + extra) >= 3 * total:
        raise ValueError("Insufficient local disk space. Increase run memory or split the inputs.")


def _stamp(path: Path) -> tuple[int, ...]:
    stat = path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


@dataclass(frozen=True)
class _Input:
    ref: dict
    supplier: str
    path: Path
    stamp: tuple[int, ...]

    @property
    def role(self) -> str:
        return "supplier" if self.supplier else "crm"

    @property
    def source_id(self) -> str:
        return self.ref["id"]

    def verify(self) -> None:
        if self.stamp != _stamp(self.path):
            raise ValueError(_CHANGED)


def _selected(spec: Spec, resources: dict[str, Path], now: datetime | None) -> list[_Input]:
    """Only adapter-provided paths are trusted. Freshness uses adapter timestamps."""
    now_seconds = (now or datetime.now(UTC)).timestamp()
    assignments = [(r, s["id"]) for s in spec.suppliers for r in s.get("sources", [])]
    assignments.extend((r, "") for r in spec.exclusions)
    inputs = []
    for ref, supplier in assignments:
        path = resources.get(ref["id"])
        if path is None or not path.is_file():
            raise ValueError(_READ)
        expected = ".csv" if "/" in ref["id"] else ".jsonl"
        if path.suffix and path.suffix.lower() != expected:
            raise ValueError("Use a dataset or an uncompressed UTF-8 CSV store record.")
        entry = _Input(ref, supplier, path, _stamp(path))
        if not supplier and "maxAgeHours" in ref:
            age = now_seconds - entry.stamp[3] / 1e9
            if age < -1:
                raise ValueError("Exclusion list timestamp is in the future. Verify the export.")
            if age > ref["maxAgeHours"] * 3600:
                raise ValueError("A required exclusion list is stale. Select a fresh export.")
        inputs.append(entry)
    return inputs


def _unique(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON field names.")
    return result


def _invalid_number(_: str) -> None:
    raise ValueError("Expected finite JSON numbers.")


def _flatten(record: dict, prefix: str = "", depth: int = 0) -> Iterator[tuple[str, object]]:
    if depth > 16:
        raise ValueError("Use a shallower dataset or a flat CSV.")
    for key, value in record.items():
        path = prefix + key
        # Preserve containers so a malformed mapped field cannot look absent.
        yield path, value
        if isinstance(value, dict):
            yield from _flatten(value, path + ".", depth + 1)


def _json_row(line: str, leaves: set[str], containers: set[str]) -> tuple[dict, dict]:
    """Return the lookup paths and the original object without reconstructing dotted keys."""
    if not line.strip():
        return {}, {}
    try:
        item = json.loads(line, object_pairs_hook=_unique, parse_constant=_invalid_number)
        if not isinstance(item, dict):
            raise TypeError
        if not any(isinstance(v, dict) for v in item.values()):
            leaves.update(item)
            return item, item
        fields = {}
        for name, value in _flatten(item):
            if name in fields:
                raise ValueError
            fields[name] = value
            if isinstance(value, dict):
                containers.add(name)
            else:
                leaves.add(name)
        return fields, item
    except (ValueError, TypeError, RecursionError):
        raise ValueError(_BAD_ROW) from None


class _Scan:
    """One pass over a resource. Limit physical lines and multiline CSV records."""

    def __init__(self, source: _Input, spec: Spec):
        self.source = source
        self.input_path = spec.source_paths.get(source.source_id, "")
        self.identity = set(match_fields(source.ref.get("type", spec.entity), spec.raw))
        self.containers: set[str] = set()
        self.digest = hashlib.sha256()
        self.count = 0
        self.headers: list[str] = []
        self._bytes = 0

    def _lines(self, handle: BinaryIO) -> Iterator[str]:
        first = True
        while data := handle.readline(_LIMIT - self._bytes):
            self._bytes += len(data)
            if self._bytes >= _LIMIT:
                raise _RecordError("Split oversized source records below 4,000,000 UTF-8 bytes.")
            self.digest.update(data)
            if b"\x00" in data:
                raise _RecordError("Remove null characters and save as UTF-8.")
            yield data.decode("utf-8-sig" if first else "utf-8")
            first = False

    def rows(self, limit: int | None = None) -> Iterator[tuple[dict, dict]]:
        self.source.verify()
        try:
            with self.source.path.open("rb") as handle:
                lines = self._lines(handle)
                if "/" in self.source.source_id:
                    reader = _table_rows(lines, self.input_path or "CSV", stored=True)
                    self.headers = next(reader, [])
                    self._bytes = 0
                    for fields in itertools.islice(reader, limit):
                        self.count += 1
                        self._bytes = 0
                        record = dict(zip(self.headers, fields))
                        yield record, record
                else:
                    names: set[str] = set()
                    for line in itertools.islice(lines, limit):
                        record, original = _json_row(line, names, self.containers)
                        if len(names) + len(self.containers) > 4096:
                            raise ValueError("Reduce the number of distinct source columns.")
                        self.count += 1
                        self._bytes = 0
                        yield record, original
                    # A company object is a container for company.domain and company.name.
                    # A CRM identity column made entirely of objects must still be checked.
                    if not self.source.supplier:
                        for name in self.containers - names:
                            candidate = detect([name], {}, self.source.ref.get("preset"))
                            if candidate.keys() & self.identity:
                                names.add(name)
                    self.headers = sorted(names)
        except _RecordError as exc:
            # Preserve ordinary validation cleanup for non-CSV input.
            raise ValueError(str(exc)) from None
        except UnicodeError:
            raise ValueError(_BAD_ROW) from None
        self.source.verify()

    def mapping(self) -> dict[str, str]:
        ref = self.source.ref
        if not self.count and not self.source.supplier and not ref.get("allowEmpty"):
            raise ValueError("A required exclusion list is empty. Verify it or set allowEmpty.")
        if not self.count and not self.headers:
            return {}
        # Suppliers often attach several unrelated IDs. Only interpret them
        # as competing identity columns when that key is explicitly selected.
        return detect(
            self.headers,
            ref.get("mapping", {}),
            ref.get("preset"),
            infer_custom_id="customId" in self.identity,
            source_path=self.input_path,
        )


def _mixed(spec: Spec, mapping: dict) -> bool:
    person = bool(mapping.keys() & set(match_fields("contact", spec.raw)))
    branch = "placeId" in mapping
    company = "domain" in mapping
    if spec.entity == "contact":
        return branch or (company and not person)
    if spec.entity == "company":
        return not company and (person or branch)
    return not branch and (person or company)


def _mapped(record: dict, mapping: dict[str, str]) -> dict[str, str]:
    result = {}
    for target, column in mapping.items():
        value = record.get(column)
        if value is None:
            if column not in record:
                # A list or scalar at an intermediate path can mask a required nested key.
                parent = column.rpartition(".")[0]
                while parent:
                    node = record.get(parent)
                    if node is not None and not isinstance(node, dict):
                        raise ValueError("Expected an object for a nested mapped field.")
                    parent = parent.rpartition(".")[0]
            continue
        if (
            not isinstance(value, (str, int, float))
            or isinstance(value, bool)
            or (isinstance(value, float) and not math.isfinite(value))
            or "\x00" in str(value)
        ):
            raise ValueError("Mapped fields must contain a single string or number.")
        result[target] = str(value)
    return result


def _custom_fields(original: dict, used: set[str], prefix: str = "") -> dict:
    """Copy only unmapped paths. Preserve nulls, empty containers and literal dotted keys."""
    custom = {}
    for name, value in original.items():
        path = prefix + name
        if path in used:
            continue
        if isinstance(value, dict) and value:
            value = _custom_fields(value, used, path + ".")
            if not value:
                continue
        custom[name] = value
    return custom


async def _write(
    source: _Input, spec: Spec, folder: Path, created: list[Path], unseen: set[str]
) -> Snapshot:
    # Discover late-arriving JSON fields and fingerprint even unused columns.
    first = _Scan(source, spec)
    for _ in first.rows():
        if first.count % _PAGE == 0:
            await asyncio.sleep(0)
    mapping = first.mapping()
    if source.supplier and _mixed(spec, mapping) and not spec.raw.get("confirmEntity"):
        raise ValueError("Check the selected entity and mappings, then set confirmEntity to true.")
    if source.supplier:
        unseen.difference_update(mapping, first.headers, first.containers)
    used = set(mapping.values())
    second = _Scan(source, spec)
    digest = hashlib.sha256()
    with NamedTemporaryFile(dir=folder, suffix=".jsonl", delete=False) as out:
        path = Path(out.name)
        created.append(path)
        for record, original in second.rows():
            values = _mapped(record, mapping)
            if source.supplier:
                if reason := filter_reason(spec.raw, record, mapping):
                    values["_filtered"] = reason
                elif spec.raw.get("preserveCustomFields"):
                    custom = _custom_fields(original, used)
                    if custom:
                        values["_custom"] = json.dumps(
                            custom,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                            allow_nan=False,
                        )
            data = (
                json.dumps(
                    values, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode()
                + b"\n"
            )
            if len(data) >= _LIMIT:
                raise ValueError("Reduce mapped record size below 4,000,000 bytes.")
            if second.count % _PAGE == 1 or len(data) > 65536:
                require_space(folder, len(data))
                await asyncio.sleep(0)
            digest.update(data)
            out.write(data)
    if second.count != first.count or second.digest.digest() != first.digest.digest():
        raise ValueError(_CHANGED)
    require_space(folder)
    version = first.digest.hexdigest()
    return Snapshot(
        source.source_id,
        source.supplier,
        first.count,
        digest.hexdigest(),
        version,
        source.role,
        mapping,
        path,
    )


async def snapshot(
    spec: Spec, folder: Path, resources: dict[str, Path], *, now: datetime | None = None
) -> list[Snapshot]:
    """Copy mapped rows into private scratch files. The caller owns completed files."""
    created: list[Path] = []
    success = False
    try:
        inputs = _selected(spec, resources, now)
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        require_space(folder)
        unseen = {rule["field"] for rule in spec.raw.get("filters", [])}
        result = [await _write(source, spec, folder, created, unseen) for source in inputs]
        if unseen and any(s.supplier_id and s.count for s in result):
            raise ValueError("A filter field is absent from every supplier. Check its spelling.")
        for source in inputs:
            source.verify()
        success = True
        return result
    except OSError:
        raise ValueError(_READ) from None
    except UnicodeError:
        raise ValueError(_BAD_ROW) from None
    finally:
        if not success:
            for path in created:
                path.unlink(missing_ok=True)


async def read_rows(source: Snapshot) -> AsyncIterator[Row]:
    """Consume a fixed, mapped snapshot. Validate the digest before yielding rows."""
    try:
        stamp = _stamp(source.path)
        with source.path.open("rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != source.digest:
                raise ValueError(_CHANGED)
            handle.seek(0)
            number = 0
            while line := handle.readline(_LIMIT):
                number += 1
                if number > source.count or len(line) >= _LIMIT:
                    raise ValueError(_CHANGED)
                values = json.loads(line)
                if not isinstance(values, dict) or not all(
                    isinstance(v, str) for v in values.values()
                ):
                    raise ValueError(_CHANGED)
                yield Row(source.source_id, number, values, source.supplier_id)
                if number % _PAGE == 0:
                    await asyncio.sleep(0)
            if number != source.count or stamp != _stamp(source.path):
                raise ValueError(_CHANGED)
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise ValueError("Cannot verify the snapshot. Restore an intact copy.") from None


async def preview(
    spec: Spec,
    resources: dict[str, Path],
    *,
    now: datetime | None = None,
    counts: dict[str, int] | None = None,
) -> dict:
    """Read a bounded sample only. Trusted picker counts may describe a larger dataset."""
    from .billing import quote
    from .delivery import charges

    details = []
    total: int | None = 0
    try:
        inputs = _selected(spec, resources, now)
        for source in inputs:
            scan = _Scan(source, spec)
            for _ in scan.rows(_SAMPLE):
                pass
            mapping = scan.mapping()
            coverage = dict.fromkeys(mapping, 0)
            missing = filtered = 0
            kind = source.ref.get("type", spec.entity) if not source.supplier else spec.entity
            # Re-read only these same local rows to keep even very wide samples bounded.
            for number, (record, _) in enumerate(_Scan(source, spec).rows(_SAMPLE), 1):
                values = _mapped(record, mapping)
                for name, value in values.items():
                    coverage[name] += bool(value.strip())
                if source.supplier and filter_reason(spec.raw, record, mapping):
                    filtered += 1
                if not keys(Row(source.source_id, number, values, source.supplier), kind, spec.raw):
                    missing += 1
            warnings = []
            if missing:
                warnings.append("Some sampled rows lack a usable key.")
            if source.supplier and _mixed(spec, mapping):
                warnings.append("Check entity and field mappings before confirming the comparison.")
            if source.supplier and spec.raw.get("filters"):
                required = {rule["field"] for rule in spec.raw["filters"]}
                if required.difference(mapping, scan.headers, scan.containers):
                    warnings.append("Some filter fields are absent from this source sample.")
            count = (counts or {}).get(source.source_id)
            if count is not None and min(count, _SAMPLE) != scan.count:
                raise ValueError(_CHANGED)
            if scan.count < _SAMPLE:
                count = scan.count
            if source.supplier:
                total = total + count if total is not None and count is not None else None
                if count is None:
                    warnings.append(
                        "Full row count and charge estimate require a complete preflight."
                    )
            details.append(
                {
                    "sourceId": source.source_id,
                    "supplierId": source.supplier,
                    "role": source.role,
                    "mapping": mapping,
                    "sampledRows": scan.count,
                    "coverage": coverage,
                    "missingKeyRows": missing,
                    "filteredRows": filtered,
                    "warnings": warnings,
                }
            )
            await asyncio.sleep(0)
        for source in inputs:
            source.verify()
    except OSError:
        raise ValueError(_READ) from None
    return {
        "status": "PREVIEW",
        "action": "preview",
        "sources": details,
        "supplierRows": total,
        "delivered": 0,
        "charges": charges(),
        "minimumScanUsd": format(quote(total, 0), ".6f") if total is not None else None,
        "maximumChargeUsd": format(quote(total, total), ".6f") if total is not None else None,
    }
