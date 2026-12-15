"""Use genuine XLSX exports and mutate individual parts to exercise rejection paths."""

import csv
import io
from datetime import date, datetime, time
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import Workbook  # type: ignore[import-untyped]
from openpyxl.utils.datetime import MAC_EPOCH  # type: ignore[import-untyped]

from lead_audit import excel_import

_SHEET = "xl/worksheets/sheet1.xml"
_SECRET = "private@example.test"


def _save(book: Workbook) -> bytes:
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def _file(*rows: list) -> bytes:
    book = Workbook()
    for row in rows:
        book.active.append(row)
    return _save(book)


def _rows(payload: bytes, sheet: str = "") -> list[list[str]]:
    table = excel_import.convert(payload, sheet)
    return list(csv.reader(io.StringIO(table.decode("utf-8"), newline=""), strict=True))


def _edit(payload: bytes, changes: dict[str, tuple[bytes, bytes]]) -> bytes:
    output = io.BytesIO()
    with ZipFile(io.BytesIO(payload)) as source, ZipFile(output, "w", ZIP_DEFLATED) as target:
        for name in set(source.namelist()) | changes.keys():
            data = source.read(name) if name in source.namelist() else b""
            if name in changes:
                old, new = changes[name]
                assert old in data
                data = data.replace(old, new, 1)
            target.writestr(name, data)
    return output.getvalue()


def _reject(payload: bytes, sheet: str = "") -> str:
    with pytest.raises(ValueError) as exc:
        excel_import.convert(payload, sheet)
    message = str(exc.value)
    assert message in excel_import.INPUT_MESSAGES
    assert _SECRET not in message
    return message


@pytest.mark.parametrize("use_mac_epoch", [False, True])
def test_text_numbers_booleans_and_excel_dates(use_mac_epoch: bool) -> None:
    book = Workbook()
    if use_mac_epoch:
        book.epoch = MAC_EPOCH
    header = ["customId", "phone", "note", "zip", "fee", "date", "at", "time", "optIn"]
    book.active.append(header)
    text = 'Søren, "A"\n臺北'
    book.active.append(
        [
            "00123",
            "+12025550121",
            text,
            42,
            10.75,
            date(2024, 2, 29),
            datetime(2024, 3, 11, 9, 15),
            time(8, 30),
            True,
        ]
    )
    book.active["D2"].number_format = "00000"
    book.active.append([12025550120, 0, None, None, None, None, None, None, False])
    assert _rows(_save(book)) == [
        header,
        [
            "00123",
            "+12025550121",
            text,
            "00042",
            "10.75",
            "2024-02-29",
            "2024-03-11T09:15:00",
            "08:30:00",
            "TRUE",
        ],
        ["12025550120", "0", "", "", "", "", "", "", "FALSE"],
    ]


def test_first_visible_tab_or_named_visible_tab_only() -> None:
    book = Workbook()
    book.active.title = "Private"
    book.active.append(["=1+1"])
    book.active.sheet_state = "veryHidden"
    book.create_sheet("Hidden").sheet_state = "hidden"
    book.create_sheet("Leads").append(["email"])
    book.create_sheet("CRM España").append(["customId"])
    book.active = book["CRM España"]
    payload = _save(book)
    assert _rows(payload) == [["email"]]
    assert _rows(payload, "CRM España") == [["customId"]]
    for missing in ("Private", "Hidden", _SECRET):
        assert "visible" in _reject(payload, missing)


def test_ignores_filter_visibility_and_preserves_iso_cells() -> None:
    book = Workbook()
    book.iso_dates = True
    book.active.append(["date", "at", "time", "email"])
    book.active.append([date(2024, 2, 29), datetime(2025, 3, 4, 6, 15), time(8, 5), _SECRET])
    book.active.row_dimensions[2].hidden = True
    assert _rows(_save(book))[1] == ["2024-02-29", "2025-03-04T06:15:00", "08:05:00", _SECRET]


def test_scientific_notation_and_literal_text() -> None:
    payload = _edit(
        _file(["phone", "notes"], [22, "text"]),
        {_SHEET: (b"<v>22</v>", b"<v>1.2025550121E10</v>")},
    )
    payload = _edit(payload, {_SHEET: (b"<t>text</t>", b"<t>=G_x005F_x000D_</t>")})
    assert _rows(payload)[1] == ["12025550121", "=G_x000D_"]


def test_sparse_rows_trailing_styles_and_empty_cells() -> None:
    book = Workbook()
    book.active.append(["email", "name", "phone"])
    book.active.append([_SECRET, None, "+12025550100"])
    book.active["J2"].number_format = "0.00"
    book.active["A5"] = "foo@test.example"
    book.active["B6"].number_format = "0.00"
    assert _rows(_save(book)) == [
        ["email", "name", "phone"],
        [_SECRET, "", "+12025550100"],
        ["foo@test.example", "", ""],
    ]


