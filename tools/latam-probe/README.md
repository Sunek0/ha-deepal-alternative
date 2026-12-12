# LatAm S05 probe

Read-only diagnostic for a Deepal S05 (`carPlatform: 2`, `protocolType: MQTT`) on the
Latin-American gateway (`m.mx.changanauto.link`). It runs on the tester's computer and answers the
open questions from the 2026-11-29 LatAm diagnostic **before** any integration change:

- Does the login return `userId` (and `caUserId`/`cacUserId`)?
- Does the legacy `/intl-app-gw/intl-app-car-condition/api/vehicle/condition` service exist?
- Which `getConnConf` body does the Mexican gateway accept?
- Which account id does `getAuthTokenByUserId` accept?
- Do the REST control routes exist, or are they also missing?
- Which parameters does the car actually report over MQTT?

It never publishes a control command, a wake or a `properties/set`. The only MQTT writes are the
`loginout` handshake, the single `properties/get` read and the protocol acknowledgements.

## What it does

1. Reads a Deepal entry copied from Home Assistant (`.storage/core.config_entries`) or logs in with
   the account email.
2. Prints which account ids the session carries (presence only, never the values).
3. Lists the vehicles and selects the first `protocolType: MQTT` one, or `--vehicle`.
4. Calls `function-config` with `vehicleId`, `carId` and `vin` and records each gateway code.
5. Calls the legacy condition endpoint once and classifies the result: available, 404 of nginx
   (route absent) or business error.
6. Calls `getConnConf` with the body the SDK sends today and with the body captured from the
   official iOS client (`tuid`, `deviceType` as string, `deviceId = userId`).
7. Calls `getAuthTokenByUserId` with `userId`, `caUserId` and `cacUserId` when the session has them.
8. Optionally checks the REST control routes with read-only queries (`security-code/get-status` and
   `condition-inquiry`): a 404 of nginx means the route is not deployed; a JSON business error means
   it exists but rejected the empty body.
9. Optionally opens one MQTT session with the config/token that worked, publishes `properties/get`
   and prints the raw parameter keys (values redacted).

## Requirements

- Python 3.10 or newer.
- The SDK from this repository. From a clone of the public mirror:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e deepal_sdk
```

The script adds `deepal_sdk` to `sys.path` on its own, but `httpx`, `pydantic` and `cryptography`
must be installed (the line above installs them).

## Usage

### Option A: reuse the entry copied from Home Assistant (recommended)

Point `--entry-file` at Home Assistant's `core.config_entries` (the probe picks the Deepal entry) or
at a private JSON copy of one entry. The entry data must contain at least `access_token`;
`refresh_token`, `cac_token`, `user_id`, `device_id`, `country` and `environment` improve the probe.

```bash
# Read HA storage directly, or copy the Deepal entry to a private file
python tools/latam-probe/probe.py \
    --entry-file /mnt/ha-config/.storage/core.config_entries
```

If you prefer a small private copy:

```bash
python - <<'PY'
import json
src = json.load(open("/mnt/ha-config/.storage/core.config_entries"))
entry = next(e for e in src["data"]["entries"] if e.get("domain") == "deepal")
json.dump(entry["data"], open("deepal-entry.json", "w"), indent=2)
PY
python tools/latam-probe/probe.py --entry-file deepal-entry.json
```

The probe uses the stored access token as-is and **never refreshes it**, so it cannot rotate the
refresh token and log the integration out. If the token is expired, open the integration once so it
refreshes, or use option B.

### Option B: log in with the account

```bash
# 1. Ask for an email code (the same flow as the integration)
DEEPAL_EMAIL=you@example.com python tools/latam-probe/probe.py --send-email-code

# 2. Run the probe with the code
DEEPAL_EMAIL=you@example.com DEEPAL_CODE=123456 \
    python tools/latam-probe/probe.py --country EC --environment release_znm

# Or with the email password (the body is still marked unverified in the SDK)
DEEPAL_EMAIL=you@example.com DEEPAL_PASSWORD=secret \
    python tools/latam-probe/probe.py --country EC
