"""Hanchuess Home Assistant integration."""
import logging
import json
import os
import asyncio
from dataclasses import dataclass
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.components import persistent_notification, websocket_api
from homeassistant.exceptions import ConfigEntryNotReady
import homeassistant.helpers.device_registry as dr
import homeassistant.helpers.entity_registry as er
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.service import async_register_admin_service
from .const import (
    DOMAIN,
    PLATFORMS,
    BASE_URL,
    BATTERY_ONLY_PLATFORMS,
    MODE_BATTERY_ONLY,
)
from .settings_12k import PLATFORM_SETTING_KEYS, is_12k_s
from .api import HanchuessApiClient
from .battery import battery_dev_ids, merge_battery_serials, station_summary
from .models import (
    DEFAULT_MODEL_NAME,
    InverterModel,
    apply_model_power_limits,
    is_like_12k_s,
    lookup_inverter_model,
)
from .coordinator import (
    HanchuessRealtimeCoordinator,
    HanchuessStatisticsCoordinator,
    HanchuessBatteryCoordinator,
    HanchuessScheduleCoordinator,
    HanchuessBatteryEnergyCoordinator,
    HanchuessHistoryCoordinator,
    HanchuessStrategyCoordinator,
    energy_store_key,
    HanchuessSettingsCoordinator,
)
from .staging import SettingsStagingBuffer
from .strategy_entity import card_entity_keys

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

SERVICE_DEVICE_CONTROL = "device_control"
SERVICE_SCHEMA = vol.Schema({
    vol.Required("sn"): cv.string,
    vol.Required("dev_type"): cv.string,
    vol.Required("value"): dict,
})

# The card is served from the integration's own path. It used to live under
# /hacsfiles/hanchuess, but /hacsfiles belongs to HACS - which Home Assistant
# 2026.11 replaced with the built-in Marketplace - so that URL stopped serving
# the card. The version query makes browsers fetch the new file after updates.
CARD_URL_BASE = "/hanchuess_card"
CARD_FILE = "hanchuess-energy-card.js"
LEGACY_CARD_URL_BASE = "/hacsfiles/hanchuess"


def _manifest_version() -> str:
    try:
        with open(os.path.join(os.path.dirname(__file__), "manifest.json"), encoding="utf-8") as fh:
            return json.load(fh).get("version", "0")
    except (OSError, ValueError):
        return "0"


def _card_url(card_file: str) -> str:
    return f"{CARD_URL_BASE}/{card_file}?v={_manifest_version()}"


CARD_URL = _card_url(CARD_FILE)

# Weather Optimize and Octopus cards (issue #74). Both import
# hanchuess-strategy-common.js from the same folder, which is not a resource.
WEATHER_CARD_FILE = "hanchuess-weather-card.js"
OCTOPUS_CARD_FILE = "hanchuess-octopus-card.js"
CARD_FILES = (CARD_FILE, WEATHER_CARD_FILE, OCTOPUS_CARD_FILE)
CARD_URLS = {card_file: _card_url(card_file) for card_file in CARD_FILES}


@dataclass
class HanchuessData:
    """Data stored on a config entry's runtime_data for the lifetime of its setup."""

    # None for a battery-only station (Hanchu batteries, third-party inverter).
    realtime: HanchuessRealtimeCoordinator | None
    statistics: HanchuessStatisticsCoordinator | None
    battery: HanchuessBatteryCoordinator | None
    number_limits: dict
    startup_values: dict
    staging: SettingsStagingBuffer
    control_registry: dict  # control_key -> entity, populated by async_added_to_hass
    # Parent device for the batteries: the inverter, or for a battery-only
    # station the station device.
    inverter_device_id: str
    # Resolved from getDeviceStatus devModel; None if missing or unknown.
    inverter_model: InverterModel | None = None
    # Inverter's own slots/work mode/SOC limits, for the Inverter Status sensor.
    schedule: HanchuessScheduleCoordinator | None = None
    battery_only: bool = False
    # Per-battery charge/discharge energy from the minute samples.
    energy: HanchuessBatteryEnergyCoordinator | None = None
    history: HanchuessHistoryCoordinator | None = None
    # Redacted outline of the station (battery-only), for diagnostics.
    station_summary: dict | None = None
    # Weather Optimize and Octopus strategy records and their staging.
    strategy: HanchuessStrategyCoordinator | None = None
    # HESS-HY-S-12K-S settings, which have their own schema; None elsewhere.
    settings: HanchuessSettingsCoordinator | None = None


def is_battery_only(entry) -> bool:
    return entry.data.get("mode") == MODE_BATTERY_ONLY


def _note_written(entry, values: dict) -> None:
    """Tell the schedule coordinator about settings written successfully."""
    data = getattr(entry, "runtime_data", None)
    schedule = getattr(data, "schedule", None) if data is not None else None
    if schedule is not None:
        schedule.note_written(values)


type HanchuessConfigEntry = ConfigEntry[HanchuessData]


