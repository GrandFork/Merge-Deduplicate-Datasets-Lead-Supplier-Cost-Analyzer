"""Run on Apify, or select explicit trusted local resources with the offline CLI."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from .app import run
from .delivery import Ports, recover


async def local() -> None:
    parser = argparse.ArgumentParser(description="Run a private comparison. Fees are simulated.")
    parser.add_argument("input", type=Path, nargs="?", help="Path to JSON input")
    parser.add_argument("--resource", action="append", default=[], metavar="ID=PATH")
    parser.add_argument("--root", type=Path, default=Path(".local"))
    parser.add_argument("--run-id")
    parser.add_argument("--recover", metavar="OPERATION")
    parser.add_argument("--replace-output", action="store_true")
    parser.add_argument("--close-partial", metavar="OPERATION")
    parser.add_argument("--approved-cap", metavar="USD")
    args = parser.parse_args()
    allowed = {}
    for value in args.resource:
        key, sep, file = value.partition("=")
        if not key or not sep or not file or key in allowed:
            parser.error("Supply each resource once as ID=PATH")
        allowed[key] = Path(file).resolve()
    ports = Ports(args.root, allowed)
    if args.run_id:
        ports.run_id = args.run_id
    elif args.recover and not args.replace_output:
        ports.run_id = args.recover
    if args.recover:
        from .intake import prepare

        try:
            if args.input:
                if not (ports.journal(args.recover) / "operation.json").is_file():
                    raise ValueError("No unresolved operation in this account.")
                # The journal stays authoritative. Restore only temporary resource
                # bindings. Recovery checks the original IDs, digests and settings.
                await prepare(json.loads(args.input.read_text(encoding="utf-8-sig")), ports)
                if not ports.temporary_inputs:
                    parser.error("Only pasted or linked inputs need their original file.")
            result = await recover(
                args.recover,
                ports,
                replace_output=args.replace_output,
                close_partial=args.close_partial,
                approved_cap=args.approved_cap,
            )
        finally:
            ports.cleanup_inputs()
    else:
        if not args.input or args.replace_output or args.close_partial or args.approved_cap:
            parser.error("Provide an input JSON file. Recovery flags require --recover.")
        result = await run(json.loads(args.input.read_text(encoding="utf-8-sig")), ports)
    if result.get("status") == "PREVIEW":
        print(json.dumps(result, indent=2))
    else:
        print(
            json.dumps(
                {
                    key: result.get(key)
                    for key in ("runId", "status", "scanned", "delivered", "charges")
                },
                indent=2,
            )
        )
    print("Open", ports.output / "SUMMARY.json")


async def main() -> None:
    os.umask(0o077)
    if os.getenv("APIFY_IS_AT_HOME") == "1" or len(sys.argv) == 1:
        from .platform import main as actor_main

        await actor_main()
    else:
        try:
            await local()
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise SystemExit(
                "Unreadable input, output or state. Check the file format and permissions."
            ) from None
        except ValueError as exc:
            raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    asyncio.run(main())
