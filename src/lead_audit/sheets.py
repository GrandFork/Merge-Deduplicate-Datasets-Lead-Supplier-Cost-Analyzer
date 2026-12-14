"""Bounded Google Sheets reads with credentials scoped to selected spreadsheet IDs."""

import csv
import io
import json
import os
import re
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from .connections import SHEET_ID, Settings

MAX_BYTES = 16_000_000
_RANGE = re.compile(
    r"[a-zA-Z]{1,3}[1-9][0-9]*|[a-zA-Z]{1,3}(?:[1-9][0-9]*)?:[a-zA-Z]{1,3}(?:[1-9][0-9]*)?|[1-9][0-9]*:[1-9][0-9]*"
)
_BAD_LINK = "Use a Google Sheets document ID or a docs.google.com spreadsheet edit link."
_BAD_DOWNLOAD = "Cannot verify Google Sheets data. Check sharing, tab, range and size."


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
        if name == "usp" and item in {"sharing", "drive_link", "share_link"}:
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
    tabs = (item["properties"] for item in metadata["sheets"])
    if sheet.gid:
        tab = next(t for t in tabs if t["sheetId"] == int(sheet.gid))
    else:
        tab = next(t for t in tabs if t["index"] == 0)
    selection = "'" + tab["title"].replace("'", "''") + "'"
    if sheet.cells:
        selection += "!" + sheet.cells
    uri = path + "/values/" + quote(selection, safe="") + "?valueRenderOption=FORMATTED_VALUE"
    data = json.loads(_get(api, uri, "application/json", token))["values"]
    if not isinstance(data, list) or not data or not isinstance(data[0], list):
        raise ValueError(_BAD_DOWNLOAD)
    width = len(data[0])
    if not 1 <= width <= 4096:
        raise ValueError(_BAD_DOWNLOAD)
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    for row in data:
        if (
            not isinstance(row, list)
            or len(row) > width
            or not all(isinstance(x, str) for x in row)
        ):
            raise ValueError(_BAD_DOWNLOAD)
        # The API omits trailing empty cells.
        writer.writerow(row + [""] * (width - len(row)))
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
        raise ValueError(_BAD_DOWNLOAD) from None
