#!/usr/bin/env python3
"""
SmartThings -> MQTT bridge (Home Assistant add-on), generic edition.

Auto-discovers every device on a SmartThings account and exposes them to Home
Assistant over MQTT discovery, using the SmartThings CLI OAuth client
(controller:stCli). No paid SmartThings API plan required.

- Monitoring (read) is generic: a broad set of capabilities becomes
  sensors / binary_sensors automatically.
- Control is provided for well-understood types: power switch, air conditioner
  (climate), robot vacuum, and audio (volume / mute / input / sound mode).

Auth: seed once with the refreshToken from the CLI credentials.json
(`smartthings devices` on a PC). The access token is refreshed automatically
and the rotating refresh token is persisted to /data.
"""

import calendar
import json
import logging
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import paho.mqtt.client as mqtt

# --------------------------------------------------------------------------
CLIENT_ID = "d18cf96e-c626-4433-bf51-ddbb10c5d1ed"
TOKEN_URL = "https://auth-global.api.smartthings.com/oauth/token"
API_BASE = "https://api.smartthings.com/v1"

DATA_DIR = "/data"
OPTIONS_PATH = os.path.join(DATA_DIR, "options.json")
TOKEN_STORE = os.path.join(DATA_DIR, "token.json")

BASE = "stbridge"
AVAIL = f"{BASE}/status"

# --------------------------------------------------------------------------
# Options
# --------------------------------------------------------------------------
with open(OPTIONS_PATH) as _f:
    OPTS = json.load(_f)

POLL = max(10, int(OPTS.get("poll_interval", 30)))
DISC = (OPTS.get("discovery_prefix") or "homeassistant").strip()
SEED_RT = (OPTS.get("refresh_token") or "").strip()
LOG_LEVEL = (OPTS.get("log_level") or "info").upper()
INCLUDE = [s.strip().lower() for s in (OPTS.get("include") or []) if s.strip()]
EXCLUDE = [s.strip().lower() for s in (OPTS.get("exclude") or []) if s.strip()]
CURVE_BASE_OPT = (OPTS.get("heating_curve_base") or "").strip()

# Optional manual MQTT settings (fallback if Supervisor service discovery fails)
MQTT_HOST = (OPTS.get("mqtt_host") or "").strip()
MQTT_PORT = int(OPTS.get("mqtt_port") or 1883)
MQTT_USER = (OPTS.get("mqtt_username") or "").strip()
MQTT_PASS = OPTS.get("mqtt_password") or ""
MQTT_SSL = bool(OPTS.get("mqtt_ssl", False))

logging.basicConfig(level=getattr(logging, LOG_LEVEL, logging.INFO),
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("stbridge")

# --------------------------------------------------------------------------
# Token management
# --------------------------------------------------------------------------
_tok_lock = threading.Lock()
_access_token = None
_access_expiry = 0.0
_refresh_fail_until = 0.0   # backoff: don't hammer the auth endpoint on failure


def _stored_rt():
    if os.path.exists(TOKEN_STORE):
        try:
            with open(TOKEN_STORE) as f:
                return json.load(f).get("refresh_token")
        except Exception:
            return None
    return None


def _save_rt(rt):
    tmp = TOKEN_STORE + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"refresh_token": rt}, f)
    os.replace(tmp, TOKEN_STORE)


def _post_refresh(rt):
    data = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "client_id": CLIENT_ID,
        "refresh_token": rt,
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("Accept", "application/json")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def refresh_token():
    global _access_token, _access_expiry, _refresh_fail_until
    if time.time() < _refresh_fail_until:
        raise RuntimeError("Token refresh in backoff (previous refresh failed). "
                           "Fix the refresh_token option and restart.")
    cands = []
    s = _stored_rt()
    if s:
        cands.append(("stored", s))
    if SEED_RT and SEED_RT not in [c[1] for c in cands]:
        cands.append(("seed", SEED_RT))
    if not cands:
        raise RuntimeError("No refresh token. Put refreshToken from credentials.json "
                           "into the add-on option 'refresh_token'.")
    err = None
    for src, rt in cands:
        try:
            body = _post_refresh(rt)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:160].replace("\n", " ")
            err = RuntimeError(f"Refresh failed ({src}) {e.code}: {detail}")
            log.warning("%s", err)
            continue
        _access_token = body["access_token"]
        _access_expiry = time.time() + int(body.get("expires_in", 300)) - 60
        if body.get("refresh_token"):
            _save_rt(body["refresh_token"])
        log.info("Access token refreshed via %s (expires in %ss)", src, body.get("expires_in"))
        return _access_token
    # all candidates failed: back off so we don't spam the auth endpoint
    _refresh_fail_until = time.time() + 60
    raise err or RuntimeError("Refresh failed")


def token():
    with _tok_lock:
        if _access_token is None or time.time() >= _access_expiry:
            refresh_token()
        return _access_token


# --------------------------------------------------------------------------
# SmartThings API
# --------------------------------------------------------------------------
def _api(method, path, body=None, _retry=True):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API_BASE + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + token())
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        if e.code == 401 and _retry:
            with _tok_lock:
                refresh_token()
            return _api(method, path, body, _retry=False)
        raise RuntimeError(f"API {method} {path} -> {e.code}: {e.read().decode(errors='replace')}")


def list_devices():
    out, page = [], "/devices?max=200"
    while page:
        resp = _api("GET", page)
        out.extend(resp.get("items", []))
        nxt = (resp.get("_links") or {}).get("next", {})
        href = nxt.get("href") if isinstance(nxt, dict) else None
        page = ("/" + href.split("/v1/", 1)[1]) if href and "/v1/" in href else None
    return out


def get_status(dev_id):
    return _api("GET", f"/devices/{dev_id}/status")


def get_health(dev_id):
    return _api("GET", f"/devices/{dev_id}/health")


