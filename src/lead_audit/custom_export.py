"""Optional CRM view of delivered leads. No writes to the clean dataset or billing state."""

import io
import json
import operator
import sqlite3
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from itertools import chain
from pathlib import Path
from tempfile import TemporaryDirectory

from . import identity, reports
from .contracts import ColumnMappingError
from .index import guard_disk
from .rules import _number
from .sources import _table_rows

_DEFAULT = (
    "leadId",
    "name",
    "email",
    "company",
    "title",
    "domain",
    "linkedin",
    "phone",
    "companyPhone",
    "placeId",
    "customId",
    "entity",
    "batchId",
    "supplierIds",
    "exclusiveTo",
    "conflicts",
)
_FIELDS = {*_DEFAULT, "fieldSources", "customFields"}
_MATH = {
    "add": operator.add,
    "subtract": operator.sub,
    "multiply": operator.mul,
    "divide": operator.truediv,
}
_TEXT: dict[str, Callable[[str], str]] = {"lower": str.lower, "upper": str.upper, "trim": str.strip}
_LIMIT = 4_000_000
_TOO_LARGE = "The export row exceeds the safe output size. Use fewer or shorter fields."
_OBJECT = "Use an export object with columns, lookups, calculated or sort."
_JSON = "Use valid UTF-8 JSON and finite numbers for export."
_SIZE = "Reduce export settings and lookup tables to 2 MB or less."
_NAMES = "Use unique export names. Existing lead names and the custom. prefix are reserved."
_HEADERS = "Use distinct export column headers."
_WIDTH = "Choose up to 100 export.columns when adding this many fields."
_SORT = "Use each export.sort field once."
_UNKNOWN = (
    "Unknown export field. Use a clean field, custom.<key> or a derived field before renaming."
)
_CYCLE = "Remove the circular dependency between export fields."
_PRESERVE = (
    "Enable Preserve original custom fields or remove references to custom fields from the export."
)
INPUT_MESSAGES = (
    _PRESERVE,
    _TOO_LARGE,
    _OBJECT,
    _JSON,
    _SIZE,
    _NAMES,
    _HEADERS,
    _WIDTH,
    _SORT,
    _UNKNOWN,
    _CYCLE,
)


@dataclass
class _Step:
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    apply: Callable[[dict[str, str]], dict[str, str]]


@dataclass
class _Plan:
    columns: list[tuple[str, str]]
    steps: list[_Step]
    sort: list[dict]
    fields: set[str]


def _json(value: object) -> str:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False
    )


def _text(value: object) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else _json(value)


def _label(value: object, path: str) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or not value.isprintable()
        or len(value) > 256
    ):
        raise ColumnMappingError(path, "needs a printable name of 1–256 characters.")
    return value


def _header_key(value: str) -> str:
    # The CSV safety prefix can otherwise turn two distinct labels into the same header.
    return str(reports._safe(value)).strip().casefold()


def _table(item: dict, path: str) -> Iterator[dict]:
    if ("rows" in item) == ("csvText" in item):
        raise ColumnMappingError(path, "needs exactly one table, rows or csvText.")
    if "rows" in item:
        if not isinstance(item["rows"], list):
            raise ColumnMappingError(path + ".rows", "needs a list of objects.")
        yield from item["rows"]
    else:
        text = item["csvText"]
        if not isinstance(text, str):
            raise ColumnMappingError(path + ".csvText", "needs a CSV header and data rows.")
        rows = _table_rows(
            iter(io.StringIO(text.removeprefix("\ufeff"), newline="")), path + ".csvText"
        )
        header = next(rows)
        for cells in rows:
            yield dict(zip(header, cells, strict=True))


