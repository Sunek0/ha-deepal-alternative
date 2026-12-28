# Changelog

All notable changes to Deepal Alternative are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## 1.11.1-b2 - 2026-12-28

This is a pre-release for testing. It does not make remote control work in Latin America: it explains
why it does not work and collects data for the next fix. It has not been tried with a real Latin
American account yet, and the stable version is still 1.11.0.

### Fixed

- **Latin America: a correct control PIN is no longer reported as invalid.** The gateway of that
  region answers the remote control service with a 404. Saving the PIN, sending a command and
  refreshing now say that remote control is not available in this region with this version. The PIN
  is not stored or sent. Other regions do not change.
- **More values hidden in diagnostics.** `createAt`, `authInfo.startTime` and `modelUrl` are masked in
  the diagnostics report and in the full capture. Capture files written by earlier versions keep them.

### Added

- **Latin America: two read-only queries for the next fix.** After that 404 the integration asks once
  per load for the control PIN status of the user service (without the PIN) and for the function list
  of the car. Nothing changes with the answers; they are recorded in the diagnostics.

### Known limitations

- In Latin America the ABS, airbag and power steering lights stay unknown: they come from the vehicle
  condition service, which the gateway does not serve.

## 1.11.1-b1 - 2026-12-25

This is a pre-release for testing. It fixes the connection of Latin American accounts, but it has not
been tried with a real Latin American account yet. The stable version is still 1.11.0.

### Fixed

- **Setup loop on Latin American accounts.** The login of that gateway returns no `userId`, so live
  telemetry over MQTT was never tried and setup kept failing on a 404. The integration now uses the
  other account ids the login returns. If you added your Latin American account before this version,
  sign in again once: start it from the repair in Settings.
- **The repair for a missing account id also appears when setup fails**, and the setup error names the
  MQTT problem instead of only the 404.
- **Latin American accounts: the second account id is tried right away.** When the MQTT broker accepted
  the connection with the first id but refused the subscription or the login, setup failed every time
  without ever trying the second one.
- A token request that finishes late can no longer leave those accounts stuck on the wrong id until
  a reload.
- A passing server error no longer makes those accounts switch away from the account id that works.

## 1.11.0 - 2026-12-22

### Added

- **Poland and the remaining European sales countries.** The login offers Poland (+48) and the other
  22 European countries of the gateway's register list (Albania, Bosnia and Herzegovina, Bulgaria,
  Croatia, Cyprus, Czechia, Denmark, Estonia, Finland, Hungary, Iceland, Latvia, Lithuania, Malta,
  Montenegro, North Macedonia, Romania, Serbia, Slovakia, Slovenia, Sweden and Turkey). They all use
  the European environment.
- **Polish translation.** The integration and the dashboard card are translated into Polish.

Thanks to @amuamurawski for the Polish translation and the European sales countries.

## 1.10.0 - 2026-12-21

Everything since 1.9.1, including the 1.9.2 betas (`1.9.2-b1` to `1.9.2-b8`), which are kept below as
their own sections.

### Added

- **Latin-American sales countries.** The login offers Brazil, Chile, Colombia, Costa Rica, Ecuador,
  Mexico and Peru, the countries the Latin-American gateway accepts.
- **Automatic regional environment.** The environment selector defaults to *Automatic (by sales
  country)*: Latin-American countries use `release_znm`, Australia uses `release_ase` and the rest use
  `release_eu`. An explicit selection still wins.
- **S07 real-time connection test (diagnostic).** S07 vehicles with the `TLV` protocol get a read-only
  button that checks the CA broker for two minutes and reports whether telemetry arrives. It never
  requests a condition, wakes the car, sends a command or refreshes the session. The result is a
  redacted, shareable report.
- **Live MQTT telemetry for the S07 on the ASEAN cluster.** With the live MQTT option enabled, the S07
  overlays the car's pushed `car_condition` reports on the REST snapshot. REST stays the source for
  the charge plan, charge limit and anything the push omits, and remote commands stay on REST. The
  European broker is not validated yet and falls back to REST.