def send_commands(dev_id, commands):
    return _api("POST", f"/devices/{dev_id}/commands", {"commands": commands})


def val(main, cap, attr, default=None):
    try:
        return main[cap][attr]["value"]
    except (KeyError, TypeError):
        return default


# --------------------------------------------------------------------------
# Capability -> entity mapping
# Read-only sensors: (cap, attr, key, name, device_class, unit)
# --------------------------------------------------------------------------
SENSORS = [
    ("battery", "battery", "battery", "Battery", "battery", "%"),
    ("temperatureMeasurement", "temperature", "temperature", "Temperature", "temperature", "°C"),
    ("relativeHumidityMeasurement", "humidity", "humidity", "Humidity", "humidity", "%"),
    ("thermostatCoolingSetpoint", "coolingSetpoint", "cooling_setpoint", "Cooling setpoint", "temperature", "°C"),
    ("illuminanceMeasurement", "illuminance", "illuminance", "Illuminance", "illuminance", "lx"),
    ("dustSensor", "fineDustLevel", "fine_dust", "Fine dust", None, "µg/m³"),
    ("dustSensor", "dustLevel", "dust", "Dust", None, "µg/m³"),
    ("airQualitySensor", "airQuality", "air_quality", "Air quality", None, None),
    ("ovenOperatingState", "machineState", "oven_state", "Oven state", None, None),
    ("ovenOperatingState", "ovenJobState", "oven_job", "Oven job", None, None),
    ("ovenOperatingState", "completionTime", "oven_completion", "Oven completion", "timestamp", None),
    ("ovenOperatingState", "progress", "oven_progress", "Oven progress", None, "%"),
    ("ovenSetpoint", "ovenSetpoint", "oven_setpoint", "Oven setpoint", "temperature", "°C"),
    ("washerOperatingState", "machineState", "washer_state", "Washer state", None, None),
    ("washerOperatingState", "washerJobState", "washer_job", "Washer job", None, None),
    ("washerOperatingState", "completionTime", "washer_completion", "Washer completion", "timestamp", None),
    ("dryerOperatingState", "machineState", "dryer_state", "Dryer state", None, None),
    ("dryerOperatingState", "dryerJobState", "dryer_job", "Dryer job", None, None),
    ("dryerOperatingState", "completionTime", "dryer_completion", "Dryer completion", "timestamp", None),
    ("dishwasherOperatingState", "machineState", "dishwasher_state", "Dishwasher state", None, None),
    ("mediaPlayback", "playbackStatus", "playback", "Playback", None, None),
    ("robotCleanerCleaningMode", "robotCleanerCleaningMode", "clean_mode", "Cleaning mode", None, None),
    ("samsungce.robotCleanerOperatingState", "operatingState", "vac_op", "Vacuum operation", None, None),
]

MEASUREMENT_CLASSES = {"battery", "temperature", "humidity", "illuminance", "power"}

# Binary sensors: (cap, attr, key, name, device_class, payload_on, payload_off)
BINARIES = [
    ("contactSensor", "contact", "contact", "Contact", "door", "open", "closed"),
    ("doorState", "doorState", "door", "Door", "door", "open", "closed"),
    ("samsungce.doorState", "doorState", "door", "Door", "door", "open", "closed"),
    ("waterSensor", "water", "leak", "Leak", "moisture", "wet", "dry"),
    ("motionSensor", "motion", "motion", "Motion", "motion", "active", "inactive"),
    ("presenceSensor", "presence", "presence", "Presence", "presence", "present", "not present"),
    ("tamperAlert", "tamper", "tamper", "Tamper", "tamper", "detected", "clear"),
]


def extract_power_energy(main):
    """powerConsumptionReport -> (power W, energy kWh) if present."""
    pc = val(main, "powerConsumptionReport", "powerConsumption")
    if isinstance(pc, dict):
        power = pc.get("power")
        energy = pc.get("energy")
        kwh = round(energy / 1000.0, 3) if isinstance(energy, (int, float)) else None
        return power, kwh
    return None, None


# --------------------------------------------------------------------------
# Device model
# --------------------------------------------------------------------------
class Device:
    def __init__(self, dev):
        self.id = dev["deviceId"]
        self.name = dev.get("label") or dev.get("name") or self.id
        self.uid = "st_" + self.id.replace("-", "")[:16]
        self.caps = set()
        self.entities = []          # (component_type, object_id, config)
        self.cmd_handlers = {}      # object_id -> builder(payload) -> [commands]
        self.supports = set()       # feature flags
        self.stale = []             # (component_type, object_id) discovery configs to clear
        self.online = True
        self.sequential = set()     # command objects whose commands go one request at a time
        self.cmd_verify = {}        # object -> fn(d, commands, retry) run after sending
        self.last_cmd = {}          # object -> newest command list, so stale checks stand down

    def device_block(self):
        return {"identifiers": [self.uid], "name": self.name,
                "manufacturer": "Samsung (SmartThings bridge)"}

    def state_topic(self):
        return f"{BASE}/{self.id}/state"

    def cmd_topic(self, obj):
        return f"{BASE}/{self.id}/{obj}/set"

    def avail_topic(self):
        return f"{BASE}/{self.id}/availability"


