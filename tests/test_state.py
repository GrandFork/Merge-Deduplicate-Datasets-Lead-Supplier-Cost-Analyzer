import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from lead_audit import state

START = datetime(2026, 1, 1, tzinfo=UTC)
A = "a" * 64
B = "b" * 64


def scope(root: Path, day=0, name="client", account="buyer", entity="contact", group=None):
    return state.Scope.from_raw(
        root,
        {
            "history": {"scope": name, "initialize": True},
            "entity": entity,
            **({"group": group} if group is not None else {}),
        },
        account,
        START + timedelta(days=day),
    )


def key(owner, value="email:ada@example.test"):
    return state.fingerprint(owner.secret, owner.scope.entity, value)


async def test_only_same_scope_suppresses(tmp_path):
    s = scope(tmp_path)
    c = await state.claim(s, "op", "batch", "digest")
    assert key(c) != key(c, "linkedin:ada@example.test")
    assert key(c) != state.fingerprint(c.secret, "company", "email:ada@example.test")
    assert await state.commit(c, [state.Delta(key(c), A, "new")], {"operationId": "op"}) == 1
    for alt in [
        scope(tmp_path, name="other"),
        scope(tmp_path, account="other"),
        scope(tmp_path, entity="location"),
        scope(tmp_path, group={"id": "team"}),
        s,
    ]:
        other = await state.claim(alt, "op2", "batch2", "digest")
        view = await state.load_history(other)
        assert view.lookup(key(other)) == (state.Hit(A, False) if alt == s else None)
        view.close()
        await state.release(other)
    for file in tmp_path.rglob("*"):
        if file.is_file():
            assert b"ada@example.test" not in file.read_bytes()
            assert "client" not in file.name
    assert (s.path.stat().st_mode & 0o077) == 0


async def test_alias_expiry_and_collision(tmp_path):
    c = await state.claim(scope(tmp_path), "op", "one", "d")
    first, second, learned = (key(c, s) for s in ("email:a", "email:b", "linkedin:a"))
    await state.commit(c, [state.Delta(first, A, "new")], {})
    c = await state.claim(scope(tmp_path, 1), "op2", "two", "d")
    await state.commit(c, [state.Delta(learned, A, "learn"), state.Delta(second, B, "new")], {})
    c = await state.claim(scope(tmp_path, 179), "op3", "three", "d")
    view = await state.load_history(c)
    assert view.lookup(first) == view.lookup(learned) == state.Hit(A, False)
    assert view.lookup(second) == state.Hit(B, False)
    await state.commit(
        c, [state.Delta(first, A, "collision"), state.Delta(second, B, "collision")], {}
    )
    # Later writes cannot change the pre-batch view.
    assert view.lookup(second) == state.Hit(B, False)
    view.close()
    c = await state.claim(scope(tmp_path, 180), "op4", "four", "d")
    view = await state.load_history(c)
    assert view.lookup(first) is None and view.lookup(learned) is None
    assert view.lookup(second) == state.Hit(B, True)
    view.close()
    with pytest.raises(ValueError):
        await state.commit(c, [state.Delta(first, B, "learn")], {})
    await state.release(c)


async def test_absent_or_damaged_history_blocks_delivery(tmp_path):
    s = scope(tmp_path)
    with pytest.raises(ValueError):
        await state.ensure(replace(s, initialize=False))
    await state.ensure(s)
    with pytest.raises(ValueError):
        await state.ensure(replace(s, version="future"))
    c = await state.claim(s, "op")
    await state.commit(c, [state.Delta(key(c), A, "new")], {})
    s.path.chmod(0)
    with pytest.raises(ValueError):
        await state.claim(s, "op2")
    s.path.chmod(0o700)
    chunk = next(s.path.glob("*.chunk"))
    chunk.write_bytes(b"x")
    with pytest.raises(ValueError):
        await state.load_history(await state.claim(s, "op2"))
    (s.path / "manifest").unlink()
    with pytest.raises(ValueError):
        await state.ensure(s)


