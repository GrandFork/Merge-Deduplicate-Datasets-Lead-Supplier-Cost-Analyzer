"""Dispatch trusted resource handles and untrusted Actor input through the same engine."""

from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from .contracts import parse_spec
from .delivery import Ports, charges, compare, sweep_journals, write_json


async def run(raw: dict, ports: Ports, *, normalized: bool = False) -> dict:
    """The hosted adapter prepares inputs and notifies after remote verification."""
    from . import notifications
    from .intake import prepare
    from .platform import normalize_event

    if ports.output.exists():
        raise ValueError("Run ID already exists. Use recovery or choose a new run ID.")
    ports.output.mkdir(parents=True, exist_ok=False, mode=0o700)
    summary_file = ports.output / "SUMMARY.json"
    write_json(summary_file, {"status": "INCOMPLETE", "delivered": 0, "charges": charges()})
    if normalized:
        return await _run(raw, ports, summary_file)
    ports.demo = False
    try:
        prepared = await prepare(normalize_event(raw, ports.actor_id), ports)
        if prepared.get("webhook"):
            notifications.validate_webhook(prepared)
        result = await _run(prepared, ports, summary_file)
    finally:
        ports.cleanup_inputs()
    if prepared.get("webhook") and result["status"] == "COMPLETE" and not ports.demo:
        receipt = await notifications.notify(prepared, result)
        if receipt:
            with suppress(OSError):
                write_json(ports.output / "WEBHOOK.json", receipt)
    return result


async def _run(raw: dict, ports: Ports, summary_file: Path) -> dict:
    from . import billing, sources, state

    if any(isinstance(key, str) and key.startswith("_") for key in raw):
        raise ValueError("Internal stage settings cannot be supplied as user input.")
    spec = parse_spec(raw)
    spec.raw.setdefault("preserveCustomFields", True)
    if "group" in raw and spec.action in ("stage", "finalize", "purge"):
        from .windows import validate_group

        validate_group(spec)
    if spec.action in {"compare", "preview"} and "group" in raw:
        raise ValueError("Keep grouped stages and one-off comparisons separate.")
    if spec.action == "compare" and not spec.batch_id:
        spec = replace(spec, raw=dict(spec.raw, batchId=ports.run_id))
    if spec.action == "preview":
        opts = {"counts": ports.preview_counts} if ports.preview_counts is not None else {}
        result = await sources.preview(spec, ports.resources, now=ports.now, **opts)
    elif spec.action == "purge":
        if not raw.get("history"):
            raise ValueError("Name a history scope for maintenance.")
        root = ports.root / "state"
        if "group" in raw:
            from .windows import purge_group

            summary: dict = await purge_group(spec, ports)
        else:
            scope = state.Scope.from_raw(root, spec.raw, ports.account, ports.now)
            summary = await state.purge(scope, ports.now, raw.get("confirmation"))
        summary["ledgers"] = billing.sweep(root, ports.account, ports.now)
        summary["journals"] = sweep_journals(ports)
        result = {"status": "PURGED", "removed": summary}
    elif spec.action == "finalize":
        from .windows import finalize

        result = await finalize(spec, ports)
    else:
        with TemporaryDirectory(dir=ports.root) as folder:
            snapshots = await sources.snapshot(spec, Path(folder), ports.resources, now=ports.now)
            if spec.action == "stage":
                from .windows import stage

                if (
                    not raw.get("history")
                    or len(snapshots) != 1
                    or snapshots[0].role != "supplier"
                    or not raw.get("group")
                ):
                    raise ValueError(
                        "Stage one supplier with grouped history. Apply CRM during finalization."
                    )
                result = await stage(spec, snapshots[0], ports)
            else:
                return await compare(spec, snapshots, ports)
    result = {
        "action": spec.action,
        "runId": ports.run_id,
        "delivered": 0,
        "charges": charges(),
        "simulated": True,
        **result,
    }
    write_json(summary_file, result)
    return result