def _lookup(item: dict, path: str) -> _Step:
    allowed = {"field", "key", "select", "rows", "csvText", "caseSensitive"}
    if not isinstance(item, dict) or item.keys() - allowed:
        raise ColumnMappingError(
            path, "needs field, key, select, rows or csvText and optional caseSensitive."
        )
    field = _label(item.get("field"), path + ".field")
    key = _label(item.get("key"), path + ".key")
    select = item.get("select")
    if not isinstance(select, dict) or not 1 <= len(select) <= 16:
        raise ColumnMappingError(
            path + ".select", "must map 1–16 table headers to new field names."
        )
    for source, alias in select.items():
        _label(source, path + ".select")
        _label(alias, path + ".select")
    case_sensitive = item.get("caseSensitive", True)
    if type(case_sensitive) is not bool:
        raise ColumnMappingError(path + ".caseSensitive", "must be true or false.")

    def match(value: str) -> str:
        return value if case_sensitive else value.casefold()

    table = {}
    for i, row in enumerate(_table(item, path)):
        if i >= 5000:
            raise ColumnMappingError(path, "exceeds 5,000 lookup rows.")
        if (
            not isinstance(row, dict)
            or key not in row
            or not select.keys() <= row.keys()
            or any(isinstance(v, (dict, list)) for v in row.values())
        ):
            raise ColumnMappingError(
                path, f"row {i + 1} needs the key and selected columns with scalar values."
            )
        index = match(_text(row[key]))
        if not index.strip() or index in table:
            raise ColumnMappingError(path, f"row {i + 1} needs a nonblank, unique lookup key.")
        table[index] = {target: _text(row[source]) for source, target in select.items()}
    if not table:
        raise ColumnMappingError(path, "needs at least one lookup row.")
    # Input objects are canonicalized in recovery. Column order must survive that round trip.
    names = tuple(select[k] for k in sorted(select))
    return _Step((field,), names, lambda data: table.get(match(data[field]), {}))


def _domain(value: str) -> str:
    value = value.strip()
    if len(value) > 4096:
        return ""
    if "@" in value and "://" not in value:
        mailbox, _, host = value.partition("@")
        return identity._host(host) if mailbox and not any(c.isspace() for c in mailbox) else ""
    return identity._url(value)[0].removeprefix("www.")


def _decimal(text: str) -> Decimal | None:
    # Bound input precision and exponent before arithmetic or fixed-point expansion.
    number = _number(text) if len(text) <= 512 else None
    return number if number is not None and abs(number.adjusted()) <= 308 else None


def _calculate(op: str, values: list[str], separator: str) -> str:
    if op in _TEXT:
        return _TEXT[op](values[0])
    if op == "domain":
        return _domain(values[0])
    if op == "coalesce":
        return next((s for s in values if s.strip()), "")
    if op == "concat":
        if sum(map(len, values)) + len(separator) * (len(values) - 1) >= _LIMIT:
            raise ValueError(_TOO_LARGE)
        return separator.join(s for s in values if s.strip())
    left, right = map(_decimal, values)
    if left is None or right is None or (op == "divide" and not right):
        return ""
    result = _MATH[op](left, right)
    return format(result.normalize(), "f") if result else "0"


def _calculation(item: dict, path: str) -> _Step:
    if not isinstance(item, dict) or item.keys() - {"name", "op", "args", "separator"}:
        raise ColumnMappingError(path, "needs name, op, args and optional concat separator.")
    name = _label(item.get("name"), path + ".name")
    op = item.get("op")
    args = item.get("args")
    if not isinstance(op, str) or op not in {*_MATH, *_TEXT, "domain", "coalesce", "concat"}:
        raise ColumnMappingError(path + ".op", "needs a supported calculation.")
    if (
        not isinstance(args, list)
        or not 1 <= len(args) <= 16
        or (op in _MATH and len(args) != 2)
        or ((op in _TEXT or op == "domain") and len(args) != 1)
    ):
        raise ColumnMappingError(
            path + ".args",
            "needs one text input, two arithmetic inputs or 1–16 concat/coalesce inputs.",
        )
    separator = item.get("separator", "")
    if not isinstance(separator, str) or ("separator" in item and op != "concat"):
        raise ColumnMappingError(
            path + ".separator", "must be text and can only be used with concat."
        )
    inputs = []
    for arg in args:
        if isinstance(arg, str):
            inputs.append(_label(arg, path + ".args"))
        elif type(arg) not in (int, float) and not (
            isinstance(arg, dict) and arg.keys() == {"value"} and isinstance(arg["value"], str)
        ):
            raise ColumnMappingError(
                path + ".args", "accepts field names, numbers or text in a value object."
            )

    def apply(data: dict[str, str]) -> dict[str, str]:
        values = [
            data[a] if isinstance(a, str) else a["value"] if isinstance(a, dict) else str(a)
            for a in args
        ]
        return {name: _calculate(op, values, separator)}

    return _Step(tuple(inputs), (name,), apply)