def test_shared_strings_rich_text_and_relative_sheet_target() -> None:
    payload = _edit(
        _file(["email"], [_SECRET]),
        {
            "xl/_rels/workbook.xml.rels": (b"/xl/worksheets/", b"worksheets/"),
            _SHEET: (
                b't="inlineStr"><is><t>private@example.test</t></is>',
                b't="s"><v>0</v>',
            ),
            "xl/sharedStrings.xml": (
                b"",
                (
                    b'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                    b"<si><r><t>private</t></r><r><t>@example.test</t></r>"
                    b"<rPh><t>omit phonetics</t></rPh></si></sst>"
                ),
            ),
        },
    )
    assert _rows(payload) == [["email"], [_SECRET]]


def test_undersized_dimension_never_silently_truncates_a_list() -> None:
    payload = _edit(_file(["email"], [_SECRET]), {_SHEET: (b"A1:A2", b"A1")})
    assert _rows(payload) == [["email"], [_SECRET]]


@pytest.mark.parametrize("value", [f'=HYPERLINK("{_SECRET}")', "#DIV/0!"])
def test_no_formula_execution_or_silent_loss_of_excel_errors(value: str) -> None:
    assert "values" in _reject(_file(["email"], [value]))


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [[], [_SECRET]],
        [["email", "", "phone"], [_SECRET]],
        [["email"], [_SECRET, "extra"]],
    ],
)
def test_requires_a_rectangular_table_with_row_one_headers(rows: list[list]) -> None:
    _reject(_file(*rows))


@pytest.mark.parametrize(
    "old,new",
    [
        (b"A1:A2", b"A1:XFD1048576"),
        (b"A1:A2", b"B2:A1"),
        (b'r="2"', b'r="1"'),
        (b'r="2"', b'r="9999999999999999"'),
        (b'r="A2"', b'r="A3"'),
        (b'r="A2"', b'r="XFD2"'),
        (b'r="A2"', b'r="A0"'),
        (b"</row>", b'<c r="A1"><v>0</v></c></row>'),
        (b"</sheetData>", b'<c r="A3"><v>0</v></c></sheetData>'),
        (b't="inlineStr"><is><t>email</t></is>', b't="s"><v>-1</v>'),
        (b't="inlineStr"><is><t>email</t></is>', b't="inlineStr"><v>123</v>'),
        (b't="inlineStr"><is><t>email</t></is>', b't="n"><v>0</v><v>1</v>'),
        (b't="inlineStr"><is><t>email</t></is>', b't="d"><v>not-a-date</v>'),
        (b't="inlineStr"><is><t>email</t></is>', b't="n"><v>1E99999999</v>'),
        (b"<worksheet ", b'<!DOCTYPE sheet [<!ENTITY bad "private@example.test">]><worksheet '),
        (b"private@example.test", b"private@example.test&bad;"),
        (b"private@example.test", b"private@example.test_x0000_"),
        (b"private@example.test", b"<r>" * 65 + b"x" + b"</r>" * 65),
    ],
)
def test_reject_bad_dimensions_coordinates_cell_types_or_xml(old: bytes, new: bytes) -> None:
    _reject(_edit(_file(["email"], [_SECRET]), {_SHEET: (old, new)}))


def test_reject_missing_or_external_worksheet_target() -> None:
    for target in (b"../private@example.test", b"https://private@example.test"):
        _reject(
            _edit(
                _file(["email"]),
                {"xl/_rels/workbook.xml.rels": (b"/xl/worksheets/sheet1.xml", target)},
            )
        )


def test_reject_non_xlsx_or_encrypted_files_without_echoing_contents() -> None:
    _reject(_SECRET.encode())
    payload = _file(["email"], [_SECRET])
    _reject(payload[:-10])
    encrypted = bytearray(payload)
    encrypted[encrypted.index(b"PK\x01\x02") + 8] |= 1
    _reject(bytes(encrypted))
    _reject(
        _edit(
            _file(["email"]),
            {
                "[Content_Types].xml": (
                    b"spreadsheetml.sheet.main+xml",
                    b"ms-excel.sheet.macroEnabled.main+xml",
                )
            },
        )
    )


def test_bound_upload_expansion_and_output_independently(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _file(["email"], [_SECRET])
    with monkeypatch.context() as patch:
        patch.setattr(excel_import, "MAX_BYTES", len(payload) - 1)
        _reject(payload)
    with monkeypatch.context() as patch:
        patch.setattr(excel_import, "_MAX_EXPANDED", 100_000)
        _reject(_edit(payload, {"extra.bin": (b"", b"X" * 100_000)}))
    with monkeypatch.context() as patch:
        patch.setattr(excel_import, "_MAX_CSV", 20)
        _reject(payload)