def build_model(dev):
    d = Device(dev)
    try:
        st = get_status(d.id)
    except Exception as e:
        log.warning("Skip %s (status failed: %s)", d.name, e)
        return None
    main = st.get("components", {}).get("main", {})
    d.caps = set(main.keys())
    dev_block = d.device_block()
    # Entities need both the bridge and the device online (SmartThings device health).
    avail = [{"topic": AVAIL}, {"topic": d.avail_topic()}]

    def sensor(obj, name, key, dclass=None, unit=None):
        cfg = {"name": name, "unique_id": f"{d.uid}_{obj}",
               "state_topic": d.state_topic(),
               "value_template": "{{ value_json.%s | default('') }}" % key,
               "availability": avail, "device": dev_block}
        if dclass:
            cfg["device_class"] = dclass
        if unit:
            cfg["unit_of_measurement"] = unit
        # state_class enables long-term statistics; energy totals feed HA's Energy dashboard.
        if dclass == "energy":
            cfg["state_class"] = "total_increasing"
        elif dclass in MEASUREMENT_CLASSES:
            cfg["state_class"] = "measurement"
        d.entities.append(("sensor", obj, cfg))

    def binary(obj, name, key, dclass, on, off):
        cfg = {"name": name, "unique_id": f"{d.uid}_{obj}",
               "state_topic": d.state_topic(),
               "value_template": "{{ value_json.%s | default('') }}" % key,
               "payload_on": on, "payload_off": off,
               "availability": avail, "device": dev_block}
        if dclass:
            cfg["device_class"] = dclass
        d.entities.append(("binary_sensor", obj, cfg))

    # ---- generic read-only sensors ----
    for cap, attr, key, name, dclass, unit in SENSORS:
        if cap in d.caps and attr in main.get(cap, {}):
            sensor(key, f"{name}", key, dclass, unit)
    for cap, attr, key, name, dclass, on, off in BINARIES:
        if cap in d.caps and attr in main.get(cap, {}):
            binary(key, name, key, dclass, on, off)
    if "powerConsumptionReport" in d.caps:
        sensor("power", "Power", "power", "power", "W")
        sensor("energy", "Energy", "energy", "energy", "kWh")

    # ---- controls ----
    is_ehs = "samsungce.ehsThermostat" in d.caps
    if is_ehs:
        build_ehs(d, st, dev_block, avail)
    is_ac = "airConditionerMode" in d.caps and not is_ehs
    is_vac = "samsungce.robotCleanerOperatingState" in d.caps or "robotCleanerMovement" in d.caps

    # Air conditioner -> climate
    if is_ac:
        modes = val(main, "airConditionerMode", "supportedAcModes") or \
            ["cool", "heat", "dry", "wind", "auto"]
        cfg = {
            "name": "Air conditioner", "unique_id": f"{d.uid}_climate",
            "availability": avail, "device": dev_block,
            "modes": ["off"] + list(modes),
            "current_temperature_topic": d.state_topic(),
            "current_temperature_template": "{{ value_json.temperature | default('') }}",
            "temperature_state_topic": d.state_topic(),
            "temperature_state_template": "{{ value_json.cooling_setpoint | default('') }}",
            "temperature_command_topic": d.cmd_topic("temperature"),
            "mode_state_topic": d.state_topic(),
            "mode_state_template": "{{ value_json.ac_mode | default('off') }}",
            "mode_command_topic": d.cmd_topic("mode"),
            "min_temp": 16, "max_temp": 30, "temp_step": 1,
        }
        fan_modes = val(main, "airConditionerFanMode", "supportedAcFanModes")
        if fan_modes:
            cfg.update({
                "fan_modes": list(fan_modes),
                "fan_mode_state_topic": d.state_topic(),
                "fan_mode_state_template": "{{ value_json.ac_fan | default('') }}",
                "fan_mode_command_topic": d.cmd_topic("fan"),
            })
        d.entities.append(("climate", "climate", cfg))
        d.cmd_handlers["temperature"] = lambda p: [cmd("thermostatCoolingSetpoint", "setCoolingSetpoint", [float(p)])]

        def _mode(p):
            if p == "off":
                return [cmd("switch", "off")]
            return [cmd("switch", "on"), cmd("airConditionerMode", "setAirConditionerMode", [p])]
        d.cmd_handlers["mode"] = _mode
        d.cmd_handlers["fan"] = lambda p: [cmd("airConditionerFanMode", "setFanMode", [p])]

    # Robot vacuum
    elif is_vac:
        # NB: "battery" is NOT a valid MQTT-vacuum supported_feature; including it
        # makes HA reject the whole discovery config. Battery stays a separate sensor.
        feats = ["start", "stop", "pause", "return_home", "status"]
        cfg = {"name": "Robot vacuum", "unique_id": f"{d.uid}_vacuum", "schema": "state",
               "state_topic": f"{BASE}/{d.id}/vacuum_state",
               "command_topic": d.cmd_topic("vacuum"),
               "availability": avail, "device": dev_block}
        # Suction power via robotCleanerTurboMode (exposed as HA fan_speed).
        if "robotCleanerTurboMode" in d.caps:
            feats.append("fan_speed")
            cfg["fan_speed_list"] = ["off", "silence", "extra_silence", "on"]
            cfg["set_fan_speed_topic"] = d.cmd_topic("vacuum_fan")
            d.cmd_handlers["vacuum_fan"] = lambda p: [
                cmd("robotCleanerTurboMode", "setRobotCleanerTurboMode", [p])]
        cfg["supported_features"] = feats
        d.entities.append(("vacuum", "vacuum", cfg))
        d.supports.add("vacuum")
        d.cmd_handlers["vacuum"] = vacuum_command

    # Power switch (skip if AC already controls power via climate)
    if "switch" in d.caps and not is_ac and not is_ehs:
        cfg = {"name": "Power switch", "unique_id": f"{d.uid}_switch",
               "state_topic": d.state_topic(),
               "value_template": "{{ value_json.switch | default('') }}",
               "command_topic": d.cmd_topic("switch"),
               "payload_on": "on", "payload_off": "off",
               "state_on": "on", "state_off": "off",
               "availability": avail, "device": dev_block}
        d.entities.append(("switch", "switch", cfg))
        d.cmd_handlers["switch"] = lambda p: [cmd("switch", p)]

    # Audio: volume (number), mute (switch), input/sound mode (select)
    if "audioVolume" in d.caps:
        d.entities.append(("number", "volume", {
            "name": "Volume", "unique_id": f"{d.uid}_volume",
            "state_topic": d.state_topic(),
            "value_template": "{{ value_json.volume | default(0) }}",
            "command_topic": d.cmd_topic("volume"),
            "min": 0, "max": 100, "step": 1,
            "availability": avail, "device": dev_block}))
        d.cmd_handlers["volume"] = lambda p: [cmd("audioVolume", "setVolume", [int(float(p))])]
    if "audioMute" in d.caps:
        d.entities.append(("switch", "mute", {
            "name": "Mute", "unique_id": f"{d.uid}_mute",
            "state_topic": d.state_topic(),
            "value_template": "{{ value_json.mute | default('') }}",
            "command_topic": d.cmd_topic("mute"),
            "payload_on": "muted", "payload_off": "unmuted",
            "state_on": "muted", "state_off": "unmuted",
            "availability": avail, "device": dev_block}))
        d.cmd_handlers["mute"] = lambda p: [cmd("audioMute", "setMute", [p])]
    for incap in ("mediaInputSource", "samsungvd.mediaInputSource"):
        if incap in d.caps:
            opts = val(main, incap, "supportedInputSources") or []
            if opts:
                d.entities.append(("select", "input", {
                    "name": "Input", "unique_id": f"{d.uid}_input",
                    "state_topic": d.state_topic(),
                    "value_template": "{{ value_json.input_source | default('') }}",
                    "command_topic": d.cmd_topic("input"),
                    "options": list(opts),
                    "availability": avail, "device": dev_block}))
                d.cmd_handlers["input"] = lambda p, c=incap: [cmd(c, "setInputSource", [p])]
            break

    if not d.entities:
        return None
    for _, _, cfg in d.entities:
        cfg["availability_mode"] = "all"
    return d


