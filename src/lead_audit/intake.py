"""Convert direct input to temporary, private resources before snapshotting."""

import asyncio
import csv
import io
import json
import os
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import auto_history, google_connector, sheets, workbook_input
from .connections import Settings
from .contracts import (
    INTAKE_FIELDS,
    _check,
    _identifier,
    _objects,
    parse_spec,
    validate_field_names,
)
from .delivery import Ports
from .sources import _table_rows, _unique, require_space

_PASTE_LIMIT = 4_000_000
_DEMO_DEFAULTS = {
    "action": "demo",
    "entity": "contact",
    "confirmEntity": False,
    "excelReport": True,
    "preserveCustomFields": True,
    "webhook": False,
    "smartMatching": "off",
    "filterMode": "all",
}


def _demo(raw: dict) -> dict:
    if any(
        name not in _DEMO_DEFAULTS
        or type(_DEMO_DEFAULTS[name]) is not type(value)
        or _DEMO_DEFAULTS[name] != value
        for name, value in raw.items()
    ):
        raise ValueError("Run the demo on its own with the default options.")
    north = """name,email,customId,phone,domain,title,segment
Bea Lake,bea@example.test,C101,+12025550101,lake.test,Buyer,West
Bea Lake,BEA@example.test,C101,,lake.test,Buyer,West
Milo Hall,milo@example.test,C102,,hall.test,Founder,East
Kim Rosa,kim@example.test,C103,,rosa.test,Director,South
Ada Lovelace,ada@example.test,,,example.test,Executive Director,West
,unfinished@example.test,,,other.test,Manager,East
"""
    south = """name,email,linkedin,customId,domain,title,tier
Milo Hall,milo@example.test,milo-hall,C102,hall.test,CEO,Gold
Kim Rosa,kim@example.test,kim-rosa,C103,rosa.test,Director,Silver
Nia Shah,nia@example.test,nia-shah,C104,shah.test,Engineer,Gold
Ada Lovelce,,ada-lovelace,,example.test,Executive Director,Gold
Service Desk,support@example.test,,,other.test,Support,Silver
"""
    return {
        "action": "compare",
        "matchBy": ["customId", "email", "linkedin", "phone"],
        "smartMatching": "review",
        "filters": [{"field": "name", "op": "notEmpty"}],
        "preserveCustomFields": True,
        "excelReport": True,
        "suppliers": [
            {
                "id": key,
                "label": label,
                "spendUsd": cost,
                "scope": "Sample contacts",
                "period": "Demo month",
                "sources": [{"csvText": data}],
            }
            for key, label, cost, data in [
                ("A", "North", "12", north),
                ("B", "South", "9", south),
            ]
        ],
        "exclusions": [{"csvText": "email,linkedin\nkim@example.test,kim-rosa\n"}],
    }


def _table(text: str, path: str, delimiter: str = ",") -> tuple[bytes, int]:
    buffer = io.StringIO(newline="")
    rows = _table_rows(io.StringIO(text, newline=""), path, delimiter)
    writer = csv.writer(buffer)
    writer.writerow(next(rows))
    count = 0
    for row in rows:
        writer.writerow(row)
        count += 1
    return buffer.getvalue().encode(), count


def _json_lines(text: str, allow_empty: bool) -> tuple[bytes, int]:
    try:
        try:
            records = json.loads(text, object_pairs_hook=_unique)
        except json.JSONDecodeError:
            records = [
                json.loads(line, object_pairs_hook=_unique) for line in text.strip().split("\n")
            ]
        if isinstance(records, dict):
            records = [records]
        if not isinstance(records, list) or not records and not allow_empty:
            raise ValueError
        out = io.BytesIO()
        for row in records:
            if not isinstance(row, dict):
                raise TypeError
            data = json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            out.write(data.encode() + b"\n")
        return out.getvalue(), len(records)
    except (ValueError, TypeError, RecursionError):
        raise ValueError("Use a JSON object, an array of objects or one object per line.") from None


