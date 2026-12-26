# HESS-HY-S-12K-S (model 29)

This page explains what the integration does differently for the Hanchu HESS-HY-S-12K-S (cloud `devModel` 29), why,
and what was and was not verified. Which models this applies to is decided in one place, `MODELS_LIKE_12K_S` in
`models.py`. It holds only 29, so other models take exactly the code paths they took before.

**Tested on one installation only**: a single HESS-HY-S-12K-S (single phase, 12 kW, 48 V battery with BMS) on the
Hanchu cloud in November and December 2026. No other model was tested, so nothing here is claimed for them.

## Why this model needs its own path

The integration reads and writes settings through the generic HA endpoints (`/app/ha/iotGet`, `/app/ha/iotSet`) using
generic keys such as `WORK_MODE_CMB` and `CHG_PWR_LMT`. For model 29:

- `/app/ha/iotGet` answers `code 100 / data 900001` instead of values, so the generic startup read and Read Settings
  returned nothing usable.
- The model's real settings use a different key set (`workMode`, `chgSocLmt`, `timedChargeEnable`,
  `startChgTime1`, `timePeriod1MaxChgPwr`, ...), with different meanings from the generic keys. The generic
  Work Mode, number and time controls would send values the device does not interpret the same way.

The same HA-scoped token does work against the encrypted platform endpoint `POST /gateway/platform/deviceNew/iotGet`
(AES body as in `crypto.py`). It is a web console endpoint, so it is called like the integration's other console
requests, through `_console_post`. That is what the model-29 path uses.

## What changes for model 29

| Change | Why |
|---|---|
| Settings are read from `/platform/deviceNew/iotGet` by a dedicated coordinator: at startup, on every schedule poll (every 5 minutes by default) and by **Read Settings**. A failed read keeps the last values | The generic read does not work on this model. This is one call in place of the generic schedule poll, so a change made in the Hanchu app shows up as it does on other models. |
| The 40 settings are exposed as read-only **diagnostic** sensors, plus a "Settings Last Refresh" sensor | Visibility without any write risk. Home Assistant does not accept the config category for sensors, so they are diagnostic. |
| The generic Work Mode, number, time, Write Settings and Fast Charge/Discharge entities are not created | Their keys and semantics do not match this model; a write through them would be unverified. |
| `hanchuess.device_control`, `hanchuess.write_settings`, `hanchuess.fast_charge` and the websocket `iot_set` and `fast_charge` are refused for a model-29 target | Defence in depth: hiding the entities is not enough while the services are still callable. The check uses the target entry's model, never the caller-supplied `dev_type`. |
| The pending-settings counter sensor is not created | Nothing is staged in the read-only version. |
| A 12K-S that was identified once is remembered in the config entry | The guards above depend on knowing the model, so a later status response without a usable `devModel` must not reopen the generic write paths. If the very first response has no `devModel`, the inverter is treated as an unknown model, with the generic controls, until a later poll identifies it; the integration then reloads itself. |
| No schedule poll for the Inverter Status sensor and the control entities | That poll reads generic keys through `/app/ha/iotGet`, which does not answer for this model. The sensor still works from the realtime data (fast charging, fast discharging, charging, discharging and idle); only the two scheduled states need the generic schedule keys and are not available on model 29. The "schedule poll interval" option sets how often the settings above are read instead. |
| A model-29 settings block appears in diagnostics | Support. It is passed through the existing redaction. |
| The websocket `iot_get` only reads the settings listed below | The platform endpoint is not limited to the HA settings, and any signed-in user can send that command. |
| The Weather Optimize and Octopus entities are not created | The cloud holds no such record for the tested inverter, and what these strategies would do on this model is unknown. |

## Settings read

`PLATFORM_SETTING_KEYS` in `settings_12k.py` lists the keys (the work mode and battery/PV/grid-charging management
options, the timed charge/discharge enables, `chgSocLmt`, and for each of the three charge and three discharge periods:
start/end time, stop SOC, stop voltage, maximum power and, for charging, the energy source). The key names and the
option labels come from the cloud menu metadata (`/app/ha/menu`). All the keys were read from the tested inverter, but
not every option was seen in use. A value that isn't in the menu is shown raw rather than guessed.

Times are `"HHMM"` strings. Numbers arrive as strings and are decoded for display.

## Updating from an earlier version

Home Assistant keeps the generic entities that an earlier version created for this model and shows them as unavailable. They can
be deleted from the device page. Automations and dashboards that use them need changing.

## Not covered

- Any other model.
- Writing settings.
- The bundled energy card: it looks for the generic work mode in the cloud menu, which this model does not have, so it shows no
  settings. Its quick charge and discharge are refused.
- The vendor manual is the authority on inverter behaviour:
  <https://oss-cdn.hanchuess.com/backend/document/pcs/HESS-HY-S-12K-S.pdf>. This integration only mirrors what the
  cloud reports.
