"""Write a deterministic, formula-free XLSX alongside the complete machine-readable exports."""

import csv
import io
import json
import re
from collections.abc import Iterable, Iterator, Sequence
from decimal import Decimal, InvalidOperation
from itertools import islice
from pathlib import Path
from typing import NamedTuple
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE = "http://schemas.openxmlformats.org/package/2006"
_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml"
_COLUMNS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_SAMPLE = 500
_CELL_LIMIT = 512
# Reserve separate uncompressed XML budgets. Even noisy, poorly compressed data fits.
_DETAIL_BYTES = 950_000
_COMPARISON_BYTES = 350_000
_TEXT, _COUNT, _USD, _PERCENT = range(4)
_TITLE, _NOTE, _HEADER, _KPI, _BODY = 1, 2, 3, 4, 6


class Column(NamedTuple):
    field: str
    label: str
    width: int
    kind: int = _TEXT


def _styles() -> str:
    fonts = [
        (10, "20394D", False),
        (17, "FFFFFF", True),
        (10, "33546D", False),
        (10, "FFFFFF", True),
        (16, "065F60", True),
    ]
    colors = ["12314A", "E6F1F6", "086764", "E1F5EF", "F1F6F9"]
    formats = [(0, 0, 0), (1, 2, 0), (2, 3, 0), (3, 4, 0), (4, 5, 3), (4, 5, 164)]
    formats.extend((0, fill, num) for fill in (0, 6) for num in (0, 3, 164, 10))
    font_xml = "".join(
        f'<font><name val="Calibri"/><sz val="{size}"/><color rgb="FF{color}"/>'
        f"{'<b/>' if bold else ''}</font>"
        for size, color, bold in fonts
    )
    fill_xml = "".join(
        f'<fill><patternFill patternType="solid"><fgColor rgb="FF{color}"/>'
        '<bgColor indexed="64"/></patternFill></fill>'
        for color in colors
    )
    xfs = "".join(
        f'<xf fontId="{font}" fillId="{fill}" numFmtId="{num}" borderId="0" xfId="0" '
        'applyAlignment="1" applyFont="1" applyFill="1" applyNumberFormat="1">'
        f'<alignment vertical="center" horizontal="{"right" if num else "left"}" '
        f'indent="1" wrapText="{int(font in (2, 3))}"/></xf>'
        for font, fill, num in formats
    )
    return (
        f'<styleSheet xmlns="{_MAIN}">'
        '<numFmts count="1"><numFmt numFmtId="164" formatCode="&quot;$&quot;#,##0.00######"/>'
        "</numFmts>"
        f'<fonts count="{len(fonts)}">{font_xml}</fonts>'
        f'<fills count="{len(colors) + 2}"><fill><patternFill patternType="none"/></fill>'
        f'<fill><patternFill patternType="gray125"/></fill>{fill_xml}</fills>'
        '<borders count="1"><border/></borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        f'<cellXfs count="{len(formats)}">{xfs}</cellXfs>'
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        "</styleSheet>"
    )


def _text(value: object) -> str:
    if isinstance(value, list):
        value = ", ".join(str(v)[:_CELL_LIMIT] for v in value[:_CELL_LIMIT])
    text = str(value)
    if len(text) > _CELL_LIMIT:
        text = text[: _CELL_LIMIT - 1] + "…"
    text = re.sub(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "�", text)
    # Keep literal SpreadsheetML escapes (e.g. a supplier named _x000A_) as typed.
    return escape(re.sub(r"_(?=x[0-9a-fA-F]{4}_)", "_x005F_", text))