# --------------------------------------------------------------------------
# Samsung EHS heat pump: "main" is the hot-water tank (modes eco/std/power/force),
# the INDOOR* components are space-heating zones.
# --------------------------------------------------------------------------
DHW_TO_HA = {"eco": "eco", "std": "heat_pump", "power": "performance", "force": "high_demand"}
HA_TO_DHW = {v: k for k, v in DHW_TO_HA.items()}
HVAC_MODES = {"auto", "cool", "heat", "dry", "fan_only", "heat_cool"}
AC_TO_HA = {"wind": "fan_only", "fan": "fan_only"}


def zone_components(st):
    return sorted(c for c in st.get("components", {}) if c.upper().startswith("INDOOR"))


def setpoint_range(comp, lo, hi):
    mn = val(comp, "custom.thermostatSetpointControl", "minimumSetpoint")
    mx = val(comp, "custom.thermostatSetpointControl", "maximumSetpoint")
    ok = isinstance(mn, (int, float)) and isinstance(mx, (int, float)) and mn < mx
    return (mn, mx) if ok else (lo, hi)


def ha_hvac(mode):
    m = AC_TO_HA.get(mode, mode)
    return m if m in HVAC_MODES else None


def build_ehs(d, st, dev_block, avail):
    comps = st.get("components", {})
    main = comps.get("main", {})
    log.debug("EHS %s components: %s", d.name,
              {c: {cap: list(a) for cap, a in v.items()} for c, v in comps.items()})
    for c, v in comps.items():
        for cap in ("samsungce.ehsFsvSettings", "samsungce.ehsTemperatureReference",
                    "samsungce.ehsCycleData", "custom.outingMode"):
            if cap in v:
                log.debug("EHS %s %s %s: %s", d.name, c, cap,
                          json.dumps({a: x.get("value") for a, x in v[cap].items()}, default=str))
    names = {"temperature": "Hot water temperature", "cooling_setpoint": "Hot water setpoint",
             "power": "Power", "energy": "Energy"}
    for _, obj, cfg in d.entities:
        if obj in names:
            cfg["name"] = names[obj]

    dhw_modes = val(main, "airConditionerMode", "supportedAcModes") or list(DHW_TO_HA)
    lo, hi = setpoint_range(main, 30, 65)
    d.entities.append(("water_heater", "dhw", {
        "name": "Hot water", "unique_id": f"{d.uid}_dhw",
        "availability": avail, "device": dev_block,
        "modes": ["off"] + [DHW_TO_HA[m] for m in dhw_modes if m in DHW_TO_HA],
        "mode_state_topic": d.state_topic(),
        "mode_state_template": "{{ value_json.dhw_mode | default('off') }}",
        "mode_command_topic": d.cmd_topic("dhw_mode"),
        "current_temperature_topic": d.state_topic(),
        "current_temperature_template": "{{ value_json.temperature | default('') }}",
        "temperature_state_topic": d.state_topic(),
        "temperature_state_template": "{{ value_json.cooling_setpoint | default('') }}",
        "temperature_command_topic": d.cmd_topic("dhw_temp"),
        "min_temp": lo, "max_temp": hi, "precision": 0.5, "temperature_unit": "C",
    }))
    d.cmd_handlers["dhw_temp"] = lambda p: [cmd("thermostatCoolingSetpoint", "setCoolingSetpoint", [float(p)])]

    def _dhw_mode(p):
        if p == "off":
            return [cmd("switch", "off")]
        if p in HA_TO_DHW:
            return [cmd("switch", "on"), cmd("airConditionerMode", "setAirConditionerMode", [HA_TO_DHW[p]])]
        return None
    d.cmd_handlers["dhw_mode"] = _dhw_mode

    for comp_id in zone_components(st):
        comp = comps[comp_id]
        key = comp_id.lower()
        n = comp_id[len("INDOOR"):] or "1"
        modes = [m for m in (ha_hvac(x) for x in
                 (val(comp, "airConditionerMode", "supportedAcModes") or ["heat"])) if m]
        lo, hi = setpoint_range(comp, 15, 30)
        d.entities.append(("climate", f"heating_{key}", {
            "name": "Heating" if n == "1" else f"Heating zone {n}",
            "unique_id": f"{d.uid}_heating_{key}",
            "availability": avail, "device": dev_block,
            "modes": ["off"] + list(dict.fromkeys(modes)),
            "current_temperature_topic": d.state_topic(),
            "current_temperature_template": "{{ value_json.%s_temperature | default('') }}" % key,
            "temperature_state_topic": d.state_topic(),
            "temperature_state_template": "{{ value_json.%s_setpoint | default('') }}" % key,
            "temperature_command_topic": d.cmd_topic(f"{key}_temp"),
            "mode_state_topic": d.state_topic(),
            "mode_state_template": "{{ value_json.%s_mode | default('off') }}" % key,
            "mode_command_topic": d.cmd_topic(f"{key}_mode"),
            "min_temp": lo, "max_temp": hi, "temp_step": 0.5, "temperature_unit": "C",
        }))
        d.cmd_handlers[f"{key}_temp"] = lambda p, c=comp_id: [
            cmd("thermostatCoolingSetpoint", "setCoolingSetpoint", [float(p)], c)]
        raw = {ha_hvac(x): x for x in (val(comp, "airConditionerMode", "supportedAcModes") or []) if ha_hvac(x)}

        def _zone_mode(p, c=comp_id, raw=raw):
            if p == "off":
                return [cmd("switch", "off", component=c)]
            return [cmd("switch", "on", component=c),
                    cmd("airConditionerMode", "setAirConditionerMode", [raw.get(p, p)], c)]
        d.cmd_handlers[f"{key}_mode"] = _zone_mode

    # Weather-compensation curve (installer FSV 2021/2022). SmartThings does not expose the
    # app's Water Law offset, so "curve shift" moves both curve points together instead.
    fsv = fsv_map(main)
    if all(i in fsv for i in CURVE_IDS):
        base = curve_base(fsv)
        d.entities.append(("number", "curve_shift", {
            "name": "Heating curve shift", "unique_id": f"{d.uid}_curve_shift",
            "availability": avail, "device": dev_block, "icon": "mdi:chart-line",
            "state_topic": d.state_topic(),
            "value_template": "{{ value_json.curve_shift | default('') }}",
            "command_topic": d.cmd_topic("curve_shift"),
            "min": -CURVE_SHIFT_MAX, "max": CURVE_SHIFT_MAX, "step": 1, "mode": "slider",
            "unit_of_measurement": "°C",
        }))

        def _shift(p, fsv=fsv, base=base):
            k = max(-CURVE_SHIFT_MAX, min(CURVE_SHIFT_MAX, int(round(float(p)))))
            return [cmd("samsungce.ehsFsvSettings", "setValue",
                        [i, max(fsv[i]["minValue"], min(fsv[i]["maxValue"], base[i] + k))])
                    for i in CURVE_IDS]
        d.cmd_handlers["curve_shift"] = _shift
        # The unit has dropped one of two FSV writes sent together: send them one at a
        # time and check they stuck.
        d.sequential.add("curve_shift")
        d.cmd_verify["curve_shift"] = verify_fsv

    if "custom.outingMode" in main:
        d.entities.append(("switch", "away", {
            "name": "Away", "unique_id": f"{d.uid}_away",
            "availability": avail, "device": dev_block, "icon": "mdi:airplane",
            "state_topic": d.state_topic(),
            "value_template": "{{ value_json.away | default('') }}",
            "command_topic": d.cmd_topic("away"),
            "payload_on": "on", "payload_off": "off", "state_on": "on", "state_off": "off",
        }))
        d.cmd_handlers["away"] = lambda p: [cmd("custom.outingMode", "setOutingMode", [p])] \
            if p in ("on", "off") else None

    if "samsungce.ehsCycleData" in main:
        for key, name, dclass, unit, extra in CYCLE_SENSORS:
            cfg = {"name": name, "unique_id": f"{d.uid}_{key}",
                   "state_topic": d.state_topic(),
                   "value_template": "{{ value_json.%s | default('') }}" % key,
                   "availability": avail, "device": dev_block,
                   "unit_of_measurement": unit, "state_class": "measurement"}
            if dclass:
                cfg["device_class"] = dclass
            cfg.update(extra)
            d.entities.append(("sensor", key, cfg))

    # The generic AC mapping published a climate config HA rejects; clear it.
    d.stale.append(("climate", "climate"))