- **S07 body and warning entities.** Front boot, front fog lamp and the dashboard warning lights.
- **S07 cabin and battery telemetry.** Cabin temperature and humidity, and battery voltage, current and
  power and charging power sensors.

### Changed

- **Status tiles on the card open Home Assistant's entity dialog.** The control buttons keep running
  their commands.
- **The climate section of the card no longer repeats the cabin humidity.** It stays available as a
  status tile.
- **New look for the dashboard card, the vehicle dialog, the settings and the confirmation.** Settings,
  entities and commands do not change. The Energy section stays hidden by default and shows the battery
  ring on electric vehicles. In Spanish the open state of the controls reads "Abierto".
- **The vehicle device is named after the car's nickname, and its model carries the brand.** A new
  **Include brand next to model** switch hides the brand. A device you renamed keeps your name. Entity
  ids that already exist do not change. Restart Home Assistant to apply it.
- **Entity names read naturally in English, German, French, Italian and Portuguese.** Existing entity
  ids do not change; new installations get ids from the new names.
- **The options form is reorganised.** Live MQTT, vehicle location and wake are listed together, the
  location help says the European gateway only supports it for the S07, and the diagnostics section is
  at the bottom. Accounts on the China platform no longer show the regional environment.
- **The license plate sensor is a diagnostic entity.** Its entity id and value do not change.
- **Only administrators can download diagnostics capture files**, as with Home Assistant's own
  diagnostics.
- **The S07 status reads `in_use` or `parked`** instead of `1` or `2`. The number remains in the
  `raw_vehicle_status` attribute.
- **Updated dependencies.** The integration asks for `pydantic` 2.14.0 or newer. The SDK needs Python
  3.14.2, `httpx` 0.28.1, `pydantic` 2.14.0 and `cryptography` 50.0.2 or newer. Tested with Home
  Assistant 2026.11.0 and 2026.12.2.
- **Code for Home Assistant versions older than 2026.11 is removed.** Entities do not change.
- **The tester tools folder is removed** from the repository and the public mirror. Use the full
  diagnostics capture in the options instead.
- **SDK: the `timeout` argument of `DeepalClient` and `DeepalIntlClient` is removed.** Every request is
  limited to 30 seconds and `client.timeout` is read-only.
- **SDK: unused names are removed:** `UserProfile`, `INTL_BASE_URL`, `INTL_CA_BASE_URL`,
  `INTL_SDA_BASE_URL`, and the seat level fields of `ClimateCondition` (seat levels are in
  `SeatsCondition`).
- **S07 live telemetry is more complete.** A parked keep-alive no longer restamps the condition;
  live-only values (speed, pack voltage and current, fan) expire after five quiet minutes unless a
  newer REST poll confirms them; live `airStatus` and `frontDefrostStatus` no longer drive the climate,
  only the fan level does; the front-door slots follow the right-hand-drive layout.
- **The S07 vehicle diagnostics and location are more complete.** The unmapped-key list uses the S07
  set, the `MQTT data` sensor is available for S05 and S07, and altitude, heading and GPS time are
  redacted.
- **The S07 real-time test report is clearer.** It records the envelope encoding and the signal keys,
  reports a post-login broker close as its own result, and the capture "delete all" action keeps probe
  reports.

### Fixed

- **Latin-American accounts no longer send Spain to the Mexican gateway.** An entry configured with
  Ecuador (or another Latin-American country) sends the matching sales country at login and on every
  request, so the vehicle condition service stops answering 404 and leaving Home Assistant in
  `SETUP_RETRY`.
- **Live MQTT starts again inside Home Assistant.** The bundled SDK had absolute imports
  (`from deepal.intl_mqtt import ...`) that made enabling live telemetry fail with
  `No module named 'deepal'`. The bundle imports its own modules relatively again, and a static check
  rejects absolute imports.
- **The climate turn on, turn off and toggle actions work.** Only changing the mode worked before.
- **The location option text is correct.** The ASEAN S07 returns the location over REST when location
  sharing is enabled; the option no longer says European vehicles never report it.