def _row(
    number: int, values: Sequence, kinds: Sequence[int] = (), *, style: int = 0, height: int = 21
) -> bytes:
    cells = [f'<row r="{number}" ht="{height}" customHeight="1">']
    for index, value in enumerate(values):
        kind = kinds[index] if kinds else _TEXT
        fmt = style or _BODY + 4 * (number % 2) + kind
        if style == _KPI and kind == _USD:
            fmt += 1
        cell = f'<c r="{_COLUMNS[index]}{number}" s="{fmt}"'
        if value is None or value == "":
            cells.append(cell + "/>")
            continue
        # Only explicit metric columns can become numbers. IDs and phones stay text.
        if kind != _TEXT:
            try:
                qty = Decimal(str(value))
            except InvalidOperation:
                qty = Decimal("NaN")
            if qty.is_finite() and -307 <= qty.adjusted() <= 307:
                if kind == _PERCENT:
                    qty /= 100
                cells.append(f'{cell} t="n"><v>{qty:f}</v></c>')
                continue
        cells.append(
            f'{cell} t="inlineStr"><is><t xml:space="preserve">{_text(value)}</t></is></c>'
        )
    return ("".join(cells) + "</row>").encode()


def _sheet(widths: list[int], title: str, note: str, rows: list[bytes], *, summary=False) -> bytes:
    last = _COLUMNS[len(widths) - 1]
    bottom = len(rows) + 2
    frozen = 4 if summary else 3
    anchor = f"A{frozen + 1}"
    cols = "".join(
        f'<col min="{i}" max="{i}" width="{w}" hidden="{int(not w)}" customWidth="1"/>'
        for i, w in enumerate(widths, 1)
    )
    filters = "" if summary else f'<autoFilter ref="A3:{last}{bottom}"/>'
    color = "12314A" if summary else "086764"
    return b"".join(
        [
            (
                f'<worksheet xmlns="{_MAIN}"><sheetPr><tabColor rgb="FF{color}"/>'
                '<pageSetUpPr fitToPage="1"/></sheetPr>'
                f'<dimension ref="A1:{last}{bottom}"/>'
                '<sheetViews><sheetView showGridLines="0" workbookViewId="0">'
                f'<pane ySplit="{frozen}" topLeftCell="{anchor}" activePane="bottomLeft" state="frozen"/>'
                f'<selection pane="bottomLeft" activeCell="{anchor}" sqref="{anchor}"/>'
                f"</sheetView></sheetViews><cols>{cols}</cols><sheetData>"
            ).encode(),
            _row(1, [title], style=_TITLE, height=36),
            _row(2, [note], style=_NOTE, height=32),
            *rows,
            (
                f'</sheetData>{filters}<mergeCells count="2"><mergeCell ref="A1:{last}1"/>'
                f'<mergeCell ref="A2:{last}2"/></mergeCells>'
                '<pageMargins left="0.3" right="0.3" top="0.5" bottom="0.5" header="0.2" footer="0.2"/>'
                f'<pageSetup orientation="landscape" fitToWidth="1" fitToHeight="{int(summary)}"/>'
                "</worksheet>"
            ).encode(),
        ]
    )


_OUTCOMES = {
    "delivered": ("Delivered", "One row per new lead"),
    "duplicateWithin": ("Within supplier", "Additional copies from the same supplier"),
    "duplicateAcross": ("Across suppliers", "Duplicates from another supplier"),
    "crm": ("CRM matches", "Suppressed by an exclusion list"),
    "history": ("Previous deliveries", "Suppressed by delivery history"),
    "review": ("Held for review", "Identity or exclusion checks need review"),
    "filtered": ("Filtered out", "Did not meet the supplier filters"),
    "diagnostic": ("Diagnostics", "Source status or error rows"),
    "unusable": ("Unusable", "No usable lead data"),
}