async def test_race_and_restart(tmp_path):
    s = scope(tmp_path)
    barrier = Barrier(2)

    def compete(id):
        barrier.wait()
        try:
            return asyncio.run(state.claim(s, id, "b", "d"))
        except ValueError:
            return None

    with ThreadPoolExecutor(2) as pool:
        owners = [c for c in pool.map(compete, ("one", "two")) if c]
    assert len(owners) == 1
    c = owners[0]
    with pytest.raises(ValueError):
        await state.claim(scope(tmp_path, 365), "other", "b", "d", resume=True)
    with pytest.raises(ValueError):
        await state.claim(s, c.operation_id, "b", "wrong", resume=True)
    recovered = await state.claim(s, c.operation_id, "b", "d", resume=True)
    recovered.check()
    with pytest.raises(ValueError):
        c.check()
    with pytest.raises(ValueError):
        await state.commit(c, [], {})
    assert await state.commit(recovered, [], {"runId": "run1"}) == 1
    with pytest.raises(ValueError):
        await state.commit(recovered, [], {})
    with pytest.raises(ValueError):
        await state.claim(s, "next", "b", "d")
    assert await state.replay(s, "b", "d") == {"batchId": "b", "runId": "run1", "generation": 1}
    with pytest.raises(ValueError):
        await state.replay(s, "b", "changed")


async def test_purge_sweeps_and_reset_requires_exact_confirmation(tmp_path):
    s = scope(tmp_path)
    c = await state.claim(s, "o", "b", "d")
    with pytest.raises(ValueError):
        await state.purge(s, START, "client")
    await state.commit(c, [state.Delta(key(c), A, "new")], {})
    with pytest.raises(ValueError):
        await state.purge(s, START, "other")
    assert (await state.purge(s, START + timedelta(days=179)))["aliases"] == 0
    assert (await state.purge(s, START + timedelta(days=180)))["aliases"] == 1
    assert not list(s.path.glob("*.chunk"))
    assert await state.replay(s, "b", "d") is None
    await state.purge(s, START, "client")
    with pytest.raises(ValueError):
        await state.ensure(replace(s, initialize=False))


async def test_large_delta_stream_corrupt_chunk_and_previous_manifest(tmp_path):
    s = scope(tmp_path)
    c = await state.claim(s, "op1")

    def rows():
        for i in range(52000):
            digest = key(c, f"email:{i}@example.test")
            yield state.Delta(digest, digest, "new")

    await state.commit(c, rows(), {})
    chunks = list(s.path.glob("*.chunk"))
    assert len(chunks) >= 2 and max(p.stat().st_size for p in chunks) <= 4_000_000
    c = await state.claim(s, "op2")
    view = await state.load_history(c)
    for i in [0, 51999]:
        digest = key(c, f"email:{i}@example.test")
        assert view.lookup(digest) == state.Hit(digest, False)
    view.close()
    await state.release(c)


async def test_refuse_third_contact_key(tmp_path):
    s = scope(tmp_path)
    c = await state.claim(s, "op")
    first, profile, replacement = (key(c, k) for k in ("email:a", "linkedin:old", "linkedin:other"))
    await state.commit(c, [state.Delta(first, A, "new"), state.Delta(profile, A, "new")], {})
    c = await state.claim(s, "next")
    view = await state.load_history(c)
    assert view.alias_count(A) == 2
    assert view.alias_count(B) == 0
    view.close()
    with pytest.raises(ValueError):
        await state.commit(c, [state.Delta(replacement, A, "learn")], {})
    c.check()
    await state.release(c)


async def test_staging_check_detects_corrupt_history_without_delivery_claim(tmp_path):
    s = scope(tmp_path)
    c = await state.claim(s, "op")
    await state.commit(c, [state.Delta(key(c), A, "new")], {})
    next(s.path.glob("*.chunk")).write_bytes(b"corrupt")
    with pytest.raises(ValueError):
        await state.ensure(s)


async def test_watermark_before_commit_keeps_recoverable_generation(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from lead_audit import index

    s = scope(tmp_path)
    c = await state.claim(s, "op", "batch", "d")
    changes = [state.Delta(key(c), A, "new")]
    with monkeypatch.context() as patch:
        patch.setattr(index, "disk_usage", lambda path: SimpleNamespace(used=75, total=100))
        with pytest.raises(ValueError):
            await state.commit(c, changes, {})
    c.check()
    assert await state.replay(s, "batch", "d") is None
    assert await state.commit(c, changes, {}) == 1


@pytest.mark.parametrize("group", [{}, {"id": ""}, [], {"id": 42}, "invalid"])
def test_invalid_group_never_resolves_to_direct_scope(tmp_path, group):
    with pytest.raises(ValueError):
        scope(tmp_path, group=group)


async def test_retry_window_outlasts_short_history_retention(tmp_path):
    s = replace(scope(tmp_path), retention_days=1)
    c = await state.claim(s, "op", "batch", "digest")
    await state.commit(c, [state.Delta(key(c), A, "new")], {})
    s = replace(s, now=START + timedelta(days=1))
    assert await state.purge(s, s.now) == {"aliases": 1, "receipts": 0}
    assert await state.replay(s, "batch", "digest") == {"batchId": "batch", "generation": 1}