# ehsCycleData: the unit's 30 s operating log as hex records, newest last. Samsung does not
# document it; offsets follow the community decoding (dwellsee.com decoding guide, localthings)
# and were checked on this unit against the API outlet and tank temperatures.
# Temperatures are byte - 55 in degrees C; 0x00 and 0xFF mean no reading.
CYCLE_INDOOR_LENGTHS = (31, 36)
CYCLE_OUTDOOR_LENGTHS = (28,)
CYCLE_MAX_AGE = 30 * 60         # seconds; the log stops advancing when the unit is off
CYCLE_MAX_FLOW = 60             # L/min; larger values are corrupt samples
WATER_J_PER_L_K = 4186
CYCLE_SENSORS = [
    ("cycle_flow_temperature", "Flow temperature", "temperature", "°C", {}),
    ("cycle_return_temperature", "Return temperature", "temperature", "°C", {}),
    ("cycle_flow_rate", "Flow rate", "volume_flow_rate", "L/min", {}),
    ("cycle_pump_speed", "Pump speed", None, "%", {"icon": "mdi:pump"}),
    ("cycle_compressor_frequency", "Compressor frequency", "frequency", "Hz", {}),
    ("cycle_outdoor_temperature", "Outdoor temperature", "temperature", "°C", {}),
    ("cycle_discharge_temperature", "Discharge temperature", "temperature", "°C",
     {"entity_category": "diagnostic"}),
    ("cycle_heat_output", "Heat output", "power", "W", {}),
]


