"""Bounded Google Sheets reads with credentials scoped to selected spreadsheet IDs."""

import csv
import io
import json
import math
import os
import re
from contextlib import closing
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from . import google_connector
from .connections import SHEET_ID, Settings

MAX_BYTES = google_connector.MAX_BYTES
_RANGE = re.compile(
    r"[a-zA-Z]{1,3}[1-9][0-9]*|[a-zA-Z]{1,3}(?:[1-9][0-9]*)?:[a-zA-Z]{1,3}(?:[1-9][0-9]*)?|[1-9][0-9]*:[1-9][0-9]*"
)
_BAD_LINK = "Use a Google Sheets document ID or a docs.google.com spreadsheet edit link."
_BAD_DOWNLOAD = "Cannot verify Google Sheets data. Check sharing, tab, range and size."
INPUT_MESSAGES = (_BAD_LINK, _BAD_DOWNLOAD)


@dataclass(frozen=True)
class Sheet:
    id: str
    gid: str
    cells: str


def parse_sheet(value: str, cells: object = "") -> Sheet:
    """Only use the spreadsheet ID, numeric tab ID and tab-relative A1 coordinates."""
    if not isinstance(cells, str) or (cells and (len(cells) > 40 or not _RANGE.fullmatch(cells))):
        raise ValueError("Use an A1 range within the selected Google Sheets tab.")
    if SHEET_ID.fullmatch(value):
        return Sheet(value, "", cells)
    if not re.fullmatch(r"https://docs\.google\.com/[!-~]{1,1024}", value):
        raise ValueError(_BAD_LINK)
    url = urlsplit(value)
    doc = re.fullmatch(r"/spreadsheets/d/([A-Za-z0-9_-]{1,128})(?:/edit)?/?", url.path)
    if not doc:
        raise ValueError(_BAD_LINK)
    gid = ""
    try:
        params = parse_qsl(url.query, strict_parsing=True, keep_blank_values=True)
        params += parse_qsl(url.fragment, strict_parsing=True, keep_blank_values=True)
    except ValueError:
        raise ValueError(_BAD_LINK) from None
    for name, item in params:
        # The iOS Copy link action adds Drive metadata. Discard it locally.
        # It must never become part of a Google request or of the source identity.
        if name == "usp" and item in {"sharing", "drive_link", "share_link", "drivesdk"}:
            continue
        if name == "ouid" and re.fullmatch(r"[0-9]{1,32}", item):
            continue
        if name in {"rtpof", "sd"} and item in {"true", "false"}:
            continue
        if name != "gid" or not re.fullmatch(r"[0-9]{1,10}", item) or gid and item != gid:
            raise ValueError(_BAD_LINK)
        gid = item
    return Sheet(doc[1], gid, cells)


def _get(host: str, path: str, mime: str, token: str = "") -> str:
    headers = {"Accept": mime, "Accept-Encoding": "identity"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    client = HTTPSConnection(host, timeout=20)
    try:
        client.request("GET", path, headers=headers)
        response = client.getresponse()
        # Public CSV exports can redirect once to a short-lived download. OAuth
        # requests never follow redirects, including redirects to other Google hosts.
        if not token and host == "docs.google.com" and response.status in (302, 303, 307):
            location = response.getheader("Location", "")
            redirect = re.fullmatch(
                r"https://(doc-[a-z0-9-]+-spreadsheets\.googleusercontent\.com)(/[!-~]+)",
                location,
            )
            if not redirect:
                raise ValueError(_BAD_DOWNLOAD)
            return _get(redirect[1], redirect[2], mime)
        content_type = response.getheader("Content-Type", "").partition(";")[0].strip().lower()
        if response.status != 200 or content_type != mime:
            raise ValueError(_BAD_DOWNLOAD)
        size = response.getheader("Content-Length")
        body = response.read(MAX_BYTES + 1)
        if not body or len(body) > MAX_BYTES or size is not None and int(size) != len(body):
            raise ValueError(_BAD_DOWNLOAD)
        return body.decode("utf-8-sig")
    finally:
        client.close()


def _private(sheet: Sheet, token: str) -> str:
    """Use formatted values to preserve display strings such as phone leading zeros."""
    api = "sheets.googleapis.com"
    path = f"/v4/spreadsheets/{sheet.id}"
    fields = "?fields=sheets(properties(sheetId,title,index))"
    metadata = json.loads(_get(api, path + fields, "application/json", token))
    selection = _selection(sheet, metadata)
    uri = path + "/values/" + quote(selection, safe="") + "?valueRenderOption=FORMATTED_VALUE"
    data = json.loads(_get(api, uri, "application/json", token))["values"]
    return _csv(data)


def _selection(sheet: Sheet, metadata: dict) -> str:
    tabs = [item["properties"] for item in metadata["sheets"]]
    key, value = ("sheetId", int(sheet.gid)) if sheet.gid else ("index", 0)
    (tab,) = [t for t in tabs if type(t.get(key)) is int and t[key] == value]
    title = tab["title"]
    if not isinstance(title, str) or not title:
        raise ValueError(_BAD_DOWNLOAD)
    selection = "'" + title.replace("'", "''") + "'"
    if sheet.cells:
        selection += "!" + sheet.cells
    return selection


def _cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int) or isinstance(value, float) and math.isfinite(value):
        return str(value)
    raise ValueError(_BAD_DOWNLOAD)


