# SmartThings Bridge for Home Assistant

Unofficial **Samsung SmartThings → MQTT** bridge for Home Assistant. It
auto-discovers every device on your account (ovens, robot vacuums, air
conditioners, washers, dryers, fridges, soundbars, TVs, etc.) and exposes them
to Home Assistant through the SmartThings cloud API, using the SmartThings CLI
client token — **without a paid SmartThings API plan**.

> ⚠️ **Unofficial method.** It uses the SmartThings CLI client token
> (`controller:stCli`) for **your own** account and **your own** devices.
> Samsung may change access at any time and break the bridge. Use at your own
> risk and only with your own account.

---

## Why this exists

Since **15 December 2026** Samsung moved the SmartThings API behind a paid plan.
The official Home Assistant SmartThings integration now requires a paid
**SmartThings Developer Plan**, which is sold in only a handful of countries.
Elsewhere you get **"Country Not Supported"** or an **"API quota exceeded"**
error (actually HTTP 402 — the paywall).

Many devices can be moved to the local
[LocalThings](https://github.com/mbillow/localthings) integration, but some
appliances (ovens, robot vacuums and others) don't expose a local key and stay
only in the SmartThings app. This bridge gives those devices a way into Home
Assistant through the cloud — with no paid plan.

## How it works

```
SmartThings CLI (one-time login on a PC) ──> refreshToken
        │
        ▼
  Add-on on Home Assistant ──(refresh)──> auth-global.api.smartthings.com
        │  access token
        ├──(GET status)──> api.smartthings.com/v1  ──> MQTT ──> Home Assistant
        └──(POST commands) <── MQTT <── Home Assistant
```

You log in once with the SmartThings CLI and take its `refreshToken`. The add-on
uses it to obtain a working access token, refreshes it as needed, and persists
the rotating refresh token to `/data` (survives restarts). Device states are
published to MQTT and Home Assistant picks them up via MQTT Discovery.

## Features

- **Monitoring (automatic for every device):** temperature, humidity, battery,
  power, door/contact/leak/motion/presence, illuminance, dust, energy (W/kWh),
  oven/washer/dryer/dishwasher states, volume, input, playback status, and more.
- **Control:**
  - power switch — `switch`;
  - air conditioner — a full `climate` entity (power, mode, setpoint, fan);
  - robot vacuum — a `vacuum` entity (start/stop/pause/return, battery, status);
  - audio (soundbar/TV) — volume (`number`), mute (`switch`), input (`select`).
- **`include` / `exclude` filters** to choose devices and avoid duplicating
  what you already have via LocalThings or the Smart TV integration.

## Requirements

- Home Assistant with add-on support (HAOS / Supervised) — e.g. HA Green,
  HA Yellow, a mini-PC running HAOS.
- An **MQTT** broker (the Mosquitto add-on) and the MQTT integration in HA.
- A Samsung/SmartThings account with your devices.
- A PC (Windows/macOS/Linux) to obtain the `refreshToken` once via the
  SmartThings CLI.

---

## Installation

### Step 1. Get the refresh_token (one time)

1. Install the **SmartThings CLI**:
   - Prebuilt binaries: <https://github.com/SmartThingsCommunity/smartthings-cli/releases>
     (the standalone Windows archive needs no Node.js), or
   - via npm: `npm install -g @smartthings/cli`.
2. Log in — any command that reads devices opens a browser to sign in to your
   Samsung account:
   ```
   smartthings devices
   ```
   (on Windows, from the program folder: `.\smartthings devices`)
3. Open `credentials.json` and find the **`refreshToken`** field inside the
   `default` profile — a long string. File locations:
   - **Windows:** `%LOCALAPPDATA%\@smartthings\cli\credentials.json`
   - **macOS:** `~/Library/Preferences/@smartthings/cli/credentials.json`
   - **Linux:** `~/.config/@smartthings/cli/credentials.json`

   Copy the `refreshToken` value — you'll need it in Step 3.

> The CLI client used by the bridge: `d18cf96e-c626-4433-bf51-ddbb10c5d1ed`,
> scope `controller:stCli`. You do **not** need to create your own OAuth app
> (which now requires a paid plan).

### Step 2. Add the repository to Home Assistant

1. **Settings → Add-ons → Add-on Store**.
2. Menu **⋮** (top right) → **Repositories**.
3. Paste this repository URL and click **Add**:
   ```
   https://github.com/dyachenkoole-bit/ha-smartthings-bridge
   ```
4. Refresh the store — **SmartThings Bridge** appears at the bottom. Click it →
   **Install**.

### Step 3. Configure and start

1. On the add-on's **Configuration** tab:
   - `refresh_token` — paste the `refreshToken` from Step 1.
   - `poll_interval` — polling period in seconds (use 60 if you have many
     devices).
   - `exclude` — name/ID substrings of devices to skip (see "Avoiding
     duplicates").
   - `log_level` — set `debug` while setting up.
2. **Save** and start the add-on (**Info** tab → **Start**).
3. Open the **Log**. On success you'll see:
   ```
   Access token refreshed via seed ...
   MQTT connected ...
   Mapped: <device name> (N entities)
   Exposing N devices
   ```
4. Devices appear under **Settings → Devices & Services → MQTT**.

---

## Configuration options

| Option | Type | Default | Description |
|---|---|---|---|
| `refresh_token` | string | — | `refreshToken` from credentials.json. **Required.** |
| `poll_interval` | int | `30` | Polling period in seconds (minimum 10). |
| `include` | list of strings | `[]` | If set, keep **only** devices whose name or ID contains one of the substrings. |
| `exclude` | list of strings | `[]` | Skip devices whose name or ID contains one of the substrings. |
| `discovery_prefix` | string | `homeassistant` | MQTT Discovery prefix (change only if yours is non-default). |
| `log_level` | string | `info` | `debug` / `info` / `warning` / `error`. |

Matching is a case-insensitive substring match against "name + ID".

## Which devices and entities are created

The bridge reads each device's status and creates entities from the
capabilities it has. A device with no recognized capability is skipped.

**Sensors (automatic):** battery, temperature, humidity, cooling setpoint,
illuminance, dust, air quality, oven/washer/dryer/dishwasher states and
completion time, oven setpoint, volume, input, playback status, power (W),
energy (kWh).

**Binary sensors:** contact/door, leak, motion, presence, tamper.

**Control:**

| Device type | HA entity | Commands |
|---|---|---|
| Anything with `switch` | `switch` | on/off |
| Air conditioner | `climate` | power, mode, setpoint, fan |
| Robot vacuum | `vacuum` | start, stop, pause, return to base |
| Soundbar/TV (audio) | `number` + `switch` + `select` | volume, mute, input |

## Control: editing commands

Commands are built from standard SmartThings capabilities and may differ on
specific models. If a button doesn't work, edit the mapping in
`smartthings_bridge/bridge.py`:

- **Vacuum** — the `vacuum_command()` function.
- **Air conditioner** — the `if is_ac:` block (`mode`, `temperature`, `fan`
  handlers).
- **Audio** — the `volume`, `mute`, `input` handlers.

After editing, bump `version` in `config.yaml`, commit and push — HA will offer
an update.

## Avoiding duplicates with LocalThings / Smart TV

If some devices are already in HA via LocalThings or the built-in Smart TV
integration, add them to `exclude` so you don't get duplicate entities:

```yaml
exclude:
  - a/c
  - fridge
  - cooktop
  - washer
  - dryer
  - qled
  - frame
  - "[tv]"
```

Or use `include` to keep only what you want:

```yaml
include:
  - oven
  - vacuum
  - soundbar
```

## Updating the add-on

Bump `version` in `smartthings_bridge/config.yaml`, commit and push to this
repository — an **Update** button appears on the add-on card.

## Troubleshooting

| Log message | Cause and fix |
|---|---|
| `No refresh token ...` | The `refresh_token` option is empty. |
| `Refresh failed ... invalid_grant` | The refresh token expired or was revoked (the add-on was off longer than the token's lifetime, or you re-logged in with the CLI). Run `smartthings devices` again, put the new `refreshToken` in the option, restart. |
| `API ... -> 401/403` | Samsung may have changed CLI client access. This is an unofficial path. |
| `API ... -> 402` | The SmartThings API paywall (not for the CLI token; if you see it, verify the token really comes from the CLI). |
| `Exposing 0 devices` | All devices filtered out (`include`/`exclude`) or none has a recognized capability. |
| No entities in HA | Make sure MQTT (Mosquitto) is installed and connected, and the log shows `MQTT connected`. |
| Duplicate entities | The device is in HA both locally and via the bridge — add it to `exclude`. |

## Security

- `refresh_token` and `/data/token.json` grant access to your SmartThings
  account. Keep the add-on and its config private; never publish the token.
- The repository code contains no secrets — the token is entered only in the
  add-on options and stored locally on your Home Assistant.

## Limitations

- Home Assistant has no MQTT media_player, so a soundbar/TV becomes
  switch + number + select + sensors, **not** a media card.
- For "exotic" capabilities only sensors (read) are created; control is provided
  for common types.
- Samsung usually blocks remote start of oven heating for safety — the oven
  stays monitoring-only.
- This is a cloud path: it needs the internet and a valid token; if the
  SmartThings cloud is unreachable, control is unavailable (unlike local
  LocalThings).

## License and disclaimer

Provided "as is", without warranty. This is an unofficial tool, not affiliated
with Samsung. All trademarks belong to their respective owners.
