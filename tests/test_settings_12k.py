"""HESS-HY-S-12K-S (model 29) settings polling, using the Home Assistant test harness."""
from datetime import timedelta
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component.common")

from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

import custom_components.hanchuess as hanchuess
from custom_components.hanchuess import models
from custom_components.hanchuess.const import DOMAIN
from custom_components.hanchuess.coordinator import HanchuessSettingsCoordinator
from custom_components.hanchuess.sensor import HanchuessReadOnlySettingSensor
from custom_components.hanchuess.settings_12k import (
    PLATFORM_SETTING_KEYS,
    SETTING_SENSORS,
    is_12k_s,
)


def _captured(name):
    """The data of a reply captured from a HESS-HY-S-12K-S, with placeholder identifiers."""
    path = Path(__file__).parent / "fixtures" / "model29" / f"{name}.json"
    return json.loads(path.read_text(encoding="utf-8"))["data"]


def _entry(hass, **options):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"sn": "SN1", "token": "tok", "stationId": "ST1", "battery_serials": []},
        options=options,
        unique_id="SN1",
    )
    entry.add_to_hass(hass)
    return entry


def _coordinator(hass, replies, **options):
    client = MagicMock()
    client.async_platform_iot_get = AsyncMock(side_effect=replies)
    return HanchuessSettingsCoordinator(hass, _entry(hass, **options), client), client


async def _next_poll(hass, seconds):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds + 1))
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_a_failed_read_keeps_the_last_values(hass):
    settings, _ = _coordinator(hass, [{"chgSocLmt": "98", "workMode": "3"}, {}])
    await settings.async_refresh()
    read_at = settings.last_read
    assert read_at is not None
    await settings.async_refresh()
    assert settings.last_update_success is True
    assert settings.data == {"chgSocLmt": "98", "workMode": "3"}
    assert settings.last_read == read_at


async def test_settings_are_polled_and_recover_from_a_failed_first_read(hass):
    settings, client = _coordinator(
        hass, [{}, {"chgSocLmt": "98"}, {"chgSocLmt": "90"}], schedule_interval=120
    )
    await settings.async_refresh()
    assert settings.last_update_success is False
    remove = settings.async_add_listener(lambda: None)
    await _next_poll(hass, 120)
    assert settings.data == {"chgSocLmt": "98"}
    # Changed in the Hanchu app: the next poll picks it up.
    await _next_poll(hass, 240)
    assert settings.data == {"chgSocLmt": "90"}
    client.async_platform_iot_get.assert_awaited_with(
        "SN1", "2", PLATFORM_SETTING_KEYS, language="en"
    )
    remove()
    await settings.async_shutdown()


def _client(status, settings):
    client = MagicMock()
    client.token = "tok"
    client.should_refresh_token.return_value = False
    client.async_get_device_status = AsyncMock(return_value=status)
    client.async_get_device_statistics = AsyncMock(return_value={"load": 1})
    client.async_get_menu = AsyncMock(return_value={"code": 200, "data": {}})
    client.async_iot_get = AsyncMock(return_value={})
    client.async_platform_iot_get = AsyncMock(return_value=settings)
    client.async_get_station_detail = AsyncMock(
        return_value={"success": True, "data": {"bmsList": []}}
    )
    return client


async def _setup(hass, entry, client):
    hass.data.setdefault(DOMAIN, {})["_client"] = client
    with patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()):
        assert await hanchuess.async_setup_entry(hass, entry) is True


@pytest.mark.parametrize("reply", [{"workMode": "3"}, {}])
async def test_setup_uses_the_settings_poll_even_if_the_first_read_fails(hass, reply):
    entry = _entry(hass)
    client = _client({"devStatus": 1, "devModel": "29"}, reply)
    await _setup(hass, entry, client)
    assert entry.data["dev_model"] == 29
    assert entry.runtime_data.schedule is None
    assert entry.runtime_data.strategy is None
    assert entry.runtime_data.settings.update_interval == timedelta(seconds=300)
    assert (entry.runtime_data.settings.data or {}) == reply
    client.async_iot_get.assert_not_awaited()


async def test_setup_remembers_model_29_when_the_status_leaves_it_out(hass):
    entry = _entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "dev_model": 29})
    client = _client({"devStatus": 1}, {"workMode": "3"})
    await _setup(hass, entry, client)
    assert is_12k_s(entry)
    client.async_iot_get.assert_not_awaited()


async def test_captured_replies_fill_every_setting_sensor(hass):
    settings = _captured("settings")
    assert set(settings) == set(PLATFORM_SETTING_KEYS)
    entry = _entry(hass)
    await _setup(hass, entry, _client(_captured("device_status"), settings))
    assert is_12k_s(entry)
    coordinator = entry.runtime_data.settings
    values = {
        key: HanchuessReadOnlySettingSensor(coordinator, entry, key, config).native_value
        for key, config in SETTING_SENSORS.items()
    }
    assert [key for key, value in values.items() if value is None] == []
    assert values["workMode"] == "Limit power to home load"
    assert values["timePeriod1StopChargingEnergySource"] == "Grid charging"
    assert values["batDischgManagement"] == "Battery to home load"
    assert values["pvChargingPriority"] == "First to Load"
    assert values["gridCharging"] == "Off"
    assert values["chgSocLmt"] == 98
    assert values["startChgTime1"] == "00:00"
    assert values["timePeriod1StopChargingV"] == 57.6
    assert values["timePeriod1MaxDisChgPwr"] == 12000


