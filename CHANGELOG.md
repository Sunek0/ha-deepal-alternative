# Changelog

All notable changes to Deepal Alternative are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## 1.9.2-b7 - 2026-12-14

### Changed

- **S07 vehicle status reads `in_use` or `parked`** instead of `1` or `2`. Update automations that
  compare the number; it remains in the `raw_vehicle_status` attribute.

### Fixed

- **S07 REST polls no longer close the hood or switch off the fog lamps.** REST does not report the
  hood, front boot or fog lamps, so each poll overwrote what the live messages had said. They now keep
  the last live value, and the hood and fog lamps are unknown until one arrives.
- **S07 AC charge current no longer disappears** when a live message does not carry it.
- **Live MQTT now steps back when another client keeps taking the session.** Only connections closed
  within 10 seconds counted, so a second client reconnecting with a growing delay was never detected.
- **Logs, diagnostics and captures hide the telematics unit id and the authorisation id.** Both were
  in clear, the first also at the start of every command id. Files and logs from earlier versions
  contain them.
- **S07 no longer shows a parked, unplugged car as charging.** The REST charge codes of the S07 are
  now decoded on their own: `6` is charging, `0` and `1` are not, and a gun is connected with `3`, not
  with `1`. The old rule also kept asking a parked car for data every ten minutes. The AC gun, DC gun
  and DC current follow the same codes.
- **S07 unplugging stays cleared.** The live "unplugged" state was lost at the second REST poll even
  when REST had not changed, so a finished charge came back. It now holds until the REST charge codes
  really change, also after restarting Home Assistant.
- **S07 charge that ends with the cable connected.** The car could stay as charging after REST reported
  the end of the charge, because the live messages were newer. The REST charge code is now always used.
- **S07 no longer repeats old readings when it wakes.** A first live message that only carried a door
  could bring back the guns, speed, battery current or fan level of before the car slept.
- **S07 plugging in shows at once with live MQTT.** A live connected gun is kept while REST catches
  up, and a current flowing into the battery reports the charge without waiting for REST.
- **S07 speed stays at 0 while the car is parked.** It became unknown five minutes after the car went
  to sleep. It is still unknown when live data stops during a drive.
- **S07 cabin humidity works without live MQTT.** REST reports it in percent, so the sensor no longer
  stays unknown until the first live message.
- **The tracker no longer believes a false jump because the car sent it twice.** A parked car that
  fell asleep on a bad GPS fix was moved to it at the second poll. The tracker now needs new fixes, and
  follows at once a drive that happened between two polls when the odometer shows it. It also ignores
  positions older than the current one and those sent before the car has a GPS fix.
- **Live MQTT connection errors no longer flood the log.** The integration retried every few minutes
  and warned each time. Each error now warns once, with its type, and again only if it changes or
  returns after a connection of at least one hour.
- **S05 electric: a charge window that is too short no longer deletes the schedule in the car.** A
  window under 30 minutes was only refused after the current plan had been deleted.
- **A busy or failing server no longer asks you to log in again.** When renewing the session was rate
  limited or got a server error (HTTP 5xx), Home Assistant requested a new login and stopped
  updating. It now retries on its own.
- **The climate turn on, turn off and toggle actions work.** An automation that used them got an
  error; only changing the mode worked.
- **The diagnostics report no longer reveals the vehicle id or your nicknames.** It now calls each
  vehicle `vehicle_1`, `vehicle_2` and so on, also where its sections were listed under the vehicle
  id. The SDK logs and the full capture hide the nicknames too, and the capture files no longer carry
  the integration's title, which is the car nickname by default. Files downloaded or captured with
  earlier versions can contain them.

### Removed

- **Tester tools.** The `tools/` folder (the SDA MQTT probe and capture kit, the China car-data probe, the MQTT live probe, the charge schedule probe and the PHEV charge probe) is removed from the repository and from the public mirror. Use the full diagnostics capture in the options instead.
- **Code for Home Assistant versions older than 2026.11**, which the integration no longer supports,
  together with unused texts, styles and S07 images. Entities do not change.
- **Unused SDK names:** `UserProfile`, `INTL_BASE_URL`, `INTL_CA_BASE_URL`, `INTL_SDA_BASE_URL` and
  the `driver_seat_ventilation_level` and `driver_seat_heating_level` fields of `ClimateCondition`,
  which were always 0. Seat levels are in `SeatsCondition`.