def _summary(summary: dict, files: list[dict]) -> bytes:
    scanned, delivered = summary.get("scanned", 0), summary.get("delivered", 0)
    suppliers = len(summary.get("suppliers", []))
    subject = summary.get("entity", "lead").title()
    note = f"{subject} analysis   •   {suppliers} supplier{'s' if suppliers != 1 else ''}   •   USD"
    if summary.get("demo"):
        note = "Synthetic demo   •   " + note
    if summary.get("batchId"):
        note += "   •   Batch " + summary["batchId"]
    rows: list[bytes] = []

    def add(values: Sequence, kinds: Sequence[int] = (), style=0, height=21):
        rows.append(_row(len(rows) + 3, values, kinds, style=style, height=height))

    add(
        ["Source rows", "Delivered leads", "Supplier spend", "Spend per delivered lead"],
        style=_HEADER,
    )
    add(
        [
            scanned,
            delivered,
            summary.get("combinedSpendUsd"),
            summary.get("combinedCostPerLeadUsd"),
        ],
        [_COUNT, _COUNT, _USD, _USD],
        _KPI,
        34,
    )
    if reason := summary.get("combinedCostReason"):
        explanation = {
            "ZERO_DENOMINATOR": "No leads were delivered.",
            "MISSING_SPEND": "Add spend for each supplier.",
            "INCOMPATIBLE_PERIOD": "Suppliers cover different periods.",
            "INCOMPATIBLE_SCOPE": "Suppliers cover different markets.",
        }
        add(["Unavailable cost", reason, "", explanation.get(reason, "")], style=_NOTE, height=32)
    fees = summary.get("combinedCharges", summary.get("charges", {}))
    if fees:
        add(
            [
                "Simulated Actor fee" if summary.get("simulated", True) else "Actor fee",
                fees["totalUsd"],
                "Separate from spend",
                "Includes scan and delivery fees",
            ],
            [_TEXT, _USD, _TEXT, _TEXT],
        )
    if (savings := summary.get("netSavingsEstimateUsd")) is not None:
        add(
            ["Estimated net savings", savings, "", "Avoided processing cost less Actor fees"],
            [_TEXT, _USD, _TEXT, _TEXT],
        )
    if suppliers > 1:
        shared = summary.get("shared", 0)
        add(["Coverage", "Leads", "Share of leads", "Supplier contribution"], style=_HEADER)
        for label, n, detail in [
            ("Exclusive", delivered - shared, "Available from only one supplier"),
            ("Shared", shared, "Counted once across all suppliers"),
        ]:
            add(
                [label, n, n * 100 / delivered if delivered else None, detail],
                [_TEXT, _COUNT, _PERCENT, _TEXT],
            )
    add(["Row outcome", "Rows", "Share of rows", "How the row was handled"], style=_HEADER)
    outcomes = summary.get("dispositions", {})
    for key, (label, definition) in _OUTCOMES.items():
        if key in outcomes:
            n = outcomes[key]
            add(
                [label, n, n * 100 / scanned if scanned else None, definition],
                [_TEXT, _COUNT, _PERCENT, _TEXT],
            )
    for warning in summary.get("warnings", [])[:10]:
        add(["Check results", "", "", warning], style=_NOTE, height=42)
    add(["Full results", "Workbook tab", "Coverage", "Contents"], style=_HEADER)
    add(["SUPPLIERS.csv", "Suppliers", "All suppliers", "Costs and eligible leads"])
    add(["OVERLAP.csv", "Overlap", "All pairs", "Common leads for each pair of suppliers"])
    add(["dataset.jsonl", "Clean leads", "Sample", "Delivered leads with all fields and sources"])
    add(["AUDIT-*.csv", "Audit", "Sample", "One outcome per input row"])
    if any(f["name"].startswith("CRM_MATCHES-") for f in files):
        add(["CRM_MATCHES-*.csv", "CRM matches", "Sample", "Matched rows and key types"])
    if any(f["name"].startswith("SMART_MATCHES-") for f in files):
        add(["SMART_MATCHES-*.csv", "Audit", "Evidence", "Candidate pairs and supporting signals"])
    if suppliers > 1:
        add(["LOST-*.csv", "Clean leads", "Exclusive to", "Lead IDs lost if a supplier is removed"])
    add(
        [
            "Sample limits",
            "Up to 500 rows",
            "512 characters per cell",
            "Large rows can reduce the sample size.",
        ],
        style=_NOTE,
        height=30,
    )
    title = "Lead supplier comparison" if suppliers > 1 else "Lead delivery summary"
    return _sheet([29, 23, 24, 49], title, note, rows, summary=True)