@pytest.mark.parametrize("codes, uses_own_settings", [({29}, False), ({28, 29}, True)])
async def test_another_model_is_added_by_its_code_alone(hass, monkeypatch, codes, uses_own_settings):
    monkeypatch.setattr(models, "MODELS_LIKE_12K_S", frozenset(codes))
    entry = _entry(hass)
    client = _client({"devStatus": 1, "devModel": "28"}, {"workMode": "3"})
    await _setup(hass, entry, client)
    assert is_12k_s(entry) is uses_own_settings
    assert (entry.runtime_data.settings is not None) is uses_own_settings
    assert (entry.runtime_data.strategy is None) is uses_own_settings
    assert client.async_platform_iot_get.await_count == uses_own_settings
    assert client.async_iot_get.called is not uses_own_settings
    assert ("dev_model" in entry.data) is uses_own_settings


async def _full_setup_then_poll(hass, late_code):
    """Set the entry up for real without a devModel, then poll with one."""
    for dep in ("http", "websocket_api", "frontend"):
        hass.config.components.add(dep)
    entry = _entry(hass)
    client = _client({"devStatus": 1}, {"workMode": "3"})
    client.async_get_station_history = AsyncMock(return_value={})
    hanchuess.HanchuessApiClient.return_value = client
    client.async_get_strategy = AsyncMock(return_value={})
    client.async_device_control = AsyncMock(return_value={"success": True})
    client.async_fast_charge_discharge = AsyncMock(return_value={"success": True})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not is_12k_s(entry)
    before = entry.runtime_data
    status = client.async_get_device_status.return_value = {"devStatus": 1, "devModel": late_code}
    before.realtime.async_set_updated_data(status)
    await hass.async_block_till_done()
    return entry, client, before


async def _write(hass):
    await hass.services.async_call(
        DOMAIN, "device_control",
        {"sn": "SN1", "dev_type": "2", "value": {"WORK_MODE_CMB": 1}}, blocking=True,
    )
    await hass.services.async_call(
        DOMAIN, "fast_charge", {"sn": "SN1", "act": 1, "duration": 600}, blocking=True
    )


@pytest.fixture
def full_setup(enable_custom_integrations):
    with patch.object(hanchuess, "_async_register_card_resource", AsyncMock()), patch.object(
        hanchuess, "HanchuessApiClient"
    ) as client_cls:
        yield client_cls


async def test_model_29_identified_after_setup_reloads_and_blocks_writes(hass, full_setup):
    with patch.object(
        hass.config_entries, "async_schedule_reload",
        wraps=hass.config_entries.async_schedule_reload,
    ) as reload:
        entry, client, before = await _full_setup_then_poll(hass, "29")
    reload.assert_called_once_with(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is not before
    assert is_12k_s(entry)
    assert entry.runtime_data.settings.data == {"workMode": "3"}
    await _write(hass)
    client.async_device_control.assert_not_awaited()
    client.async_fast_charge_discharge.assert_not_awaited()
    # It still reloads and unloads normally afterwards.
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_an_added_model_identified_after_setup_reloads_too(hass, full_setup, monkeypatch):
    monkeypatch.setattr(models, "MODELS_LIKE_12K_S", frozenset({28, 29}))
    entry, client, before = await _full_setup_then_poll(hass, "28")
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is not before
    assert entry.runtime_data.settings.data == {"workMode": "3"}
    await _write(hass)
    client.async_device_control.assert_not_awaited()
    client.async_fast_charge_discharge.assert_not_awaited()
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_reload_that_has_not_happened_yet_is_not_requested_again(hass):
    entry = _entry(hass)
    await _setup(hass, entry, _client({"devStatus": 1}, {}))
    realtime = entry.runtime_data.realtime
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        realtime.async_set_updated_data({"devModel": "29"})
        realtime.async_set_updated_data({"devModel": "29"})
    reload.assert_called_once_with(entry.entry_id)
    # The generic writes are already blocked, whatever happens to the reload.
    assert is_12k_s(entry)
    await realtime.async_shutdown()


@pytest.mark.parametrize("late_code", ["4", "99", None])
async def test_other_models_are_not_reloaded_when_identified_late(hass, full_setup, late_code):
    entry, client, before = await _full_setup_then_poll(hass, late_code)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is before
    assert "dev_model" not in entry.data
    await _write(hass)
    client.async_device_control.assert_awaited_once()
    client.async_fast_charge_discharge.assert_awaited_once()
    assert await hass.config_entries.async_unload(entry.entry_id)