def _text(value: object, limit: int, *, table: bool = False) -> str:
    if (
        isinstance(value, str)
        and value.strip()
        and (table or "\x00" not in value)
        and len(value) <= limit
    ):
        try:
            if len(value.encode()) <= limit:
                return value.removeprefix("\ufeff")
        except UnicodeError:
            pass
    raise ValueError(f"Provide nonempty UTF-8 text up to {limit:,} bytes.")


def _source(ref: dict, kind: str, path: str) -> tuple[bytes, int] | sheets.Sheet:
    text = _text(ref.pop(kind), _PASTE_LIMIT, table=kind in ("csvText", "excelText"))
    if kind == "googleSheet":
        return sheets.parse_sheet(text, ref.pop("sheetRange", ""))
    if kind == "jsonText":
        return _json_lines(text, ref.get("allowEmpty") is True)
    return _table(text, path, "\t" if kind == "excelText" else ",")


def _references(raw: dict, ports: Ports) -> dict[str, tuple[bytes, int] | sheets.Sheet]:
    """Use stable source names across retries and across independently staged suppliers."""
    if "crmExcelSheet" in raw and "crmExcelFile" not in raw:
        raise ValueError(workbook_input.INVALID)
    if "crmExcelFile" in raw:
        _objects(raw.setdefault("exclusions", [])).append(
            {"excelFile": raw.pop("crmExcelFile"), "excelSheet": raw.pop("crmExcelSheet", "")}
        )
    if quick := INTAKE_FIELDS.intersection(raw):
        suppliers = _objects(raw.setdefault("suppliers", [{"id": "source"}]))
        if "datasetId" in raw or len(suppliers) != 1 or "sources" in suppliers[0]:
            raise ValueError("Use one quick source or assign each source inside its supplier.")
        suppliers[0]["sources"] = [{name: raw.pop(name) for name in quick}]

    assigned = [
        (_identifier(supplier.get("id")), _objects(supplier.get("sources", [])))
        for supplier in _objects(raw.get("suppliers", []))
    ]
    assigned.append(("", _objects(raw.get("exclusions", []))))
    reserved = {key.partition("/")[0] for key in ports.resources}
    if "datasetId" in raw:
        reserved.add(_identifier(raw["datasetId"]))
    for key in ("sourceDatasets", "sourceStores", "crmDatasets", "crmStores"):
        picks = raw.get(key, [])
        _check(isinstance(picks, list), "Select storage IDs in a list.")
        reserved.update(_identifier(item) for item in picks)
    for _, group in assigned:
        for ref in group:
            if isinstance(ref.get("id"), str):
                reserved.add(ref["id"].partition("/")[0])

    inputs: dict[str, tuple[bytes, int] | sheets.Sheet] = {}
    for index, (supplier_id, group) in enumerate(assigned):
        for number, ref in enumerate(group, 1):
            if not INTAKE_FIELDS.intersection(ref):
                continue
            if "excelSheet" in ref and "excelFile" not in ref:
                raise ValueError(workbook_input.INVALID)
            kinds = INTAKE_FIELDS.intersection(ref) - {"sheetRange", "excelSheet"}
            if "id" in ref or len(kinds) != 1 or ("sheetRange" in ref and "googleSheet" not in ref):
                raise ValueError("Choose exactly one source. Use sheetRange with googleSheet only.")
            (kind,) = kinds
            location = (
                f"suppliers[{index}].sources[{number - 1}]"
                if supplier_id
                else f"exclusions[{number - 1}]"
            )
            path = kind if quick and supplier_id else f"{location}.{kind}"
            if kind == "excelFile":
                ref["id"] = workbook_input.bind(
                    ref.pop(kind), ref.pop("excelSheet", ""), ports.workbooks
                )
                continue
            data = _source(ref, kind, path)
            role = "source" if supplier_id else "crm"
            owner = sha256(supplier_id.encode()).hexdigest()[:16] if supplier_id else "crm"
            storage = f"inline-{owner}-{kind}-{number}"
            # Bind replay to the same tab and range without retaining a share link.
            if isinstance(data, sheets.Sheet):
                target = f"{data.id}/{data.gid}/{data.cells}"
                storage += "-" + sha256(target.encode()).hexdigest()[:16]
            if storage in reserved:
                raise ValueError("A direct source conflicts with a selected resource ID.")
            reserved.add(storage)
            dataset = kind == "jsonText"
            raw.setdefault(role + ("Datasets" if dataset else "Stores"), []).append(storage)
            ref["id"] = storage if dataset else storage + "/rows.csv"
            inputs[ref["id"]] = data
    return inputs