def _table(
    title: str,
    note: str,
    columns: list[Column],
    records: Iterable[dict],
    total: int,
    *,
    detail: bool = False,
) -> bytes:
    rows = [_row(3, [col.label for col in columns], style=_HEADER, height=32)]
    kinds = [col.kind for col in columns]
    remaining = _DETAIL_BYTES if detail else _COMPARISON_BYTES
    populated: set[int] = set()
    for record in islice(records, _SAMPLE):
        values = [record.get(c.field) for c in columns]
        row = _row(len(rows) + 3, values, kinds)
        if len(row) > remaining:
            break
        remaining -= len(row)
        rows.append(row)
        populated.update(i for i, v in enumerate(values) if v not in (None, "", []))
    if detail or len(rows) - 1 < total:
        note = f"Showing {len(rows) - 1:,} of {total:,} rows   •   {note}"
    # Collapse unused optional columns while keeping the full header for empty results.
    widths = [col.width for col in columns]
    if len(populated) >= 3:
        widths = [
            w if i in populated or columns[i].kind != _TEXT else 0 for i, w in enumerate(widths)
        ]
    return _sheet(widths, title, note, rows)


def _supplier_columns(multi: bool) -> list[Column]:
    columns = [
        Column("label", "Supplier", 26),
        Column("id", "ID", 18),
        Column("raw", "Source rows", 17, _COUNT),
        Column("usable", "Usable", 15, _COUNT),
        Column("eligible", "Eligible", 15, _COUNT),
    ]
    if multi:
        columns += [
            Column("shared", "Shared", 14, _COUNT),
            Column("exclusive", "Exclusive", 15, _COUNT),
            Column("lossPct", "Loss if removed", 20, _PERCENT),
        ]
    else:
        columns.append(Column("newFromThisSource", "New leads", 16, _COUNT))
    columns += [
        Column("spendUsd", "Spend", 19, _USD),
        Column("costPerEligibleUsd", "Cost per eligible", 21, _USD),
    ]
    if multi:
        columns.append(Column("costPerExclusiveUsd", "Cost per exclusive", 22, _USD))
    columns += [
        Column("period", "Period", 18),
        Column("scope", "Scope", 20),
        Column("costPerEligibleReason", "Eligible cost note", 29),
    ]
    if multi:
        columns += [
            Column("costPerExclusiveReason", "Exclusive cost note", 29),
            Column("lossReason", "Loss note", 28),
        ]
    return columns


def _leads(path: Path) -> Iterator[dict]:
    with path.open("rb") as source:
        # The delivery writer already limits each JSON line to under 4 MB.
        while source.tell() < 8_000_000 and (line := source.readline(4_000_000)):
            yield json.loads(line)


def _csv_rows(folder: Path, parts: Iterable[dict]) -> Iterator[dict]:
    for item in parts:
        with (folder / item["name"]).open(encoding="utf-8-sig", newline="") as source:
            yield from csv.DictReader(source)


