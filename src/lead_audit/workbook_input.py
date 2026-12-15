"""Resolve Excel uploads through role-bound Apify stores without fetching user URLs."""

import io
import os
import re
from hashlib import sha256
from pathlib import Path
from urllib.parse import unquote

from .sources import _table_rows, require_space

INVALID = "Choose an Excel file in a selected Apify store and an optional visible tab."
LIMIT = "Split the Excel file into smaller workbooks or use a CSV export."
_RECORD = re.compile(
    r"(?:(?:https://api\.apify\.com/v2/|apify://)key-value-stores/([A-Za-z0-9_-]{1,128})/records/|([A-Za-z0-9_-]{1,128})/)([^/?#\\]+)"
)


def messages() -> tuple[str, ...]:
    from .excel_import import INPUT_MESSAGES

    return (INVALID, LIMIT, *INPUT_MESSAGES)


def bind(value: object, sheet: object, bindings: dict[str, tuple[str, str]]) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 2048
        or not isinstance(sheet, str)
        or len(sheet) > 31
        or (bool(sheet) and not sheet.isprintable())
    ):
        raise ValueError(INVALID)
    # The Console may provide a signed record link. Discard that signature.
    # The selected store and the run-scoped client still authorize every read.
    if value.startswith("https://api.apify.com/v2/key-value-stores/"):
        value = re.sub(r"\?signature=[A-Za-z0-9_-]{1,256}\Z", "", value)
    match = _RECORD.fullmatch(value)
    if not match:
        raise ValueError(INVALID)
    store = match[1] or match[2]
    try:
        key = unquote(match[3], errors="strict")
    except UnicodeError:
        raise ValueError(INVALID) from None
    if (
        not key.isprintable()
        or key in {".", ".."}
        or len(key) > 256
        or any(c in key for c in "/\\?#%")
    ):
        raise ValueError(INVALID)
    suffix = sha256((key + "\0" + sheet).encode()).hexdigest()
    source_id = f"{store}/excel-{suffix}.csv"
    bindings[source_id] = (key, sheet)
    return source_id


def materialize(original: Path, target: Path, sheet: str, location: str) -> int:
    from .excel_import import MAX_BYTES, convert

    with original.open("rb") as source:
        stamp = os.fstat(source.fileno()).st_mtime_ns
        data = convert(source.read(MAX_BYTES + 1), sheet)
    rows = _table_rows(io.StringIO(data.decode("utf-8-sig"), newline=""), location)
    next(rows)
    count = sum(1 for _ in rows)
    require_space(target.parent, len(data))
    target.write_bytes(data)
    os.utime(target, ns=(stamp, stamp))
    return count
