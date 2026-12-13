# smartHome

A lightweight home automation controller: Modbus TCP devices, a REST API and a
small live dashboard. Built to replace a full Home Assistant install for a
handful of devices (door lockers + a Panasonic heat exchanger).

## Features

- Modbus TCP switches (coils or holding registers) with optional verify-read
- Modbus sensors polled on per-sensor intervals (int16/uint16/int32/uint32/float32/custom struct)
- Automation rules: trigger actions on time, sensor thresholds, switch states and weather
- Weather integration (QWeather, China-friendly) exposed as live sensor entities
- REST API protected by a bearer token
- Web dashboard with live WebSocket updates and polling fallback
- Runtime editing of device/entity settings from the dashboard, persisted back to `config.yaml`
- Runs in a single process; no database, no add-ons

## Quick start

Requires Python 3.9 or newer.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# edit config.yaml: set api_token and your device addresses
.venv/bin/python -m app
```

Open <http://localhost:8080> and paste the `api_token` from `config.yaml`.

## Configuration

All configuration lives in `config.yaml` (path overridable with
`SMART_HOME_CONFIG`, token overridable with `SMART_HOME_TOKEN`).

```yaml
server:
  host: 0.0.0.0
  port: 8080
  api_token: "a-long-random-string"
  shutdown_timeout: 10   # seconds to wait for open connections on shutdown

modbus:
  - name: unit_door_locker
    host: 10.0.0.30
    port: 502
    slave: 1
    timeout: 5            # seconds, optional
    reconnect_interval: 5 # seconds between reconnect attempts, optional
    switches:
      - id: unit_door_locker1
        name: Unit Door Locker 1
        type: coil          # coil | holding (default coil)
        address: 2
        command_on: 1       # value written for on (default 1)
        command_off: 0      # value written for off (default 0)
        verify_delay: 1     # seconds to wait before reading state back (0 = no verify)
        scan_interval: 30   # optional periodic state refresh in seconds
        pulse_duration: 10  # optional: switch off again this many seconds after 'on'
    sensors:
      - id: exchanger_warning_value
        name: Exchanger Warning Value
        address: 15
        data_type: int16    # int16 | uint16 | int32 | uint32 | float32 | custom
        scan_interval: 10
        unit: H             # optional
        scale: 1.0          # optional multiplier
        precision: 1        # optional rounding
      - id: exchanger_timer
        address: 17
        data_type: custom
        count: 3            # number of 16-bit registers
        struct: "=BBBBBB"   # struct format applied to the register bytes
```

Entity IDs are exposed as `switch.<id>` and `sensor.<id>`.

Sensors with enumerated numeric values can declare their labels under `options`.
The keys are decoded values after applying scale and precision. For example, a
device whose documentation defines 0 as Standby and 3 as Boost can use:

```yaml
      - id: ventilation_mode
        address: 2
        data_type: int16
        options:
          0: Standby
          3: Boost
```

Use the mappings from your device documentation. Raw readings stay numeric; the
dashboard displays their labels and the Playground uses these choices for
**Equals** conditions and simulated readings. Weather condition labels and
switch on/off choices are provided automatically through entity
`attributes.options` as `{ "value": ..., "label": ... }` entries, including
when those entities are offline.

A switch with `pulse_duration` set switches off automatically that many seconds
after it is turned on (from the dashboard or the API). The `duration` field in a
`set` request overrides the configured value for that call.

## Automation rules

Rules watch the entity state store (and the clock) and run actions when their
conditions hold. Define them under a top-level `rules:` key:

```yaml
rules:
  - id: close_locker_on_high_temp
    name: Close locker when the room is too hot
    enabled: true                 # optional, default true
    match: all                    # "all" (default) or "any"
    time:                         # optional: fire at a clock time
      at: "22:00"                 #   HH:MM daily in server-local time
      # every: "1h"               #   or repeat on an interval ("30m", "2h", "90s")
      # days: [0, 1, 2, 3, 4]     #   optional Mon..Sun filter (0=Mon, 6=Sun) for "at"
    numeric:                      # optional: compare a sensor against thresholds
      - entity: sensor.exchanger_warning_value
        above: 30                 # value > 30
        # below: 40               # and value < 40 (optional)
    switch:                       # optional: require a switch state
      - entity: switch.exchanger_state
        state: on
    weather:                      # optional: compare a weather sensor
      - entity: sensor.weather_today_condition
        equals: "rain"            # or above:/below: for numeric fields
    actions:                      # required: what to do when it fires
      - entity: switch.unit_door_locker1
        state: off
      - entity: switch.unit_door_locker2
        state: on
        duration: 10              # optional pulse: auto-off after 10s