def _sheets(folder: Path, summary: dict, files: list[dict]) -> Iterator[tuple[str, bytes]]:
    suppliers, pairs = summary.get("suppliers", []), summary.get("overlap", [])
    multi = len(suppliers) > 1
    yield "Summary", _summary(summary, files)
    yield (
        "Suppliers",
        _table(
            "Supplier performance",
            "Loss if removed is the share of delivered leads exclusive to that supplier. See SUPPLIERS.csv."
            if multi
            else "Eligible leads are new deliveries from this source. See SUPPLIERS.csv.",
            _supplier_columns(multi),
            suppliers,
            len(suppliers),
        ),
    )
    yield (
        "Overlap",
        _table(
            "Supplier overlap",
            "A lead supplied by three sources appears in three pairs. See OVERLAP.csv."
            if multi
            else "A comparison needs at least two suppliers.",
            [
                Column("supplierA", "Supplier A", 32),
                Column("supplierB", "Supplier B", 32),
                Column("count", "Shared leads", 24, _COUNT),
            ],
            pairs,
            len(pairs),
        ),
    )
    yield (
        "Clean leads",
        _table(
            "Delivered leads",
            "Selected fields only. See the default dataset or dataset.jsonl for all fields.",
            [
                Column("name", "Name", 26),
                Column("email", "Email", 34),
                Column("company", "Company", 26),
                Column("title", "Title", 28),
                Column("supplierIds", "Suppliers", 22),
                Column("exclusiveTo", "Exclusive to", 19),
                Column("phone", "Phone", 22),
                Column("linkedin", "LinkedIn", 36),
                Column("domain", "Domain", 27),
                Column("customId", "Custom ID", 24),
                Column("placeId", "Place ID", 30),
                Column("companyPhone", "Company phone", 22),
                Column("conflicts", "Conflicting fields", 26),
                Column("leadId", "Lead ID", 74),
            ],
            _leads(folder / "dataset.jsonl"),
            summary.get("delivered", 0),
            detail=True,
        ),
    )
    source = [
        Column("supplierId", "Supplier ID", 20),
        Column("sourceId", "Source ID", 50),
        Column("row", "Source row", 17, _COUNT),
    ]

    def parts(stem: str) -> Iterator[dict]:
        return (f for f in files if re.fullmatch(rf"{stem}-[0-9]+\.csv", f["name"]))

    for stem, tab, title, columns in [
        (
            "AUDIT",
            "Audit",
            "Supplier row audit",
            [
                Column("disposition", "Outcome", 23),
                Column("reason", "Reason", 30),
                Column("smartEvidence", "Smart match evidence", 43),
                Column("leadId", "Lead ID", 74),
            ],
        ),
        (
            "CRM_MATCHES",
            "CRM matches",
            "CRM match references",
            [
                Column("crmSourceId", "CRM source ID", 37),
                Column("crmRow", "CRM row", 16, _COUNT),
                Column("matchedBy", "Matched by", 20),
            ],
        ),
    ]:
        # Read only the selected reference columns from the exported parts in manifest order.
        total = sum(part["rows"] for part in parts(stem))
        note = f"See {stem}-*.csv for the complete list." if total else "No rows to show."
        if stem == "CRM_MATCHES" and total:
            note = "One source row can match multiple keys. " + note
        yield (
            tab,
            _table(
                title, note, source + columns, _csv_rows(folder, parts(stem)), total, detail=True
            ),
        )


def write_workbook(folder: Path, summary: dict, files: list[dict]) -> Path:
    """Pack the six sheets in standard Office Open XML with stable part timestamps."""
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:

        def put(name: str, content: str | bytes) -> None:
            archive.writestr(ZipInfo(name), content, compress_type=ZIP_DEFLATED)

        sheets, rels, types = [], [], []
        put(
            "_rels/.rels",
            f'<Relationships xmlns="{_PACKAGE}/relationships">'
            f'<Relationship Id="rId1" Type="{_REL}/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        )

        def register(path: str, part: str, rel_id: str = "") -> None:
            types.append(f'<Override PartName="/xl/{path}" ContentType="{_TYPE}.{part}+xml"/>')
            if rel_id:
                rels.append(f'<Relationship Id="{rel_id}" Type="{_REL}/{part}" Target="{path}"/>')

        register("workbook.xml", "sheet.main")
        register("styles.xml", "styles", "style")
        put("xl/styles.xml", _styles())
        for i, (name, data) in enumerate(_sheets(folder, summary, files), 1):
            path = f"worksheets/sheet{i}.xml"
            register(path, "worksheet", f"rId{i}")
            sheets.append(f'<sheet name="{name}" sheetId="{i}" r:id="rId{i}"/>')
            put("xl/" + path, data)
        put(
            "xl/workbook.xml",
            f'<workbook xmlns="{_MAIN}" xmlns:r="{_REL}">'
            f"<bookViews><workbookView/></bookViews><sheets>{''.join(sheets)}</sheets></workbook>",
        )
        put(
            "xl/_rels/workbook.xml.rels",
            f'<Relationships xmlns="{_PACKAGE}/relationships">{"".join(rels)}</Relationships>',
        )
        put(
            "[Content_Types].xml",
            f'<Types xmlns="{_PACKAGE}/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f"{''.join(types)}</Types>",
        )
    if buffer.tell() >= 4_000_000:
        raise ValueError("Workbook exceeds the safe output size.")
    output = folder / "REPORT.xlsx"
    output.write_bytes(buffer.getbuffer())
    return output
