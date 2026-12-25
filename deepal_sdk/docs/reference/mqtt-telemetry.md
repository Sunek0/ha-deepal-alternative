# MQTT telemetry reference

Vehicles whose API reports `protocolType: MQTT` (for example the S05) do not refresh their state
over REST: the REST condition returns a frozen snapshot. The app keeps a foreground MQTT session
with the CA gateway; the SDK replicates the one-shot exchange and can keep a supervised live session.

`SDA-MQTT` vehicles (for example the E07) share the broker but read the condition through the
SDA/VOT services instead; that path is documented in
[SDA-MQTT telemetry and wake](#9-sda-mqtt-telemetry-and-wake-beta) and is still in **beta**.

## Contents

1. [Requirements](#1-requirements)
2. [Bootstrap on the CA gateway](#2-bootstrap-on-the-ca-gateway)
3. [Connection options](#3-connection-options)
4. [The exchange](#4-the-exchange)
5. [Parameter mapping](#5-parameter-mapping)
6. [Unknown and sleep semantics](#6-unknown-and-sleep-semantics)
7. [Methods](#7-methods)
8. [Live session](#8-live-session)
9. [SDA-MQTT telemetry and wake (beta)](#9-sda-mqtt-telemetry-and-wake-beta)
10. [Limitations](#10-limitations)

## 1. Requirements

- A logged-in `DeepalIntlClient` with an account id (`user_id`, or `ca_user_id`/`cac_user_id`,
  returned by the login) and a stable `device_id`.
- The vehicle's `protocol_type` must be `MQTT` or `SDA-MQTT`; use
  `DeepalIntlClient.is_mqtt_vehicle(vehicle)` to check it and `is_sda_mqtt_vehicle(vehicle)` to
  select the SDA service.
- Network access to the environment's CA gateway and MQTT broker.

## 2. Bootstrap on the CA gateway

The CA host (`ca_base_url`, see [Environments](intl-api.md#2-environments)) serves the connection
configuration and the MQTT password. All requests are POST with the same session headers and
`authorization` as the international gateway.

| Method | Endpoint | Body | Response |
| --- | --- | --- | --- |
| `get_mqtt_config(vehicle_id)` | `/user-apigw/vot-connect-conf-center/api/device/getConnConf` | `deviceId`, `carId`, `deviceType: 1`, `confTimestamp: 0`, `deviceTimestamp` (ms) | `mqttConnectionInfos[0]` with the broker URL/port and the topic maps |
| `get_mqtt_token()` | `/user-apigw/vot-connect-auth-center/api/auth/getAuthTokenByUserId` | `userId` | `authToken`, used as the MQTT password |

`getConnConf` is the only broker-configuration source. `appGetCarConfFunc` returns the vehicle
function tree (used by `get_car_function_config`) and is **not** a broker fallback, so a failed
`getConnConf` propagates its original error instead of retrying that endpoint.

The CA auth token has no cross-gateway fallback. The `/app-apigw/vot-auth` route is served by the
SDA gateway (`sda_base_url`) for the SDA broker flow; it does not exist on the CA gateway and its
token is not valid for the CA broker (`ca-rtm`). When `getAuthTokenByUserId` fails, the SDK raises
the original error (with its gateway code when present) so the coordinator can refresh the session
and retry.

`get_mqtt_token()` uses `user_id`. When the login omitted it (seen on the Latin American gateway) it
tries `ca_user_id` and then `cac_user_id`, moves to the other id if the gateway or the broker refuses
one, and keeps the id that completes a broker login. `client.mqtt_user_ids` lists the ids in trial
order; without any of them the method raises `DeepalAPIError`.

The `X-Tsp-User-Token`/`X-VCS-User-Token` headers must carry the **access token**; the CA gateway
rejects the CAC token with `APIGW_-1_7_01_004` and an empty header with `APIGW_1_7_02_001`
(verified against the production EU gateway on 2026-09-19).

## 3. Connection options

| Constructor option | Default | Purpose |
| --- | --- | --- |
| `mqtt_client_id` | `None` | Override the MQTT client id; otherwise resolved from the connection config with a fallback to the login DID |
| `mqtt_username` | `None` | Override the MQTT username; otherwise resolved from the connection config with a fallback to the login DID |
| `mqtt_keepalive` | `None` (effective 50) | Explicit keepalive override; when left unset the cluster `heartTimeInterval` governs the session |
| `mqtt_clean_start` | `True` | MQTT 5.0 clean-start flag |
| `mqtt_tls_insecure` | `False` | Disables TLS certificate and hostname verification (diagnostic; logs a warning when the context is built). The context is cached per client and rebuilt only when this option changes |

The broker limits come from `mqttConnectionInfos[0].clusterInfos[0]`: `qos` selects the SUBSCRIBE
and PUBLISH QoS (0 or 1), `timeOutInterval` bounds the TCP/TLS connect timeout (5-60 s) and
`heartTimeInterval` sets the keepalive (15-3600 s). Missing values keep the defaults 1/15/50, and
out-of-range values are clamped. A CONNACK `server_keep_alive` replaces the keepalive and a
`maximum_qos` caps the resolved QoS before SUBSCRIBE and PUBLISH.

TLS uses `ssl.create_default_context()` by default. The context is built once per client (off the
event loop) and reused by every session; changing `mqtt_tls_insecure` rebuilds it. The SDK speaks
MQTT 5.0 (protocol level 5) with an empty CONNECT properties block, like the app's Paho client.

## 4. The exchange

`s05_mqtt_condition(vehicle_id, vin=None)` runs one connection/read/close cycle:

1. Fetch the connection config and the auth token.
2. Connect over TLS to the broker (`ssl://host`, default port `8883`) with the resolved client id
   and username and the auth token as password. The CONNECT keepalive and the SUBSCRIBE/PUBLISH QoS
   come from the cluster settings; the CONNACK `server_keep_alive` and `maximum_qos` override and
   cap them. An authentication rejection (`0x86`, `0x87` or `0x8C`) raises
   `DeepalMqttAuthRejected`; the SDK drops the cached token and configuration and retries the
   exchange once with fresh bootstrap material. Any other non-zero reason code raises
   `DeepalAPIError` with the MQTT 5.0 reason description and is not retried.
3. Subscribe to the configured **subscription** topics with the effective QoS; command topics
   (`/commands/`, `/set/`, `/client/action` and the app `msgType` command values) are excluded.
   Publish topics are never
   subscribed, even when their message type is `event`: the S05 configuration lists
   `events/down` as the client publish topic and `events/up` as the event subscription. When the
   config omits the login or event topics, they are derived from the app templates
   (`$vdp/<did>/client/loginout`, `$vdp/<did>/server/loginout`,
   `$vdp/<did>/<did>/server/event`).
4. Read the SUBACK and validate it before the login. The parser skips the MQTT 5 properties block
   before reading the reason codes, so reason *n* belongs to the *n*-th sorted subscription. A
   missing packet, a different packet id, an unreadable properties block or a failure reason
   (`>= 0x80`, for example `0x87` not authorized) closes the session without publishing the login
   or wake request.
5. Publish the `loginout` message at the effective QoS (QoS 1 by default, capped by the cluster and
   CONNACK settings) with the `ReqPayLoad` envelope (`did`, `r`, `v`, `mt`, `e`, `z`, `tf`, `dt`,
   `sers` and `b` with the known `vin`/`sc`/`mc`/`uid`/`cid`/`ruid` identifiers), using a unique
   packet id.
6. The response carries a `secretKey`. Publish the `car_condition` properties request at the
   effective QoS with the payload AES-CBC encrypted (key = `secretKey`, IV = MD5 of the request id)
   over `base64 + gzip + JSON`.
7. Decrypt the `rs`/`sers` fields of the responses and accumulate the parameters of the
   `car_condition`, `BDC_Service`, `BMS_Service`, `OBC_Service` and `THU_Service` services.
8. Send `PINGREQ` when the effective keepalive expires while waiting; one `MqttPacketReader` per
   connection keeps the ping deadline and a partially read packet across reads, and acknowledges a
   QoS 1 message before its payload is decoded. Before closing, publish the
   `logout` service on the login topic at the effective QoS (only when the login completed) and
   then send `DISCONNECT` (reason code `0`). A logout failure is recorded and never prevents the
   socket from closing. The wait for the peer's close is bounded by the connect timeout; a silent
peer is aborted.

The exchange returns as soon as a `/properties/get/res` message carries more than 10 parameters, or
once the accumulated partial set exceeds 30 parameters after the request, or at the timeout
(`max(timeout, 20)` seconds) with whatever was collected. The raw decrypted parameters are kept in
`VehicleCondition.mqtt_raw_data` for diagnostics; `raw_data` holds the normalized payload that
`parse_condition` maps into the shared model.

## 5. Parameter mapping

`normalize_s05_params()` translates the S05 parameter names into the international condition shape;
the tables in [REST telemetry](intl-api.md#7-rest-telemetry) then apply unchanged.

| S05 parameter | Normalized field | Model property |
| --- | --- | --- |
| `lastUpdatedTime`, `lastUpdatedAt`, `latestDate` | `lastUpdatedAt` | `last_updated_timestamp` (seconds) |
| `soc`, `socDsp`, `remainPower` | `vehicleStatus.soc` | `battery.soc_percentage` |
| `remainedPowerMile`, `totalResidualMileage` | `vehicleStatus.drvMileage` | `battery.remaining_range_km` |
| `totalOdometer` | `vehicleStatus.totalMileage` | `total_odometer_km` |
| `engineStatus` / `powerStatusFeedBack` / `electronichandbrakeStatus` | `vehicleStatus.engineSts` / `powerStatus` / `epbSts` | `engine_on` / `power_status` / `epb_status` |
| `vehicleTemperature` | `hvac.insideTemp` (x10) | `climate.inside_temperature_c` |
| `outsideTemperature`, `externalTemperature` | `hvac.outsideTemp` (x10; source unit assumed Celsius, pending live confirmation) | `climate.outside_temperature_c` |
| `innerHumidity` | `hvac.insideHumidity` (raw tenths of g/m³) | `climate.absolute_humidity` / `climate.relative_humidity` |
| `airConditioningSetTemperature` | `hvac.remoteTemp` (x10) | `climate.target_temperature_c` |
| `airStatus` | `hvac.acStatus` | `climate.power_on` |
| `frontDefrostStatus` | `hvac.defrostStatus` | `climate.defrost_on` |
| `airPurifierStatus` | `hvac.insideAirQualityLevel` | `climate.air_quality_level` |
| `airConditioningHairRatings` | `hvac.fanLevel` | `climate.fan_level` |
| `ChrgSts` | `charge.chargeStatus` (state enum: `0` not charging, `1` AC connected, `2` DC connected, `3` AC charging, `4` DC charging, `5` charging stopped/finished, `8` AC connected and waiting for the scheduled charge window; anything else unknown) | `battery.charging_status` |
| `acChargeGunConnectionState`, `dcDhargeGunConnectionState`, `dcChargeGunConnectionState` | `charge.chargeConStatus` (`0` not connected, any other reported value connected). State `0` ignores these raw fields for every S05; state `5` uses the DC field to choose the gun (see below) | `battery.charger_connected` |
| `BattACChrgInCurr` / `BattDCChrgInCurr` | `charge.acChargeCurrent` / `dcChargeCurrent` and `chargeCurrent` (the field of the active state; the other is zeroed when reported; readings whose absolute value exceeds the applicable ceiling become unknown: `600 A` for the S05 BEV and an unknown model, `250 A` for the S05 PHEV; negative readings are exposed as their magnitude) | `battery.ac_charge_current_a` / `dc_charge_current_a`, `charge_current_a` |
| `chargDeltMins` | `charge.remainChargeTime` (`8191` sentinel to unknown) | `battery.remaining_charge_time_min` |
| `remainingFuel` / `remainedOilMile` | `fuel.leftPercent` / `fuel.remainingRange` | `fuel.level_percent` / `fuel.remaining_range_km` |
| `fuelLeftover` | `fuel.leftVolume` (litres; 27 at 53 % on the S05 PHEV, about a 51 L tank) | `fuel.volume_l` |
| `driverDoor`, `passengerDoor`, `leftRearDoor`, `rightRearDoor` | `door.doors[0..3]` | `doors.*_door_open` |
| `trunk` | `door.trunk` | `doors.trunk_open` |
| `hood`, `hoodStatus` | `door.hood` | `doors.hood_open` |
| `driverDoorLock`, `passengerDoorLock` | `door.driverLock`, `door.passengerLock` | `doors.locked`, `doors.driver_locked`, `doors.passenger_locked` |
| `diverWindow`, `passengerWindow`, `leftRearWindow`, `rightRearWindow` | `window.windows[0..3]` | `windows.*_open` |
| `highBeam`, `lowBeam`, `positionLamp`, `frontFoglamp`, `rearFoglamp`, `turnLndicatorLeft`, `turnLndicatorRight` | `lamp.*` | `lamps.*` |
| `lfTyrePressure`, `rfTyrePressure`, `lrTyrePressure`, `rrTyrePressure` | `tire.*.pressure` (kPa) | `tires.*.pressure_bar` (kPa / 100) |
| `leftFrontTireTemperature`, `rightFrontTireTemperature`, `leftRearTireTemperature`, `rightRearTireTemperature` | `tire.*.temperature` | `tires.*.temperature_c` |
| `lfPressureWarning`, `rfPressureWarning`, `lrPressureWarning`, `rrPressureWarning` | `tire.*.alarm` | `tires.*.alarm` |
| `driverSeatHeatStatus` / `driverSeatAirStatus` | `seat.leftFront.heatStatus` / `ventStatus` | `seats.front_left.heating_level` / `ventilation_level` |
| `passengerSeatHeatStatus` / `passengerSeatAirStatus` | `seat.rightFront.heatStatus` / `ventStatus` | `seats.front_right.*` |
| `leftBackSeatHeatStatus` / `leftBackSeatVentilateStatus` | `seat.leftBack.heatStatus` / `ventStatus` | `seats.rear_left.*` |
| `rightBackSeatHeatStatus` / `rightBackSeatVentilateStatus` | `seat.rightBack.heatStatus` / `ventStatus` | `seats.rear_right.*` |

`innerHumidity` keeps the raw fixed-point value (0-1000 tenths of a gram per cubic metre) in the
normalized payload; `parse_condition()` converts it to g/m³ exactly once and derives the relative
percentage with the cabin temperature the same report carries.

The normalizer reads the vehicle model code from the MQTT envelope (`b.mc`, with `b.modelCode` as a
fallback) and uses it to select the PHEV handling for an absent or unrecognized state. On every
S05, `ChrgSts=0` resolves every gun flag to false even when `acChargeGunConnectionState` is stale
at `1`: the BEV did so for at least 25 minutes while being driven on 2026-10-30 and the PHEV for
hours on 2026-10-26, and only a plug/unplug cycle refreshes the field. States `1`-`4` stay
authoritative and state `5` keeps the cable connected, with the raw DC field selecting the DC gun
and the AC gun assumed otherwise. A response without `b.mc` uses the same state-`0` rule; a PHEV
keeps the AC gun unknown only when the state is absent or unrecognized.

The same model code selects the charge-current plausibility ceiling. An S05 PHEV (a `HEV` model
code without `BEV`) uses `250 A`; the S05 BEV and an envelope without `b.mc` keep `600 A`. The
tighter PHEV bound rejects the `400 A` reading the PHEV published on 2026-11-13 while the real
current was about `17-18 A`, and still keeps the PHEV's real peak of about `200 A`. The REST
condition parser applies the same ceiling only when the caller passes `model_code`; a caller that
omits it keeps `600 A`.

The S05 PHEV advertises `BatteryMaxSoc`/`#chargeSet` in its function configuration, but neither the
MQTT payload nor the REST condition carries `maxSocPercent` (2026-10-26 diagnostic). The Home
Assistant integration therefore does not create the charge-limit sensor or number for that model
until a readable source is verified.

`steeringWheelHeating` uses **`2` = on and `1` = off** (verified live on 2026-11-20 with the app
and the physical wheel). It is mapped to `vehicleStatus.steeringWheelHeater` and takes priority
when the MQTT payload carries it; the REST condition (`steeringWheelHeater` /
`steeringWheelHeaterLevel`) is only the fallback for a snapshot that omits the field. This matters
for app-originated changes: the REST field can stay `0` while the wheel is physically on.

Every S05 parameter not listed above is currently unmapped. Debug logging of unmapped keys is
available through `logging.getLogger("deepal_sdk")` at `DEBUG` level.

## 6. Unknown and sleep semantics

Seat heating and ventilation levels are only trusted in the `0-3` range. The sleeping-module
sentinel `6` maps to `0` (off), matching the app; other out-of-range values are mapped to `None`
(unknown), and callers that keep state should retain the last valid level until a good report
arrives. The same
applies to `climate.defrost_on`, `steering_wheel_heater_on` and `steering_wheel_heater_level`,
which are exposed as unknown when the report omits them.

## 7. Methods

| Method | Purpose |
| --- | --- |
| `is_mqtt_vehicle(vehicle)` | Static: `protocol_type` is `MQTT` or `SDA-MQTT` |
| `is_sda_mqtt_vehicle(vehicle)` | Static: `protocol_type` is `SDA-MQTT` |
| `get_mqtt_config(vehicle_id)` | CA connection configuration (no fallback) |
| `get_mqtt_token(force=False)` | MQTT auth token from the account user id: reused within `mqtt_token_ttl` (one minute by default), `force` bypasses the cache after a rejection |
| `s05_mqtt_condition(vehicle_id, vin=None, *, sda=False)` | Full single-use exchange returning a `VehicleCondition`; `sda=True` selects the SDA `Get_CarCondition` service |
| `wake_vehicle(vehicle_id)` | Wake a sleeping MQTT-backed vehicle (see [SDA-MQTT telemetry and wake](#9-sda-mqtt-telemetry-and-wake-beta)) |

Errors: a refused CONNACK, missing topics, a missing `authToken`, and timeouts/EOF/TLS failures
surface as `DeepalAPIError`; an authentication rejection (`0x86`, `0x87` or `0x8C`) surfaces as
`DeepalMqttAuthRejected` after one retry. Transport errors on the CA requests use the standard
taxonomy (`DeepalConnectionError`, `DeepalAuthError`, `DeepalRateLimitError`).

## 8. Live session

`DeepalIntlClient.create_mqtt_session(vehicles, **options)` creates a supervised session for the
`protocolType: MQTT` vehicles of one broker identity (typically one S05). `SDA-MQTT` vehicles are
ignored. The caller owns its lifecycle:

```python
session = client.create_mqtt_session(
    [vehicle],
    on_condition=on_condition,
    on_event=on_event,
    on_state=on_state,
)
await session.start()
try:
    ...
finally:
    await session.stop()
```

Methods and properties:

| Member | Purpose |
| --- | --- |
| `start()` / `stop()` | Start the supervisor or close it with logout + DISCONNECT. Idempotent. |
| `is_connected` / `is_active` / `is_connecting` / `state` | Connection state (`connecting`, `connected`, `backoff`, `conflict`, `stopped`). |
| `wait_connected(timeout)` | Wait for an in-flight connection attempt; returns whether it connected. |
| `supports(vehicle_id)` | Whether the session covers a vehicle. |
| `request_condition(vehicle_id, timeout=..., require_timestamp=False)` | Condition request on the open session. |
| `wake(vehicle_id, timeout=...)` | Wake request on the open session. |
| `wait_for_report(vehicle_id, previous_timestamp=..., interval=..., timeout=...)` | Wait for a newer report, using pushes and condition probes. |
| `stats()` | `MqttSessionStats` with state, connects, reconnects, messages, reports, events, drops and last error. |

The session accumulates each vehicle's raw parameters before parsing. The car publishes full
snapshots (about 68-113 parameters) and small deltas (often 2-3 fields); a delta updates only its
keys, so the rest of the condition is preserved. Reports older than the last accepted report are
dropped; a same-second fragment is still merged because the car splits one snapshot into several
messages, while an exact duplicate does not emit another condition. Unsolicited reports use
`condition_source = "mqtt-push"`; a response to the caller's own condition request resolves that
call with `condition_source = "legacy-mqtt"` and is not re-emitted as a push.

The connection uses the identity resolved from `getConnConf` (explicit `clientId`/`userName` or the
login DID), clean start and the cluster/CONNACK limits. A keepalive task sends `PINGREQ` and closes
the socket when `PINGRESP` is missing. Reconnects use exponential backoff with jitter; a rejected
authentication triggers one session refresh and retry. A connected session shorter than
`conflict_window` (60 seconds) counts as short; three short sessions that end within
`conflict_period` (10 minutes), with no session of at least 60 seconds between them, enter a
conflict backoff instead of a tight loop. Failed attempts that never connect do not count. The
transport lock is held only while connecting; once connected, a one-shot call acquires the lock,
sees the live session and delegates to it. While a connection attempt is in flight the one-shot
waits briefly (5 seconds), then either delegates or proceeds when the session is in backoff. A
one-shot call queues behind another one-shot exchange for up to 60 seconds. The TLV probe holds the
same lock for its whole listen window, so the live session waits to reconnect and one-shot calls
fail fast while it runs. A missing `PINGRESP` aborts the socket at once.

Limitations:

- The Home Assistant integration covers the vehicles that resolve the same broker endpoint and
  client identity. A second identity group stays on the one-shot/REST path; an SDK caller that
  needs both live can use a separate client per group.
- On an account with both `MQTT` and `SDA-MQTT` vehicles, the SDA condition path tries REST first
  and may still open a CA-broker exchange as its fallback. Verify the broker identity before relying
  on the live session and that fallback at the same time.
- The charge plan (`chargePlanList`) is REST-only; the live session does not carry it.
- Clean start is used, so there is no broker offline queue or message replay.
- The session does not publish control commands; only the login, logout, condition request, wake
  request and protocol acknowledgements.

## 9. SDA-MQTT telemetry and wake (beta)

> The SDA-MQTT path is recovered from the 1.12.0 app and was verified read-only against a live E07
> (bootstrap, connect, subscribe and login exchange); publishing SDA control commands is not
> implemented yet. Treat this section as **beta**.

`SDA-MQTT` vehicles bootstrap the broker through the **SDA gateway** (`sda_base_url`) instead of the
CA host:

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `get_sda_broker_config(vehicle_id)` | `GET /app-apigw/sda-app-control/api/v1/sda-app/car-ctrl/get-mqtt-server-config?carId=<vehicle_id>` | Broker host/port and topic template; the `vot-app-conf` alternate exists in the app but is unconfirmed |
| `get_sda_auth_token()` | `GET /app-apigw/vot-auth/api/token/getAuthTokenByUserId` (no parameters; the account travels in the session headers) | Broker password (`authToken`) |
| `get_car_function_config(vehicle_id)` | `appGetCarConfFunc` on the CA gateway, then the SDA `get-function-config` routes | Per-function VOT tree used to derive the condition device and signals when the configuration omits them |

`open_sda_session(vehicle_id, device_ids=None, topics=None, seconds=10.0, login=False)` connects
read-only with the app's confirmed `authType 2` identity (`clientId` and `username` are a device
DID, the password is the `vot-auth` token; the DID candidates found in the CA configuration and the
function tree are tried in order; a DID whose connection closes or is rejected leaves the next one
to try), subscribes to the configured topics or to the topics derived for the DID the broker
accepted, and never publishes a control command. `login=True` opts into the app's
`client/loginout` exchange. It returns an `SdaSessionResult`; an authentication rejection (`0x86`,
`0x87`, `0x8C`) raises `DeepalAuthError`, any other rejection and every transport failure raise
`DeepalConnectionError`. The socket is closed on every exit path.

Condition reads have two paths:

- `s05_mqtt_condition(vehicle_id, sda=True)` requests the SDA condition service
  (`Get_CarCondition`) over the broker session, probing the function-tree device and signal codes
  within `mqtt_sda_probe_grace` seconds before falling back to the legacy `car_condition` request.
- `get_sda_vehicle_condition(vehicle_id, vin=None)` reads the flat SDA REST condition
  (`GET .../car-ctrl/getCarConditionByCarId` with the snake_case `car_id` query; camelCase
  candidates are tried after it) on the SDA gateway.
- `VehicleCondition.condition_source` reports which service produced the snapshot (`sda-mqtt`,
  `sda-mqtt-signal-list`, `legacy-mqtt` or `rest`); `sda_plan` and `mqtt_variants` keep the derived
  plan and every raw variant attempted, for diagnostics.

`wake_vehicle(vehicle_id)` publishes the app's `TxWakeup`/`Cnr_ReWakeup` service on the
`properties/set` topic at QoS 1 (independent of the cluster's telemetry `qos`, capped only by the
CONNACK `maximum_qos`) and returns once the gateway acknowledges it (`000000`); the car then
publishes fresh data within a few seconds and the caller reads the condition again. When the broker
caps QoS at 0, the wake is published at QoS 0 and the SDK logs that it cannot be queued offline. The
wait is bounded by `mqtt_wake_timeout` (default `max(timeout, 20)` seconds).

## 10. Limitations

- The one-shot API uses one connection/read/close cycle per call. The live session keeps a
  supervised connection with automatic reconnect; callers that do not need unsolicited reports can
  keep using the one-shot call.
- The REST condition of a legacy `MQTT` vehicle is a frozen snapshot; only the MQTT exchange
  reflects live state. The SDA REST condition of an `SDA-MQTT` vehicle is also a snapshot.
- The CA gateway can reject the account (TSP/VCS headers); the call fails and the REST condition
  remains the fallback.
- The broker identity and topic layout come from the server configuration; the app templates are
  only used when the configuration omits them.
- The SDA-MQTT path is beta: publishing SDA control commands is not implemented, the
  `vot-app-conf` bootstrap variant is unconfirmed, and the condition plan depends on the function
  tree the gateway returns.
- `mqtt_tls_insecure=True` disables certificate verification and is meant for diagnostics only.
