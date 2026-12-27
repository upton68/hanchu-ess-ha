"""Diagnostics support for Hanchuess."""
from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntry

from . import HanchuessConfigEntry
from .battery import station_summary

TO_REDACT = {"token", "account", "password", "sn", "stationId", "username", "pwd",
             "unique_id", "title", "devId", "battery_serials", "deviceId",
             "stationName"}
# The Octopus record carries the postcode it uses for prices.
STRATEGY_REDACT = TO_REDACT | {"postalCode"}


def _redact_battery_payload(payload: Any) -> dict[str, Any]:
    """Return battery coordinator payload with serial keys anonymised."""
    if not isinstance(payload, dict):
        return {}
    redacted: dict[str, Any] = {}
    for index, (_, battery_data) in enumerate(payload.items(), start=1):
        bucket = f"battery_{index}"
        if isinstance(battery_data, dict):
            redacted[bucket] = async_redact_data(battery_data, TO_REDACT)
        else:
            redacted[bucket] = battery_data
    return redacted


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: HanchuessConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    diag: dict[str, Any] = {
        "entry": async_redact_data(entry.as_dict(), TO_REDACT),
        "resolved": async_redact_data(
            {
                "dev_type": entry.data.get("dev_type"),
                "sn": entry.data.get("sn"),
            },
            TO_REDACT,
        ),
    }

    store = getattr(entry, "runtime_data", None)
    if store is None:
        # Entry not fully set up yet — return what we have so download never fails.
        return diag

    if getattr(store, "battery_only", False):
        diag["mode"] = "battery_only"
        latest = getattr(store.battery, "station_detail", None) if store.battery else None
        diag["station_summary"] = (
            station_summary(latest) if latest else getattr(store, "station_summary", None)
        )
    statuses = getattr(store.battery, "battery_status", None) if store.battery else None
    if isinstance(statuses, dict):
        serials = entry.data.get("battery_serials", []) or list(statuses)
        diag["battery_status"] = {
            f"battery_{index}": statuses.get(serial)
            for index, serial in enumerate(serials, start=1)
        }
    history = getattr(store, "history", None)
    if history is not None:
        diag["energy_history"] = {
            "data": getattr(history, "data", None),
            "errors": getattr(history, "errors", None),
        }
    energy = getattr(store, "energy", None)
    if energy is not None:
        energy_data = getattr(energy, "data", None) or {}
        energy_errors = getattr(energy, "errors", None) or {}
        serials = entry.data.get("battery_serials", []) or list(energy_data)
        diag["battery_energy"] = {
            f"battery_{index}": {
                "state": energy_data.get(serial),
                "error": energy_errors.get(serial),
            }
            for index, serial in enumerate(serials, start=1)
        }

    diag["device_status"] = async_redact_data(
        getattr(store.realtime, "data", None) or {}, TO_REDACT
    )
    diag["statistics"] = async_redact_data(
        getattr(store.statistics, "data", None) or {}, TO_REDACT
    )
    battery = store.battery
    battery_payload = getattr(battery, "data", None) or {}
    configured_serials = entry.data.get("battery_serials", []) or []
    diag["battery"] = async_redact_data(
        {
            "coordinator_present": battery is not None,
            "configured_serial_count": len(configured_serials),
            "payload_count": len(battery_payload) if isinstance(battery_payload, dict) else 0,
            "payload": _redact_battery_payload(battery_payload),
        },
        TO_REDACT,
    )
    diag["number_limits"] = store.number_limits
    model = getattr(store, "inverter_model", None)
    diag["inverter_model"] = (
        {
            "dev_model": model.code,
            "name": model.name,
            "ac_rating_w": model.ac_rating_w,
            "battery_max_w": model.battery_max_w,
        }
        if model is not None
        else {"dev_model": (getattr(store.realtime, "data", None) or {}).get("devModel"), "name": None}
    )
    settings = getattr(store, "settings", None)
    diag["settings"] = async_redact_data(
        getattr(settings, "data", None) or {}, TO_REDACT
    )
    diag["startup_values"] = async_redact_data(
        store.startup_values or {}, TO_REDACT
    )
    strategy = getattr(store, "strategy", None)
    if strategy is not None:
        records = getattr(strategy, "data", None) or {}
        diag["strategy"] = {
            kind: {
                "record": async_redact_data(records.get(kind), STRATEGY_REDACT)
                if isinstance(records.get(kind), dict) else records.get(kind),
                "error": (getattr(strategy, "errors", None) or {}).get(kind),
                "pending": sorted(strategy.staging[kind].pending),
            }
            for kind in ("weather", "octopus")
        }

    return diag


async def async_get_device_diagnostics(
    hass: HomeAssistant, entry: HanchuessConfigEntry, device: DeviceEntry
) -> dict[str, Any]:
    """Return diagnostics for a device.

    One config entry maps to exactly one physical device (keyed by the stored
    serial-number field), so the device diagnostics are the same as the
    config-entry diagnostics.
    """
    return await async_get_config_entry_diagnostics(hass, entry)