def _cycle_latest(entries, lengths, now):
    for e in reversed(entries or []):
        try:
            b = bytes.fromhex(e["data"])
            ts = calendar.timegm(time.strptime(e["timestamp"][:19], "%Y-%m-%dT%H:%M:%S"))
        except (KeyError, TypeError, ValueError):
            continue
        if len(b) in lengths and now - ts <= CYCLE_MAX_AGE:
            return b
        return None
    return None


def _cycle_temp(x):
    return None if x in (0x00, 0xFF) else x - 55


def ehs_cycle(main, now=None):
    """Decode the newest indoor and outdoor ehsCycleData records into payload values."""
    now = time.time() if now is None else now
    out = {}
    indoor = _cycle_latest(val(main, "samsungce.ehsCycleData", "indoor"), CYCLE_INDOOR_LENGTHS, now)
    if indoor:
        out["cycle_return_temperature"] = _cycle_temp(indoor[2])
        out["cycle_flow_temperature"] = _cycle_temp(indoor[3])
        lpm = int.from_bytes(indoor[6:8], "big") / 10
        out["cycle_flow_rate"] = lpm if lpm <= CYCLE_MAX_FLOW else None
        out["cycle_pump_speed"] = indoor[8] if indoor[8] <= 100 else None
        flow, ret, lpm = out["cycle_flow_temperature"], out["cycle_return_temperature"], out["cycle_flow_rate"]
        if None not in (flow, ret, lpm):
            out["cycle_heat_output"] = max(0, round(lpm / 60 * WATER_J_PER_L_K * (flow - ret)))
    outdoor = _cycle_latest(val(main, "samsungce.ehsCycleData", "outdoor"), CYCLE_OUTDOOR_LENGTHS, now)
    if outdoor:
        out["cycle_compressor_frequency"] = int.from_bytes(outdoor[0:2], "big", signed=True)
        out["cycle_discharge_temperature"] = _cycle_temp(outdoor[5])
        out["cycle_outdoor_temperature"] = _cycle_temp(outdoor[8])
    return {k: v for k, v in out.items() if v is not None}


CURVE_IDS = ("2021", "2022")    # flow temperature at the cold and the mild outdoor point
CURVE_SHIFT_MAX = 5
SEQUENTIAL_GAP = 5              # seconds between FSV writes
VERIFY_DELAY = 90               # seconds before reading the FSV values back
CURVE_BASE_FILE = os.path.join(DATA_DIR, "ehs_curve_base.json")
_curve_base = {}


def fsv_map(main):
    return {str(f.get("id")): f for f in (val(main, "samsungce.ehsFsvSettings", "fsvSettings") or [])
            if isinstance(f, dict) and isinstance(f.get("value"), (int, float))}


def parse_curve_base(text):
    """'35/25' -> {'2021': 35, '2022': 25}; None if empty or malformed."""
    parts = [x.strip() for x in text.split("/")] if text else []
    try:
        vals = [int(x) for x in parts]
    except ValueError:
        vals = []
    if len(vals) != len(CURVE_IDS):
        if text:
            log.error("heating_curve_base %r is not like 35/25; ignoring it", text)
        return None
    return dict(zip(CURVE_IDS, vals))


def curve_base(fsv):
    """The installer's curve: the heating_curve_base option, else the values saved on first
    sight. Shifts are applied relative to it."""
    global _curve_base
    opt = parse_curve_base(CURVE_BASE_OPT)
    if opt:
        _curve_base = opt
        return _curve_base
    try:
        with open(CURVE_BASE_FILE) as fh:
            saved = json.load(fh)
        _curve_base = {i: saved[i] for i in CURVE_IDS}
    except (OSError, ValueError, KeyError):
        _curve_base = {i: fsv[i]["value"] for i in CURVE_IDS}
        with open(CURVE_BASE_FILE, "w") as fh:
            json.dump(_curve_base, fh)
        log.info("Saved heating curve base %s to %s", _curve_base, CURVE_BASE_FILE)
    return _curve_base


def ehs_state(st, payload):
    comps = st.get("components", {})
    main = comps.get("main", {})
    on = val(main, "switch", "switch") != "off"
    payload["dhw_mode"] = DHW_TO_HA.get(val(main, "airConditionerMode", "airConditionerMode"), "off") if on else "off"
    for comp_id in zone_components(st):
        comp = comps[comp_id]
        key = comp_id.lower()
        zone_on = val(comp, "switch", "switch") != "off"
        payload[f"{key}_mode"] = (ha_hvac(val(comp, "airConditionerMode", "airConditionerMode")) or "off") if zone_on else "off"
        payload[f"{key}_temperature"] = val(comp, "temperatureMeasurement", "temperature")
        payload[f"{key}_setpoint"] = val(comp, "thermostatCoolingSetpoint", "coolingSetpoint")
    fsv = fsv_map(main)
    if _curve_base and all(i in fsv for i in CURVE_IDS):
        payload["curve_shift"] = fsv[CURVE_IDS[0]]["value"] - _curve_base[CURVE_IDS[0]]
    away = val(main, "custom.outingMode", "outingMode")
    if away in ("on", "off"):
        payload["away"] = away
    payload.update(ehs_cycle(main))


def cmd(capability, command, arguments=None, component="main"):
    c = {"component": component, "capability": capability, "command": command}
    if arguments:
        c["arguments"] = arguments
    return c


# Vacuum command mapping (edit here if a command does not work on your model).
# Mapped onto robotCleanerMovement, which POWERBOT / Jet Bot report and accept
# directly (states seen on-device: cleaning, pause, homing, stop, charging...).
def vacuum_command(payload):
    table = {
        "start": [cmd("robotCleanerMovement", "setRobotCleanerMovement", ["cleaning"])],
        "stop": [cmd("robotCleanerMovement", "setRobotCleanerMovement", ["stop"])],
        "pause": [cmd("robotCleanerMovement", "setRobotCleanerMovement", ["pause"])],
        "return_to_base": [cmd("robotCleanerMovement", "setRobotCleanerMovement", ["homing"])],
    }
    return table.get(payload)