def _connected_range(sheet: Sheet, session: google_connector.Session) -> str:
    # Mobile Copy link often has no gid. A bare A1 range is resolved by
    # Sheets against its first visible tab, without listing the other tabs.
    if sheet.cells and not sheet.gid:
        return sheet.cells
    try:
        metadata = session.read(
            "get_spreadsheet",
            spreadsheetId=sheet.id,
            fields=[
                "sheets.properties.sheetId",
                "sheets.properties.title",
                "sheets.properties.index",
            ],
        )["content"]
        return _selection(sheet, metadata)
    except google_connector.ConnectorError:
        raise
    except (ValueError, TypeError, LookupError, AttributeError):
        raise google_connector.ConnectorError(2, "invalid tab") from None


def _connected(sheet: Sheet, proxy: google_connector.Proxy) -> str:
    with closing(google_connector.Session(proxy)) as session:
        session.start()
        selection = _connected_range(sheet, session)
        try:
            data = session.read("get_values", spreadsheetId=sheet.id, range=selection)["values"]
            if data == []:
                raise google_connector.ConnectorError(3, "empty range")
            return _csv(data, typed=True)
        except google_connector.ConnectorError:
            raise
        except (ValueError, TypeError, LookupError, AttributeError, csv.Error):
            raise google_connector.ConnectorError(3, "invalid data") from None


def _csv(data: list, *, typed: bool = False) -> str:
    if not isinstance(data, list) or not data or not isinstance(data[0], list):
        raise ValueError(_BAD_DOWNLOAD)
    width = len(data[0])
    if not 1 <= width <= 4096:
        raise ValueError(_BAD_DOWNLOAD)
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    for row in data:
        if typed and isinstance(row, list):
            row = [_cell(cell) for cell in row]
        if not isinstance(row, list) or not all(isinstance(x, str) for x in row):
            raise ValueError(_BAD_DOWNLOAD)
        # Pad omitted trailing blanks. Preserve excess cells for row-specific validation.
        writer.writerow(row + [""] * max(0, width - len(row)))
        if out.tell() > MAX_BYTES:
            raise ValueError(_BAD_DOWNLOAD)
    return out.getvalue()


def download(sheet: Sheet, *, connections: Settings | None = None) -> str:
    if connections is None:  # Offline CLI only. Hosted calls always supply explicit settings.
        allowed = os.getenv("LEAD_AUDIT_GOOGLE_SHEET_IDS", "").split(",")
        connections = Settings(
            google_access_token=os.getenv("LEAD_AUDIT_GOOGLE_TOKEN", ""),
            private_sheet_ids=frozenset(item.strip() for item in allowed),
        )
    try:
        if connections.google_proxy:
            return _connected(sheet, connections.google_proxy)
        if sheet.id in connections.private_sheet_ids:
            token = connections.google_access_token
            if not re.fullmatch(r"[!-~]+", token):
                raise ValueError
            return _private(sheet, token)
        params = {"format": "csv"}
        if sheet.gid:
            params["gid"] = sheet.gid
        if sheet.cells:
            params["range"] = sheet.cells
        path = f"/spreadsheets/d/{sheet.id}/export?" + urlencode(params)
        return _get("docs.google.com", path, "text/csv")
    except google_connector.ConnectorError:
        raise
    except (
        OSError,
        HTTPException,
        ValueError,
        TypeError,
        LookupError,
        AttributeError,
        StopIteration,
        RecursionError,
        csv.Error,
    ):
        if connections.google_proxy:
            raise ValueError(google_connector.DENIED) from None
        raise ValueError(_BAD_DOWNLOAD) from None