- **S07 charging follows live MQTT when the cable stays connected.** A verified AC stop clears the
  charging sensor at once. Partial pushes and REST polls keep fresh live connector, current and
  remaining-time readings.
- **S07 REST polls no longer close the hood or switch off the fog lamps.** REST does not report them,
  so the last live value is kept; the hood and fog lamps are unknown until a live message arrives.
- **S07 AC charge current no longer disappears** when a live message does not carry it.
- **S07 no longer shows a parked, unplugged car as charging.** The REST charge codes are decoded on
  their own (`6` charging; `0` and `1` not; a connected gun is `3`). A parked car is no longer polled
  every ten minutes for charge data.
- **S07 unplugging stays cleared** until the REST charge codes really change, also after a restart.
- **S07 charge that ends with the cable connected** no longer stays charging, because the REST charge
  code is always used.
- **S07 no longer repeats old readings when it wakes.** A first live message carrying only a door no
  longer brings back the guns, speed, battery current or fan of before the car slept.
- **S07 plugging in shows at once with live MQTT,** and a current flowing into the battery reports the
  charge without waiting for REST.
- **S07 speed stays at 0 while parked** and is unknown only when live data stops during a drive.
- **S07 cabin humidity works without live MQTT.**
- **S07 hood, front boot and fog lamps no longer stay open or on for good.** The fog lamps turn off when
  the car is switched off or live reports stop for five minutes; the hood and front boot show unknown
  after five minutes without live reports.
- **S07 REST no-reading values are unknown:** lamps reporting `3`, PM2.5 `1023` and out-of-range
  values. Trunk and front-lock `3` values keep the last REST state, and four zero tyre pressures keep
  the last real values.
- **S07 live MQTT steps back when another client keeps taking the session,** and connection errors warn
  once per error type instead of flooding the log.
- **S07 live MQTT keeps the connection alive** through long probe and one-shot waits, reads split
  messages correctly, and no longer drops on one undecodable report. After a reconnection an older
  report no longer replaces newer values.
- **S07 REST refresh no longer returns a half-empty condition** right after the live connection opens.
- **S07 tracker no longer believes a false jump** from a car that sent a bad GPS fix twice. It needs
  new fixes, follows a drive seen between two polls, and ignores older or pre-fix positions.
- **Values from the periodic poll keep updating while the car drives or charges.** Live reports no
  longer postpone the poll, so the S07 charge plan, charge limit and charging state no longer freeze.
- **S05 electric: a charge window that is too short no longer deletes the schedule in the car.**
- **S05 waiting for its charging schedule shows the charger as plugged** when the data comes from the
  REST fallback.
- **S05 PHEV schedule switch-off is reported as done only once the car confirms it.** Schedule
  switch-off errors are translated.
- **Charge schedule times written without quotes in YAML are rejected.** Home Assistant reads an
  unquoted `22:00` as a number; write `start_time: "22:00"`.
- **The charge schedule service ignores entries that failed to load** instead of sending through a
  stopped integration.
- **The control PIN can be cleared in the options.** Emptying the field used to restore the old PIN.
- **Reauthentication no longer accepts a different account** for entries created before the user id was
  stored. The new account must own the configured car.
- **The PIN check shows the real reason when it fails** (unreachable API or expired session), instead
  of reporting an invalid PIN.
- **Changing the temperature no longer turns the air conditioning on.** While it is off, the new
  temperature is kept and used the next time you turn it on. Restoring a scene saved with the AC off no
  longer starts it.
- **Adding or reauthenticating a China SDA account no longer stalls Home Assistant.** The secure
  connection is prepared in the background.
- **A car whose server reports no model name keeps the default device name** and is no longer treated
  as an S05 because of a made-up name.
- **The 3D model download honours server rate limits**, and a rejected session is reported as an
  authentication problem. A malformed image link answers "not found".
- **Doors, windows and the trunk are no longer sent twice after a server error** on a PIN-protected
  command.
