"""Read a single tab of an untrusted .xlsx without executing formulas or following links."""

import csv
import io
import math
import re
from collections.abc import Iterator
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from xml.etree.ElementTree import Element
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from defusedxml.ElementTree import fromstring, iterparse  # type: ignore[import-untyped]
from openpyxl.styles import numbers  # type: ignore[import-untyped]
from openpyxl.utils.cell import coordinate_to_tuple  # type: ignore[import-untyped]
from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH, from_excel  # type: ignore[import-untyped]
from openpyxl.utils.escape import unescape  # type: ignore[import-untyped]

MAX_BYTES = 16_000_000
_MAX_EXPANDED = 96_000_000
_MAX_CSV = 16_000_000
_MAX_ROW = 250_001  # includes the header
_MAX_COLUMN = 4096
_MAX_RECORD = 4_000_000
_INVALID = "Use an intact, unencrypted .xlsx workbook with a plain table."
_SIZE = "Split the Excel file into smaller workbooks or use a CSV export."
_TAB = "Check the Excel tab name and select a visible worksheet."
_VALUES = "Replace Excel formulas and error cells with their values before uploading."
_TABLE = "Put headers in Excel row 1 and keep all values under a header."
INPUT_MESSAGES = (_INVALID, _SIZE, _TAB, _VALUES, _TABLE)

_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_WORKBOOK = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"


class _Problem(Exception):
    """Only static guidance from this module can pass through to the user."""


def _metadata(archive: ZipFile, name: str) -> Element:
    if archive.getinfo(name).file_size > 2_000_000:
        raise _Problem(_SIZE)
    return fromstring(archive.read(name), forbid_dtd=True)


def _select(archive: ZipFile, sheet: str) -> tuple[str, datetime]:
    parts = archive.infolist()
    if len(parts) > 4096 or sum(p.file_size for p in parts) > _MAX_EXPANDED:
        raise _Problem(_SIZE)
    if len({p.filename for p in parts}) != len(parts) or any(
        p.flag_bits & 1 or p.compress_type not in (ZIP_STORED, ZIP_DEFLATED) for p in parts
    ):
        raise _Problem(_INVALID)
    types = _metadata(archive, "[Content_Types].xml")
    if not any(
        item.get("PartName") == "/xl/workbook.xml" and item.get("ContentType") == _WORKBOOK
        for item in types
    ):
        raise _Problem(_INVALID)

    book = _metadata(archive, "xl/workbook.xml")
    props = book.find(_MAIN + "workbookPr")
    mac = props is not None and props.get("date1904") in ("1", "true")
    links = _metadata(archive, "xl/_rels/workbook.xml.rels")
    by_id = {link.attrib["Id"]: link for link in links}
    tabs = book.findall(f"{_MAIN}sheets/{_MAIN}sheet")
    if len(by_id) != len(links) or len({t.attrib["name"].casefold() for t in tabs}) != len(tabs):
        raise _Problem(_INVALID)
    for tab in tabs:
        if tab.get("state", "visible") != "visible" or (sheet and sheet != tab.get("name")):
            continue
        link = by_id[tab.attrib[f"{{{_REL}}}id"]]
        if link.get("Type") != _REL + "/worksheet":
            continue
        target = link.attrib["Target"]
        path = target[1:] if target.startswith("/") else "xl/" + target
        if link.get("TargetMode", "Internal") != "Internal" or not re.fullmatch(
            r"xl/worksheets/[^/\\]+\.xml", path
        ):
            raise _Problem(_INVALID)
        return path, MAC_EPOCH if mac else WINDOWS_EPOCH
    raise _Problem(_TAB)


def _coordinate(value: str) -> tuple[int, int]:
    if not re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]{0,6}", value):
        raise _Problem(_INVALID)
    row, column = coordinate_to_tuple(value)
    if row > _MAX_ROW or column > _MAX_COLUMN:
        raise _Problem(_SIZE)
    return row, column


def _dimension(ref: str) -> None:
    if len(ref) > 21:
        raise _Problem(_INVALID)
    first, separator, end = ref.partition(":")
    row, column = _coordinate(first)
    if separator:
        last_row, last_column = _coordinate(end)
        if last_row < row or last_column < column:
            raise _Problem(_INVALID)


