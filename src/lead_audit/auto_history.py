"""Translate the public, opt-in project settings into one direct history operation."""

import re

_PROJECT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}")
_NAME = (
    "Set historyScope to a project ID of 1–64 letters, numbers, underscores, hyphens or dots. "
    "Start with a letter, number, underscore or hyphen."
)
_DAYS = "Use historyDays with historyScope and choose a whole number from 1 to 180."
_MIXED = (
    "Use historyScope only with Compare or Preview. "
    "Remove manual history, batch, group and integration settings."
)
INPUT_MESSAGES = frozenset({_NAME, _DAYS, _MIXED})


def prepare(raw: dict, run_id: str) -> dict:
    """Use the verified run identity for every batch. Preview never opens history."""
    if "historyScope" not in raw and "historyDays" not in raw:
        return raw
    request = dict(raw)
    days = request.pop("historyDays", 180)
    if "historyScope" not in request or type(days) is not int or not 1 <= days <= 180:
        raise ValueError(_DAYS)
    name = request.pop("historyScope")
    if not isinstance(name, str) or not _PROJECT.fullmatch(name):
        raise ValueError(_NAME)
    if request.get("action", "compare") not in ("compare", "preview") or request.keys() & {
        "history",
        "batchId",
        "group",
        "payload",
        "upstreamRunId",
        "finishedAt",
        "confirmation",
    }:
        raise ValueError(_MIXED)
    if request.get("action") != "preview":
        request["history"] = {"scope": name, "retentionDays": days, "initialize": True}
        request["batchId"] = run_id
    return request