def _compile(config: object) -> _Plan:
    if not isinstance(config, dict) or config.keys() - {"columns", "lookups", "calculated", "sort"}:
        raise ValueError(_OBJECT)
    try:
        size = len(_json(config).encode())
    except (ValueError, TypeError, RecursionError):
        raise ValueError(_JSON) from None
    if size > 2_000_000:
        raise ValueError(_SIZE)
    for key, maximum in (("columns", 100), ("lookups", 8), ("calculated", 32), ("sort", 8)):
        if key in config and (
            not isinstance(config[key], list) or not 1 <= len(config[key]) <= maximum
        ):
            raise ColumnMappingError(f"export.{key}", f"needs a list of 1–{maximum} items.")
    steps = [_lookup(v, f"export.lookups[{i}]") for i, v in enumerate(config.get("lookups", []))]
    steps.extend(
        _calculation(v, f"export.calculated[{i}]")
        for i, v in enumerate(config.get("calculated", []))
    )
    names = [name for step in steps for name in step.outputs]
    if len({_header_key(n) for n in [*_FIELDS, *names]}) != len(_FIELDS) + len(names) or any(
        n.casefold().startswith("custom.") for n in names
    ):
        raise ValueError(_NAMES)

    columns = []
    for index, col in enumerate(config.get("columns", [])):
        path = f"export.columns[{index}]"
        if isinstance(col, str):
            col = {"field": col}
        if not isinstance(col, dict) or col.keys() - {"field", "as"}:
            raise ColumnMappingError(
                path, "needs a field name or an object with field and optional as."
            )
        field = _label(col.get("field"), path)
        columns.append((field, _label(col.get("as", field), path + ".as")))
    if len({_header_key(header) for _, header in columns}) != len(columns):
        raise ValueError(_HEADERS)
    if not columns and len(_DEFAULT) + len(names) > 100:
        raise ValueError(_WIDTH)

    sort = config.get("sort", [])
    seen: set[str] = set()
    for i, key in enumerate(sort):
        if (
            not isinstance(key, dict)
            or key.keys() - {"field", "direction", "numeric"}
            or key.get("direction", "asc") not in ("asc", "desc")
            or not isinstance(key.get("numeric", False), bool)
        ):
            raise ColumnMappingError(
                f"export.sort[{i}]",
                "needs a field, asc or desc direction and optional numeric boolean.",
            )
        field = _label(key.get("field"), f"export.sort[{i}].field")
        if field in seen:
            raise ValueError(_SORT)
        seen.add(field)

    # Resolve dependencies separately from display order, allowing e.g. domain → lookup → price.
    refs = seen | {f for f, _ in columns} | {f for step in steps for f in step.inputs}
    fields = _FIELDS | {
        r for r in refs if r.startswith("custom.") and r.removeprefix("custom.").strip()
    }
    if refs - fields - set(names):
        raise ValueError(_UNKNOWN)
    ordered: list[_Step] = []
    available = fields.copy()
    pending = steps.copy()
    while pending:
        ready = [s for s in pending if available.issuperset(s.inputs)]
        if not ready:
            raise ValueError(_CYCLE)
        for step in ready:
            pending.remove(step)
            available.update(step.outputs)
            ordered.append(step)
    if not columns:
        columns = [(name, name) for name in [*_DEFAULT, *names]]
    return _Plan(columns, ordered, sort, fields.intersection(refs | {f for f, _ in columns}))


def validate(config: object, *, preserve_custom: bool = True) -> None:
    """Reject bad settings and ambiguous joins before scanning any supplier rows."""
    plan = _compile(config)
    if not preserve_custom and any(
        k == "customFields" or k.startswith("custom.") for k in plan.fields
    ):
        raise ValueError(_PRESERVE)


def _values(row: dict, plan: _Plan) -> dict[str, str]:
    data = {field: _text(row.get(field)) for field in plan.fields}
    custom = {key.removeprefix("custom.") for key in plan.fields if key.startswith("custom.")}
    if custom:
        groups = row.get("customFields", {})
        for supplier in sorted(groups):
            for item in groups[supplier]:
                for key, value in item["fields"].items():
                    if key in custom and (text := _text(value)).strip():
                        data["custom." + key] = text
                        custom.remove(key)
                if not custom:
                    break
    size = 0
    for step in plan.steps:
        result = step.apply(data)
        for key in step.outputs:
            data[key] = result.get(key, "")
            size += len(data[key].encode())
            if size >= _LIMIT:
                raise ValueError(_TOO_LARGE)
    return data


