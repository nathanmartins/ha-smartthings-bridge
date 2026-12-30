# SmartThings Bridge (Home Assistant add-on)

Generic **Samsung SmartThings → MQTT** bridge. It finds every device on the account and exposes it to Home Assistant through MQTT Discovery. It uses the SmartThings v1 cloud API with the SmartThings CLI client token (`controller:stCli`), **without a paid SmartThings API plan**.

## Features
- **Monitoring (automatic):** temperature, humidity, battery, power, doors/contacts/leaks/motion, illuminance, dust, energy use (W/kWh), oven/washer/dryer/dishwasher states, volume, input, playback and more.
- **Control:** power switch, air conditioner (climate: power/mode/setpoint/fan), robot vacuum (start/stop/pause/dock), audio (volume, mute, input) for soundbars and TVs.
- **Samsung EHS heat pumps:** the hot-water tank (`main`) becomes a `water_heater` (eco → eco, std → heat_pump, power → performance, force → high_demand); each `INDOOR*` zone becomes a heating `climate`. In Auto (weather compensation) the unit ignores the zone setpoint; use the `Heating curve shift` number instead, which moves both points of the installer's curve (FSV 2021/2022) by the same amount. The installer's values are saved to `/data/ehs_curve_base.json` on first start; set the `heating_curve_base` option (`35/25`: flow temperature at FSV 2021/2022) to give them explicitly, for example after the installer changes the curve. The two writes go one at a time and are read back after 90 s; one the unit dropped is re-sent once, then logged as an error. An `Away` switch maps to the app's Away mode. Sensors decoded from the unit's operating log (`samsungce.ehsCycleData`, undocumented, community offsets): flow and return temperature, flow rate, pump speed, compressor frequency, outdoor temperature, discharge temperature, and heat output (flow rate × ΔT × 4186 J/(L·K)). They read unknown when the log is older than 30 minutes.
- **Availability:** each device is polled for SmartThings health; entities go unavailable when the device is OFFLINE (for example after a power or Wi-Fi loss), not only when the add-on stops.
- **Limitation:** HA has no MQTT media_player, so a soundbar/TV is a set of switch + number (volume) + select (input) + sensors, not a media card.

## How it works
You sign in once with the SmartThings CLI on a computer and take the `refreshToken`. The add-on refreshes the access token itself and keeps the current refresh token in `/data`.

## Installation
Add this repository as an add-on repository (see the repository README), or copy the `smartthings_bridge` folder into `/addons`.

## Configuration
- `refresh_token`: the `refreshToken` value from the CLI's `credentials.json` (profile `default`).
- `include`: name/ID substrings; if set, **only** matching devices are exposed. Empty = all.
- `exclude`: name/ID substrings to **skip**, e.g. devices already in HA through LocalThings or another integration.
- `poll_interval`: polling period in seconds (minimum 10). With many devices use more (e.g. 60) to spare the API.
- `log_level`: `debug` while setting up.

## Getting the refresh_token
1. Get the SmartThings CLI (github.com/SmartThingsCommunity/smartthings-cli).
2. Run `smartthings devices` and sign in to the Samsung account.
3. Open `credentials.json`, profile `default`, copy `refreshToken` into the `refresh_token` option. Do not run the CLI again afterwards: it can invalidate the token.

## Vacuum / air conditioner control
Commands are built from standard SmartThings capabilities. If one does not work on your model, edit the mapping in `bridge.py`: `vacuum_command()` for the vacuum, the `is_ac` block for the air conditioner, `build_ehs()` for heat pumps.

## Troubleshooting
- `invalid_grant` in the log: the refresh token expired or was revoked. Run `smartthings devices` again, put the new `refreshToken` in the option, restart.
- `401/403`: Samsung may have changed access for the CLI client (unofficial route).

## Important
- `refresh_token` and `/data/token.json` give full access to the account. Keep them private.
- This is an unofficial route and can stop working when Samsung changes things.
- Samsung usually blocks remote oven start, so ovens stay monitor-only.