```

The login prints the presence of `userId`, `caUserId` and `cacUserId`. That is the first answer the
2026-11-29 diagnostic needs.

### Options

| Option | Meaning |
| --- | --- |
| `--entry-file <path>` | HA `core.config_entries` copy, a single entry dict or a token JSON |
| `--vehicle <car-id-or-vin>` | probe a specific vehicle (default: the first MQTT one) |
| `--country EC` | sales country sent to the gateway (default `EC`) |
| `--environment release_znm` | regional environment (default `release_znm`) |
| `--send-email-code` | send an email code and exit |
| `--list-vehicles` | print the account vehicles and exit |
| `--no-mqtt` | skip the MQTT condition read |
| `--probe-control-routes` | check whether the REST control routes exist |
| `--timeout 30` | HTTP and MQTT timeout |
| `--report latam-probe-report.json` | redacted JSON report path |
| `--api-logging` | log the SDK API responses (redacted) |

## The interesting run

```bash
DEEPAL_EMAIL=you@example.com DEEPAL_CODE=123456 \
    python tools/latam-probe/probe.py \
    --country EC --environment release_znm \
    --probe-control-routes --report ~/latam-probe-report.json
```

Before the MQTT step:

- **Disable the Deepal entry in Home Assistant** (or stop the Deepal app session on the phone). Two
  clients with the same login identity can kick each other. The REST steps do not need this.
- Keep the car awake if possible. The `properties/get` can wake it, but a sleeping car may answer
  late or not at all.

## What to send back

Send the generated `latam-probe-report.json`. It is redacted: tokens, account and car ids, VIN,
plate, `$vdp` device segments, location and the encrypted `sers`/`rs` blobs are masked. It keeps the
error codes, HTTP statuses, broker host/port, topic types and the MQTT parameter keys, which is what
we need.

If the report is not enough, also send the console output. Do **not** send the entry file or the
tokens.

## How to read the result

| Observation | Meaning |
| --- | --- |
| `userId present: False` after a fresh login | The LatAm login does not return `userId`. The MQTT path needs a fallback (`caUserId`/`cacUserId`) or the profile endpoint. |
| `userId present: True` but the HA entry has no `user_id` | The entry was created by an older version or without a full login. Re-authenticate the entry; the probe proves the login can provide it. |
| `condition available: False`, `kind: route_absent` | The legacy condition service is not deployed on `m.mx`. The integration must not depend on it for MQTT vehicles. |
| `sdk-current: fail`, `app-captured: OK` | The gateway wants the app body (`tuid`, `deviceType` as string, `deviceId = userId`). Add it as a fallback in the SDK. |
| `sdk-current: OK` | The current SDK body is fine; the LatAm failure is elsewhere (most likely the missing `user_id`). |
| `userId: fail`, `caUserId`/`cacUserId: OK` | The MQTT auth token needs the CA account id, not `userId`. Extend the token fallback. |
| `control_routes: route_absent` | The REST control service is not deployed either. Remote controls need the VOT/MQTT command path, a separate change. |
| `control_routes: route_present_business_error` | The control routes exist; the empty body was rejected. Test a real command before assuming they are broken. |
| `mqtt: OK` with parameter keys | Those are the real wire keys. Compare them with `normalize_s05_params`; only add mappings that are actually present. |
| `mqtt: fail` with a CONNACK reason | The broker rejected the identity/token. Send the reason; it decides between a token issue and a topic/identity issue. |

## Safety

- **Read-only:** no lock, climate, window, charge or wake commands. No `properties/set`.
- **No token rotation:** the stored access token is used as-is. A login creates a normal session but
  does not touch the integration's stored refresh token.
- **One MQTT session:** the MQTT step opens one short session, reads one condition and disconnects.
  It can conflict with the phone app or the integration's live session; disable one of them first.
- **Redacted output:** the report masks every identifier and secret. Still, review it before you
  publish it in an issue.
- **Not a production path:** the `getConnConf` variants are diagnostic experiments. The SDK keeps its
  strict production behavior (one endpoint, one body) until a variant is confirmed and implemented.
