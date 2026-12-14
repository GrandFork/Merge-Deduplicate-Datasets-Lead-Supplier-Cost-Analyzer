"""Supplier filter rules. Diagnostics refer only to the rule number, never to input values."""

import math
import operator
from decimal import Decimal, InvalidOperation

_NUMERIC = {"gt": operator.gt, "gte": operator.ge, "lt": operator.lt, "lte": operator.le}
_TEXT = {"contains", "notContains", "startsWith", "endsWith"}
_LIST = {"in", "notIn"}
_PRESENCE = {"empty", "notEmpty"}
_NEGATIVE = {"neq", "notIn", "notContains"}
_OPS = _NUMERIC.keys() | _TEXT | _LIST | _PRESENCE | {"eq", "neq"}


def _number(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, float, int)):
        return None
    text = str(value).strip()
    if not text or "_" in text:
        return None
    try:
        result = Decimal(text)
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def _scalar(value: object) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, str):
        return bool(value.strip())
    return isinstance(value, int)  # Includes Boolean columns.


def _valid(rule: object) -> bool:
    if not isinstance(rule, dict):
        return False
    field, op, value = rule.get("field"), rule.get("op"), rule.get("value")
    if (
        not isinstance(field, str)
        or not field.strip()
        or len(field) > 256
        or not isinstance(op, str)
        or op not in _OPS
    ):
        return False
    if op in _PRESENCE:
        return rule.keys() == {"field", "op"}
    if rule.keys() != {"field", "op", "value"}:
        return False
    if op in _LIST:
        return isinstance(value, list) and 1 <= len(value) <= 100 and all(map(_scalar, value))
    if op in _NUMERIC:
        return _number(value) is not None
    if op in _TEXT:
        return isinstance(value, str) and bool(value.strip())
    return _scalar(value)


def validate_rules(raw: dict) -> None:
    if raw.get("filterMode", "all") not in ("all", "any"):
        raise ValueError("Choose all or any for filterMode.")
    rules = raw.get("filters", [])
    if not isinstance(rules, list) or len(rules) > 50:
        raise ValueError("Provide up to 50 filter rules in a list.")
    for index, rule in enumerate(rules):
        if not _valid(rule):
            raise ValueError(
                f"Check filters[{index}]. Use a field, supported op and matching value."
            )


def _fold(value: object) -> str:
    return str(value).strip().casefold()


def _matches(actual: object, op: str, value: object) -> bool:
    if op in _PRESENCE:
        empty = not actual if isinstance(actual, (list, dict)) else not _scalar(actual)
        return empty if op == "empty" else not empty
    # Lists are tested member by member. A negative rule requires at least one
    # usable value and rejects the whole list if any member matches.
    items = actual if isinstance(actual, list) else (actual,)
    if op in _NUMERIC:
        limit = _number(value)
        return limit is not None and any(
            _NUMERIC[op](number, limit) for item in items if (number := _number(item)) is not None
        )
    term = _fold(value) if not isinstance(value, list) else ""
    choices = {_fold(v) for v in value} if isinstance(value, list) else {term}
    seen = False
    for item in items:
        if not _scalar(item):
            continue
        seen = True
        text = _fold(item)
        if op in {"contains", "notContains"}:
            found = term in text
        elif op == "startsWith":
            found = text.startswith(term)
        elif op == "endsWith":
            found = text.endswith(term)
        else:
            found = text in choices
        if found:
            return op not in _NEGATIVE
    return seen and op in _NEGATIVE


def filter_reason(raw: dict, record: dict, mapping: dict[str, str]) -> str | None:
    """Resolve canonical names through this source's mapping, else use the original path."""
    any_rule = raw.get("filterMode") == "any"
    rules = raw.get("filters", [])
    for number, rule in enumerate(rules, 1):
        field = rule["field"]
        value = record.get(mapping.get(field, field))
        if _matches(value, rule["op"], rule.get("value")):
            if any_rule:
                return None
        elif not any_rule:
            return f"FILTER_RULE_{number}"
    return "FILTER_NO_MATCH" if rules and any_rule else None