```

(`on`/`off` may be written with or without quotes — both are accepted.)

- **Fire-on-change**: a rule runs its actions once when the conditions
  transition from false to true. While a condition stays true (e.g. the room
  stays above 30°C all afternoon) nothing re-fires. After it goes false and
  true again, the rule fires again.
- **Time conditions** can be a fixed daily time (`at: "22:00"`), optionally
  filtered to weekdays via `days:`, or a repeating interval (`every: "1h"`,
  aligned to whole multiples — `1h` fires at the top of each hour).
- **Any combination** of `time`/`numeric`/`switch`/`weather` conditions is
  allowed; `match: all` requires every condition, `match: any` requires at
  least one.
- Rules are re-evaluated whenever a referenced entity changes and at every time
  boundary. Disabled rules (`enabled: false`) never fire and can be toggled
  live from the dashboard.

### Playground (dry-run)

The **Playground** is a rule editor for private drafts. Start with a copy
of a configured rule, or choose **New draft** to build conditions and actions from scratch,
even when no automations are configured. Editing or evaluating a draft never
saves to configuration, changes a live rule, or executes device actions.

- **Add, edit, and delete conditions**: choose a sensor, switch, weather, or time
  condition. Select the entity from a dropdown showing names and IDs, filtered
  by condition type. Change the comparison, threshold, required switch state,
  weather value, or schedule. Sensor ranges use exclusive bounds (`above < value < below`).
- **Enum values**: weather conditions and sensors with declared `options` show
  labeled value dropdowns for **Equals** comparisons and test values. Numeric
  enums also support range comparisons and display their known values as a guide.
  Existing values absent from the list remain visible and are marked as unknown.
  Sensors without declared choices keep numeric inputs; the app cannot infer a
  complete set of mode/status meanings from a single reading.
- **Choose the relationship**: AND (`all`) requires every condition to pass;
  OR (`any`) requires at least one. The editor uses one flat group and supports
  one time condition, matching the automation engine.
- **Add, edit, and delete actions**: choose a target switch and turn it on or off.
  An on action can include a duration in seconds, after which it would turn off.
  An empty duration uses the switch's configured pulse duration, or leaves it on
  if it has no default pulse. Copies of existing rules include their actions.
- **Test values**: simulate entity readings and server-local date/time without
  changing live state. Leave fields empty to use live readings/current time.
  **Reset test values** clears simulations while keeping the edited conditions.
- **Evaluate draft** validates the conditions and shows PASS/FAIL for each,
  the value used, and the combined verdict. The action preview shows each command
  in order as **WOULD RUN** when conditions pass or **SKIPPED** when they fail,
  including effective pulse durations and target availability. This previews a
  single matching evaluation; it never sends commands or schedules auto-off tasks.
  Editing conditions, actions, or test values invalidates the previous result.
- **Save as automation**: after evaluating a draft with at least one action,
  review the result, enter a name, and save. Both a PASS and an expected FAIL are
  valid test results. Saving creates a new **disabled** automation in configuration
  and the Automations tab; it does not overwrite the rule used as the draft source.
  Only the verified conditions and actions are saved, excluding simulated readings
  and time. Enable the saved rule in **Automations** when ready to use real devices.
  Enabling checks live conditions immediately and may run its actions if they hold.
- Drafts and test values survive dashboard polling and switching rules or tabs
  within the page. **Restore source rule** reloads its conditions and actions.
  **New draft** clears the blank draft. Reloading the page discards unsaved drafts;
  saved automations survive page reloads and server restarts.

The draft API accepts the complete condition set and an optional ordered list
of actions, with no rule ID:

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"conditions":{"match":"all","numeric":[{"entity":"sensor.exchanger_warning_value","above":25}],"time":{"at":"22:00"}},"actions":[{"entity":"switch.unit_door_locker1","state":"on","duration":5}],"overrides":{"sensor.exchanger_warning_value":35},"now":"22:00"}' \
     http://localhost:8080/api/playground/evaluate
```