- **`tools/phev-charge-probe.tgz`.** Use the `tools/phev-charge-probe` folder, which has the same
  scripts.

### Changed

- **Options form.** The international options are listed as live MQTT connection, vehicle location and
  wake, and the help of the location option now says that the European gateway only supports it for the
  S07. Accounts on the China platform no longer show the regional environment, which had no effect
  there. The full diagnostics section is now at the bottom of the form, with its status and download link.

## 1.9.2-b6 - 2026-12-12

### Improved

- **S07 live MQTT alignment with the b4-b23 evidence.** The parked keep-alive is ignored instead
  of restamping the condition, the accumulated signals survive a reconnect, live-only values
  (speed, pack voltage/current and fan) expire after five quiet minutes, and a newer REST poll
  keeps them while pushes are fresh. Live `airStatus`/`frontDefrostStatus` no longer drive the
  climate; the fan level does.
- **S07 cabin and pack telemetry.** `vehicleTemperature` and `innerHumidity` now feed the cabin
  temperature and relative humidity, and `totalVoltage`/`totalCurrent` feed new battery voltage,
  battery current, battery power and charging power sensors.
- **S07 unplugging clears a stale charge.** Both live guns at `0` turn the charging flag, cable
  and remaining time off, hold through unchanged REST polls and are released when a gun reconnects
  or the REST charge block changes. The raw regional charging enum is never rewritten.
- **S07 body and warning entities.** Front boot (`energytrunk`), the front fog lamp and the
  dashboard warning lights (`3` is unknown, only `1` is lit) are exposed. Four zero tyre pressures
  keep the last real values.
- **S07 diagnostics and location.** The unmapped-key list uses the S07-specific set, and the
  `MQTT data` sensor is available for the S05 and S07. The tracker holds parked location jumps
  until they are confirmed. Altitude, heading and GPS time are redacted in diagnostics.
- **S07 RHD doors.** `driveSeatPosition` places the role-based live front doors in the correct
  left/right slots.

## 1.9.2-b5 - 2026-12-12

### Fixed