VAC_STATE_MAP = {
    "charged": "docked", "charging": "docked", "chargingForRemainingJob": "docked",
    "homing": "returning", "cleaning": "cleaning", "moving": "cleaning",
    "exploring": "cleaning", "monitoring": "cleaning", "patrol": "cleaning",
    "point": "cleaning", "after": "cleaning", "washing_mop": "cleaning",
    "paused": "paused", "pause": "paused",
    "idle": "idle", "powerSaving": "idle", "reserve": "idle", "off": "idle",
    "alarm": "error", "error": "error",
}


# --------------------------------------------------------------------------
# State publishing
# --------------------------------------------------------------------------
def publish_health(cl, d):
    try:
        state = get_health(d.id).get("state")
    except Exception as e:
        log.warning("Health %s failed: %s", d.name, e)
        state = None
    online = state != "OFFLINE"     # unknown health keeps the entities available
    if online != d.online:
        log.info("%s is %s in SmartThings", d.name, "online" if online else "OFFLINE")
    d.online = online
    cl.publish(d.avail_topic(), "online" if online else "offline", retain=True)


def publish_state(cl, d):
    publish_health(cl, d)
    try:
        st = get_status(d.id)
    except Exception as e:
        log.error("Status %s failed: %s", d.name, e)
        return
    main = st.get("components", {}).get("main", {})
    payload = {}
    for cap, attr, key, *_ in SENSORS:
        if cap in main:
            v = val(main, cap, attr)
            if v is not None:
                payload[key] = v
    for cap, attr, key, *_ in BINARIES:
        if cap in main:
            v = val(main, cap, attr)
            if v is not None:
                payload[key] = v
    power, energy = extract_power_energy(main)
    if power is not None:
        payload["power"] = power
    if energy is not None:
        payload["energy"] = energy
    if "switch" in main:
        payload["switch"] = val(main, "switch", "switch")
    if "samsungce.ehsThermostat" in main:
        ehs_state(st, payload)
    elif "airConditionerMode" in main:
        sw = val(main, "switch", "switch")
        payload["ac_mode"] = "off" if sw == "off" else val(main, "airConditionerMode", "airConditionerMode")
        payload["ac_fan"] = val(main, "airConditionerFanMode", "fanMode")
    if "audioVolume" in main:
        payload["volume"] = val(main, "audioVolume", "volume")
    if "audioMute" in main:
        payload["mute"] = val(main, "audioMute", "mute")
    for incap in ("mediaInputSource", "samsungvd.mediaInputSource"):
        if incap in main:
            payload["input_source"] = val(main, incap, "inputSource")
            break
    cl.publish(d.state_topic(), json.dumps(payload), retain=True)

    if "vacuum" in d.supports:
        op_state = val(main, "samsungce.robotCleanerOperatingState", "operatingState")
        movement = val(main, "robotCleanerMovement", "robotCleanerMovement")
        # A clear "on the dock" signal wins; otherwise go by movement.
        if op_state in ("charged", "charging", "chargingForRemainingJob"):
            state = "docked"
        else:
            state = VAC_STATE_MAP.get(movement or op_state, "idle")
        vac = {"state": state}
        turbo = val(main, "robotCleanerTurboMode", "robotCleanerTurboMode")
        if turbo is not None:
            vac["fan_speed"] = turbo
        cl.publish(f"{BASE}/{d.id}/vacuum_state", json.dumps(vac), retain=True)


# --------------------------------------------------------------------------
# MQTT
# --------------------------------------------------------------------------
DEVICES = {}            # device_id -> Device
_cmd_index = {}         # topic -> (device, object_id)


def mqtt_config():
    # 1) Manual options win if provided (most portable; works with any broker).
    if MQTT_HOST:
        log.info("Using MQTT from add-on options: %s:%s", MQTT_HOST, MQTT_PORT)
        return {"host": MQTT_HOST, "port": MQTT_PORT,
                "username": MQTT_USER, "password": MQTT_PASS, "ssl": MQTT_SSL}
    # 2) Otherwise ask the Supervisor for the MQTT service.
    sup = os.environ.get("SUPERVISOR_TOKEN")
    if not sup:
        raise RuntimeError("No SUPERVISOR_TOKEN and no mqtt_host option set")
    req = urllib.request.Request("http://supervisor/services/mqtt")
    req.add_header("Authorization", "Bearer " + sup)
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Supervisor /services/mqtt -> {e.code}: "
                           f"{e.read().decode(errors='replace')}")
    data = (body or {}).get("data") or {}
    if not data.get("host"):
        raise RuntimeError("Supervisor returned no MQTT host (data=%s)" % body)
    log.info("Using MQTT from Supervisor service: %s:%s", data.get("host"), data.get("port"))
    return data


client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="smartthings_bridge")


def on_connect(cl, userdata, flags, rc, props):
    log.info("MQTT connected (%s)", rc)
    cl.publish(AVAIL, "online", retain=True)
    for d in DEVICES.values():
        for comp, obj in d.stale:
            cl.publish(f"{DISC}/{comp}/{d.uid}/{obj}/config", "", retain=True)
        for comp, obj, cfg in d.entities:
            cl.publish(f"{DISC}/{comp}/{d.uid}/{obj}/config", json.dumps(cfg), retain=True)
        for obj in d.cmd_handlers:
            topic = d.cmd_topic(obj)
            _cmd_index[topic] = (d, obj)
            cl.subscribe(topic)
    log.info("Published discovery for %d devices, %d command topics",
             len(DEVICES), len(_cmd_index))