- **An expired session is recognised on more servers,** and a busy or failing server (rate limit or
  HTTP 5xx) retries on its own instead of asking you to log in again.
- **Logs, diagnostics and captures hide personal data:** the licence plate, car picture link, account
  and device ids, command ids, telematics unit id and authorisation id. Request bodies of rejected
  answers are masked too. Files from earlier versions can still contain them.
- **Debug logs no longer show vehicle ids or unexpected answers in clear.**
- **The diagnostics report calls each vehicle `vehicle_1`, `vehicle_2`** and so on, and no longer
  reveals nicknames. Files from earlier versions can contain them.
- **SDK: logging in or out cleans up the whole session.** A login clears the previous account's PIN token
  and MQTT credentials, logout waits for a refresh in progress, numeric account ids no longer fail the
  login, and `AuthToken` no longer shows its tokens when printed. `refresh_tokens()` accepts
  `rejected_token`.
- **SDK: the SDA broker session tries the next device id after a broker close,** closes its socket on
  every failure and raises `DeepalAuthError` only for authentication rejections. A malformed function
  tree can no longer hang the plan, and a rate limit stops the SDA fallback requests.
- **SDK: a rejected account token is reported correctly.** A CA gateway token rejection is reported as
  `ca_token_rejected` and asks to sign in again, instead of reading as "no broker".
- **China SDA readings of zero and `"0"` flags are read correctly,** and an unusable answer no longer
  fails the whole update.
- **Live MQTT no longer competes with the probe.** While the probe runs, the live connection waits.
- **A refresh pressed during another MQTT request waits for it** instead of failing after five seconds.
- **Network drops spread over hours are no longer reported as a competing app.** Stopping the
  integration after a network loss no longer takes 30 seconds.
- **A command the car rejects no longer leaves its value on screen,** and a poll running during a command
  no longer flips the entity back.
- **A short network error after the car accepted a command is no longer reported as failed.**
- **The integration recovers when the server briefly lists no cars at startup** instead of staying
  empty until a reload.
- **Removing the integration deletes the last stored car state,** and a reload keeps the latest values.
- **A card set up for a car that is no longer found shows "no vehicle"** instead of controlling another car.
- **The card does not offer Lock/Unlock without a control PIN,** and a confirmed lock or window command
  does what the dialog said.
- **A new licence plate or car picture shows without reloading,** and two picture requests share one
  download.
- **Card settings saved to the dashboard no longer revert after a reload,** and the editor stays on the
  tab you are editing.
- **Typing a charge schedule time in the card is not interrupted by car updates.**
- **The card no longer shows "0.0" without a target temperature,** and its wheel uses the Home Assistant
  unit, so Fahrenheit installations see °F.
- **Entities hidden in Home Assistant no longer appear in the card,** and card errors appear in your
  language.
- **The card recognises S05 and S07 model codes** such as `SC6460` or `C673`.
- **The card's dashboard resource comes back** when you add an account again after deleting the last one.
- **Deleting an integration entry removes its diagnostics files and 3D model images,** also when the
  entry was disabled before a restart.
- **Downloading several diagnostics files no longer freezes Home Assistant,** and the "invalid charge
  schedule time" error is readable in the interface.

### Upgrade notes

- **Climate automations:** changing the temperature no longer starts the AC. An automation that started
  it with `climate.set_temperature` must call `climate.turn_on` or add `hvac_mode: heat_cool`.
- **S07 status:** update automations that compare the S07 vehicle status with `1` or `2`; it now reads
  `in_use` or `parked`.
- **S07 live telemetry is opt-in** through the existing live MQTT option. If the broker is unavailable,
  the token is rejected or the payload is not JSON, the car stays on REST without marking its entities as
  failed. Run one Home Assistant instance with the live option enabled: a session takeover from the app
  or another instance is handled by the shared conflict backoff.
- **SDK:** remove the `timeout` argument of `DeepalClient` and `DeepalIntlClient` if you pass it.
- **Latin-American entries** created while only European countries were offered keep `country: ES`.
  Reauthenticate the entry, select the real sales country and leave the environment on *Automatic*.
  Changing only the environment option does not reissue the session for the correct cluster.