def _records(archive: ZipFile, path: str, *, strings: bool = False) -> Iterator[Element]:
    """Stream shared strings or rows. Never materialize a rectangle from the dimension hint."""
    record = _MAIN + ("si" if strings else "row")
    parents = [_MAIN + "sst"] if strings else [_MAIN + "worksheet", _MAIN + "sheetData"]
    stack: list[Element] = []
    nodes = 0
    with archive.open(path) as source:
        for event, node in iterparse(source, ("start", "end"), forbid_dtd=True):
            if event == "start":
                nodes += 1
                if len(stack) >= 64 or nodes > 100_000:
                    raise _Problem(_SIZE)
                if node.tag == record and [p.tag for p in stack] != parents:
                    raise _Problem(_INVALID)
                if node.tag == _MAIN + "c" and (not stack or stack[-1].tag != _MAIN + "row"):
                    raise _Problem(_INVALID)
                if node.tag == _MAIN + "dimension":
                    _dimension(node.attrib["ref"])
                stack.append(node)
                continue
            stack.pop()
            if node.tag == record:
                yield node
            # Keep children only until their enclosing record has been consumed.
            if len(stack) <= len(parents) or stack[len(parents)].tag != record:
                if stack:
                    stack[-1].remove(node)
                node.clear()
                nodes = 0


def _text(item: Element) -> str:
    # Include rich text runs, excluding phonetic annotations and formatting.
    raw = "".join(
        (part.text if part.tag == _MAIN + "t" else part.findtext(_MAIN + "t")) or ""
        for part in item
        if part.tag in (_MAIN + "t", _MAIN + "r")
    )
    if len(raw) > 32767 * 7:  # a single character can be escaped as _xHHHH_
        raise _Problem(_SIZE)
    result = unescape(raw)
    if len(result) > 32767 or "\x00" in result:
        raise _Problem(_INVALID)
    return result


def _format_kind(code: str) -> str:
    """Classify each declared format once, even when millions of cells reuse it."""
    if re.fullmatch("0{2,255}", code):
        return code
    if numbers.is_timedelta_format(code):
        return "duration"
    return numbers.is_datetime(code.lower()) or ""


def _formats(archive: ZipFile) -> list[str]:
    if "xl/styles.xml" not in archive.namelist():
        return [""]
    styles = _metadata(archive, "xl/styles.xml")
    formats = numbers.BUILTIN_FORMATS.copy()
    for item in styles.findall(f"{_MAIN}numFmts/{_MAIN}numFmt"):
        code = item.attrib["formatCode"]
        if len(code) > 512:
            raise _Problem(_SIZE)
        formats[int(item.attrib["numFmtId"])] = code
    kinds = {key: _format_kind(code) for key, code in formats.items()}
    return [
        kinds.get(int(item.get("numFmtId", "0")), "")
        for item in styles.findall(f"{_MAIN}cellXfs/{_MAIN}xf")
    ] or [""]


def _number(value: str, fmt: str, epoch: datetime) -> str:
    if not re.fullmatch(
        r"[+-]?(?:[0-9]{1,40}(?:\.[0-9]{0,40})?|\.[0-9]{1,40})(?:[eE][+-]?[0-9]{1,3})?", value
    ):
        raise _Problem(_INVALID)
    number = Decimal(value)
    if not math.isfinite(float(number)) or abs(number.adjusted()) > 324:
        raise _Problem(_INVALID)
    if fmt and not fmt.startswith("0"):
        parsed = from_excel(float(number), epoch, timedelta=fmt == "duration")
        if isinstance(parsed, timedelta):
            return str(parsed)
        if fmt in ("date", "datetime") and isinstance(parsed, time) and epoch == MAC_EPOCH:
            parsed = datetime.combine(epoch.date(), parsed)
        if fmt == "date" and isinstance(parsed, datetime) and parsed.time() == time.min:
            return parsed.date().isoformat()
        return parsed.isoformat()
    if number == number.to_integral_value():
        digits = str(int(number))
        if fmt:
            return digits.zfill(len(fmt) + int(number < 0))
        return digits
    return format(number, "f")