def on_message(cl, userdata, msg):
    payload = msg.payload.decode(errors="replace").strip()
    entry = _cmd_index.get(msg.topic)
    if not entry:
        return
    d, obj = entry
    handler = d.cmd_handlers.get(obj)
    log.info("CMD %s [%s.%s] <- %s", d.name, d.id[:8], obj, payload)
    try:
        commands = handler(payload)
        if not commands:
            log.warning("No command mapping for %s=%s", obj, payload)
            return
        if obj in d.sequential:
            d.last_cmd[obj] = commands
            threading.Thread(target=send_sequential, args=(cl, d, obj, commands), daemon=True).start()
            return
        send_commands(d.id, commands)
        threading.Timer(3.0, lambda: publish_state(cl, d)).start()
    except Exception as e:
        log.error("Command %s/%s failed: %s", d.name, obj, e)


def send_sequential(cl, d, obj, commands, retry=True):
    try:
        for i, c in enumerate(commands):
            if i:
                time.sleep(SEQUENTIAL_GAP)
            send_commands(d.id, [c])
    except Exception as e:
        log.error("Command %s/%s failed: %s", d.name, obj, e)
        return
    threading.Timer(3.0, lambda: publish_state(cl, d)).start()
    verify = d.cmd_verify.get(obj)
    if verify:
        threading.Timer(VERIFY_DELAY, verify, args=(cl, d, obj, commands, retry)).start()


def verify_fsv(cl, d, obj, commands, retry):
    """Re-send FSV setValue commands the unit did not apply; one retry, then log an error."""
    if d.last_cmd.get(obj) is not commands and retry:
        return      # a newer command for this object was sent since
    try:
        fsv = fsv_map(get_status(d.id).get("components", {}).get("main", {}))
    except Exception as e:
        log.warning("Verify %s/%s failed: %s", d.name, obj, e)
        return
    missed = [c for c in commands if fsv.get(str(c["arguments"][0]), {}).get("value") != c["arguments"][1]]
    if not missed:
        log.info("Verified %s/%s: %s", d.name, obj, [c["arguments"] for c in commands])
        return
    got = {str(c["arguments"][0]): fsv.get(str(c["arguments"][0]), {}).get("value") for c in missed}
    if retry:
        log.warning("%s/%s not applied (unit has %s); re-sending %s", d.name, obj, got,
                    [c["arguments"] for c in missed])
        send_sequential(cl, d, obj, missed, retry=False)
    else:
        log.error("%s/%s still not applied after a retry (unit has %s)", d.name, obj, got)


client.on_connect = on_connect
client.on_message = on_message


# --------------------------------------------------------------------------
# Discovery filter
# --------------------------------------------------------------------------
def wanted(dev):
    name = (dev.get("label") or dev.get("name") or "").lower()
    did = dev.get("deviceId", "").lower()
    hay = name + " " + did
    if INCLUDE and not any(s in hay for s in INCLUDE):
        return False
    if any(s in hay for s in EXCLUDE):
        return False
    return True


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    # 1) Resolve MQTT first — before any device/API calls — so a misconfig
    #    doesn't make us re-poll 17 devices on every restart.
    cfg = None
    while cfg is None:
        try:
            cfg = mqtt_config()
        except Exception as e:
            log.error("MQTT not available: %s", e)
            log.error("Fix: set mqtt_host (e.g. core-mosquitto) + mqtt_username / "
                      "mqtt_password in the add-on options, or make sure the Mosquitto "
                      "add-on is running. Retrying in 60s.")
            time.sleep(60)

    # 2) Token
    try:
        token()
    except Exception as e:
        log.error("Startup token error: %s", e)

    # 3) Discover and map devices
    try:
        devs = list_devices()
    except Exception as e:
        log.error("Device list failed: %s", e)
        devs = []
    log.info("Account has %d devices", len(devs))
    for dev in devs:
        if not wanted(dev):
            continue
        model = build_model(dev)
        if model:
            DEVICES[model.id] = model
            log.info("Mapped: %s (%d entities)", model.name, len(model.entities))
    log.info("Exposing %d devices", len(DEVICES))

    # 4) Connect to MQTT (discovery is published from on_connect)
    if cfg.get("username"):
        client.username_pw_set(cfg["username"], cfg.get("password") or None)
    use_ssl = str(cfg.get("ssl", False)).lower() in ("true", "1")
    # Safety net: port 1883 is the standard plaintext MQTT port. SSL there
    # always fails with an EOF handshake error, so ignore the flag in that case.
    if use_ssl and int(cfg.get("port", 1883)) == 1883:
        log.warning("mqtt_ssl is enabled but port is 1883 (plaintext MQTT). "
                    "Ignoring SSL. Use port 8883 if you really want TLS.")
        use_ssl = False
    if use_ssl:
        client.tls_set(cert_reqs=ssl.CERT_NONE)
        client.tls_insecure_set(True)
    client.will_set(AVAIL, "offline", retain=True)
    # Retry the MQTT connection instead of crashing the whole add-on (which
    # would restart in a tight loop and hammer the token endpoint).
    while True:
        try:
            client.connect(cfg["host"], int(cfg["port"]), keepalive=60)
            break
        except Exception as e:
            log.error("MQTT connect to %s:%s failed: %s", cfg["host"], cfg["port"], e)
            log.error("Check mqtt_host / mqtt_port / mqtt_ssl. For the Mosquitto "
                      "add-on use host core-mosquitto, port 1883, mqtt_ssl: false. "
                      "Retrying in 15s.")
            time.sleep(15)
    client.loop_start()

    try:
        while True:
            for d in list(DEVICES.values()):
                publish_state(client, d)
            time.sleep(POLL)
    except KeyboardInterrupt:
        pass
    finally:
        client.publish(AVAIL, "offline", retain=True)
        client.loop_stop()
        client.disconnect()


if __name__ == "__main__":
    main()
