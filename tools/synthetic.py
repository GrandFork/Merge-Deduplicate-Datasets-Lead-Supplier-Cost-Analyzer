"""Synthetic JSONL fixtures and a count oracle independent of lead_audit."""

import json
import random
import shutil
from array import array
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Fixture:
    rows: int
    resources: dict[str, Path]
    current: dict[str, str]
    prior: dict[str, str]
    tag: str

    def index(self, email: str) -> int:
        number = int(email.split("+")[1].split("@")[0])
        if not 0 <= number < self.rows or email != f"p{self.tag}+{number}@example.test":
            raise ValueError("Unknown fixture identity")
        return number

    @property
    def source_bytes(self) -> int:
        return sum(self.resources[key].stat().st_size for key in self.current.values())


def generate(folder: Path, rows: int, suppliers: int, seed: int, width: int) -> Fixture:
    """Write exact-width supplier lines, plus two disjoint, padded lookup sets."""
    if not 1 <= suppliers <= 20:
        raise ValueError("Choose 1 to 20 suppliers")
    if rows % 20 or rows < 20 * ((suppliers + 1) // 2):
        raise ValueError("Use a multiple of 20 with at least one prior row per supplier")
    if not 128 <= width < 4_000_000:
        raise ValueError("Choose a source width between 128 and 3,999,999 bytes")
    folder.mkdir(parents=True, exist_ok=True)
    total, used, _ = shutil.disk_usage(folder)
    if used + rows * (width + 16) >= total * 0.75:
        raise ValueError("Insufficient disk for fixtures below the 75% watermark")

    current = {f"S{i:02}": f"current{i:02}" for i in range(suppliers)}
    prior = {f"S{i:02}": f"prior{i:02}" for i in range(suppliers)}
    resources = {
        key: folder / f"{key}.jsonl" for key in [*current.values(), *prior.values(), "crm"]
    }
    tag = f"{random.Random(seed).getrandbits(48):012x}"
    with ExitStack() as stack:
        files = {key: stack.enter_context(path.open("xb")) for key, path in resources.items()}
        new = [files[key] for key in current.values()]
        old = [files[key] for key in prior.values()]
        for block in range(rows // 20):
            # 16 new, 2 excluded, 2 lookup-only. Append a within- and a cross-supplier copy.
            keys = [
                f'{{"email":"p{tag}+{block * 20 + number}@example.test"'.encode()
                for number in range(20)
            ]
            for i in (16, 18):
                files["crm"].write(keys[i] + b"}\n")
            for i, item in enumerate((17, 19)):
                old[(2 * block + i) % suppliers].write(keys[item] + b"}\n")
            for pos, item in enumerate((*range(8), 16, 0, *range(8, 16), 17, 1)):
                # Split two suppliers evenly. Give S00 half of a larger skew test.
                supplier = 0
                if pos >= 10 and suppliers > 1:
                    supplier = 1 + (block * 10 + pos - 10) % (suppliers - 1)
                prefix = keys[item] + b',"title":"Engineer","extra":"'
                new[supplier].write(prefix + b"x" * (width - len(prefix) - 3) + b'"}\n')
    return Fixture(rows, resources, current, prior, tag)


@dataclass(frozen=True)
class Expected:
    dispositions: dict[str, int]
    raw: dict[str, int]
    eligible: dict[str, int]
    exclusive: dict[str, int]
    shared: int
    fixture: Fixture
    masks: array

    def verify_output(self, path: Path) -> None:
        """Every expected contact must occur once with its original memberships."""
        remaining = self.masks[:]
        flags = {supplier: 1 << i for i, supplier in enumerate(self.fixture.current)}
        with path.open("rb") as stream:
            for line in stream:
                row = json.loads(line)
                pos = self.fixture.index(row["email"])
                members = row["supplierIds"]
                exclusive = members[0] if len(members) == 1 else None
                if (
                    not members
                    or len(set(members)) != len(members)
                    or remaining[pos] != sum(flags[supplier] for supplier in members)
                    or row["exclusiveTo"] != exclusive
                ):
                    raise ValueError("Incorrect delivery membership or duplicate output")
                remaining[pos] = 0
        if any(remaining):
            raise ValueError("Output missing eligible contacts")


def oracle(data: Fixture) -> Expected:
    """Read actual generated memberships using one 32-bit mask per synthetic email."""
    masks = array("I", [0]) * data.rows
    crm, history = 1 << 20, 1 << 21

    def identities(key: str) -> Iterator[int]:
        with data.resources[key].open("rb") as stream:
            for line in stream:
                email = json.loads(line)["email"]
                yield data.index(email)

    for flag, sources in [(crm, ["crm"]), (history, list(data.prior.values()))]:
        count = 0
        for source in sources:
            for identity in identities(source):
                if masks[identity]:
                    raise ValueError("Lookup sets must be disjoint without duplicates")
                masks[identity] = flag
                count += 1
        if count != data.rows // 10:
            raise ValueError("Invalid lookup row count")

    counts: Counter[str] = Counter()
    raw: Counter[str] = Counter()
    eligible = dict.fromkeys(data.current, 0)
    exclusive = dict.fromkeys(data.current, 0)
    ids = list(data.current)
    for i, (sid, source) in enumerate(data.current.items()):
        flag = 1 << i
        for identity in identities(source):
            raw[sid] += 1
            seen = masks[identity]
            if seen == crm:
                counts["crm"] += 1
            elif seen == history:
                counts["history"] += 1
            elif seen & flag:
                counts["duplicateWithin"] += 1
            else:
                counts["duplicateAcross" if seen else "delivered"] += 1
                eligible[sid] += 1
                masks[identity] |= flag

    if sum(raw.values()) != data.rows:
        raise ValueError("Invalid supplier row count")
    shared = 0
    for index, mask in enumerate(masks):
        if not 0 < mask < crm:
            masks[index] = 0
            continue
        if mask.bit_count() > 1:
            shared += 1
        else:
            exclusive[ids[mask.bit_length() - 1]] += 1
    return Expected(dict(counts), dict(raw), eligible, exclusive, shared, data, masks)