def _cell(cell: Element, strings: list[str], formats: list[str], epoch: datetime) -> str:
    kind = cell.get("t", "n")
    if cell.find(_MAIN + "f") is not None or kind == "e":
        raise _Problem(_VALUES)
    contents = [part for part in cell if part.tag != _MAIN + "extLst"]
    if len(contents) > 1:
        raise _Problem(_INVALID)
    content = contents[0] if contents else None
    if kind == "inlineStr":
        if content is not None and content.tag != _MAIN + "is":
            raise _Problem(_INVALID)
        return _text(content) if content is not None else ""
    if content is not None and (content.tag != _MAIN + "v" or len(content)):
        raise _Problem(_INVALID)
    value = cell.findtext(_MAIN + "v") or ""
    if len(value) > 32767:
        raise _Problem(_INVALID)
    if kind == "s" and value.isdigit():
        return strings[int(value)]
    if kind == "b" and value in ("0", "1"):
        return "TRUE" if value == "1" else "FALSE"
    if kind == "d":
        if "T" in value:
            return datetime.fromisoformat(value).isoformat()
        if ":" in value:
            return time.fromisoformat(value).isoformat()
        return date.fromisoformat(value).isoformat()
    if kind == "str":
        return unescape(value)
    if kind == "n":
        style = int(cell.get("s", "0"))
        if style >= 0:
            return _number(value, formats[style], epoch) if value else ""
    raise _Problem(_INVALID)


def _read(archive: ZipFile, path: str, epoch: datetime) -> bytes:
    strings: list[str] = []
    if "xl/sharedStrings.xml" in archive.namelist():
        for item in _records(archive, "xl/sharedStrings.xml", strings=True):
            if len(strings) >= 1_000_000:
                raise _Problem(_SIZE)
            strings.append(_text(item))
    formats = _formats(archive)
    out = io.BytesIO()
    stream = io.TextIOWrapper(out, encoding="utf-8", newline="", write_through=True)
    writer = csv.writer(stream)
    last = width = 0
    for row in _records(archive, path):
        number = int(row.get("r", str(last + 1)))
        if not last < number <= _MAX_ROW or len(row) > _MAX_COLUMN:
            raise _Problem(_INVALID)
        last = number
        fields: list[str] = []
        size = 0
        for cell in row:
            if cell.tag != _MAIN + "c":
                raise _Problem(_INVALID)
            ref = cell.get("r")
            index, column = _coordinate(ref) if ref is not None else (number, len(fields) + 1)
            if index != number or not len(fields) < column <= _MAX_COLUMN:
                raise _Problem(_INVALID)
            value = _cell(cell, strings, formats, epoch)
            size += len(value)
            if size >= _MAX_RECORD:
                raise _Problem(_SIZE)
            fields.extend([""] * (column - len(fields) - 1))
            fields.append(value)
        while fields and not fields[-1]:
            fields.pop()
        if number == 1:
            if not fields or not all(field.strip() for field in fields):
                raise _Problem(_TABLE)
            width = len(fields)
        if len(fields) > width:
            raise _Problem(_TABLE)
        if fields:
            before = out.tell()
            writer.writerow(fields + [""] * (width - len(fields)))
            if out.tell() - before >= _MAX_RECORD or out.tell() > _MAX_CSV:
                raise _Problem(_SIZE)
    if not width:
        raise _Problem(_TABLE)
    return out.getvalue()


def convert(payload: bytes, sheet: str = "") -> bytes:
    """Return UTF-8 CSV for the exact visible tab or the first visible worksheet."""
    if len(payload) > MAX_BYTES:
        raise ValueError(_SIZE)
    if not isinstance(sheet, str) or "\x00" in sheet:
        raise ValueError(_TAB)
    try:
        with ZipFile(io.BytesIO(payload)) as archive:
            path, epoch = _select(archive, sheet)
            return _read(archive, path, epoch)
    except _Problem as exc:
        raise ValueError(str(exc)) from None
    except Exception:  # noqa: BLE001
        # ZIP, XML and conversion errors can contain raw cells, tab names or URLs.
        raise ValueError(_INVALID) from None
