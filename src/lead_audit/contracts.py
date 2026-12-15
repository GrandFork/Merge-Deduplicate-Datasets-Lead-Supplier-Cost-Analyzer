"""Shared data types and input validation for the local and hosted adapters."""

import re
from copy import deepcopy
from dataclasses import dataclass, field
from difflib import get_close_matches
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Row:
    source_id: str
    number: int
    values: dict[str, str]
    supplier_id: str = ""


@dataclass(frozen=True, slots=True)
class Snapshot:
    source_id: str
    supplier_id: str
    count: int
    digest: str
    version: str
    role: str
    mapping: dict[str, str]
    path: Path


@dataclass(frozen=True, slots=True)
class Spec:
    """Use parse_spec for untrusted input. Internal workflows may build a trusted Spec."""

    raw: dict
    # Original input positions are for diagnostics only. Keep them out of replay fingerprints.
    source_paths: dict[str, str] = field(default_factory=dict, compare=False, repr=False)

    @property
    def action(self) -> str:
        return self.raw.get("action", "compare")

    @property
    def entity(self) -> str:
        return self.raw.get("entity", "contact")

    @property
    def batch_id(self) -> str:
        return self.raw.get("batchId", "")

    @property
    def suppliers(self) -> list[dict]:
        return self.raw.get("suppliers", [])

    @property
    def exclusions(self) -> list[dict]:
        return self.raw.get("exclusions", [])


_ID = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,255}")
_STORAGE = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_USD = re.compile(r"[0-9]+(?:\.[0-9]{1,6})?")
_CREDENTIALS = {
    "token",
    "apikey",
    "apitoken",
    "password",
    "secret",
    "authorization",
    "accesstoken",
    "apifytoken",
    "credentials",
    "clientsecret",
    "bearertoken",
}
FIELDS = frozenset(
    {
        "email",
        "linkedin",
        "name",
        "phone",
        "domain",
        "company",
        "placeId",
        "title",
        "companyPhone",
        "customId",
        "status",
    }
)
PRESETS = ("generic", "code-crafter", "compass", "harvestapi")

# Keep this contract aligned with the Console schema. It also protects local
# callers and saved inputs that reach the Actor without schema validation.
INTAKE_FIELDS = frozenset(
    {"csvText", "excelText", "jsonText", "googleSheet", "sheetRange", "excelFile", "excelSheet"}
)
CONTACT_KEYS = ("email", "linkedin", "phone", "customId")
_OPTIONS = INTAKE_FIELDS | frozenset(
    {
        "action",
        "historyScope",
        "historyDays",
        "export",
        "exportToGoogleSheets",
        "crmExcelFile",
        "crmExcelSheet",
        "matchBy",
        "smartMatching",
        "filters",
        "filterMode",
        "preserveCustomFields",
        "excelReport",
        "webhook",
        "entity",
        "confirmEntity",
        "datasetId",
        "sourceDatasets",
        "sourceStores",
        "suppliers",
        "crmDatasets",
        "crmStores",
        "exclusions",
        "history",
        "batchId",
        "group",
        "maxChargeUsd",
        "savings",
        "confirmation",
        "upstreamRunId",
        "finishedAt",
    }
)
_CHILD_FIELDS = {
    "history": frozenset({"scope", "initialize", "retentionDays"}),
    "suppliers": frozenset({"id", "label", "entity", "spendUsd", "period", "scope", "sources"}),
    "filters": frozenset({"field", "op", "value"}),
    "sources": INTAKE_FIELDS | frozenset({"id", "entity", "mapping", "preset"}),
    "exclusions": INTAKE_FIELDS
    | frozenset({"id", "type", "mapping", "preset", "maxAgeHours", "allowEmpty"}),
    "mapping": FIELDS,
    "group": frozenset({"id", "expected", "firstWindow", "window", "resolution"}),
    "resolution": frozenset({"action", "groupId", "window", "supplierId", "deliveryId"}),
    "savings": frozenset({"avoidableActions", "pricePerThousandUsd"}),
}