- **Charge schedule times** must be quoted in YAML: `start_time: "22:00"`.

## 1.9.2-b8 - 2026-12-16

### Changed

- **Status tiles on the card open Home Assistant's entity dialog.** Clicking any tile in the
  **Estado** (status) block, built in or `info_custom`, now opens the standard more-info dialog with
  that entity's details and history. The control buttons keep running their commands.
- **The climate section of the card no longer repeats the cabin humidity.** The humidity is still
  available as a status tile when enabled.
- **New look for the dashboard card.** The hero shows the range as the main figure with a status line
  and a glass capsule for refresh and data age; the control buttons are round, coloured by state and
  show their state below; the status tiles, the battery ring and the climate dial share one colour
  language that follows light and dark themes. Settings, entities and commands do not change. The
  Energy section stays hidden by default and now also shows the battery ring on electric vehicles.
  In Spanish the open state of the controls now reads "Abierto" instead of "Abrir".
- **The vehicle dialog, the settings and the confirmation follow the same look.** The climate tab uses
  the same dial as the card, seats show heating in orange and ventilation in blue, tyre readings stay
  plain text, the settings use soft groups, filled tabs and switches, and the card editor follows the
  light or dark theme. Controls and options do not change.
- **The vehicle device is named after the nickname of the car and its model carries the brand.**
  The account nickname ("Chispa") becomes the device name, and short series names from the API
  ("S05", "S07") become the branded model ("Deepal S05", "Deepal S07"). The card shows both, and a
  new **Include brand next to model** switch under the Model hero item hides the brand when you want
  only "S05". A device you renamed in Home Assistant keeps your custom name; clear that custom name
  to let the nickname show. Vehicles without a nickname fall back to the branded model. Entity ids
  that already exist do not change; entities added later take their id from the new device name.
  Restart Home Assistant to apply it.
- **Entity names read naturally again in English, German, French, Italian and Portuguese.** Names such
  as "Door front left" and "Charge AC current" are now "Front left door" and "AC charging current".
  Entity ids of existing installations do not change; new installations get ids built from the new
  names. The Spanish names are untouched.
- **SDK: the `timeout` argument of `DeepalClient` and `DeepalIntlClient` is gone.** Every HTTP request
  is limited to a fixed 30 seconds and `client.timeout` is read-only. Remove the argument if you
  pass it.
- **Updated dependencies.** The integration asks for `pydantic` 2.14.0 or newer, which Home Assistant
  2026.11 and later already provide. The SDK needs Python 3.14.2, `httpx` 0.28.1, `pydantic` 2.14.0
  and `cryptography` 50.0.2 or newer. Tested with Home Assistant 2026.11.0 and 2026.12.2.
- **The license plate sensor is now a diagnostic entity.** It no longer shows in the dashboards
  Home Assistant builds by default; its entity id and value do not change, and the card still shows
  the plate.
- **Only administrators can download the diagnostics capture files**, as with Home Assistant's own
  diagnostics. The download link in the options form keeps working for the administrator who opens
  it; a link in a probe notification started by an automation no longer does.

### Fixed

- **Charge schedule times written without quotes in YAML are rejected.** Home Assistant reads an
  unquoted `22:00` as a number, and the service used to take it as 13:20. Write the time in quotes,
  for example `start_time: "22:00"`.
- **The control PIN can be cleared in the options.** Emptying the field used to bring the old PIN
  back when saving.
- **Reauthentication no longer accepts a different account** for entries created before the user id
  was stored. The new account must own the configured car.
- **The PIN check shows the real reason when it fails.** A network or server error now says the API
  could not be reached, and an expired session says so, instead of reporting an invalid PIN.
- **An S05 PHEV schedule switch-off is only reported as done once the car confirms it.** When the
  plan list cannot be read afterwards, the service reports that the change is not confirmed.
  Schedule switch-off errors are now translated.
- **The charge schedule service ignores entries that failed to load.** It used to send the command
  through an integration that was not running.
