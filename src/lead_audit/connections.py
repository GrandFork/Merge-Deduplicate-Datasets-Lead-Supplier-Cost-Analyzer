"""Separate decrypted, run-local credentials from all ordinary Actor options."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import google_connector
from .contracts import UnknownInputField
from .notifications import validate_webhook

if TYPE_CHECKING:
    from . import sheet_export

SHEET_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
SECRET_FIELDS = frozenset(
    {
        "googleAccessToken",
        "privateSheetIds",
        "webhookUrl",
        "webhookSecret",
        "googleServiceAccount",
        "outputSpreadsheetId",
    }
)


class _UnavailableHistory(UnknownInputField):
    """Safe, fixed input diagnostic for the hosted run banner."""

    def __init__(self) -> None:
        ValueError.__init__(
            self,
            "Use historyScope for automatic delivery history. Legacy history controls and daily groups are unavailable.",
        )


@dataclass(frozen=True, slots=True, repr=False)
class Settings:
    google_proxy: google_connector.Proxy | None = None
    google_access_token: str = ""
    private_sheet_ids: frozenset[str] = frozenset()
    webhook_url: str = ""
    webhook_secret: str = ""
    sheet_export: sheet_export.Destination | None = None


def extract(
    raw: dict, *, proxy_base: str = "", run_token: str | None = None, hosted: bool = False
) -> tuple[dict, Settings]:
    """Always return explicit settings, even for a hosted run with no connections."""
    if not isinstance(raw, dict):
        raise ValueError("Expected an input object.")  # noqa: TRY004
    # Reject unsupported workflows before binding credentials or reading a Sheet.
    if (
        hosted
        and os.getenv("LEAD_AUDIT_PRIVATE_STATE") != "1"
        and (
            raw.get("action") in ("stage", "finalize", "purge")
            or raw.keys() & {"history", "group", "confirmation"}
        )
    ):
        raise _UnavailableHistory()
    clean = raw.copy()
    secrets = {}
    for name in SECRET_FIELDS.intersection(raw):
        value = clean.pop(name)
        if (
            not isinstance(value, str)
            or not value.strip()
            or (name != "googleServiceAccount" and not value.isprintable())
            or value.lstrip().startswith(("ENCRYPTED_VALUE:", "ENCRYPTED_JSON:"))
        ):
            raise ValueError("Provide valid decrypted connection settings or omit unused fields.")
        secrets[name] = value
    proxy = None
    if "googleConnector" in clean:
        if "googleAccessToken" in secrets or "privateSheetIds" in secrets:
            raise ValueError(google_connector.INVALID)
        proxy = google_connector.bind(
            clean.pop("googleConnector"), proxy_base, run_token, hosted=hosted
        )
    if (secrets or proxy) and clean.get("action") == "demo":
        raise ValueError("Run the demo without connection settings.")

    token = secrets.get("googleAccessToken", "")
    ids = secrets.get("privateSheetIds", "")
    allowed = frozenset(item.strip() for item in ids.split(",")) if ids else frozenset()
    if (token or allowed) and (
        not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token)
        or not allowed
        or not all(SHEET_ID.fullmatch(item) for item in allowed)
    ):
        raise ValueError("Provide a Google access token and comma-separated spreadsheet IDs.")
    enabled = clean.pop("exportToGoogleSheets", False)
    destination = None
    if enabled is not False or secrets.keys() & {"outputSpreadsheetId", "googleServiceAccount"}:
        from . import sheet_export

        if (
            enabled is not True
            or not hosted
            or clean.get("action", "compare") not in ("compare", "preview")
            or not {"outputSpreadsheetId", "googleServiceAccount"} <= secrets.keys()
        ):
            raise ValueError(sheet_export.INVALID)
        destination = sheet_export.bind(
            secrets["outputSpreadsheetId"], secrets["googleServiceAccount"]
        )
    settings = Settings(
        sheet_export=destination,
        google_proxy=proxy,
        google_access_token=token,
        private_sheet_ids=allowed,
        webhook_url=secrets.get("webhookUrl", ""),
        webhook_secret=secrets.get("webhookSecret", ""),
    )
    validate_webhook(clean, connections=settings)
    return clean, settings
