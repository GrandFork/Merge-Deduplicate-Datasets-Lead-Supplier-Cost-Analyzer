"""Exercise run access with Apify's actual Run model and simulated API calls."""

from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from apify_client import ApifyClientAsync
from apify_client._models import Run

from lead_audit import platform
from tests.test_meter import PaidHost
from tests.test_platform import Host


def live(**changes):
    fields = {
        "id": "run",
        "actId": "analyzer",
        "userId": "user",
        "startedAt": "2026-12-14T17:31:00Z",
        "status": "RUNNING",
        "meta": {"origin": "DEVELOPMENT"},
        "stats": {},
        "options": {"build": "0.0.1", "timeoutSecs": 300, "memoryMbytes": 2048, "diskMbytes": 4096},
        "buildId": "build",
        "defaultDatasetId": "output",
        "defaultKeyValueStoreId": "report",
        "defaultRequestQueueId": "runlock",
    }
    return Run.model_validate({**fields, **changes})


def stub(host, *responses, update=None):
    api = Obj(get=AsyncMock(side_effect=list(responses)), update=AsyncMock(side_effect=update))

    def run(run_id):
        assert run_id == "run"
        return api

    host.run = run
    return api


@pytest.mark.parametrize("initial", [{}, {"generalAccess": "FOLLOW_USER_SETTING"}])
async def test_restrict_inherited_run_then_read_back_before_demo(tmp_path, initial):
    host = Host()
    api = stub(host, live(**initial), live(generalAccess="RESTRICTED"))
    result = await platform.execute(host, host.cfg, {"action": "demo"}, tmp_path)
    api.update.assert_awaited_once_with(general_access="RESTRICTED")
    assert api.get.await_count == 2
    assert result["status"] == "COMPLETE" and result["scanned"] == 11
    assert result["delivered"] == 3 and result["simulated"]
    assert result["charges"]["source-row"] == result["charges"]["new-lead"] == 0


@pytest.mark.parametrize(
    "issue, expected",
    [
        ({"id": "foreign-canary"}, "run ID"),
        ({"actId": "foreign-canary"}, "Actor ID"),
        ({"userId": "foreign-canary"}, "account"),
        ({"defaultDatasetId": "foreign-canary"}, "dataset"),
        ({"defaultKeyValueStoreId": "foreign-canary"}, "key-value store"),
        ({"defaultRequestQueueId": "foreign-canary"}, "queue"),
        ({"status": "ABORTING"}, "RUNNING"),
        ({"generalAccess": "ANYONE_WITH_ID_CAN_READ"}, "General resource access"),
        ({"generalAccess": "ANYONE_WITH_NAME_CAN_READ"}, "General resource access"),
        ({"generalAccess": "foreign-canary"}, "access"),
    ],
)
async def test_refuse_before_mutation_and_explain_the_failed_check(tmp_path, issue, expected):
    host = Host()
    progress = platform._Progress()
    api = stub(host, live(**issue))
    with pytest.raises(ValueError) as caught:
        await platform.execute(
            host, host.cfg, {"datasetId": "incoming"}, tmp_path, progress=progress
        )
    api.update.assert_not_awaited()
    assert not host.storages["incoming"].reads and not host.storages["runlock"].requests
    message = progress.failure(caught.value)
    assert expected in message and "BILLING" not in message and "foreign-canary" not in message


@pytest.mark.parametrize(
    "bad",
    [
        {"userId": "foreign-canary", "generalAccess": "RESTRICTED"},
        {"defaultDatasetId": "foreign-canary", "generalAccess": "RESTRICTED"},
        {"generalAccess": "ANYONE_WITH_ID_CAN_READ"},
        {"generalAccess": "FOLLOW_USER_SETTING"},
        {},
    ],
)
async def test_never_assume_the_update_worked(tmp_path, bad, monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    host = Host()
    api = stub(host, live(), *[live(**bad) for _ in range(12)])
    with pytest.raises(ValueError):
        await platform.execute(host, host.cfg, {"datasetId": "incoming"}, tmp_path)
    assert api.get.await_count >= 2
    api.update.assert_awaited_once_with(general_access="RESTRICTED")
    assert not host.storages["incoming"].reads
    assert not host.storages["output"].rows


async def test_denied_run_update_has_private_actionable_message(tmp_path):
    host = Host()
    api = stub(host, live(), update=PermissionError("foreign-canary"))
    progress = platform._Progress()
    with pytest.raises(ValueError) as caught:
        await platform.execute(host, host.cfg, {"action": "demo"}, tmp_path, progress=progress)
    api.update.assert_awaited_once()
    message = progress.failure(caught.value)
    assert "Restricted" in message and "foreign-canary" not in message
    assert "BILLING" not in message and not host.storages["report"].records


async def test_read_only_retry_while_starting(tmp_path, monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    host = Host()
    api = stub(host, live(status="READY"), live(generalAccess="RESTRICTED"))
    result = await platform.execute(host, host.cfg, {"action": "demo"}, tmp_path)
    assert result["status"] == "COMPLETE"
    api.update.assert_not_awaited()


async def test_pricing_conflict_prevents_run_update(tmp_path):
    host = PaidHost()
    api = stub(host, live())
    with pytest.raises(ValueError):
        await platform.execute(
            host, host.cfg, {"datasetId": "incoming"}, tmp_path, charge=host.charge
        )
    api.update.assert_not_awaited()
    assert not host.calls and not host.storages["incoming"].reads


@pytest.mark.parametrize(
    "access", ["ANYONE_WITH_ID_CAN_READ", "ANYONE_WITH_NAME_CAN_READ", "unknown"]
)
async def test_public_ready_state_never_gets_an_update(tmp_path, monkeypatch, access):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    host = Host()
    api = stub(
        host, live(status="READY", generalAccess=access), live(), live(generalAccess="RESTRICTED")
    )
    with pytest.raises(ValueError):
        await platform.execute(host, host.cfg, {"action": "demo"}, tmp_path)
    api.update.assert_not_awaited()
    assert api.get.await_count == 1


async def test_sdk_requests_only_run_restriction_and_rereads(tmp_path, monkeypatch):
    host = Host()
    client = ApifyClientAsync(max_retries=0)
    run = client.run(host.cfg.actor_run_id)

    def response(access):
        data = live(generalAccess=access).model_dump(mode="json", by_alias=True, exclude_none=True)
        return Obj(json=lambda: {"data": data})

    send = AsyncMock(
        side_effect=[
            response("FOLLOW_USER_SETTING"),
            response("RESTRICTED"),
            response("RESTRICTED"),
        ]
    )
    monkeypatch.setattr(run._http_client, "call", send)
    host.run = lambda key: run
    summary = await platform.execute(host, host.cfg, {"action": "demo"}, tmp_path)
    requests = [call.kwargs for call in send.await_args_list]
    assert [x["method"] for x in requests] == ["GET", "PUT", "GET"]
    assert all(x["url"].endswith("/actor-runs/run") for x in requests)
    assert requests[1]["json"] == {"generalAccess": "RESTRICTED"}
    assert summary["delivered"] == 3


async def test_late_privacy_change_does_not_reapply_the_fix(tmp_path):
    host = PaidHost()
    first = await host.run("run").get()
    second = await host.run("run").get()
    second.general_access = "FOLLOW_USER_SETTING"
    api = stub(host, first, second)
    with pytest.raises(ValueError):
        await platform.execute(
            host,
            host.cfg,
            {"action": "compare", "datasetId": "incoming"},
            tmp_path,
            charge=host.charge,
        )
    api.update.assert_not_awaited()
    assert not host.calls and not host.storages["incoming"].reads