- **Changing the temperature no longer turns the air conditioning on.** While the climate is off,
  the new temperature is kept, shown as the target and used the next time you turn it on; while it
  is on, it is sent to the car as before. Restoring a scene saved with the AC off no longer starts
  it. Automations that started the AC with `climate.set_temperature` must call `climate.turn_on` or
  add `hvac_mode: heat_cool`.
- **Adding or reauthenticating a China SDA account no longer stalls Home Assistant.** The SDA client
  prepared its secure connection inside the event loop; it now does it in the background on the
  first request.
- **A car whose server reports no model name is no longer called "Deepal S05".** It keeps the
  integration's default device name and is no longer treated as an S05 because of a made-up name.
- **The 3D model download honours server rate limits.** A "too many requests" answer now carries
  the wait the server asks for, and a rejected session is reported as an authentication problem.
- **Logs, diagnostics and captures hide the licence plate and more account ids.** The SDA plate
  (`car_num`), the car picture link and the CA, CAC, TSP, hardware and login device ids were written
  in clear. Command ids are now also masked inside error texts and under the `command_id` name.
- **Captures also hide personal data in rejected requests.** The body of a "forbidden" or "too many
  requests" answer was stored as plain text, so its fields were not masked. Each request in the
  capture now also has its own id.
- **An expired session is recognised on more servers.** A server that reports the expiry without a
  success flag, or together with an error status, now asks for reauthentication instead of returning
  an empty vehicle list or a generic error.
- **Doors, windows and the trunk are no longer sent twice after a server error.** When the server
  answered a PIN-protected command with an error page, the command was sent again with a new PIN
  token although the car might already have acted. Two commands at once also no longer cost two PIN
  checks or go out without their token.
- **SDK: logging in or out cleans up the whole session.** A login clears the previous account's PIN
  token and MQTT credentials, logout waits for a refresh in progress, numeric account ids no longer
  fail the login, and `AuthToken` no longer shows its tokens when printed. `refresh_tokens()`
  accepts `rejected_token`, so a late rejection does not refresh a session that was already renewed.
- **China SDA readings of zero and "0" flags are read correctly.** A battery, range or odometer of 0
  was shown as unknown, and a `"0"` flag as open, on or plugged in. An unusable answer from the
  server no longer fails the whole update with an unexpected error.
- **Debug logs no longer show vehicle ids or unexpected answers in clear.** Wake and 3D model log
  lines show only the end of the vehicle id, and unexpected capability or digital key answers are
  masked.
- **The live connection no longer drops because of one bad report.** A report that cannot be decoded
  or read is skipped, and the next reports arrive on the same connection.
- **After a reconnection an older report no longer replaces newer values.** The live connection
  keeps the time of the last report across reconnections.
- **A refresh no longer returns a half-empty condition right after the live connection opens.** A
  lone door or window change waits for the full snapshot first.
- **An S05 waiting for its charging schedule shows the charger as plugged** when the data comes
  from the REST fallback.
- **The MQTT probe no longer competes with a reconnecting live connection.** While the probe runs,
  the live connection waits, so the probe result is not disturbed by our own session.
- **A refresh pressed during another MQTT request waits for it** instead of failing after five
  seconds.
- **Network drops spread over hours are no longer reported as a competing app.** Only three short
  connections within ten minutes start the five-minute pause.
- **Stopping the integration after a network loss no longer takes 30 seconds,** and a broker that
  stops answering pings is detected at once.
- **Long MQTT waits keep the connection alive and read split messages correctly.** The probe and
  the one-shot requests sent no keepalive ping during repeated short reads, and a message cut
  between two reads could garble the rest of the session.
- **SDK: the SDA broker session tries the next device id after a broker close,** subscribes to the
  topics of the accepted id, closes its socket on every failure and raises `DeepalAuthError` only
  for authentication rejections. A list function tree is kept, a malformed tree can no longer hang
  the plan, and a rate limit stops the SDA fallback requests.