Response: per-condition `passed`/`operator`/`used`/`current`/`overridden`,
`match`, the overall `holds`, and the simulated `now` (if supplied). `now`
accepts `HH:MM`, `HH:MM:SS`, or an ISO 8601 date/time; values without a timezone
use the server's local timezone. Invalid drafts return 422.

The response also includes `actions`, each with `entity`, `state`, requested
`duration`, `effective_duration` (including the switch default), `would_run`, and
the live `current`/`available` values. Action targets must be configured switches;
duration must be positive and finite and is only valid for an on action. An
omitted or empty action list still allows condition-only evaluation.

Evaluations with actions also return a `verification_token`. To save that exact
draft, POST to `/api/rules` with `name`, the evaluated `conditions` and `actions`,
and `verification_token`. The response is the saved rule with `enabled: false`.
The save endpoint rejects simulation fields and enablement. Editing the draft or
restarting the server requires evaluation again. Repeating the same save request
returns the same rule instead of creating a duplicate. Unknown entity references
cannot be saved as automations.

The existing `/api/playground/rules/{rule_id}` endpoint also remains available
to evaluate a configured rule using `{"overrides": {...}, "now": "22:00"}`.

### Weather (QWeather)

Readings can be pulled from [QWeather](https://dev.qweather.com) — a China-based
provider with a free tier — and exposed as live sensor entities:

```yaml
weather:
  api_key: "your-qweather-api-key"
  location: "101010100"   # QWeather LocationID (ADCode for China cities)
  scan_interval: 900      # seconds between fetches, default 900
```

The fetcher publishes these entities (available when weather is configured):

`sensor.weather_temperature`, `sensor.weather_feels_like`,
`sensor.weather_humidity`, `sensor.weather_wind_speed`,
`sensor.weather_condition` (label like `sunny`, `moderate-rain`),
`sensor.weather_today_high`, `sensor.weather_today_low`,
`sensor.weather_today_condition`.

Use them in rule conditions like any other sensor (`numeric` with `above`/`below`
for numbers, or `weather` with `equals` for the condition labels).

## API

All endpoints except `/api/health` require `Authorization: Bearer <api_token>`.

| Method | Path | Description |
| ------ | ---- | ----------- |
| GET | `/api/health` | Service and device connection status |
| GET | `/api/entities?domain=switch` | List entities (optional domain filter) |
| GET | `/api/entities/{entity_id}` | Get one entity |
| POST | `/api/entities/{entity_id}/set` | Switch: `{"state": "on"}` or `{"state": "off"}`; `{"state": "on", "duration": 5}` auto-off after 5s |
| GET | `/api/devices` | List devices with editable connection settings |
| PATCH | `/api/devices/{device_name}` | Update device settings (host/port/slave/timeout/reconnect_interval) |
| PATCH | `/api/entities/{entity_id}` | Update entity settings (address/scan_interval/scale/name/...) |
| GET | `/api/rules` | List automation rules with runtime state |
| POST | `/api/rules` | Save a verified Playground draft as a disabled automation: `{"name": "...", "conditions": {...}, "actions": [...], "verification_token": "..."}` |
| PATCH | `/api/rules/{rule_id}` | Toggle a rule (`{"enabled": false}`) or rename it |
| POST | `/api/playground/evaluate` | Evaluate conditions and preview actions: `{"conditions": {"match": "all", "numeric": [...]}, "actions": [...], "overrides": {...}, "now": "22:00"}`; no device commands or configuration changes |
| POST | `/api/playground/rules/{rule_id}` | Dry-run a rule's conditions (no actions executed); `{"overrides": {...}, "now": "22:00"}` for what-if values and a simulated clock |
| GET | `/api/weather` | Weather provider settings |
| PATCH | `/api/weather` | Update weather settings (api_key/location/scan_interval) |
| WS | `/ws?token=<api_token>` | Live state stream (snapshot + `state_changed` events) |

Example:

```bash
curl -H "Authorization: Bearer $TOKEN" http://localhost:8080/api/entities
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"state":"on"}' http://localhost:8080/api/entities/switch.exchanger_state/set

# pulse: on, then off again after the configured pulse_duration
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"state":"on"}' \
     http://localhost:8080/api/entities/switch.unit_door_locker2/set

# pulse with an explicit duration in seconds (overrides pulse_duration)
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"state":"on","duration":5}' \
     http://localhost:8080/api/entities/switch.unit_door_locker2/set

# list automations and toggle one off
curl -H "Authorization: Bearer $TOKEN" http://localhost:8080/api/rules
curl -X PATCH -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"enabled":false}' http://localhost:8080/api/rules/close_locker_on_high_temp

# weather settings
curl -H "Authorization: Bearer $TOKEN" http://localhost:8080/api/weather
```

## iOS Shortcuts

iOS Shortcuts can flip a switch from the Home Screen, Siri or an automation.
Create one shortcut per action:

1. Open the **Shortcuts** app, tap **+**, and add a **Get Contents of URL**
   action.
2. Set the URL to the entity's `set` endpoint, e.g.
   `http://<target>:8080/api/entities/switch.unit_door_locker2/set`.
3. Expand **Show More** and set:
   - **Method**: `POST`
   - **Headers**: `Authorization` = `Bearer <api_token>` and
     `Content-Type` = `application/json`
   - **Request Body**: `JSON` with a `state` field set to `on` (or `off`)
4. Name the shortcut (e.g. "Unlock Unit Door 2") and tap **Done**.
5. Optional: add a **Show Notification** action using the request result.
6. Add it to the Home Screen from the share sheet, or run it via Siri by
   name.

To control both states from one shortcut, add a **Choose from Menu** action
with On/Off entries and use the chosen value in the `state` field.

Notes:

- To use a timed on, add a `duration` (Number) field next to `state` in the
  JSON body.
- The token is `server.api_token` in `config.yaml`; iOS asks for Local
  Network permission the first time a shortcut calls the service.
- A switch with `verify_delay` (e.g. `unit_door_locker2` waits 10s) only
  returns after reading the state back, so the shortcut waits accordingly.
- If the service is behind a reverse proxy with TLS, use the `https://` URL.
- Shortcuts store the token in the shortcut itself; keep it off shared
  devices or lock it down as you would the dashboard token.

## Deploy on Raspberry Pi (systemd)

```bash
sudo apt update && sudo apt install -y python3-venv
sudo mkdir -p /opt/smart-home
sudo chown "$USER":"$USER" /opt/smart-home
# copy the project into /opt/smart-home (git clone, scp, ...)
cd /opt/smart-home
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# edit /opt/smart-home/config.yaml and set a strong api_token
sudo cp deploy/smart-home.service /etc/systemd/system/smart-home.service
sudo systemctl daemon-reload
sudo systemctl enable --now smart-home
systemctl status smart-home
journalctl -u smart-home -f
```

Adjust `User=`/`Group=` and paths in the unit file if you do not deploy as `pi`
and `/opt/smart-home`.

### One-shot install (dedicated user + systemd user service)

Build a release tarball (on the development machine):

```bash
./deploy/package.sh          # -> dist/smartHome-<version>.tar.gz (+ .sha256)
```

Copy it to the target, extract it, then install:

```bash
tar -xzf smartHome-<version>.tar.gz
cd smartHome-<version>
sudo ./deploy/install.sh
```

Creates a dedicated `smartHome` user, installs the app and a virtualenv into
`/home/smartHome/.smartHome`, installs a systemd *user* unit
(`deploy/smart-home.user.service`), a `smart-home-ctl` control wrapper in
`/usr/local/bin` and enables lingering so it starts at boot. Re-running the
script upgrades the code and dependencies while keeping `config.yaml`.

## Operations

Open the dashboard at `http://<target>:8080` (or the configured
`server.host`/`server.port`) and paste the `api_token` from `config.yaml`.

The one-shot install runs smartHome as a systemd *user* service for the
`smartHome` account. Since that account has no login shell, `systemctl --user`
needs its runtime directory:

```bash
sudo -u smartHome env XDG_RUNTIME_DIR=/run/user/$(id -u smartHome) systemctl --user status smart-home
sudo -u smartHome env XDG_RUNTIME_DIR=/run/user/$(id -u smartHome) systemctl --user restart smart-home
sudo -u smartHome env XDG_RUNTIME_DIR=/run/user/$(id -u smartHome) systemctl --user stop smart-home
```

The installer also drops a `smart-home-ctl` wrapper in `/usr/local/bin`, so
the common commands are just:

```bash
smart-home-ctl status smart-home
smart-home-ctl restart smart-home
smart-home-ctl stop smart-home
```

Follow the logs (user-unit messages are in the system journal under the
`smartHome` UID):

```bash
sudo journalctl _UID=$(id -u smartHome) -f
```

For the `/opt/smart-home` system service from the section above, use plain
`sudo systemctl status smart-home` and `sudo journalctl -u smart-home -f`
instead.

### Edit the configuration

The live configuration is `/home/smartHome/.smartHome/config.yaml`:

```bash
sudo nano /home/smartHome/.smartHome/config.yaml
smart-home-ctl restart smart-home     # apply server.* changes
```

- `server.host`, `server.port`, `server.api_token` and
  `server.shutdown_timeout` are read at startup, so restart after changing
  them. After changing `api_token`, log in again with the new token.
- `modbus` device and entity settings can also be edited live from the
  dashboard; those updates take effect immediately and are written back to
  `config.yaml`.
- Automation rules and weather settings are defined in `config.yaml`; rule
  `enabled` can be toggled live from the dashboard (persisted to `config.yaml`).
- `SMART_HOME_CONFIG` overrides the config path and `SMART_HOME_TOKEN`
  overrides the token, e.g. via
  `smart-home-ctl edit smart-home` (adds an override drop-in).

### Upgrade

Build a new tarball with `./deploy/package.sh`, copy and extract it on the
target, then run `sudo ./deploy/install.sh` again. It refreshes the code and
dependencies, keeps `config.yaml`, and restarts the service.

### Uninstall

```bash
smart-home-ctl disable --now smart-home
sudo loginctl disable-linger smartHome
sudo rm -f /usr/local/bin/smart-home-ctl
sudo userdel -r smartHome
```

`userdel -r` deletes `/home/smartHome`, including `config.yaml`; back it up
first if needed.

## Security

- The API and dashboard can open door lockers: always set a strong
  `api_token`, and prefer binding `server.host` to your LAN interface.
- Put the service behind a reverse proxy with TLS if it is reachable from
  outside your home network.
- The dashboard stores the token in browser `localStorage`; use the **Lock**
  button on shared devices.

## Development

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
.venv/bin/ruff check .
```

The Playground browser regression runs against an isolated test server with
fake devices and temporary configuration. With Node.js and Chromium installed:

```bash
npm install --prefix /tmp/opencode/playground-browser --no-save playwright
NODE_PATH=/tmp/opencode/playground-browser/node_modules \
  PYTHON="$PWD/.venv/bin/python" CHROMIUM=/usr/bin/chromium \
  node tests/browser/playground.cjs
```

It covers condition and action editing, action previews and pulse defaults, AND/OR,
all four condition types, enum value choices, draft switching, polling while typing, validation errors,
stale responses, saving verified drafts, persistence, failed-save retries, and zero
device writes or scheduled actions during evaluation and saving.