async def prepare(raw: dict, ports: Ports, *, connections: Settings | None = None) -> dict:
    """Check every binding before network access. The run owner removes temporary files."""
    _check(isinstance(raw, dict), "Expected an input object.")
    validate_field_names(raw)
    scoped = "historyScope" in raw
    raw = auto_history.prepare(raw, ports.run_id)
    demo = raw.get("action") == "demo"
    settings = _demo(raw) if demo else deepcopy(raw)
    inputs = _references(settings, ports)
    # Apply the same default as upstream runs, including storage-only inputs.
    # The demo CRM is generated locally from fictional data on each run.
    if not demo and (
        scoped
        or any(
            os.getenv(name, "").upper() in {"SCHEDULE", "SCHEDULER"}
            for name in ("APIFY_META_ORIGIN", "APIFY_ACTOR_RUN_ORIGIN")
        )
    ):
        for ref in settings.get("exclusions", []):
            ref.setdefault("maxAgeHours", 48)
    if (
        connections
        and connections.google_proxy
        and not any(isinstance(value, sheets.Sheet) for value in inputs.values())
    ):
        raise ValueError(google_connector.MISSING)
    if not inputs and not ports.workbooks:
        return settings

    spec = parse_spec(settings)
    for ref in spec.exclusions:
        if ref["id"] in inputs and "maxAgeHours" in ref:
            raise ValueError("Select a timestamped CRM resource for freshness checks.")
    ports.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if connections is None:
        for source_id, (record, tab) in ports.workbooks.items():
            original = ports.resources.get(source_id.partition("/")[0] + "/" + record)
            if original is None:
                raise ValueError(workbook_input.INVALID)
            with NamedTemporaryFile(dir=ports.root, suffix=".csv", delete=False) as target:
                path = Path(target.name)
                ports.temporary_inputs.append(path)
            count = await asyncio.to_thread(
                workbook_input.materialize, original, path, tab, spec.source_paths[source_id]
            )
            ports.resources[source_id] = path
            if spec.action == "preview":
                if ports.preview_counts is None:
                    ports.preview_counts = {}
                ports.preview_counts[source_id] = count
    for key, data in inputs.items():
        if isinstance(data, sheets.Sheet):
            text = await asyncio.to_thread(sheets.download, data, connections=connections)
            location = spec.source_paths[key]
            quick = "googleSheet" in raw and location.startswith("suppliers[")
            field = "googleSheet" if quick else f"{location}.googleSheet"
            data = _table(_text(text, sheets.MAX_BYTES, table=True), field)
        payload, count = data
        require_space(ports.root, len(payload))
        suffix = ".csv" if "/" in key else ".jsonl"
        with NamedTemporaryFile(dir=ports.root, suffix=suffix, delete=False) as stream:
            path = Path(stream.name)
            ports.temporary_inputs.append(path)
            stream.write(payload)
        ports.resources[key] = path
        # Parsing direct inputs already visited each record. Reuse that count for the
        # fee bounds without increasing the sample used for filters or field coverage.
        if spec.action == "preview":
            if ports.preview_counts is None:
                ports.preview_counts = {}
            ports.preview_counts[key] = count
    ports.demo = demo
    return settings