def processing_options(raw: dict) -> dict:
    """Treat explicit Console defaults like omitted options on retries and staged runs."""
    defaults = {
        "matchBy": ["email", "linkedin"],
        "smartMatching": "off",
        "filters": [],
        "filterMode": "all",
        "preserveCustomFields": True,
    }
    return {key: raw[key] for key, value in defaults.items() if key in raw and raw[key] != value}


class ColumnMappingError(ValueError):
    """Keep header suggestions out of logs. Paths use indexes and known field names only."""

    def __init__(self, path: str, problem: str, detail: str = ""):
        self.log_message = f"{path} {problem}"
        super().__init__(f"{path} {detail}" if detail else self.log_message)


class UnknownInputField(ValueError):
    """A bounded diagnostic safe for the run banner. Never include input values."""

    def __init__(self, parent: str, key: str, allowed: frozenset[str], position: int):
        if (
            not isinstance(key, str)
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", key)
            or re.search(
                r"apify[_-]api|token|secret|password|api[_-]?key|^sk-|^gh[pousr]_",
                key,
                re.IGNORECASE,
            )
        ):
            where = f'in "{parent}"' if parent else "at the top level"
            super().__init__(f"Unknown input field #{position} {where}. Check its spelling.")
            return
        path = f"{parent}.{key}" if parent else key
        names = {name.lower(): name for name in allowed}
        matches = get_close_matches(key.lower(), names, n=1, cutoff=0.7)
        hint = f'Did you mean "{names[matches[0]]}"?' if matches else "Remove or rename it."
        super().__init__(f'Unknown input field "{path}". {hint}')


def validate_field_names(raw: dict, *, integration: bool = False) -> None:
    """Check original indexes before sorting, defaulting or interpreting a callback."""

    def visit(obj: object, allowed: frozenset[str], parent: str) -> None:
        if not isinstance(obj, dict):
            return  # Existing type and value checks handle malformed containers.
        for position, (key, value) in enumerate(obj.items(), 1):
            if key not in allowed:
                raise UnknownInputField(parent, key, allowed, position)
            children = _CHILD_FIELDS.get(key)
            if children is None:
                continue
            path = f"{parent}.{key}" if parent else key
            if isinstance(value, list):
                for index, item in enumerate(value):
                    visit(item, children, f"{path}[{index}]")
            else:
                visit(value, children, path)

    # Only the integration adapter may consume Apify's extensible event payload.
    visit(raw, _OPTIONS | {"payload"} if integration else _OPTIONS, "")


