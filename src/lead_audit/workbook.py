"""Write a deterministic, formula-free XLSX alongside the complete machine-readable exports."""

import csv
import io
import json
import re
import textwrap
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
_NUMBER_FORMATS = (0, 3, 164, 10, 0, 0)
_TEXT, _COUNT, _USD, _PERCENT, _CENTER, _TAB = range(len(_NUMBER_FORMATS))
_TITLE, _NOTE, _HEADER, _CENTER_HEADER, _KPI, _KPI_USD, _FOOTER, _CENTER_FOOTER, _BODY = range(
    1, 10
)
_NUMERIC = (_COUNT, _USD, _PERCENT)
_METRICS = (_TEXT, _COUNT, _PERCENT, _TEXT)
_DIRECTORY = (_TEXT, _TAB, _CENTER, _TEXT)
_REVIEW = _BODY + 2 * len(_NUMBER_FORMATS)
_BACK = _REVIEW + len(_METRICS)
_IMPACT = (_TEXT, _COUNT, _PERCENT, _USD)
_EXCLUSIVE_SHARE = "Exclusive share of delivered leads"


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
        (10, "006B71", True),
        (10, "794200", True),
        (16, "12314A", True),
    ]
    colors = ["12314A", "E6F1F6", "086764", "E1F5EF", "F1F6F9", "FFF0CF"]
    # Font, fill, number format, vertical divider, alignment. Use the same
    # alignment for each column's label and its values, including blank cells.
    formats = [
        (0, 0, 0, 0, "left"),
        (1, 2, 0, 0, "left"),
        (2, 3, 0, 0, "left"),
        (3, 4, 0, 2, "left"),
        (3, 4, 0, 2, "center"),
        (4, 5, 3, 1, "center"),
        (4, 5, 164, 1, "center"),
        (2, 3, 0, 1, "left"),
        (2, 3, 0, 1, "center"),
    ]
    for fill in (0, 6):
        for kind, num in enumerate(_NUMBER_FORMATS):
            formats.append(
                (5 if kind == _TAB else 0, fill, num, 1, "left" if kind == _TEXT else "center")
            )
    for kind in _METRICS:
        formats.append((6, 7, _NUMBER_FORMATS[kind], 1, "left" if kind == _TEXT else "center"))
    # Some viewers force all internal links to dark blue. Keep this title light.
    formats.append((7, 3, 0, 0, "left"))
    font_xml = "".join(
        f'<font><name val="Calibri"/><sz val="{size}"/><color rgb="FF{color}"/>'
        f"{'<b/>' if bold else ''}{'<u/>' if index == 5 else ''}</font>"
        for index, (size, color, bold) in enumerate(fonts)
    )
    fill_xml = "".join(
        f'<fill><patternFill patternType="solid"><fgColor rgb="FF{color}"/>'
        '<bgColor indexed="64"/></patternFill></fill>'
        for color in colors
    )
    xfs = "".join(
        f'<xf fontId="{font}" fillId="{fill}" numFmtId="{num}" borderId="{border}" xfId="0" '
        'applyAlignment="1" applyBorder="1" applyFont="1" applyFill="1" applyNumberFormat="1">'
        f'<alignment vertical="center" horizontal="{align}" '
        f'indent="{int(align == "left")}" wrapText="{int(not num and font != 1)}" '
        f'shrinkToFit="{int(bool(num))}"/></xf>'
        for font, fill, num, border, align in formats
    )
    return (
        f'<styleSheet xmlns="{_MAIN}">'
        # Keep ordinary prices short and retain sub-cent fees without rounding them to zero.
        '<numFmts count="1"><numFmt numFmtId="164" '
        'formatCode="[&gt;=1]&quot;$&quot;#,##0.00;[&lt;=-1]-&quot;$&quot;#,##0.00;'
        '&quot;$&quot;0.00######"/>'
        "</numFmts>"
        f'<fonts count="{len(fonts)}">{font_xml}</fonts>'
        f'<fills count="{len(colors) + 2}"><fill><patternFill patternType="none"/></fill>'
        f'<fill><patternFill patternType="gray125"/></fill>{fill_xml}</fills>'
        '<borders count="3"><border/>'
        '<border><right style="thin"><color rgb="FFD4E3E6"/></right></border>'
        '<border><right style="thin"><color rgb="FF5AA29E"/></right></border></borders>'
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
        fmt = style or _BODY + len(_NUMBER_FORMATS) * (number % 2) + kind
        if style == _HEADER and kind != _TEXT:
            fmt = _CENTER_HEADER
        elif style == _FOOTER and kind != _TEXT:
            fmt = _CENTER_FOOTER
        elif style == _KPI and kind == _USD:
            fmt = _KPI_USD
        elif style == _REVIEW:
            fmt = _REVIEW + index
        cell = f'<c r="{_COLUMNS[index]}{number}" s="{fmt}"'
        if value is None or value == "":
            cells.append(cell + "/>")
            continue
        # Only explicit metric columns can become numbers. IDs and phones stay text.
        if kind in _NUMERIC and style in (0, _KPI, _REVIEW):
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


def _sheet(
    widths: list[int],
    title: str,
    note: str,
    rows: list[bytes],
    *,
    summary: bool = False,
    links: Sequence[tuple[int, str]] = (),
) -> bytes:
    last = _COLUMNS[len(widths) - 1]
    bottom = len(rows) + 2
    frozen = 4 if summary else 3
    anchor = f"A{frozen + 1}"
    cols = "".join(
        f'<col min="{i}" max="{i}" width="{w}" hidden="{int(not w)}" customWidth="1"/>'
        for i, w in enumerate(widths, 1)
    )
    filters = "" if summary else f'<autoFilter ref="A3:{last}{bottom}"/>'
    # Only fixed workbook tab names can be targets. No external links or formulas.
    navigation = ""
    if links:
        items = "".join(
            f"""<hyperlink ref="B{row}" location="'{tab}'!A1" tooltip="Open {tab}"/>"""
            for row, tab in links
        )
        navigation = f"<hyperlinks>{items}</hyperlinks>"
    elif not summary:
        title = "‹  Summary     /     " + title
        navigation = (
            """<hyperlinks><hyperlink ref="A1" location="'Summary'!A1" """
            """tooltip="Back to Summary"/></hyperlinks>"""
        )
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
            _row(1, [title], style=_TITLE if summary else _BACK, height=36),
            _row(2, [note], style=_NOTE, height=32),
            *rows,
            (
                f'</sheetData>{filters}<mergeCells count="2"><mergeCell ref="A1:{last}1"/>'
                f'<mergeCell ref="A2:{last}2"/></mergeCells>{navigation}'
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
    if suppliers > 1:
        note += "   •   To measure the change, compare again without the supplier."
    rows: list[bytes] = []

    def add(values: Sequence, kinds: Sequence[int] = (), style=0, height=23):
        rows.append(_row(len(rows) + 3, values, kinds, style=style, height=height))

    add(
        ["Source rows", "Delivered leads", "Supplier spend", "Spend per delivered lead"],
        style=_CENTER_HEADER,
        height=27,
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
        38,
    )
    if reason := summary.get("combinedCostReason"):
        explanation = {
            "ZERO_DENOMINATOR": "No leads were delivered.",
            "MISSING_SPEND": "Add spend for each supplier.",
            "INCOMPATIBLE_PERIOD": "Suppliers cover different periods.",
            "INCOMPATIBLE_SCOPE": "Suppliers cover different markets.",
        }
        add(["Unavailable cost", reason, "", explanation.get(reason, "")], _METRICS, _REVIEW, 32)
    fees = summary.get("combinedCharges", summary.get("charges", {}))
    if fees:
        add(
            [
                "Actor fee (demo)"
                if summary.get("demo")
                else "Simulated Actor fee"
                if summary.get("simulated", True)
                else "Actor fee",
                fees["totalUsd"],
                "Separate from spend",
                "Free sample with fictional leads"
                if summary.get("demo")
                else "Includes scan and delivery fees",
            ],
            [_TEXT, _USD, _CENTER, _TEXT],
        )
    if (savings := summary.get("netSavingsEstimateUsd")) is not None:
        add(
            ["Estimated net savings", savings, "", "Avoided processing cost less Actor fees"],
            [_TEXT, _USD, _TEXT, _TEXT],
        )
    if suppliers > 1:
        # Use the same counts and denominators as SUPPLIERS.csv. Supplier IDs are
        # unique even when the buyer has assigned identical display labels.
        add(
            ["Supplier ID", "Exclusive leads", _EXCLUSIVE_SHARE, "Cost per exclusive lead"],
            _IMPACT,
            _HEADER,
            36,
        )
        for supplier in summary["suppliers"]:
            cost = supplier.get("costPerExclusiveUsd")
            if cost is None:
                cost = {
                    "ZERO_DENOMINATOR": "No exclusive leads",
                    "MISSING_SPEND": "Spend missing",
                    "INCOMPATIBLE_PERIOD": "Different periods",
                    "INCOMPATIBLE_SCOPE": "Different markets",
                }.get(supplier.get("costPerExclusiveReason"), "Unavailable")
            sid = supplier["id"]
            add(
                [sid, supplier.get("exclusive"), supplier.get("lossPct"), cost],
                _IMPACT,
                height=23 + 15 * ((len(sid) - 1) // 25),
            )
        shared = summary.get("shared", 0)
        add(["Coverage", "Leads", "Share of leads", "Supplier contribution"], _METRICS, _HEADER)
        for label, n, detail in [
            ("Exclusive", delivered - shared, "Available from only one supplier"),
            ("Shared", shared, "Counted once across all suppliers"),
        ]:
            add(
                [label, n, n * 100 / delivered if delivered else None, detail],
                _METRICS,
            )
    add(["Row outcome", "Rows", "Share of rows", "How the row was handled"], _METRICS, _HEADER)
    outcomes = summary.get("dispositions", {})
    for key, (label, definition) in _OUTCOMES.items():
        if key in outcomes:
            n = outcomes[key]
            review = key == "review" and n > 0
            if review:
                definition = "Check the reason in Audit before using these rows."
            add(
                [label, n, n * 100 / scanned if scanned else None, definition],
                _METRICS,
                _REVIEW if review else 0,
                34 if review else 23,
            )
    for warning in summary.get("warnings", [])[:10]:
        add(["Check results", "", "", warning], _METRICS, _REVIEW, 42)
    links: list[tuple[int, str]] = []

    def reference(filename: str, tab: str, coverage: str, contents: str) -> None:
        links.append((len(rows) + 3, tab))
        add([filename, tab, coverage, contents], _DIRECTORY)

    add(["Full results", "Workbook tab", "Coverage", "Contents"], _DIRECTORY, _HEADER)
    reference("SUPPLIERS.csv", "Suppliers", "All suppliers", "Costs and eligible leads")
    reference("OVERLAP.csv", "Overlap", "All pairs", "Common leads for each pair of suppliers")
    reference(
        "dataset.jsonl", "Clean leads", "Sample", "Delivered leads with all fields and sources"
    )
    reference("AUDIT-*.csv", "Audit", "Sample", "One outcome per input row")
    if any(f["name"].startswith("CRM_MATCHES-") for f in files):
        reference("CRM_MATCHES-*.csv", "CRM matches", "Sample", "Matched rows and key types")
    if any(f["name"].startswith("SMART_MATCHES-") for f in files):
        reference(
            "SMART_MATCHES-*.csv", "Audit", "Evidence", "Candidate pairs and supporting signals"
        )
    if suppliers > 1:
        reference(
            "LOST-*.csv", "Clean leads", "Exclusive to", "Current exclusive lead IDs by supplier"
        )
    add(
        [
            "Sample limits",
            "Up to 500 rows",
            "512 characters per cell",
            "Large rows can reduce the sample size.",
        ],
        _DIRECTORY,
        style=_FOOTER,
        height=30,
    )
    title = "Lead supplier comparison" if suppliers > 1 else "Lead delivery summary"
    return _sheet([30, 26, 26, 46], title, note, rows, summary=True, links=links)


def _row_height(columns: list[Column], values: Sequence) -> int:
    """Give long text space to wrap without letting one record fill the entire screen."""
    lines = 1
    for col, value in zip(columns, values, strict=True):
        if col.kind in _NUMERIC or not value:
            continue
        text = _text(value) if isinstance(value, list) else str(value)[:_CELL_LIMIT]
        width = max(1, col.width - 3)
        if len(text) > width or "\n" in text or "\r" in text:
            count = sum(max(1, len(textwrap.wrap(line, width))) for line in text.splitlines())
            lines = max(lines, min(count, 6))
    return 23 + 15 * (lines - 1)


def _table(
    title: str,
    note: str,
    columns: list[Column],
    records: Iterable[dict],
    total: int,
    *,
    detail: bool = False,
) -> bytes:
    kinds = [col.kind for col in columns]
    rows = [_row(3, [col.label for col in columns], kinds, style=_HEADER, height=34)]
    remaining = _DETAIL_BYTES if detail else _COMPARISON_BYTES
    populated: set[int] = set()
    for record in islice(records, _SAMPLE):
        values = [record.get(c.field) for c in columns]
        row = _row(len(rows) + 3, values, kinds, height=_row_height(columns, values))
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
            w if i in populated or columns[i].kind in _NUMERIC else 0 for i, w in enumerate(widths)
        ]
    return _sheet(widths, title, note, rows)


def _supplier_columns(multi: bool) -> list[Column]:
    columns = [
        Column("label", "Supplier", 26),
        Column("id", "ID", 18, _CENTER),
        Column("raw", "Source rows", 17, _COUNT),
        Column("usable", "Usable", 15, _COUNT),
        Column("eligible", "Eligible", 15, _COUNT),
    ]
    if multi:
        columns += [
            Column("shared", "Shared", 14, _COUNT),
            Column("exclusive", "Exclusive", 15, _COUNT),
            Column("lossPct", _EXCLUSIVE_SHARE, 26, _PERCENT),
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
            Column("lossReason", "Exclusive share note", 28),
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
            "Exclusive share = exclusive leads ÷ all delivered leads in this run. "
            "To measure the change, compare again without that supplier."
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
                Column("supplierA", "Supplier A", 32, _CENTER),
                Column("supplierB", "Supplier B", 32, _CENTER),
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
                Column("supplierIds", "Suppliers", 22, _CENTER),
                Column("exclusiveTo", "Exclusive to", 19, _CENTER),
                Column("phone", "Phone", 22),
                Column("linkedin", "LinkedIn", 36),
                Column("domain", "Domain", 27),
                Column("customId", "Custom ID", 24, _CENTER),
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
        Column("supplierId", "Supplier ID", 20, _CENTER),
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
                Column("matchedBy", "Matched by", 20, _CENTER),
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
            '<bookViews><workbookView showSheetTabs="1" activeTab="0"/></bookViews>'
            f"<sheets>{''.join(sheets)}</sheets></workbook>",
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