- **Live MQTT starts again inside Home Assistant.** The bundled SDK shipped two absolute imports
  (`from deepal.intl_mqtt import ...`) in `1.9.2-b4`, so enabling live telemetry logged
  `Deepal live MQTT session could not start: No module named 'deepal'` and the vehicle stayed on
  REST polling. The bundled copy imports its own modules relatively again, restoring the
  supervised S05/S07 live session. A new regression test blocks the top-level `deepal` package and
  creates the session through `custom_components.deepal.deepal`, plus a static check that rejects
  absolute imports in the bundle (issue #13).

## 1.9.2-b4 - 2026-12-11

### Added

- **Live MQTT telemetry for the S07 on the ASEAN cluster.** A `protocolType: TLV` vehicle now keeps
  the supervised CA MQTT session open and overlays the car's unsolicited `car_condition` reports on
  the REST snapshot. The live session covers every device id announced by `getConnConf`, so a report
  published under a different id is routed correctly. REST remains the initial and fallback source
  for the charge plan, charge limit and any field the push omits; remote commands stay on the signed
  REST path and no MQTT command or wake is sent. Verified on an Australian S07; the European broker
  is still pending validation and falls back to REST.

### Improved

- **S07 real-time connection test report.** The read-only probe now decodes the plain `sers` list,
  records the envelope encoding and the non-sensitive signal keys, omits the JSON payload bytes,
  reports a post-login broker close as a separate `broker_disconnected` result, and writes a clean
  report that is no longer mixed with capture segments. The `ha_version` header is filled in and the
  capture "delete all" action keeps probe reports while removing an entry deletes the full
  diagnostics directory.

### Fixed

- **S07 REST no-reading values and charging fields.** Lamps reporting `3` are unknown instead of on;
  PM2.5 `1023` and out-of-range values are unknown; the REST `window.openDegree` list feeds the
  window-opening sensors; the S07 front-seat function codes are recognized. Cabin humidity stays
  unknown while its scale is unverified, and the ambiguous DC gun/current fields are no longer shown
  as a DC connection during AC charging. Trunk/front-lock `3` values keep the last REST state;
  `3` is a per-signal no-reading value, not a sleep flag.
- **Location option text.** The option no longer says European vehicles never report a location;
  the ASEAN S07 returns it over REST when location sharing is enabled.

### Notes

- The S07 live session is opt-in (the existing live MQTT option). If the broker is unavailable, the
  token is rejected or the payload is not JSON, the car stays on the REST condition without marking
  the entities as failed. Run one Home Assistant instance with the live option enabled: a session
  takeover from the app or another instance is handled by the shared conflict backoff.
- `positionLamp=1` and seat `ventStatus=3` remain under owner evidence; the current mapping is
  unchanged until they are confirmed.

## 1.9.2-b3 - 2026-12-09

### Fixed

- **A rejected account token is no longer read as "no broker".** The real-time connection test
  treated every `getConnConf` failure as "the server does not offer a connection", so a CA gateway
  token rejection (`APIGW_-1_7_01_004`, `APIGW_1_7_02_001`) produced the opposite conclusion: the
  probe never got to ask. It now reports `ca_token_rejected`, explains that the result says nothing
  about the car and asks to reload the integration (or sign in again) before repeating the test.
  Both shapes are covered: the gateway code as an error attribute and the code only inside the
  message when the session-token classifier rebuilt the error.

## 1.9.2-b2 - 2026-12-08

### Added

- **S07 real-time connection test (diagnostic).** A Spanish-market S07 reports
  `protocolType: TLV`, a third protocol next to the S05 `MQTT` and the E07 `SDA-MQTT`. The
  integration now shows a read-only diagnostic button on TLV vehicles that bootstraps the CA
  broker, listens for two minutes and reports whether the broker exists and whether telemetry
  arrives. It never requests a condition, wakes the car, sends a command or refreshes the account
  session.
- **Shareable probe report.** The button writes a redacted JSONL report with a plain-language
  result and a technical appendix, and links it through a signed download. Credentials, VIN,
  `carId`, DID, plate and location are removed.

### Notes

- This beta is a go/no-go probe, not S07 MQTT support. If the probe finds a broker with TLV
  telemetry, the next change is the TLV schema and decoder. If it finds no broker, the S07 stays
  on the REST condition.
- The probe is serialized with the other MQTT sessions and is cancelled when the entry unloads.

## 1.9.2-b1 - 2026-11-29

### Added

- **Latin-American sales countries.** The international login steps now offer Brazil, Chile,
  Colombia, Costa Rica, Ecuador, Mexico and Peru, the countries the Latin-American gateway
  (`release_znm`) accepts in its public register list.
- **Automatic regional environment.** The environment selector defaults to *Automatic (by sales
  country)*: Latin-American countries use `release_znm`, Australia uses `release_ase` and the rest
  keep `release_eu`. An explicit selection still wins.

### Fixed

- **Latin-American accounts no longer send Spain to the Mexican gateway.** An entry configured
  with Ecuador (or any other LatAm country) now sends the matching `salesCountry` at login and
  `selectcountry` on every request, so the vehicle-scoped condition service stops answering the
  nginx 404 that left Home Assistant in `SETUP_RETRY`.

### Upgrade

- Existing Latin-American entries created while only European countries were offered keep
  `country: ES`. Reauthenticate the entry (repair/reconfigure), select the real sales country and
  leave the environment on *Automatic* (or on the region that matches it); changing only the
  environment option does not reissue the session for the correct cluster.

## 1.9.1 - 2026-11-27

### Added

- **VIN sensor.** Every configured vehicle exposes its Vehicle Identification Number as a
  diagnostic sensor, read from the account vehicle list and kept available while the car is asleep
  or a telemetry poll fails.
- **Norway in the login country list.** The sales-country selector of the international login steps
  offers Norway (`NO`, +47), and the phone/SMS step sends `countryCode` `47` with the request.
  Whether Changan accepts a Norwegian account is still up to their backend.

### Fixed

- **The card's settings sheet can be closed on phones.** On narrow screens the sheet is full
  screen: the close button now stays below the device safe areas, the scrollable body clears the
  home indicator and the sheet uses the dynamic viewport height. The close control has a 44 px
  target and the panel is announced as a dialog. Escape, a tap outside the panel and the close
  button all dismiss it through the same path that saves pending changes; focus returns to the
  settings button.

### Known issue

- **SMS login may not deliver the code.** Changan's gateway accepts the SMS request
  (`data: "SUC"`) but often does not deliver the code. Failed attempts are documented in September
  and October 2026, and the official *My Changan* app shows the same behaviour with the same
  account and number, so this is a delivery problem on Changan's side. Use the **email code**
  login instead; both methods use the same gateway and the country selector applies to both.

### Upgrade

- Update through HACS and restart Home Assistant. No entity ids or unique ids change; the new VIN
  diagnostic sensor is registered on the next reload. Existing entries keep their stored country,
  so the Norway option only shows up when configuring a new account or reauthenticating. Reload
  the dashboard (or reopen the Companion app) to load the card bundle with the new version.

## 1.9.1-b3 - 2026-11-26

### Added

- **Norway in the login country list.** The sales-country selector of the international login steps
  offers Norway (`NO`, +47), and the phone/SMS step sends `countryCode` `47` with the request.
  Whether Changan accepts a Norwegian account is still up to their backend.

### Known issue

- **SMS login may not deliver the code.** Changan's gateway accepts the SMS request
  (`data: "SUC"`) but often does not deliver the code. Failed attempts are documented in September
  and October 2026, and the official *My Changan* app shows the same behaviour with the same
  account and number, so this is a delivery problem on Changan's side. Use the **email code**
  login instead; both methods use the same gateway and the country selector applies to both.

### Upgrade

- Update through HACS and restart Home Assistant. Existing entries keep their stored country; the
  new option only shows up when configuring a new account or reauthenticating.

## 1.9.1-b2 - 2026-11-25

### Added

- **VIN sensor.** Every configured vehicle exposes its Vehicle Identification Number as a
  diagnostic sensor, read from the account vehicle list and kept available while the car is asleep
  or a telemetry poll fails.

### Upgrade

- Update through HACS and restart Home Assistant. No entity ids or unique ids change; the new
  diagnostic sensor is registered on the next reload. Reload the dashboard (or reopen the
  Companion app) to load the card bundle with the new version.

## 1.9.1-b1 - 2026-11-24

### Fixed

- **The card's settings sheet can be closed on phones.** On narrow screens the sheet is full
  screen: the close button now stays below the device safe areas, the scrollable body clears the
  home indicator and the sheet uses the dynamic viewport height. The close control has a 44 px
  target and the panel is announced as a dialog. Escape, a tap outside the panel and the close
  button all dismiss it through the same path that saves pending changes; focus returns to the
  settings button.

### Upgrade

- Update through HACS and restart Home Assistant. No entity ids change. Reload the dashboard (or
  reopen the Companion app) to load the new card bundle.

## 1.9.0 - 2026-11-22

### Added

- **Live MQTT telemetry for the S05 family.** One supervised connection receives the car's
  unsolicited reports within seconds, merges the partial deltas and publishes them to Home
  Assistant; the periodic poll remains the fallback and keeps refreshing the REST-only fields. The
  session is enabled by default and can be disabled in the options.
- **Charge-schedule control.** A switch and start/end time entities for the S05 BEV and PHEV, a
  read-only "Charge schedule enabled" binary sensor, the `deepal.set_charge_schedule` service and a
  **Charge schedule to full** switch on the S05 PHEV for the plan the app stores as a start with no
  end time. The PHEV switches expose `set_by` (`app_or_car`, `home_assistant` or `none`) and
  `controllable`, so a dashboard can disable its controls for a plan Home Assistant cannot change.
- **Absolute and relative cabin humidity.** `absolute_humidity` exposes the g/m³ value the car
  reports, and `cabin_humidity` now derives the relative percentage from it instead of showing the
  raw absolute reading.
- Tester tools: `tools/deepal-cn-probe/` renders a China `car/data` payload, including the offline
  `--payload-file` mode, and `tools/mqtt-live-probe/` validates topics, identity, latency and
  coexistence with the phone app.

### Changed

- The S05 PHEV charge schedule replaces the plan instead of editing it: `add-plan` enables it and
  applies time edits and full charge, `delete-plan` disables it. The car rejects `modify-plan` and
  the plan on/off command for the plan the app and the car follow.
- An S05 plan whose end is less than 30 minutes after its start is rejected before the command, as
  the app does, including windows that cross midnight.
- Dashboard warning lights wait for a settled 60-second ready window before reporting a fault, and a
  confirmed fault is hidden while the car is off or asleep. Healthy values keep their last known
  state.
- The 10-minute charging read requests the telemetry on the open MQTT connection instead of waking
  the vehicle; the REST-only charge plan keeps refreshing through the app-condition overlay.
- The SDA (China) client uses the production gateway, the `/app-apigw` prefix and the
  `X-VCS-User-Token` header; SDA entries expose the charging sessions and start the charge read loop
  as soon as a session is detected.

### Fixed

- The S05 PHEV switch no longer stays on after the app switched the plan off, no longer shows the
  times of a plan the car does not follow and no longer needs a second press: plan fields are held
  for 30 seconds so a push or an old REST read cannot revert them.
- Switching the PHEV schedule off no longer fails with `HW_1_1_01_001` for a plan saved in the app
  or on the car: the integration explains where to switch it off, and only reports the schedule as
  off once the plan list confirms it.
- The S05 no longer reports the dashboard self-check as a fault when it wakes: the live session
  drops the light bits of a report that predates the ready state, removing the false brake, airbag,
  ABS and power-steering warnings.
- The module-initialisation values the car publishes when it wakes no longer reach Home Assistant:
  a `0.0 bar` tire pressure is held for 60 seconds, an impossible cabin target is ignored, a
  `0 min` remaining charge time without an active charge is unknown and the `-400 A` DC sentinel is
  dropped.
- SDA condition polls complete their first refresh; expired or missing SDA tokens (`46000`/`40005`)
  start reauthentication, a transport error during the token refresh is an update failure and
  impossible readings such as the `255` SOC sentinel become unknown.
- The vehicle image stays available and keeps serving the cached or bundled image across failed
  polls.
- The S05 scheduled charge state follows the car's `ChrgSts` values instead of the previous
  heuristic.

### Removed

- **The "Log API traffic" option.** The full diagnostics capture replaces it: it records every REST
  request/response and MQTT exchange, survives reloads and can be downloaded. Entries that stored
  the option stop writing those log lines, and the stale key is dropped the next time the options
  are saved. The SDK-level `enable_api_logging` flag is unchanged.
- `sensor.mileage_yesterday` and `sensor.trip_mileage`, which no source reports, and the S05 PHEV
  fuel tank capacity sensor, which is always unknown. Their entity-registry entries are removed on
  setup.

### Upgrade

- **Home Assistant 2026.11.0 or newer is required.** Update through HACS and restart Home
  Assistant.
- New entities: `absolute_humidity`, the S05 BEV charge-schedule entities and, on the S05 PHEV,
  `switch.<car>_charge_schedule_to_full`. Removed: the two mileage sensors and the S05 PHEV tank
  capacity sensor. The other entity ids and unique ids do not change.
- `cabin_humidity` keeps its entity id but now shows the derived relative percentage.
- The live MQTT session is enabled by default; disable **Keep a live MQTT connection** in the
  options to fall back to polling.
- SDA entries now validate against the production gateway. If a stored token is expired, use the
  reauthentication flow to paste a fresh one.

## 1.9.0-b8 - 2026-11-22

### Added

- **"Charge schedule to full" switch (S05 PHEV).** The app and the car store a "continue to full
  charge" plan as a start with no end time, and the end time entity cannot be cleared, so the new
  switch is the way to set it from Home Assistant. Turning it off gives the plan an end time again
  (08:00, or the end time entity).
- The S05 PHEV schedule switches expose `set_by` (`app_or_car`, `home_assistant` or `none`) and
  `controllable`, so a dashboard can disable its controls for a plan Home Assistant cannot change.

### Changed

- The S05 PHEV charge schedule replaces the plan instead of editing it: `add-plan` to enable, on a
  time edit and for full charge, `delete-plan` to disable. The car rejects `modify-plan` and the
  plan on/off command for the plan the app and the car follow, so that path never worked.
- The S05 PHEV parser follows the first `chargePlanList` entry, on or off, and treats a missing end
  time as unknown (full charge) instead of reusing another entry's end. Other models keep the
  first valid plan.
- An S05 plan whose end is less than 30 minutes after its start is rejected before the command, as
  the app does, including windows that cross midnight. A plan without an end time is exempt.
- Dashboard warning lights are only published as a fault once the car has been ready for 60 seconds,
  and a confirmed fault stops being shown while the car is off or asleep. Healthy values keep their
  last known state.

### Fixed

- The S05 PHEV switch no longer stays on after the app switched the plan off, no longer shows the
  times of a plan the car does not follow, and no longer needs a second press: plan fields are
  held for 30 seconds so a push or an old REST read cannot revert them.
- Switching the schedule off no longer fails with `HW_1_1_01_001` for a plan saved in the app or on
  the car: the integration explains where to switch it off instead of sending a command the car
  rejects, and only reports the schedule as off once the plan list confirms it.
- Older plans Home Assistant added are removed only after the car lists the new one, and a delete
  the car no longer lists is skipped instead of retried.
- The S05 no longer reports the dashboard self-check as a fault when it wakes: the live session
  drops the light bits of a report that predates the ready state, and every warning light waits for
  the settled ready window. This removes the false brake warning seen for a few seconds after a
  wake or a command, and closes the same window for the other dashboard lights.

### Upgrade

- Update through HACS and restart Home Assistant. The new `switch.<car>_charge_schedule_to_full`
  appears on S05 PHEV vehicles only; the existing schedule switch and time entities keep their ids.
  A PHEV schedule may need one action in the app or on the car if it was set there.
- A warning light can take up to 60 seconds to appear after the car starts, and a confirmed fault no
  longer stays on while the car sleeps. No entity ids change.

## 1.9.0-b7 - 2026-11-21

### Added

- **Absolute and relative cabin humidity.** The car reports `innerHumidity` as an absolute humidity
  in g/m³, not a percentage. The integration now creates an `absolute_humidity` sensor in g/m³ and
  derives the relative percentage from the cabin temperature, so `cabin_humidity` keeps its entity
  id and `%` unit but shows the real value (for example ~46 % where it used to show 11.1).

### Changed

- The 10-minute charging read no longer wakes an MQTT vehicle: the live session already streams the
  charge telemetry, so the read requests it on the open connection and the REST-only charge plan
  keeps refreshing through the app-condition overlay.
- The power status sensor accepts the `3` transition the car reports for about 0.1 s during a power
  cycle as `on`.

### Fixed

- The module-initialisation values the car publishes when it wakes no longer reach Home Assistant:
  a `0.0 bar` tire pressure is held for 60 seconds (and published if it persists, so a real puncture
  is still visible), an impossible cabin target temperature is ignored, a `0 min` remaining charge
  time without an active charge is unknown, and the `-400 A` DC current sentinel is dropped.

### Removed

- `sensor.mileage_yesterday` and `sensor.trip_mileage`: neither the MQTT reports nor the European
  REST condition carry `totalMeterYesterday`/`igniteCumulativeMileage`, so the entities were
  permanently unknown. Their entity-registry entries are removed on setup.

### Upgrade

- Update through HACS and restart Home Assistant. The two mileage entities disappear,
  `cabin_humidity` changes from the raw absolute reading to the derived percentage and the new
  `absolute_humidity` entity appears. The other entity ids and unique ids do not change.

## 1.9.0-b6 - 2026-11-21

### Fixed

- The S05 PHEV no longer creates the fuel tank capacity sensor, which was always unknown because
  the car reports fuel level, range and litres left but never a tank capacity. The entity-registry
  entry is removed on setup; other fuel vehicles keep the sensor. Contributed by @rmxs.

## 1.9.0-b5 - 2026-11-21

### Added

- `--payload-file` mode in `tools/deepal-cn-probe/`: render a captured `car/data` payload from
  disk, with the same redacted summary and `--raw` output, without a token or a network request.
  The file can be the full gateway envelope or the bare data object.

### Upgrade

- No integration behaviour changes; this beta only updates the tester tool. HACS users can stay on
  `1.9.0-b4` unless they want the tool update.

## 1.9.0-b4 - 2026-11-20

### Added

- Live MQTT telemetry for international MQTT entries (S05 family): one supervised connection
  receives the vehicle's unsolicited reports in seconds, accumulates partial deltas and publishes
  them to Home Assistant with burst coalescing. The live session is enabled by default and can be
  disabled in the options; the one-shot exchange remains the fallback. REST-only fields (charge
  plan, seats while asleep, steering wheel, defrost and static fuel values) keep refreshing with the
  periodic scan.
- A read-only MQTT live probe under `tools/mqtt-live-probe/` to validate topics, identity,
  coexistence with the phone app and message latency.

### Fixed

- The S05 airbag, ABS and power-steering warning lights no longer report a false `Problem` after a
  wake or a Home Assistant restart. A non-zero REST subsystem register is only trusted after a
  settled ready window and a fresh app report; healthy last values survive sleep and restart, but an
  unconfirmed fault is not revived. Live pushes and command confirmations go through the same rule,
  and a confirmed fault is kept when a push wins the poll.
- A REST-only S05, or an MQTT vehicle that falls back to REST, follows the same warning rule.

## 1.9.0-b3 - 2026-11-19

### Changed

- The S05 PHEV charge schedule follows the reported plan id: a plan is updated with
  `modify-plan` and falls back to `add-plan` when the car rejects it, while a car without a plan
  creates one with `add-plan`. Disabling uses the plan on/off command (`/charge/validity`) and
  deletes the plan when the command fails.
- The plan-command fallback is applied after any plan-command failure, not only after the
  `HW_1_1_01_001` rejection, and the service response no longer includes the `noop` strategy.

## 1.9.0-b2 - 2026-11-19

### Fixed

- The S05 PHEV charge schedule works when the car only reports the placeholder plan (a
  `planId` without an end time or end switch): the reservation is created with
  `/charge/add-plan` instead of a `modify-plan` the car rejects with `HW_1_1_01_001`.
- The charge schedule switch uses the plan on/off command (`/charge/validity`) to enable and
  disable the PHEV reservation, so turning it off no longer rewrites the plan. A rejected
  disable deletes the plan and never creates a new one; if the delete also fails, the service
  reports one translated error.
- A rejected `modify-plan` falls back to `/charge/add-plan` when enabling and to
  `/charge/delete-plan` when disabling. Authentication, rate-limit and transport errors are
  still reported instead of retried, and the service response names the command that ran
  (`plan-validity`, `modify-plan`, `add-plan`, `delete-plan` or `noop`).

## 1.9.0-b1 - 2026-11-19

### Added

- `deepal.set_charge_schedule` service for the S05 BEV and PHEV, with the model-aware
  `add-plan`/`delete-plan` (BEV) and `modify-plan` (PHEV) paths.
- Charge schedule switch and start/end time entities for the S05 BEV, plus the read-only
  "Charge schedule enabled" binary sensor, driven by the active plan (`isValid`).
- `tools/deepal-cn-probe/`, a read-only tester probe for the China Deepal app
  `app2/api/car/data` endpoint. It prints a redacted telemetry summary and never logs in,
  requests an SMS or sends commands.

### Changed

- The SDA (China) client now uses the production gateway, the `/app-apigw` prefix and the
  `X-VCS-User-Token` header; the login requests are form-encoded on `v3`.
- SDA entries expose the charging session entities and start the charge read loop as soon as
  a session is detected.
- The location option is offered only to international entries; leftover SDA
  `device_tracker` entities are removed during setup.
- A rejected CA MQTT bootstrap triggers at most one token refresh per hour; skipped attempts
  stay on the REST condition.

### Fixed

- SDA condition polls no longer pass the international-only `model_code` argument, so SDA
  entries complete their first refresh.
- Expired or missing SDA tokens (`46000`/`40005`) raise an auth error, so Home Assistant
  starts reauthentication instead of reporting a connection failure.
- A transport error while refreshing the session is reported as an update failure, not as a
  rejected session.
- The vehicle image stays available and keeps serving the cached or bundled image across
  failed polls.
- The S05 scheduled charge state follows the car's `ChrgSts` values instead of the previous
  heuristic.
- SDA telemetry parsing sanitizes impossible readings (for example the `255` SOC sentinel)
  and tolerates unusable `data` payloads instead of aborting the poll.

### Upgrade

- Update through HACS and restart Home Assistant. Entity IDs and unique IDs do not change.
- SDA entries now validate against the production gateway. If a stored token is expired, use
  the reauthentication flow to paste a fresh one.
- The SMS login for SDA remains captcha-gated; a pasted access token is the supported path.

## 1.8.1 - 2026-11-17

### Fixed

- The S05 power-steering, ABS and airbag warning lights keep their last value while the car
  sleeps, update on the next ready report and survive a Home Assistant restart, without using
  the unreliable MQTT bits.

## 1.8.0 - 2026-11-14

### Added

- One vehicle dialog with Climate, Seats and Tyres tabs, and the seats/steering-wheel map.
- Single status block with the `info_order` setting.
- Vehicle condition preserved across Home Assistant restarts.
- S05 warning lights from the REST subsystem registers.

### Changed

- S05 BEV no longer creates the charge-schedule entities; the PHEV keeps them.
- The PHEV rejects charge-current readings above 250 A.
- The one-shot MQTT exchange uses the broker cluster's QoS, timeouts and keepalive.