def _check(condition: object, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _safe_input(value: object, path: tuple[str, ...] = ()) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _check(
                isinstance(key, str) and re.sub("[^a-z]", "", key.lower()) not in _CREDENTIALS,
                "Do not include credentials. Use read-only storage pickers.",
            )
            _safe_input(item, (*path, key))
    elif isinstance(value, str) and re.match(r"^\s*[a-zA-Z][a-zA-Z0-9+.-]*://", value):
        # Values in a pasted lookup or calculation are inert display text.
        if path[:-1] != ("export", "lookups", "rows") and path != (
            "export",
            "calculated",
            "args",
            "value",
        ):
            raise ValueError("Select a resource ID rather than a URL.")
    elif isinstance(value, list):
        for item in value:
            _safe_input(item, path)


def _identifier(value: object, pattern: re.Pattern = _ID) -> str:
    if isinstance(value, str) and pattern.fullmatch(value):
        return value
    raise ValueError("Use a stable ID or record key without paths or URLs.")


def _objects(items: object) -> list[dict]:
    if isinstance(items, list) and all(isinstance(item, dict) for item in items):
        return items
    raise ValueError("Expected a list of objects.")


def _money(value: object) -> None:
    _check(
        isinstance(value, str) and _USD.fullmatch(value),
        "Enter a nonnegative USD amount as text with at most six decimal places.",
    )


def _extended_options(spec: Spec) -> None:
    raw = spec.raw
    _check(
        not raw.keys() & {"historyScope", "historyDays", "crmExcelFile", "crmExcelSheet"},
        "Prepare project and file inputs first.",
    )
    _check(
        raw.get("exportToGoogleSheets", False) is False, "Configure Google Sheets output on Apify."
    )
    if "export" in raw:
        from . import custom_export

        _check(spec.action in ("compare", "preview"), "Use custom export with Compare or Preview.")
        custom_export.validate(raw["export"], preserve_custom=raw.get("preserveCustomFields", True))
    _check(not INTAKE_FIELDS.intersection(raw), "Prepare pasted and linked inputs first.")
    for name in ("excelReport", "preserveCustomFields", "webhook"):
        _check(isinstance(raw.get(name, False), bool), f"Use true or false for {name}.")
    if raw.get("webhook"):
        _check(spec.action in ("compare", "finalize"), "Send results after compare or finalize.")
    mode = raw.get("smartMatching", "off")
    _check(mode in ("off", "review", "auto"), "Choose off, review or auto for smartMatching.")
    if "matchBy" in raw or mode != "off":
        _check(spec.entity == "contact", "Use contact matching options with contacts only.")
    if "matchBy" in raw:
        order = raw["matchBy"]
        _check(
            isinstance(order, list)
            and 1 <= len(order) <= len(CONTACT_KEYS)
            and all(key in CONTACT_KEYS for key in order)
            and len(set(order)) == len(order),
            "Choose distinct contact keys in priority order from email, linkedin, phone and customId.",
        )
    if "filters" in raw or "filterMode" in raw:
        from .rules import validate_rules

        validate_rules(raw)


def _validate_options(spec: Spec) -> None:
    raw = spec.raw
    _check(
        spec.action in ("compare", "preview", "stage", "finalize", "purge"), "Unsupported action."
    )
    _check(
        spec.entity in ("contact", "company", "location"), "Choose contact, company or location."
    )
    _check(
        isinstance(raw.get("confirmEntity", False), bool), "Use true or false for confirmEntity."
    )
    _extended_options(spec)
    for key in ("batchId", "upstreamRunId"):
        if key in raw:
            _identifier(raw[key])
    if "history" in raw:
        history = raw["history"]
        _check(isinstance(history, dict), "History requires a scope.")
        _identifier(history.get("scope"))
        days = history.get("retentionDays", 180)
        _check(type(days) is int and 1 <= days <= 180, "Choose 1–180 retention days.")
        _check(
            isinstance(history.get("initialize", False), bool), "Use true or false for initialize."
        )
        if spec.action == "compare":
            _check(spec.batch_id, "Provide a stable batchId when comparing with history.")
    if "maxChargeUsd" in raw:
        _money(raw["maxChargeUsd"])
    if "savings" in raw:
        savings = raw["savings"]
        _check(
            isinstance(savings, dict), "Specify a count and unit price for the savings estimate."
        )
        actions = savings.get("avoidableActions")
        _check(
            type(actions) is int and 0 <= actions < 2**63,
            "Use a nonnegative avoidable action count.",
        )
        _money(savings.get("pricePerThousandUsd"))


def _resources(raw: dict, key: str) -> set[str]:
    selected = raw.get(key, [])
    _check(isinstance(selected, list), "Select storage IDs in a list.")
    ids = {_identifier(value, _STORAGE) for value in selected}
    _check(len(ids) == len(selected), "Select each storage resource once.")
    if key in raw:
        raw[key] = sorted(ids)
    return ids


def _bindings(spec: Spec, refs: list[tuple[dict, str]], role: str) -> None:
    """Selections authorize a resource. References bind it to a role, including its CSV key."""
    raw = spec.raw
    datasets = _resources(raw, role + "Datasets")
    stores = _resources(raw, role + "Stores")
    if role == "source" and "datasetId" in raw:
        datasets.add(_identifier(raw["datasetId"], _STORAGE))
    used_stores: set[str] = set()
    for ref, path in refs:
        _check(not INTAKE_FIELDS.intersection(ref), "Prepare pasted and linked inputs first.")
        value = ref.get("id")
        if not isinstance(value, str) or value in spec.source_paths:
            raise ValueError("Provide a unique ID for each source.")
        spec.source_paths[value] = path
        storage, separator, key = value.partition("/")
        _identifier(storage, _STORAGE)
        if separator:
            _identifier(key)
            _check(storage in stores, "Select the referenced key-value store with READ permission.")
            used_stores.add(storage)
        else:
            _check(storage in datasets, "Select the referenced dataset with READ permission.")
            datasets.remove(storage)
        mapping = ref.get("mapping", {})
        if not isinstance(mapping, dict):
            raise ColumnMappingError(
                f"{path}.mapping", 'must be an object such as {"customId":"Client"}.'
            )
        for target, header in mapping.items():
            # validate_field_names already restricted target to FIELDS.
            if not isinstance(header, str) or not header.strip():
                raise ColumnMappingError(
                    f"{path}.mapping.{target}", "needs the exact column header as nonempty text."
                )
        _check(
            ref.get("preset", "generic") in PRESETS, "Use a supported preset or generic mapping."
        )
        if role == "source":
            _check(
                ref.get("entity", spec.entity) == spec.entity,
                "Use one entity type for every supplier.",
            )
    _check(not datasets and stores == used_stores, "Assign every selected resource to a source.")


def parse_spec(raw: dict) -> Spec:
    """Validate all references before opening any files. Canonicalize order for replay."""
    _check(isinstance(raw, dict), "Expected an input object.")
    _safe_input(raw)
    validate_field_names(raw)
    raw = deepcopy(raw)
    spec = Spec(raw)
    _validate_options(spec)
    needs_sources = spec.action in ("compare", "preview", "stage")
    if "datasetId" in raw and needs_sources:
        raw.setdefault("suppliers", [{"id": "source"}])
    suppliers = _objects(spec.suppliers)
    _check(
        len(suppliers) <= 20 and (suppliers or not needs_sources),
        "Provide one to twenty suppliers for a comparison.",
    )
    _check(spec.action != "stage" or len(suppliers) == 1, "Stage exactly one supplier at a time.")
    refs: list[tuple[dict, str]] = []
    ids: set[str] = set()
    for i, supplier in enumerate(suppliers):
        supplier_id = _identifier(supplier.get("id"))
        _check(supplier_id not in ids, "Use unique supplier IDs.")
        ids.add(supplier_id)
        _check(
            supplier.get("entity", spec.entity) == spec.entity,
            "Use one entity type for every supplier.",
        )
        label = supplier.setdefault("label", supplier_id)
        _check(isinstance(label, str) and label.strip(), "Provide a nonempty supplier label.")
        if "spendUsd" in supplier:
            _money(supplier["spendUsd"])
        for key in ("period", "scope"):
            if key in supplier:
                _check(
                    isinstance(supplier[key], str) and supplier[key].strip(),
                    "Use text for period and scope.",
                )
        if len(suppliers) == 1 and "datasetId" in raw and needs_sources:
            supplier.setdefault("sources", [{"id": raw["datasetId"]}])
        sources = _objects(supplier.get("sources", []))
        _check(bool(sources) == needs_sources, "Assign source IDs when comparing or staging only.")
        refs.extend((ref, f"suppliers[{i}].sources[{j}]") for j, ref in enumerate(sources))
    _bindings(spec, refs, "source")
    suppliers.sort(key=lambda x: x["id"])
    for supplier in suppliers:
        supplier.get("sources", []).sort(key=lambda x: x["id"])

    exclusions = _objects(spec.exclusions)
    _bindings(spec, [(ref, f"exclusions[{i}]") for i, ref in enumerate(exclusions)], "crm")
    for ref in exclusions:
        kind = ref.setdefault("type", spec.entity)
        _check(kind in (spec.entity, "company"), "Choose a compatible suppression type.")
        _check(isinstance(ref.get("allowEmpty", False), bool), "Use true or false for allowEmpty.")
        if spec.action in ("stage", "finalize") or "history" in raw or "upstreamRunId" in raw:
            ref.setdefault("maxAgeHours", 48)
        if "maxAgeHours" in ref:
            age = ref["maxAgeHours"]
            _check(type(age) is int and age > 0, "Choose a positive freshness limit in hours.")
    exclusions.sort(key=lambda x: x["id"])
    return spec