def _project(
    rows: Iterable[dict], plan: _Plan
) -> Iterator[tuple[tuple[str, ...], list[str | None]]]:
    for row in rows:
        data = _values(row, plan)
        cells = tuple(data[f] for f, _ in plan.columns)
        if sum(map(len, cells)) >= _LIMIT:
            raise ValueError(_TOO_LARGE)
        keys: list[str | None] = []
        for key in plan.sort:
            text = data[key["field"]].strip()
            if key.get("numeric"):
                keys.append(text if _decimal(text) is not None else None)
            else:
                keys.append(text.casefold() or None)
        yield cells, keys


def _compare_decimal(a: str, b: str) -> int:
    left, right = Decimal(a), Decimal(b)
    return (left > right) - (left < right)


def _sorted(rows: Iterable[dict], plan: _Plan, folder: Path) -> Iterator[tuple[str, ...]]:
    # SQL contains only generated column numbers and fixed keywords. The order
    # index keeps the payload out of the sort and rowid preserves ties in delivery order.
    fields, order = [], []
    for i, key in enumerate(plan.sort):
        col = f"k{i}"
        fields.append(col + (" TEXT COLLATE numeric_text" if key.get("numeric") else " TEXT"))
        direction = "DESC" if key.get("direction") == "desc" else "ASC"
        order.extend([f"{col} IS NULL", f"{col} {direction}"])
    ordering = ", ".join(order)
    with (
        TemporaryDirectory(dir=folder) as temp,
        closing(sqlite3.connect(Path(temp) / "sort.db")) as db,
    ):
        db.create_collation("numeric_text", _compare_decimal)
        db.executescript(f"""
            PRAGMA journal_mode=OFF;
            PRAGMA synchronous=OFF;
            PRAGMA temp_store=FILE;
            PRAGMA cache_size=-8192;
            CREATE TABLE data (payload TEXT, {", ".join(fields)});
            CREATE INDEX ordering ON data ({ordering});
        """)
        insert = "INSERT INTO data VALUES (" + ",".join(["?"] * (1 + len(fields))) + ")"
        # Wide rows could exhaust the volume long before a fixed row-count checkpoint.
        pending = 0
        for i, (cells, keys) in enumerate(_project(rows, plan)):
            payload = _json(cells)
            pending += len(payload) + sum(len(k) for k in keys if k is not None)
            if i % 1000 == 0 or pending >= _LIMIT:
                guard_disk(folder)
                pending = 0
            db.execute(insert, (payload, *keys))
        for (payload,) in db.execute(f"SELECT payload FROM data ORDER BY {ordering}, rowid"):
            yield tuple(json.loads(payload))


def project(
    rows: Iterable[dict], config: dict, folder: Path
) -> Generator[tuple[str, ...], None, None]:
    """Yield raw values for Sheets, starting with one header even for zero leads."""
    plan = _compile(config)
    iterator = iter(rows)
    if "columns" not in config:
        # iter_leads pads all mapped fields on the first delivered row.
        first = next(iterator, None)
        available = set(first) if first is not None else set(_DEFAULT[:4])
        plan.columns = [(f, h) for f, h in plan.columns if f not in _FIELDS or f in available]
        if first is not None:
            iterator = chain((first,), iterator)
    yield tuple(h for _, h in plan.columns)
    if plan.sort:
        yield from _sorted(iterator, plan, folder)
    else:
        for cells, _ in _project(iterator, plan):
            yield cells


def write_export(rows: Iterable[dict], config: dict, folder: Path) -> list[dict]:
    """Write guarded, individually verifiable CSV parts under the standard report limits."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(project(rows, config, folder)) as result:
        header = next(result)
        parts = list(reports._csv(folder, "EXPORT", header, result, split=True))
    if len(parts) == 1:
        (folder / parts[0]["name"]).replace(folder / "EXPORT.csv")
        parts[0]["name"] = "EXPORT.csv"
    return parts