- **Values that only come from the periodic poll keep updating while the car drives or charges.**
  Every live report used to postpone the poll, so the S07 charge plan, charge limit and charging
  state froze, and so did any other car of the account. A server request to slow down is now
  honoured even while reports arrive.
- **A command the car rejects no longer leaves its value on screen.** When a newer report arrived
  while the command was pending, the entity used to keep showing the requested state for good. A
  failed command also no longer undoes the pending state of an earlier command that the car
  accepted, and a poll that was running during a command no longer flips the entity back.
- **A short network error after the car accepted a command no longer reports it as failed.** The
  integration keeps checking until the confirmation window ends. A charge schedule change no longer
  leaves an old plan active, or tries a second way, because of such an error.
- **The integration recovers when the server briefly lists no cars at startup.** It used to load
  without any entity and stay that way until a manual reload; Home Assistant now retries the setup
  and keeps the existing entities.
- **Removing the integration deletes the last stored car state.** That file, which can hold the
  car's position when location is enabled, stayed on disk and a pending save could write it again
  after the removal. A reload no longer loses the latest values either, and the state is now saved
  every 30 seconds during a drive instead of never.
- **The S07 hood, front boot and fog lamps no longer stay open or on for good.** Only live reports
  carry them, so a missed closing report used to leave them stuck, also after a restart. The fog
  lamps now turn off when the car is switched off or live reports stop for five minutes. The hood
  and front boot show unknown after five minutes without live reports, or when the live session is
  turned off, until the car reports them again.
- **A card set up for a car that is no longer found shows "no vehicle".** It used to show and
  control the first other car of the account.
- **The card no longer offers Lock/Unlock without a control PIN.** The button did nothing.
- **A confirmed lock or window command does what the dialog said.** If the car locked itself while
  the dialog was open, "Yes" used to send the opposite command.
- **A new licence plate or car picture shows without reloading the integration.** Both kept the
  value read when the integration started. Two picture requests at the same time now share one
  download instead of the second one showing the generic drawing.
- **A malformed 3D model image link answers "not found"** instead of a server error.
- **Card settings saved to the dashboard no longer revert after a reload.** A copy kept in your
  user data by an earlier save that could not reach the dashboard took precedence; a successful
  dashboard save now clears it. Other users can still have their own older copy.
- **The card editor stays on the tab you are editing** instead of jumping back to the first one
  after each change.
- **Typing a charge schedule time in the card is no longer interrupted by car updates.** The card
  waits until you leave the field before it redraws.
- **The card no longer shows "0.0" when the car reports no target temperature**, and its
  temperature wheel uses the Home Assistant unit, so Fahrenheit installations see °F.
- **Entities you hide in Home Assistant no longer appear in the card.**
- **Card errors appear in your language.** A failed command used to show the English message; the
  card now uses the Home Assistant translation and keeps the English text when there is none.
- **The card recognises S05 and S07 model codes** such as `SC6460` or `C673` in the device model, as
  the integration does, instead of falling back to the generic layout.
- **The card's dashboard resource comes back when you add an account again** after deleting the
  last one, without restarting Home Assistant.
- **Deleting an integration entry removes its diagnostics files and 3D model images** also when
  the entry was disabled before a restart. They used to stay on disk with no way to remove them from
  Home Assistant.
- **Downloading several diagnostics files no longer freezes Home Assistant** for a moment: the ZIP
  file is built in the background.
- **The "invalid charge schedule time" error is readable in the Home Assistant interface.** Its
  text used a Python-only placeholder that the interface could not format.

## 1.9.2-b7 - 2026-12-14

### Changed

- **S07 vehicle status reads `in_use` or `parked`** instead of `1` or `2`. Update automations that
  compare the number; it remains in the `raw_vehicle_status` attribute.
- **Options form.** The international options are listed as live MQTT connection, vehicle location and
  wake, and the help of the location option now says that the European gateway only supports it for the
  S07. Accounts on the China platform no longer show the regional environment, which had no effect
  there. The full diagnostics section is now at the bottom of the form, with its status and download link.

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