def _iter_entry_runtime_data(hass: HomeAssistant):
    """Yield (entry, runtime_data) for every Hanchuess entry that has finished setup."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        data = getattr(entry, "runtime_data", None)
        if data is not None:
            yield entry, data


def _find_realtime_coordinator(hass: HomeAssistant, sn: str | None = None):
    """Return the realtime coordinator for `sn`, or the first configured one if sn is None."""
    for entry, data in _iter_entry_runtime_data(hass):
        if data.realtime is None:
            continue
        if sn is None or entry.data.get("sn") == sn:
            return data.realtime
    return None


def _find_entry(hass: HomeAssistant, sn: str | None = None):
    """Return the config entry for `sn`, or the first one if sn is None."""
    for entry, _data in _iter_entry_runtime_data(hass):
        if is_battery_only(entry):
            continue
        if sn is None or entry.data.get("sn") == sn:
            return entry
    return None


def _resolve_inverter_model(hass, entry, dev_model):
    """Identify the model from the status ``devModel``.

    A status response without a usable ``devModel`` must not make a known
    HESS-HY-S-12K-S look unrecognised (that would re-enable the generic write
    paths), so a 12K-S identified earlier is remembered in the config entry
    and used when the code is missing or unknown.
    """
    remembered = entry.data.get("dev_model")
    model = lookup_inverter_model(dev_model) or lookup_inverter_model(remembered)
    if is_like_12k_s(model) and remembered != model.code:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "dev_model": model.code}
        )
    return model


def _reload_when_12k_identified(hass, entry, coordinator) -> None:
    """Reload once if an inverter set up without a known model is a 12K-S after all.

    Without this, a first status response that omits ``devModel`` would leave the
    generic controls in place until the next restart.
    """

    reloading = False

    @callback
    def _check() -> None:
        nonlocal reloading
        if reloading:
            return
        dev_model = (coordinator.data or {}).get("devModel")
        model = _resolve_inverter_model(hass, entry, dev_model)
        if is_like_12k_s(model):
            reloading = True
            hass.config_entries.async_schedule_reload(entry.entry_id)

    # Unloading removes the listener. Removing it twice makes the unload fail.
    entry.async_on_unload(coordinator.async_add_listener(_check))


async def async_flush_staged(hass: HomeAssistant, entry) -> bool:
    """Flush all staged settings for ``entry`` to the device in one iotSet call.

    Returns True on success, False on failure.  On double failure a persistent
    notification is created and the buffer is left intact so the user can retry.
    """
    if is_12k_s(entry):
        _LOGGER.error(
            "[HANCHUESS] Generic settings writes are disabled for this inverter model"
        )
        try:
            persistent_notification.async_create(
                hass,
                title="Hanchuess — Settings Write Blocked",
                message=(
                    "Generic settings writes are disabled for this inverter model. "
                    "It has its own settings, which are shown read-only."
                ),
                notification_id=f"hanchuess_write_blocked_{entry.data['sn']}",
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("[HANCHUESS] Could not create write-block notification: %s", err)
        return False

    staging = entry.runtime_data.staging
    snapshot = staging.snapshot()
    if not snapshot:
        _LOGGER.debug("[HANCHUESS] async_flush_staged: nothing staged, skipping")
        return True

    inverter_serial_number = entry.data["sn"]
    client = entry.runtime_data.realtime.client
    _LOGGER.info(
        "[HANCHUESS] Flushing %d staged setting(s) for %s: %s",
        len(snapshot),
        inverter_serial_number,
        list(snapshot.keys()),
    )

    result = await client.async_device_control(inverter_serial_number, "2", snapshot)
    if result.get("success"):
        staging.discard_written(snapshot)
        _note_written(entry, snapshot)
        _LOGGER.info("[HANCHUESS] Write Settings succeeded for %s", inverter_serial_number)
        return True

    # First attempt failed — wait 5 s and retry once.
    _LOGGER.warning(
        "[HANCHUESS] Write Settings first attempt failed (%s), retrying in 5 s…",
        result.get("msg"),
    )
    import asyncio as _asyncio
    await _asyncio.sleep(5)
    result = await client.async_device_control(inverter_serial_number, "2", snapshot)
    if result.get("success"):
        staging.discard_written(snapshot)
        _note_written(entry, snapshot)
        _LOGGER.info("[HANCHUESS] Write Settings retry succeeded for %s", inverter_serial_number)
        return True

    # Both attempts failed — notify the user and leave the buffer intact.
    _LOGGER.error(
        "[HANCHUESS] Write Settings failed after retry for %s: %s",
        inverter_serial_number,
        result.get("msg"),
    )
    try:
        persistent_notification.async_create(
            hass,
            title="Hanchuess — Write Settings Failed",
            message=(
                f"Could not write settings to inverter **{inverter_serial_number}** after two attempts.\n\n"
                f"Pending keys: `{', '.join(snapshot.keys())}`\n\n"
                f"Error: {result.get('msg', 'Unknown error')}\n\n"
                "The changes are still staged — press **Write Settings** again to retry."
            ),
            notification_id=f"hanchuess_write_failed_{inverter_serial_number}",
        )
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("[HANCHUESS] Could not create persistent notification: %s", err)
    return False


async def async_device_control_service(hass: HomeAssistant, call: ServiceCall) -> dict:
    """Handle the `hanchuess.device_control` service call.

    Returns {"success": bool, "message": str} so automations can inspect the
    outcome via `response_variable`.
    """
    inverter_serial_number = call.data["sn"]
    dev_type = call.data["dev_type"]
    value = call.data["value"]
    _LOGGER.info(
        "[HANCHUESS] service device_control: %s %s",
        inverter_serial_number,
        value,
    )
    coordinator = _find_realtime_coordinator(hass, inverter_serial_number)
    if not coordinator:
        message = f"Device {inverter_serial_number} not found"
        _LOGGER.error("[HANCHUESS] device_control: %s", message)
        return {"success": False, "message": message}

    entry = _find_entry(hass, inverter_serial_number)
    # Blocked on the target's model alone: a caller-supplied dev_type must never
    # decide whether the generic /app/ha/iotSet path is reachable.
    if is_12k_s(entry):
        message = (
            "Generic settings writes are disabled for this inverter model: it uses "
            "different settings, which are shown read-only."
        )
        _LOGGER.error("[HANCHUESS] device_control blocked: %s", message)
        return {"success": False, "message": message}

    result = await coordinator.client.async_device_control(
        inverter_serial_number, dev_type, value
    )
    if result.get("success"):
        entry = _find_entry(hass, inverter_serial_number)
        if entry is not None:
            from .button import apply_iot_values

            apply_iot_values(entry, value)
            entry.runtime_data.staging.discard(value.keys())
            _note_written(entry, value)
        else:
            _LOGGER.warning(
                "[HANCHUESS] device_control: no config entry found for %s, "
                "skipping control entity sync",
                inverter_serial_number,
            )
        return {"success": True, "message": "OK"}

    message = result.get("msg", "Unknown error")
    _LOGGER.error("[HANCHUESS] device_control failed: %s", message)
    return {"success": False, "message": message}


async def _async_initial_refresh(coordinator, entry: ConfigEntry) -> None:
    """Run the first coordinator refresh in a state-safe way.

    Home Assistant requires async_config_entry_first_refresh() to be called only
    while the entry is SETUP_IN_PROGRESS. Some test setups call async_setup_entry
    directly with NOT_LOADED entries, so fall back to async_refresh() there.
    """
    if entry.state is ConfigEntryState.SETUP_IN_PROGRESS:
        await coordinator.async_config_entry_first_refresh()
        return

    await coordinator.async_refresh()
    if not coordinator.last_update_success:
        raise ConfigEntryNotReady(
            f"Initial coordinator refresh failed for {coordinator.name}"
        )


async def _resolve_station_id(
    hass: HomeAssistant,
    entry: ConfigEntry,
    client: HanchuessApiClient,
    device_status: dict | None = None,
) -> str | None:
    """Return the stored station ID, backfilling it from device status if needed.
    resolve_station_id(...) checks entry.data["stationId"]. If it already exists, it returns it immediately.
    If missing, it uses a provided device_status payload (when available) or calls
    client.async_get_device_status(sn, language), pulls stationId from the response,
    writes it back into the config entry (async_update_entry), and returns it (or None if unavailable).
    """
    station_id = entry.data.get("stationId")
    if station_id:
        return station_id

    if device_status is None:
        language = hass.config.language or "en"
        device_status = await client.async_get_device_status(entry.data["sn"], language)
    station_id = device_status.get("stationId") if device_status else None
    if station_id:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, "stationId": station_id},
        )
    return station_id


async def _refresh_battery_serials(
    hass: HomeAssistant,
    entry: ConfigEntry,
    client: HanchuessApiClient,
    station_id: str | None,
) -> tuple[list[str], dict | None]:
    """Refresh stored battery serials from the latest station detail.

    Returns the serials and the station detail (or None if not fetched).
    refresh_battery_serials(...) starts from stored battery_serials. If there is no station_id, it returns
    existing serials unchanged. Otherwise, it fetches station detail, merges discovered battery serials
    with existing ones via merge_battery_serials, and if the merged list is changed, it updates all Hanchu
    entries that share that same stationId so they all store the same battery_serials. It finally returns
    the merged serial list."""
    existing_serials = entry.data.get("battery_serials", [])
    if not station_id:
        return existing_serials, None

    language = hass.config.language or "en"
    station_detail = await client.async_get_station_detail(station_id, language)
    merged_serials = merge_battery_serials(existing_serials, station_detail)
    if merged_serials != existing_serials:
        for other_entry in hass.config_entries.async_entries(DOMAIN):
            if other_entry.data.get("stationId") == station_id:
                hass.config_entries.async_update_entry(
                    other_entry,
                    data={**other_entry.data, "battery_serials": merged_serials},
                )
    return merged_serials, station_detail


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    hass.data.setdefault(DOMAIN, {})

    from homeassistant.components.http import StaticPathConfig

    www = os.path.join(os.path.dirname(__file__), "www")
    try:
        await hass.http.async_register_static_paths(
            [StaticPathConfig(CARD_URL_BASE, www, cache_headers=False)]
        )
    except Exception:
        _LOGGER.warning("[HANCHUESS] Static path registration failed")
    try:
        # Old URL, kept for dashboards whose resources are managed in YAML.
        # Best effort: on 2026.11+ the Marketplace may own /hacsfiles.
        await hass.http.async_register_static_paths(
            [StaticPathConfig(LEGACY_CARD_URL_BASE, www, cache_headers=False)]
        )
    except Exception:
        _LOGGER.debug("[HANCHUESS] Legacy /hacsfiles card path not registered")

    websocket_api.async_register_command(hass, ws_iot_get)
    websocket_api.async_register_command(hass, ws_iot_set)
    websocket_api.async_register_command(hass, ws_fast_charge)
    websocket_api.async_register_command(hass, ws_clear_staging)
    websocket_api.async_register_command(hass, ws_strategy_entities)

    async def handle_device_control(call: ServiceCall):
        return await async_device_control_service(hass, call)

    # Admin-only: forwards caller-chosen keys and values straight to the
    # inverter's iotSet. Automations and scripts run without a user and
    # are unaffected.
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_DEVICE_CONTROL,
        handle_device_control,
        schema=SERVICE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    async def handle_fast_charge(call: ServiceCall):
        inverter_serial_number = call.data.get("sn")

        if not inverter_serial_number:
            coordinator = _find_realtime_coordinator(hass)
            inverter_serial_number = coordinator.entry.data.get("sn") if coordinator else None

        if not inverter_serial_number:
            _LOGGER.error("[HANCHUESS] fast_charge: No inverter serial found")
            return

        act = call.data["act"]
        duration = call.data.get("duration", 0)

        coordinator = _find_realtime_coordinator(hass, inverter_serial_number)
        if not coordinator:
            _LOGGER.error(
                "[HANCHUESS] fast_charge: device %s not found",
                inverter_serial_number,
            )
            return

        entry = _find_entry(hass, inverter_serial_number)
        if is_12k_s(entry):
            _LOGGER.error(
                "[HANCHUESS] fast_charge blocked: not supported on this inverter model"
            )
            return

        result = await coordinator.client.async_fast_charge_discharge(
            inverter_serial_number, act, duration
        )

        if not result.get("success"):
            _LOGGER.error("[HANCHUESS] fast_charge failed: %s", result.get("msg"))

    hass.services.async_register(
        DOMAIN,
        "fast_charge",
        handle_fast_charge,
        schema=vol.Schema({
            vol.Optional("sn"): cv.string,
            vol.Required("act"): vol.All(int, vol.Range(min=-3, max=3)),
            vol.Optional("duration"): vol.All(int, vol.Range(min=0)),
        }),
    )

    async def handle_write_settings(call: ServiceCall):
        """Flush staged settings for the specified (or only) inverter."""
        sn = call.data.get("sn")
        if sn:
            target = _find_entry(hass, sn)
            if not target:
                _LOGGER.error("[HANCHUESS] write_settings: device %s not found", sn)
                return
            await async_flush_staged(hass, target)
            return

        all_entries = list(_iter_entry_runtime_data(hass))
        if len(all_entries) == 1:
            target_entry, _ = all_entries[0]
            await async_flush_staged(hass, target_entry)
        elif len(all_entries) == 0:
            _LOGGER.error("[HANCHUESS] write_settings: no configured inverters found")
        else:
            _LOGGER.error(
                "[HANCHUESS] write_settings: multiple inverters configured — "
                "provide 'sn' to specify which one to flush"
            )

    hass.services.async_register(
        DOMAIN,
        "write_settings",
        handle_write_settings,
        schema=vol.Schema({vol.Optional("sn"): cv.string}),
    )

    return True


@websocket_api.websocket_command({
    vol.Required("type"): "hanchuess/iot_get",
    vol.Required("sn"): str,
    vol.Required("dev_type"): str,
    vol.Required("keys"): [str],
})
@websocket_api.async_response
async def ws_iot_get(hass, connection, msg):
    inverter_serial_number = msg["sn"]
    dev_type = msg["dev_type"]
    keys = msg["keys"]
    coordinator = _find_realtime_coordinator(hass, inverter_serial_number)
    if not coordinator:
        connection.send_error(
            msg["id"], "not_found", f"Device {inverter_serial_number} not found"
        )
        return
    entry = _find_entry(hass, inverter_serial_number)
    if is_12k_s(entry):
        # This endpoint isn't limited to the HA settings and any signed-in user
        # can send this command, so only the settings shown as sensors are read.
        keys = [key for key in keys if key in PLATFORM_SETTING_KEYS]
        result = {}
        if keys:
            values = await coordinator.client.async_platform_iot_get(
                inverter_serial_number,
                "2",
                keys,
                language=hass.config.language or "en",
            )
            result = {key: values[key] for key in keys if key in values}
        connection.send_result(msg["id"], result)
        return
    result = await coordinator.client.async_iot_get(
        inverter_serial_number, dev_type, keys
    )
    if entry is not None:
        from .button import apply_iot_values

        apply_iot_values(entry, result)
    else:
        _LOGGER.warning(
            "[HANCHUESS] ws_iot_get: no config entry found for %s, "
            "skipping control entity sync",
            inverter_serial_number,
        )
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    vol.Required("type"): "hanchuess/iot_set",
    vol.Required("sn"): str,
    vol.Required("dev_type"): str,
    vol.Required("value"): dict,
})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_iot_set(hass, connection, msg):
    inverter_serial_number = msg["sn"]
    dev_type = msg["dev_type"]
    value = msg["value"]
    for k, v in value.items():
        if isinstance(v, str):
            try:
                value[k] = int(v)
            except ValueError:
                pass
    coordinator = _find_realtime_coordinator(hass, inverter_serial_number)
    if not coordinator:
        connection.send_error(
            msg["id"], "not_found", f"Device {inverter_serial_number} not found"
        )
        return
    entry = _find_entry(hass, inverter_serial_number)
    if is_12k_s(entry):
        connection.send_error(
            msg["id"],
            "unsupported_model_write",
            "Generic settings writes are disabled for this inverter model",
        )
        return

    result = await coordinator.client.async_device_control(
        inverter_serial_number, dev_type, value
    )
    if result.get("success"):
        entry = _find_entry(hass, inverter_serial_number)
        if entry is not None:
            from .button import apply_iot_values

            apply_iot_values(entry, value)
            entry.runtime_data.staging.discard(value.keys())
            _note_written(entry, value)
        else:
            _LOGGER.warning(
                "[HANCHUESS] ws_iot_set: no config entry found for %s, "
                "skipping control entity sync",
                inverter_serial_number,
            )
        connection.send_result(msg["id"], result.get("data", {}))
    else:
        connection.send_error(msg["id"], "control_failed", result.get("msg", "Unknown error"))


@websocket_api.websocket_command({
    vol.Required("type"): "hanchuess/fast_charge",
    vol.Required("sn"): str,
    vol.Required("act"): vol.All(int, vol.Range(min=-3, max=3)),
    vol.Required("duration"): vol.All(int, vol.Range(min=0)),
})
@websocket_api.async_response
async def ws_fast_charge(hass, connection, msg):
    inverter_serial_number = msg["sn"]
    coordinator = _find_realtime_coordinator(hass, inverter_serial_number)
    if not coordinator:
        connection.send_error(
            msg["id"], "not_found", f"Device {inverter_serial_number} not found"
        )
        return
    entry = _find_entry(hass, inverter_serial_number)
    if is_12k_s(entry):
        connection.send_error(
            msg["id"],
            "unsupported_model_write",
            "Fast charge/discharge is not supported on this inverter model",
        )
        return

    result = await coordinator.client.async_fast_charge_discharge(
        inverter_serial_number, msg["act"], msg["duration"]
    )
    if result.get("success"):
        connection.send_result(msg["id"], result.get("data", {}))
    else:
        connection.send_error(msg["id"], "fast_charge_failed", result.get("msg", "Unknown error"))


@websocket_api.websocket_command({
    vol.Required("type"): "hanchuess/clear_staging",
    vol.Required("sn"): str,
})
@websocket_api.async_response
async def ws_clear_staging(hass, connection, msg):
    """Clear the staging buffer for the given inverter.

    Called by the Lovelace card after a successful Load or Set so that the
    HA Pending Changes sensor reflects the now-clean state.
    """
    inverter_serial_number = msg["sn"]
    entry = _find_entry(hass, inverter_serial_number)
    if entry is None:
        connection.send_error(
            msg["id"], "not_found", f"Device {inverter_serial_number} not found"
        )
        return
    entry.runtime_data.staging.clear()
    _LOGGER.debug("[HANCHUESS] Staging buffer cleared via WS for %s", inverter_serial_number)
    connection.send_result(msg["id"], {})


@websocket_api.websocket_command({
    vol.Required("type"): "hanchuess/strategy_entities",
    vol.Required("sn"): str,
})
@callback
def ws_strategy_entities(hass, connection, msg):
    """Entity ids for the Weather Optimize and Octopus cards (issue #74).

    Looked up in the entity registry by unique id, so renamed entities and
    older installs' entity ids are found. Returns
    ``{"entities": {key: {"entity_id", "disabled"}}}``; an entity that isn't
    in the registry is left out.
    """
    inverter_serial_number = msg["sn"]
    entry = next(
        (
            e for e in hass.config_entries.async_entries(DOMAIN)
            if e.data.get("sn") == inverter_serial_number and not is_battery_only(e)
        ),
        None,
    )
    if entry is None:
        connection.send_error(
            msg["id"], "not_found", f"Device {inverter_serial_number} not found"
        )
        return
    registry = er.async_get(hass)
    entities = {}
    for key, (platform, suffix) in card_entity_keys().items():
        entity_id = registry.async_get_entity_id(
            platform, DOMAIN, f"{inverter_serial_number}_{suffix}"
        )
        if entity_id is None:
            continue
        reg_entry = registry.async_get(entity_id)
        entities[key] = {
            "entity_id": entity_id,
            "disabled": bool(reg_entry is not None and reg_entry.disabled_by is not None),
        }
    connection.send_result(msg["id"], {"entities": entities})


async def _async_register_card_resource(hass: HomeAssistant) -> None:
    """Add the cards to the Lovelace resources if they aren't there already.

    The storage-mode resource collection is loaded lazily, and this can run
    during startup before anything else has touched it. Until it is loaded,
    async_items() returns an empty list, so the cards look missing; on older
    HA versions async_create_item() would then save a short list over
    .storage/lovelace_resources, wiping every other resource (issue #41).
    async_get_info() is the public method HA uses to force that load, so
    call it before reading or changing the collection. Only the cards' own
    entries are ever created or updated.
    """
    lovelace_data = hass.data.get("lovelace")
    if not lovelace_data or lovelace_data.resource_mode != "storage":
        return
    resources = lovelace_data.resources
    await resources.async_get_info()  # forces the lazy load from storage
    for card_file in CARD_FILES:
        await _async_register_one_card(resources, card_file, CARD_URLS[card_file])


async def _async_register_one_card(resources, card_file: str, card_url: str) -> None:
    existing = [
        r for r in resources.async_items() if card_file in r.get("url", "")
    ]
    if not existing:
        await resources.async_create_item({"res_type": "module", "url": card_url})
        _LOGGER.info("[HANCHUESS] Card resource auto-registered: %s", card_file)
        return
    # Point an old entry (e.g. /hacsfiles/..., or a URL rewritten by the
    # HACS-to-Marketplace migration) or an older version at the current URL.
    for item in existing:
        if item.get("url") != card_url:
            await resources.async_update_item(
                item["id"], {"res_type": "module", "url": card_url}
            )
            _LOGGER.info(
                "[HANCHUESS] Card resource updated: %s -> %s", item.get("url"), card_url
            )


async def async_setup_entry(hass: HomeAssistant, entry: HanchuessConfigEntry) -> bool:
    hass.data.setdefault(DOMAIN, {})

    if not hass.data[DOMAIN].get("_card_registered"):
        try:
            await _async_register_card_resource(hass)
            hass.data[DOMAIN]["_card_registered"] = True
        except Exception as err:
            _LOGGER.warning("[HANCHUESS] Card resource auto-register failed: %s", err)

    if "_client" not in hass.data[DOMAIN]:
        hass.data[DOMAIN]["_client"] = HanchuessApiClient(
            hass,
            domain=BASE_URL,
            token=entry.data.get("token"),
        )
    client = hass.data[DOMAIN]["_client"]

    # The shared client can outlive a deleted/re-added entry. If the entry
    # carries a different (newer) token, adopt it rather than keep using a
    # stale one, which would 401 and then fail refresh with 90076.
    entry_token = entry.data.get("token")
    if entry_token and entry_token != client.token:
        client.set_token(entry_token)
    else:
        # Re-arm the one-shot reauth trigger so an auth failure during this
        # setup raises ConfigEntryAuthFailed (reauth prompt) instead of
        # UpdateFailed (endless setup_retry).
        client._reauth_triggered = False

    # Entries created before credentials were stored have none; they keep the
    # old behaviour (reauth prompt) until the next reauth saves them.
    if entry.data.get("account") and entry.data.get("password"):
        client.set_credentials(entry.data["account"], entry.data["password"])

    if is_battery_only(entry):
        return await _async_setup_battery_only(hass, entry, client)

    coordinator = HanchuessRealtimeCoordinator(hass, entry, client)
    await _async_initial_refresh(coordinator, entry)

    stats_coordinator = HanchuessStatisticsCoordinator(hass, entry, client)
    await _async_initial_refresh(stats_coordinator, entry)

    station_id = await _resolve_station_id(hass, entry, client, coordinator.data)
    battery_serials, station_detail = await _refresh_battery_serials(
        hass, entry, client, station_id
    )

    battery_coordinator = None
    if battery_serials:
        battery_coordinator = HanchuessBatteryCoordinator(hass, entry, client)
        # Read batteries by the device ID the station lists for them: some
        # (e.g. older batteries) are registered under a devId that differs
        # from their serial, and come back empty when queried by serial.
        battery_coordinator.dev_ids.update(battery_dev_ids(station_detail))
        # Batteries are optional on an inverter install: if the cloud has no
        # battery detail (seen on HESS-HY-T three-phase systems, #76), carry
        # on without it instead of failing the whole setup. The coordinator
        # keeps polling, and the battery sensors stay unavailable until a
        # read succeeds.
        await battery_coordinator.async_refresh()
        if not battery_coordinator.last_update_success:
            _LOGGER.warning(
                "[HANCHUESS] Battery data not available yet; continuing without it"
            )
            battery_coordinator.data = {}

    # Fetch menu to get device-specific min/max values for number entities
    language = hass.config.language or "en"
    inverter_serial_number = entry.data["sn"]
    number_limits = {
        "CHG_PWR_LMT": {"min": 0, "max": 5000},
        "DSCHG_PWR_LMT": {"min": 0, "max": 5000},
        "CHG_BAT_SOC_LMT": {"min": 50, "max": 100},
        "DSCHG_BAT_SOC_LMT": {"min": 5, "max": 45},
        "DTU_AC_CHG_SOC_LMT": {"min": 20, "max": 100},
    }
    try:
        menu_data = await client.async_get_menu(inverter_serial_number, language)
        energy = menu_data.get("data", {}).get("energy", {})
        for group in energy.get("items", []):
            for item in group:
                signal = item.get("itemCodeSignal", "")
                if signal in number_limits:
                    try:
                        min_val = float(item.get("minVal", number_limits[signal]["min"]))
                        max_val = float(item.get("maxVal", number_limits[signal]["max"]))
                        if min_val is not None and max_val is not None:
                            number_limits[signal]["min"] = min_val
                            number_limits[signal]["max"] = max_val
                            _LOGGER.info("[HANCHUESS] %s limits: %s-%s", signal, min_val, max_val)
                    except (ValueError, TypeError):
                        pass
    except Exception as err:
        _LOGGER.warning("[HANCHUESS] Could not fetch menu for number limits, using defaults: %s", err)

    # Identify the inverter model from getDeviceStatus devModel. The menu's
    # power entry is shared across the whole single-phase range (0-5000 for
    # 3 kW to 10 kW alike), so where the model table knows the battery
    # maximum it overrides the menu. Unknown codes keep the menu values.
    dev_model = (coordinator.data or {}).get("devModel")
    inverter_model = _resolve_inverter_model(hass, entry, dev_model)
    if inverter_model is None:
        _LOGGER.info(
            "[HANCHUESS] Inverter model not recognised (devModel=%r); "
            "using menu power limits",
            dev_model,
        )
    else:
        _LOGGER.info(
            "[HANCHUESS] Inverter model %s (devModel=%s): AC rating %s W, "
            "battery max %s W",
            inverter_model.name,
            inverter_model.code,
            inverter_model.ac_rating_w,
            inverter_model.battery_max_w,
        )
        for signal, menu_max, table_max in apply_model_power_limits(
            number_limits, inverter_model
        ):
            _LOGGER.warning(
                "[HANCHUESS] %s maximum set to %s W for %s (the cloud menu "
                "reports %s W). If writes above the menu value are rejected, "
                "please report it.",
                signal,
                table_max,
                inverter_model.name,
                menu_max,
            )

    # Model 29 has its own settings coordinator, which reads them now, on every
    # poll and on Read Settings. If this first read fails it carries on without
    # them and the next poll fills them in.
    settings_coordinator = None
    if is_like_12k_s(inverter_model):
        settings_coordinator = HanchuessSettingsCoordinator(hass, entry, client)
    startup_values = {}
    try:
        if settings_coordinator is not None:
            await settings_coordinator.async_refresh()
            startup_values = settings_coordinator.data or {}
            _LOGGER.info(
                "[HANCHUESS] Loaded %d of this inverter model's own settings",
                len(startup_values),
            )
        else:
            startup_values = await client.async_iot_get(
                inverter_serial_number,
                "2",
                [
                    "WORK_MODE_CMB",
                    "CHG_PWR_LMT",
                    "DSCHG_PWR_LMT",
                    "CHG_BAT_SOC_LMT",
                    "DSCHG_BAT_SOC_LMT",
                    "DTU_AC_CHG_SOC_LMT",
                    "TCT_START_1", "TCT_END_1",
                    "TCT_START_2", "TCT_END_2",
                    "TCT_START_3", "TCT_END_3",
                    "TDT_START_1", "TDT_END_1",
                    "TDT_START_2", "TDT_END_2",
                    "TDT_START_3", "TDT_END_3",
                ],
            )
            _LOGGER.info("[HANCHUESS] Startup values fetched: %s", startup_values)
    except Exception as err:
        _LOGGER.warning("[HANCHUESS] Could not fetch startup values: %s", err)
        
    device_registry = dr.async_get(hass)
    inverter_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, inverter_serial_number)},
        name=f"Hanchuess {inverter_serial_number}",
        manufacturer="Hanchu",
        model=inverter_model.name if inverter_model else DEFAULT_MODEL_NAME,
    )

    # Seed the schedule cache from the startup read so the status sensor is
    # right immediately and the first extra iotGet waits a full interval.
    # Model 29 has no generic schedule keys: /app/ha/iotGet does not answer for it,
    # so its settings coordinator is polled instead (the status sensor then uses the
    # realtime data only).
    schedule_coordinator = None
    if settings_coordinator is None:
        schedule_coordinator = HanchuessScheduleCoordinator(hass, entry, client)
        if startup_values:
            schedule_coordinator.seed(startup_values)
        else:
            await schedule_coordinator.async_refresh()

    entry.runtime_data = HanchuessData(
        realtime=coordinator,
        statistics=stats_coordinator,
        battery=battery_coordinator,
        settings=settings_coordinator,
        number_limits=number_limits,
        startup_values=startup_values,
        staging=SettingsStagingBuffer(),
        control_registry={},
        inverter_device_id=inverter_device.id,
        inverter_model=inverter_model,
        schedule=schedule_coordinator,
        energy=_start_energy(hass, entry, client, battery_coordinator),
        history=_start_history(hass, entry, client),
        # No Weather Optimize or Octopus entities on model 29.
        strategy=(
            HanchuessStrategyCoordinator(hass, entry, client)
            if settings_coordinator is None
            else None
        ),
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if inverter_model is None:
        _reload_when_12k_identified(hass, entry, coordinator)

    if startup_values and settings_coordinator is None:
        from .button import apply_iot_values
        apply_iot_values(entry, startup_values)
        _LOGGER.info(
            "[HANCHUESS] Applied %d startup value(s) to control entities",
            len(startup_values),
        )

    if schedule_coordinator is not None and entry.runtime_data.control_registry:
        # Keep the control entities in step with the inverter on each schedule
        # poll, so a change made elsewhere (Predbat, the Hanchu app) shows up
        # without pressing Read Settings.
        from .button import sync_polled_values
        entry.async_on_unload(
            schedule_coordinator.async_add_listener(lambda: sync_polled_values(entry))
        )

    pending = entry.data.get("pending_devices", [])
    if pending:
        for item in pending:
            await hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": "import"},
                data={
                    "sn": item["sn"],
                    "dev_type": item.get("devType", "2"),
                    "token": entry.data["token"],
                    "account": entry.data.get("account"),
                    "password": entry.data.get("password"),
                    "stationId": entry.data.get("stationId"),
                    "battery_serials": entry.data.get("battery_serials", []),
                },
            )
        new_data = {k: v for k, v in entry.data.items() if k != "pending_devices"}
        hass.config_entries.async_update_entry(entry, data=new_data)

    return True


def _start_energy(hass, entry, client, battery_coordinator):
    """Create the battery energy coordinator and read it in the background.

    The first read after a restart may fetch the day so far for each battery,
    so it isn't allowed to hold up setup.
    """
    if battery_coordinator is None or not entry.data.get("battery_serials"):
        return None
    energy = HanchuessBatteryEnergyCoordinator(
        hass, entry, client, battery_coordinator.dev_ids, battery_coordinator
    )
    entry.async_create_background_task(
        hass, energy.async_refresh(), "hanchuess battery energy first read"
    )
    return energy


def _start_history(hass, entry, client):
    """Create the station energy history coordinator; first read in the background."""
    history = HanchuessHistoryCoordinator(hass, entry, client)
    entry.async_create_background_task(
        hass, history.async_refresh(), "hanchuess energy history first read"
    )
    return history


async def _async_setup_battery_only(
    hass: HomeAssistant, entry: HanchuessConfigEntry, client: HanchuessApiClient
) -> bool:
    """Set up a station with Hanchu batteries but no Hanchu inverter.

    Batteries come from the station's bmsList; there is no realtime,
    statistics, schedule or control side, since the inverter belongs to
    another brand.
    """
    station_id = entry.data["stationId"]
    language = hass.config.language or "en"
    station_detail = await client.async_get_station_detail(station_id, language)
    summary = station_summary(station_detail) if station_detail else None
    if summary is not None:
        _LOGGER.info("[HANCHUESS] Battery-only station: %s", summary)

    existing = entry.data.get("battery_serials", [])
    battery_serials = merge_battery_serials(existing, station_detail or {})
    if battery_serials != existing:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "battery_serials": battery_serials}
        )
    if not battery_serials:
        raise ConfigEntryNotReady("No batteries found for this station")

    battery_coordinator = HanchuessBatteryCoordinator(hass, entry, client)
    battery_coordinator.dev_ids.update(battery_dev_ids(station_detail))
    await _async_initial_refresh(battery_coordinator, entry)

    station_name = entry.data.get("stationName") or "Hanchu"
    device_registry = dr.async_get(hass)
    station_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"station_{station_id}")},
        name=f"Hanchu Station {station_name}",
        manufacturer="Hanchu",
        model="Battery-only station",
    )

    entry.runtime_data = HanchuessData(
        realtime=None,
        statistics=None,
        battery=battery_coordinator,
        number_limits={},
        startup_values={},
        staging=SettingsStagingBuffer(),
        control_registry={},
        inverter_device_id=station_device.id,
        battery_only=True,
        station_summary=summary,
        energy=_start_energy(hass, entry, client, battery_coordinator),
    )
    await hass.config_entries.async_forward_entry_setups(entry, BATTERY_ONLY_PLATFORMS)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: HanchuessConfigEntry) -> None:
    """Delete the saved battery energy totals when the entry is removed."""
    from homeassistant.helpers.storage import Store

    await Store(hass, 1, energy_store_key(entry.entry_id)).async_remove()


async def async_unload_entry(hass: HomeAssistant, entry: HanchuessConfigEntry) -> bool:
    platforms = BATTERY_ONLY_PLATFORMS if is_battery_only(entry) else PLATFORMS
    unloaded = await hass.config_entries.async_unload_platforms(entry, platforms)
    if unloaded:
        energy = getattr(getattr(entry, "runtime_data", None), "energy", None)
        if energy is not None:
            await energy.async_save_now()
        still_loaded = [
            other
            for other in hass.config_entries.async_entries(DOMAIN)
            if other.entry_id != entry.entry_id
            and other.state is ConfigEntryState.LOADED
        ]
        if not still_loaded:
            # Drop the shared client so a re-add starts with a fresh token
            # instead of inheriting a dead one.
            hass.data.get(DOMAIN, {}).pop("_client", None)
    return unloaded
