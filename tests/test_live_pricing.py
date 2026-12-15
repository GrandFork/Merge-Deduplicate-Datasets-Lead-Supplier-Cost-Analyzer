"""Run the same PPE checks on Apify SDK objects and raw buyer evidence."""

from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from lead_audit.meter import RunCheckFailed, secure_current_run
from lead_audit.platform import _Progress
from tests.test_hosted_pilot import ACTOR, BUILD, FIRST, sample
from tests.test_meter import RATES, PaidHost, open_meter
from tools import hosted_pilot


@pytest.mark.parametrize("source", ["configuration", "run", "both"])
@pytest.mark.parametrize("missing", [True, False], ids=["absent", "null"])
async def test_optional_platform_charge_flag(source, missing, caplog):
    prices = deepcopy(RATES)
    if missing:
        del prices["isPPEPlatformUsagePaidByUser"]
    else:
        prices["isPPEPlatformUsagePaidByUser"] = None
    host = PaidHost(rates=RATES if source == "run" else prices)
    run = await host.run(host.cfg.actor_run_id).get()
    run.pricing_info = PaidHost(
        rates=RATES if source == "configuration" else prices
    ).cfg.actor_pricing_info
    api = AsyncMock()
    api.get.return_value = run
    with caplog.at_level("INFO"):
        await secure_current_run(api, host.cfg)
    assert "platform" in caplog.text and source in caplog.text
    await open_meter(host)
    assert not host.calls


@pytest.mark.parametrize("source", ["configuration", "run"])
@pytest.mark.parametrize("key", ["isPPEPlatformUsagePaidByUser", "isPpePlatformUsagePaidByUser"])
async def test_platform_usage_contradictions_stop_both_sources(source, key):
    prices = {**RATES, key: True}
    host = PaidHost(rates=prices if source == "configuration" else RATES)
    run = await host.run(host.cfg.actor_run_id).get()
    run.pricing_info = PaidHost(rates=prices if source == "run" else RATES).cfg.actor_pricing_info
    api = AsyncMock()
    api.get.return_value = run
    with pytest.raises(RunCheckFailed, match="platform"):
        await secure_current_run(api, host.cfg)
    assert not host.calls


@pytest.mark.parametrize("problem", ["primary", "events", "price", "tier", "one-time", "model"])
async def test_diagnostic_names_the_check_without_input_values(problem):
    host = PaidHost()
    data = await host.run(host.cfg.actor_run_id).get()
    info = data.pricing_info.model_copy(deep=True)
    data.pricing_info = info
    events = info.pricing_per_event.actor_charge_events
    events["new-lead"].event_title = "never-display-this"
    if problem == "primary":
        events["new-lead"].is_primary_event = None
    if problem == "events":
        events["never-display-this"] = events["source-row"]
    if problem == "price":
        events["new-lead"].event_price_usd = 0.03
    if problem == "tier":
        events["source-row"].event_tiered_pricing_usd = {}
    if problem == "one-time":
        events["source-row"].is_one_time_event = True
    if problem == "model":
        data.pricing_info = None
    api = AsyncMock()
    api.get.return_value = data
    with pytest.raises(RunCheckFailed) as caught:
        await secure_current_run(api, host.cfg)
    message = _Progress(step="checking live run identity and pricing").failure(caught.value)
    assert problem in message and "never-display-this" not in message
    assert not host.calls


@pytest.mark.parametrize("missing", [True, False], ids=["absent", "null"])
def test_nullable_flag_in_buyer_evidence(missing):
    record = sample()
    info = record["run"]["pricingInfo"]
    if missing:
        del info["isPPEPlatformUsagePaidByUser"]
    else:
        info["isPPEPlatformUsagePaidByUser"] = None
    hosted_pilot.verify(record, FIRST, ACTOR, BUILD, "alpha", buyer=True)
    info["isPpePlatformUsagePaidByUser"] = True
    with pytest.raises(ValueError):
        hosted_pilot.verify(record, FIRST, ACTOR, BUILD, "alpha", buyer=True)
