"""Behaviour tests for the dashboard card, run on the served bundle in node.

The bundle is evaluated in a node ``vm`` context with a small DOM stub: a
shadow root that records listeners and HTML, a window that counts listeners,
and a fake ``hass`` built from the integration's panel keys. No browser is
needed; the tests skip when node is not installed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLE = (
    REPO_ROOT / "custom_components" / "deepal" / "frontend" / "panel" / "deepal-frontend.js"
)

PRELUDE = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.env.DEEPAL_BUNDLE, "utf8");
const windowListeners = new Map();
let windowListenerSeq = 0;
const calls = [];
class Shadow {
  constructor() { this._html = ""; this.listeners = {}; this.activeElement = null; }
  get innerHTML() { return this._html; }
  set innerHTML(value) { this._html = value; this.activeElement = null; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  dispatch(type, event) { for (const fn of this.listeners[type] || []) fn(event); }
  querySelector() { return null; }
  querySelectorAll() { return []; }
  contains() { return false; }
  append() {}
}
class HTMLElement {
  attachShadow() { this.shadowRoot = new Shadow(); return this.shadowRoot; }
  addEventListener() {}
  dispatchEvent(event) { (this.events = this.events || []).push(event); }
  toggleAttribute() {}
  setAttribute() {}
  hasAttribute() { return false; }
}
const registry = new Map();
const ctx = {
  console,
  HTMLElement,
  CustomEvent: class { constructor(type, options) { this.type = type; Object.assign(this, options); } },
  customElements: { get: (tag) => registry.get(tag), define: (tag, cls) => registry.set(tag, cls) },
  document: {
    createElement: () => ({
      setAttribute() {}, addEventListener() {}, append() {}, appendChild() {}, dataset: {}, pause() {},
    }),
    addEventListener() {},
    removeEventListener() {},
    documentElement: { lang: "en" },
  },
  navigator: { language: "en" },
  setTimeout: () => 0,
  clearTimeout() {},
  requestAnimationFrame() {},
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  location: { pathname: "/lovelace/0" },
  Intl,
};
ctx.window = {
  addEventListener(type, fn) { windowListenerSeq += 1; windowListeners.set(`${type}:${windowListenerSeq}`, fn); },
  removeEventListener(type, fn) {
    for (const [key, value] of windowListeners) {
      if (key.startsWith(`${type}:`) && value === fn) { windowListeners.delete(key); return; }
    }
  },
  setInterval: () => 1,
  clearInterval() {},
  setTimeout: () => 0,
  matchMedia: () => ({ matches: false }),
};
vm.createContext(ctx);
vm.runInContext(
  src + "\nglobalThis.X = { DeepalCard, DeepalCardSettings, DeepalCardEditor, PANEL_KEYS,"
    + " discoverVehicles, detectProfile, colorIsLight, compactAge, batteryTone, PANEL_CSS,"
    + " seatFallbackBodyHtml };",
  ctx,
);
const { DeepalCard, DeepalCardSettings, DeepalCardEditor, PANEL_KEYS } = ctx.X;
const STATE = {
  sensor: "42", binary_sensor: "off", lock: "locked", cover: "closed", climate: "off",
  number: "1", switch: "off", time: "08:00:00", button: "unknown", image: "2026-01-01T00:00:00+00:00",
};
function mkHass(devices, opt = {}) {
  const hass = {
    entities: {}, devices: {}, states: {}, language: "en", user: { is_admin: true },
    config: opt.config || { unit_system: { temperature: "°C" } },
    callService: async (domain, service, data) => {
      calls.push([domain, service, data]);
      if (opt.fail) throw opt.fail;
    },
    callWS: opt.ws || (async () => ({})),
  };
  if (opt.localize) hass.localize = opt.localize;
  if (opt.loadBackendTranslation) hass.loadBackendTranslation = opt.loadBackendTranslation;
  for (const [id, model, modelId] of devices) {
    hass.devices[id] = { name: `${id} ${model}`, model, model_id: modelId || null };
    for (const [domain, keys] of Object.entries(PANEL_KEYS)) {
      if (opt.skip && opt.skip.includes(domain)) continue;
      for (const key of Object.values(keys)) {
        const entityId = `${domain}.${id}_${key}`;
        hass.entities[entityId] = {
          entity_id: entityId, platform: "deepal", device_id: id, translation_key: key,
          hidden: opt.hidden ? opt.hidden.includes(key) : undefined,
        };
        hass.states[entityId] = {
          state: STATE[domain], last_updated: "1",
          attributes: { temperature: 21, min_temp: 18, max_temp: 32 },
        };
      }
    }
  }
  return hass;
}
function mk(hass, config) {
  const card = new DeepalCard();
  card.setConfig(config);
  card.hass = hass;
  return card;
}
function withState(hass, entityId, changes) {
  return { ...hass, states: { ...hass.states, [entityId]: { ...hass.states[entityId], ...changes } } };
}
const tick = () => new Promise((resolve) => setImmediate(resolve));
const out = (value) => console.log(JSON.stringify(value));
process.on("unhandledRejection", (error) => { console.error(error); process.exit(3); });
"""


def _run(body: str) -> dict:
    """Run a test body after the prelude and return the JSON it printed."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = PRELUDE + "\n(async () => {\n" + body + "\n})();\n"
    result = subprocess.run(
        [node, "-e", script],
        capture_output=True,
        text=True,
        check=False,
        env={"DEEPAL_BUNDLE": str(BUNDLE), "PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert lines, result.stderr
    return json.loads(lines[-1])


# --- 1. Vehicle selection and commands -----------------------------------


def test_missing_configured_vehicle_shows_no_vehicle_and_sends_nothing() -> None:
    result = _run(
        """
const hass = mkHass([["b", "Deepal S07"]]);
const card = mk(hass, { device_id: "a" });
card._executeAction("cover-toggle", { key: "windows" });
card._runAction("windows");
out({
  vehicle: card._vehicle ? card._vehicle.deviceId : null,
  calls: calls.length,
  empty: card.shadowRoot.innerHTML.includes('class="empty"'),
});
"""
    )
    assert result == {"vehicle": None, "calls": 0, "empty": True}


def test_card_without_configured_vehicle_uses_the_first_one() -> None:
    result = _run(
        """
const hass = mkHass([["b", "Deepal S07"]]);
const card = mk(hass, {});
out({ vehicle: card._vehicle ? card._vehicle.deviceId : null });
"""
    )
    assert result == {"vehicle": "b"}


def test_no_lock_action_without_a_lock_entity() -> None:
    result = _run(
        """
const hass = mkHass([["a", "Deepal S05"]], { skip: ["lock", "cover"] });
const card = mk(hass, { device_id: "a" });
const ids = card._actionDefs(card._vehicle).map((def) => def.id);
card._runAction("lock");
out({ lock: ids.includes("lock"), confirm: Boolean(card._confirm), calls: calls.length });
"""
    )
    assert result == {"lock": False, "confirm": False, "calls": 0}


def test_confirmed_lock_keeps_the_direction_shown_by_the_dialog() -> None:
    result = _run(
        """
let hass = mkHass([["a", "Deepal S05"]]);
hass = withState(hass, "lock.a_doors", { state: "unlocked" });
const card = mk(hass, { device_id: "a", confirm: ["lock", "unlock"] });
card._runAction("lock");
const shown = card._confirm.confirm;
card.hass = withState(hass, "lock.a_doors", { state: "locked", last_updated: "2" });
card._handleCustomClick({ dataset: { action: "confirm-yes" } });
out({ shown, sent: calls.map((call) => call[1]) });
"""
    )
    assert result == {"shown": "lock", "sent": ["lock"]}


def test_confirmed_window_command_keeps_the_direction_shown_by_the_dialog() -> None:
    result = _run(
        """
const hass = mkHass([["a", "Deepal S05"]]);
const card = mk(hass, { device_id: "a", confirm: ["windows"] });
card._runAction("windows");
const shown = card._confirm.confirm;
card.hass = withState(hass, "cover.a_windows", { state: "open", last_updated: "2" });
card._handleCustomClick({ dataset: { action: "confirm-yes" } });
out({ shown, sent: calls.map((call) => call[1]) });
"""
    )
    assert result == {"shown": "windows", "sent": ["open_cover"]}


# --- 2. Settings persistence and editor ----------------------------------


def test_yaml_save_clears_the_user_data_fallback() -> None:
    result = _run(
        """
const store = { deepal_card_a: { hero_style: "planta" } };
const dash = { views: [{ cards: [{ type: "custom:deepal-card", device_id: "a" }] }] };
const ws = async (message) => {
  if (message.type === "frontend/get_user_data") return { value: store[message.key] };
  if (message.type === "frontend/set_user_data") { store[message.key] = message.value; return null; }
  if (message.type === "lovelace/config") return JSON.parse(JSON.stringify(dash));
  if (message.type === "lovelace/config/save") { dash.views = message.config.views; return null; }
  return null;
};
const hass = mkHass([["a", "Deepal S05"]], { ws });
let card = mk(hass, { ...dash.views[0].cards[0] });
await tick(); await tick();
const loaded = card._config.hero_style;
card._patch({ hero_style: "photo" });
await card._persist();
card = mk(hass, { ...dash.views[0].cards[0] });
await tick(); await tick();
out({
  loaded,
  yaml: dash.views[0].cards[0].hero_style,
  stored: store.deepal_card_a,
  reloaded: card._config.hero_style,
});
"""
    )
    assert result == {
        "loaded": "planta",
        "yaml": "photo",
        "stored": {},
        "reloaded": "photo",
    }


def test_visual_editor_keeps_its_tab_after_set_config() -> None:
    result = _run(
        """
const hass = mkHass([["a", "Deepal S05"]]);
const editor = new DeepalCardEditor();
let settings = null;
let html = editor.shadowRoot._html;
editor.shadowRoot.querySelector = (selector) => {
  if (selector === "deepal-card-settings") {
    if (!settings || editor.shadowRoot._html !== html) {
      settings = new DeepalCardSettings();
      html = editor.shadowRoot._html;
    }
    return settings;
  }
  if (selector === "[data-device]") return { addEventListener() {} };
  return null;
};
// Each draw replaces the markup, which creates a new settings element.
const shadowSet = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(editor.shadowRoot), "innerHTML").set;
Object.defineProperty(editor.shadowRoot, "innerHTML", {
  get() { return this._html; },
  set(value) { shadowSet.call(this, value); settings = null; },
});
editor.hass = hass;
editor.setConfig({ type: "custom:deepal-card", device_id: "a" });
editor._settings.tab = "actions";
editor.setConfig({ type: "custom:deepal-card", device_id: "a", button_size: "l" });
out({ tab: editor._settings._tab, size: editor._settings._config.button_size });
"""
    )
    assert result == {"tab": "actions", "size": "l"}


# --- 3. Rendering ---------------------------------------------------------


def test_focused_input_defers_the_render_until_focus_leaves() -> None:
    result = _run(
        """
const hass = mkHass([["a", "Deepal S05"]]);
const card = mk(hass, { device_id: "a" });
let renders = 0;
const render = card._render.bind(card);
card._render = () => { renders += 1; render(); };
card.shadowRoot.activeElement = { tagName: "INPUT" };
card.hass = withState(hass, "sensor.a_battery_level", { state: "50", last_updated: "2" });
const whileFocused = renders;
card.shadowRoot.dispatch("pointerdown", {});
card._releasePointer();
const afterPointer = renders;
card.shadowRoot.dispatch("focusout", { relatedTarget: { tagName: "SELECT" } });
const movedToField = renders;
card.shadowRoot.activeElement = null;
card.shadowRoot.dispatch("focusout", { relatedTarget: null });
out({ whileFocused, afterPointer, movedToField, afterFocusout: renders });
"""
    )
    assert result == {
        "whileFocused": 0,
        "afterPointer": 0,
        "movedToField": 0,
        "afterFocusout": 1,
    }


def test_temperature_wheel_hidden_without_a_target() -> None:
    result = _run(
        """
const hass = mkHass([["a", "Deepal S05"]]);
hass.states["climate.a_cabin_climate"].attributes.temperature = null;
const card = mk(hass, { device_id: "a", hidden: [] });
const html = card.shadowRoot.innerHTML;
out({ wheel: html.includes('class="temp-wheel-current"'), zero: html.includes(">0.0<") });
"""
    )
    assert result == {"wheel": False, "zero": False}


def test_temperature_wheel_uses_the_home_assistant_unit() -> None:
    result = _run(
        """
const hass = mkHass([["a", "Deepal S05"]], { config: { unit_system: { temperature: "°F" } } });
hass.states["climate.a_cabin_climate"].attributes = { temperature: 70, min_temp: 64, max_temp: 90 };
const card = mk(hass, { device_id: "a", hidden: [] });
const html = card.shadowRoot.innerHTML;
const wheel = html.slice(html.indexOf('class="temp-wheel"'));
out({ fahrenheit: wheel.includes("°F"), celsius: wheel.includes("°C") });
"""
    )
    assert result == {"fahrenheit": True, "celsius": False}


def test_hidden_entities_are_skipped() -> None:
    result = _run(
        """
const hass = mkHass([["a", "Deepal S05"]], { hidden: ["trunk"] });
const [vehicle] = ctx.X.discoverVehicles(hass);
out({ trunk: Boolean(vehicle.entities.cover.trunk), windows: Boolean(vehicle.entities.cover.windows) });
"""
    )
    assert result == {"trunk": False, "windows": True}


def test_window_listeners_only_while_connected() -> None:
    result = _run(
        """
const before = windowListeners.size;
const card = new DeepalCard();
const created = windowListeners.size - before;
card.connectedCallback();
const connected = windowListeners.size - before;
card.disconnectedCallback();
out({ created, connected, disconnected: windowListeners.size - before });
"""
    )
    assert result == {"created": 0, "connected": 2, "disconnected": 0}


# --- 4. Translated errors and model codes ---------------------------------


def test_service_error_is_translated_from_its_key() -> None:
    result = _run(
        """
const error = {
  code: "home_assistant_error",
  message: "ENGLISH RAW",
  translation_domain: "deepal",
  translation_key: "command_failed",
  translation_placeholders: { error: "asleep" },
};
const loads = [];
const localize = (key, values) =>
  key === "component.deepal.exceptions.command_failed.message" ? `Fallo: ${values.error}` : "";
const hass = mkHass([["a", "Deepal S05"]], {
  fail: error,
  localize: () => "",
  loadBackendTranslation: async (category, domain) => { loads.push([category, domain]); return localize; },
});
const card = mk(hass, { device_id: "a" });
await card._callService("button", "press", {});
const translated = card._error;
const plain = mk(mkHass([["a", "Deepal S05"]], { fail: { message: "ENGLISH RAW" } }), { device_id: "a" });
await plain._callService("button", "press", {});
const missing = mk(
  mkHass([["a", "Deepal S05"]], { fail: { ...error, translation_key: "unknown" }, localize: () => "" }),
  { device_id: "a" },
);
await missing._callService("button", "press", {});
out({ translated, loads, plain: plain._error, missing: missing._error });
"""
    )
    assert result == {
        "translated": "Fallo: asleep",
        "loads": [["exceptions", "deepal"]],
        "plain": "ENGLISH RAW",
        "missing": "ENGLISH RAW",
    }


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("SC6460AAAA7HEV", "s05"),
        ("SC6464AAKBEV", "s05"),
        ("C857-EU", "s05"),
        ("Deepal S05", "s05"),
        ("SC6471EAHBEV", "s07"),
        ("C673-ASE", "s07"),
        ("Deepal S07", "s07"),
        ("SC6501", "generic"),
        ("Deepal", "generic"),
    ],
)
def test_profile_follows_the_integration_model_rules(model: str, expected: str) -> None:
    result = _run(
        f"""
const hass = mkHass([["a", {json.dumps(model)}]], {{ skip: ["sensor"] }});
const [vehicle] = ctx.X.discoverVehicles(hass);
out({{ profile: vehicle.profile }});
"""
    )
    assert result["profile"].startswith(expected)


# --- 6. Visual redesign: tokens, hero, actions, tiles, gauge, dial ---------


def test_styles_define_the_semantic_tokens_and_a_light_scheme() -> None:
    result = _run(
        r"""
const css = ctx.X.PANEL_CSS;
const tokens = ["--dp-c-ok", "--dp-c-warn", "--dp-c-bad", "--dp-c-info", "--dp-soft", "--dp-hair", "--dp-fg-rgb"];
out({
  missing: tokens.filter((token) => !css.includes(token + ":")),
  light: css.includes(':host([data-scheme="light"])'),
  fallback: css.includes("var(--rgb-primary-text-color, 255, 255, 255)"),
});
"""
    )
    assert result == {"missing": [], "light": True, "fallback": True}


def test_every_keyframe_is_covered_by_reduced_motion() -> None:
    result = _run(
        r"""
const css = ctx.X.PANEL_CSS;
const names = [...css.matchAll(/@keyframes ([\w-]+)/g)].map((m) => m[1]);
const reduced = css.split("@media (prefers-reduced-motion: reduce)").slice(1)
  .map((part) => part.split("\n}\n")[0]).join("\n");
const unguarded = [];
for (const name of names) {
  for (const rule of css.split("}")) {
    if (!rule.includes("animation:") || !rule.includes(name)) continue;
    const selector = rule.split("{")[0].trim().split("\n").pop().trim();
    if (!reduced.includes(selector)) unguarded.push([name, selector]);
  }
}
out({ names, unguarded });
"""
    )
    assert result["unguarded"] == []
    assert {"dp-ring", "dp-spin"} <= set(result["names"])


def test_scheme_follows_the_card_background_luminance() -> None:
    result = _run(
        r"""
const { colorIsLight } = ctx.X;
const hass = mkHass([["a", "Deepal S05"]]);
const card = mk(hass, { device_id: "a" });
const attrs = [];
card.setAttribute = (name, value) => attrs.push([name, value]);
card._hass = { ...hass, themes: { darkMode: false, theme: "default" } };
card._applyScheme();
card._hass = { ...hass, themes: { darkMode: true, theme: "default" } };
card._applyScheme();
out({
  white: colorIsLight("#ffffff"), short: colorIsLight("#fff"), dark: colorIsLight("rgb(28, 28, 28)"),
  rgba: colorIsLight("rgba(255, 255, 255, 0.9)"), unknown: colorIsLight("var(--x)"), empty: colorIsLight(""),
  attrs,
});
"""
    )
    assert result["white"] is True and result["short"] is True and result["rgba"] is True
    assert result["dark"] is False
    assert result["unknown"] is None and result["empty"] is None
    assert result["attrs"] == [["data-scheme", "light"], ["data-scheme", "dark"]]


def test_hero_shows_the_range_as_the_focal_figure() -> None:
    result = _run(
        r"""
const hass = mkHass([["a", "Deepal S05"]]);
hass.states["sensor.a_remaining_range"].state = "412.4";
hass.states["sensor.a_remaining_range"].attributes = { unit_of_measurement: "km" };
hass.states["sensor.a_fuel_range"].attributes = { unit_of_measurement: "km" };
const html = mk(hass, { device_id: "a" }).shadowRoot.innerHTML;
const off = mk(hass, { device_id: "a", hero_show: ["name"] }).shadowRoot.innerHTML;
out({
  big: html.includes('<span class="big">412</span>'),
  unit: html.includes('<span class="unit">km</span>'),
  caption: html.includes('<span class="caption">Range</span>'),
  fuel: html.includes('class="split"'),
  hidden: off.includes('class="hero-range"'),
  name: off.includes("hero-name"),
});
"""
    )
    assert result == {"big": True, "unit": True, "caption": True, "fuel": True, "hidden": False, "name": True}


def test_hero_capsule_groups_refresh_cloud_and_age_and_respects_the_items() -> None:
    result = _run(
        r"""
const now = new Date(Date.now() - 5 * 60000).toISOString();
const hass = mkHass([["a", "Deepal S05"]]);
hass.states["sensor.a_last_updated"].state = now;
const full = mk(hass, { device_id: "a" }).shadowRoot.innerHTML;
const noAge = mk(hass, { device_id: "a", hero_show: ["name", "cloud"] }).shadowRoot.innerHTML;
const noRefresh = mk(hass, { device_id: "a", refresh_button: false }).shadowRoot.innerHTML;
const card = mk(hass, { device_id: "a" });
card._refreshPending = true;
const pending = card._renderHtml();
out({
  capsule: full.includes('class="hero-actions"') && full.includes('data-action="refresh"')
    && full.includes("hero-cloud"),
  badge: /<i class="age[^"]*">5m<\/i>/.test(full),
  noAge: noAge.includes('class="age'),
  noRefresh: noRefresh.includes('data-action="refresh"'),
  looseAge: noRefresh.includes('class="hero-updated"'),
  capsuleAge: /class="hero-actions">[\s\S]*?<span class="age-text[^"]*"[^>]*>5m<\/span>/.test(noRefresh),
  pending: pending.includes("icon-button pending") && pending.includes("disabled"),
});
"""
    )
    assert result == {
        "capsule": True, "badge": True, "noAge": False, "noRefresh": False,
        "looseAge": False, "capsuleAge": True, "pending": True,
    }


def test_hero_model_brand_toggle_and_settings_visibility() -> None:
    result = _run(
        r"""
const hass = mkHass([["a", "Deepal S05"]]);
hass.devices.a.name = "Chispa";
const model = (html) => {
  const match = /<span class="hero-model">([^<]*)<\/span>/.exec(html);
  return match ? match[1] : null;
};
const withBrand = mk(hass, { device_id: "a" }).shadowRoot.innerHTML;
const withoutBrand = mk(hass, { device_id: "a", hero_model_brand: false }).shadowRoot.innerHTML;
const settings = new DeepalCardSettings();
settings.hass = hass;
settings.config = {
  type: "custom:deepal-card", device_id: "a", hidden: [],
  hero_show: ["name", "model"], hero_model_brand: true,
};
const shown = settings.shadowRoot.innerHTML;
settings.config = {
  type: "custom:deepal-card", device_id: "a", hidden: [],
  hero_show: ["name"], hero_model_brand: true,
};
const hidden = settings.shadowRoot.innerHTML;
out({
  withBrand: model(withBrand),
  withoutBrand: model(withoutBrand),
  shownSwitch: shown.includes('data-setting="hero_model_brand"'),
  shownLabel: shown.includes("Include brand next to model"),
  shownSubRow: shown.includes("setting-row sub"),
  hiddenSwitch: hidden.includes('data-setting="hero_model_brand"'),
});
"""
    )
    assert result == {
        "withBrand": "Deepal S05",
        "withoutBrand": "S05",
        "shownSwitch": True,
        "shownLabel": True,
        "shownSubRow": True,
        "hiddenSwitch": False,
    }


def test_compact_age_and_battery_tone_thresholds() -> None:
    result = _run(
        r"""
const { compactAge, batteryTone } = ctx.X;
const now = Date.parse("2026-01-01T12:00:00Z");
const at = (minutes) => compactAge(new Date(now - minutes * 60000).toISOString(), now);
out({
  now: at(0), m: at(5), h: at(180), d: at(3000), bad: compactAge("nope", now),
  tones: [at(30).tone, at(600).tone, at(3000).tone],
  battery: [batteryTone(null), batteryTone(55), batteryTone(20), batteryTone(21), batteryTone(10), batteryTone(0)],
});
"""
    )
    assert result["now"]["text"] == "<1m" and result["m"]["text"] == "5m"
    assert result["h"]["text"] == "3h" and result["d"]["text"] == "2d" and result["bad"] is None
    assert result["tones"] == ["", "warn", "bad"]
    assert result["battery"] == ["", "", "warn", "", "bad", "bad"]


def test_hero_status_line_priority_and_no_duplicated_lock() -> None:
    result = _run(
        r"""
const status = (hass, config) => {
  const html = mk(hass, { device_id: "a", ...config }).shadowRoot.innerHTML;
  const m = /<div class="hero-status ([a-z]*)">[\s\S]*?<span class="st-main">([^<]*)<\/span>/.exec(html);
  return m ? [m[1], m[2]] : null;
};
const base = mkHass([["a", "Deepal S05"]]);
const charging = withState(base, "binary_sensor.a_charging", { state: "on", last_updated: "2" });
const plugged = withState(base, "binary_sensor.a_charger_plugged", { state: "on", last_updated: "2" });
const open = withState(base, "binary_sensor.a_window_open_front_left", { state: "on", last_updated: "2" });
const unlocked = withState(base, "lock.a_doors", { state: "unlocked", last_updated: "2" });
const noLockButton = { buttons_hidden: ["lock"] };
out({
  charging: status(charging, {}),
  plugged: status(plugged, {}),
  chargingBeatsLock: status(charging, noLockButton),
  closed: status(base, {}),
  open: status(open, {}),
  lockedNoAction: status(base, noLockButton),
  unlockedNoAction: status(unlocked, noLockButton),
  unlockedWithAction: status(unlocked, {}),
  lockItemOff: status(base, { ...noLockButton, hero_show: ["name"] }),
  sub: /st-sub" data-tone="([a-z]*)">([^<]*)</.exec(
    mk(
      withState(charging, "binary_sensor.a_window_open_front_left", { state: "on", last_updated: "3" }),
      { device_id: "a" },
    ).shadowRoot.innerHTML,
  ).slice(1),
});
"""
    )
    assert result["charging"] == ["ok", "Charging"]
    assert result["plugged"] == ["ok", "Cable plugged"]
    assert result["chargingBeatsLock"] == ["ok", "Charging"]
    # With the lock action on the card the hero only reports the openings.
    assert result["closed"] == ["ok", "All closed"]
    assert result["open"] == ["warn", "1 open"]
    assert result["unlockedWithAction"] == ["ok", "All closed"]
    # Without it the hero reports the lock state itself.
    assert result["lockedNoAction"] == ["ok", "Locked"]
    assert result["unlockedNoAction"] == ["warn", "Unlocked"]
    assert result["lockItemOff"] == ["ok", "All closed"]
    # Charging shows its own text and still adds the openings summary.
    assert result["sub"] == ["warn", "1 open"]


def test_action_tones_follow_the_vehicle_state() -> None:
    result = _run(
        r"""
const tones = (hass, config = {}) => {
  const card = mk(hass, { device_id: "a", ...config });
  return Object.fromEntries(card._actionDefs(card._vehicle).map((def) => [def.id, def.tone]));
};
const base = mkHass([["a", "Deepal S05"]]);
let unsafe = withState(base, "lock.a_doors", { state: "unlocked", last_updated: "2" });
unsafe = withState(unsafe, "cover.a_windows", { state: "open", last_updated: "3" });
let climate = withState(base, "climate.a_cabin_climate", { state: "heat_cool", last_updated: "2" });
climate.states["climate.a_cabin_climate"].attributes = { temperature: 21.5 };
const climateCard = mk(climate, { device_id: "a" });
out({
  secured: tones(base), unsafe: tones(unsafe), climate: tones(climate),
  climateText: climateCard._actionDefs(climateCard._vehicle).find((def) => def.id === "climate").value,
  html: mk(unsafe, { device_id: "a" }).shadowRoot.innerHTML,
  warnings: Object.values(tones(unsafe)).filter((tone) => tone === "warn").length,
});
"""
    )
    secured, unsafe = result["secured"], result["unsafe"]
    assert secured["lock"] == "ok" and secured["windows"] == "" and secured["climate"] == ""
    assert unsafe["lock"] == "warn" and unsafe["windows"] == "warn"
    assert result["climate"]["climate"] == "on"
    assert result["climateText"] == "On · 21.5°"
    html = result["html"]
    # Every action that needs attention carries the marker (the 42 bar tyres count too).
    assert result["warnings"] >= 2
    assert html.count('<i class="dot"></i>') == result["warnings"]
    assert 'class="action warn size-m"' in html and 'class="action-orb"' in html
    assert 'class="action-value"' in html and "Unlocked" in html


def test_every_actions_layout_renders_the_round_buttons_with_their_state() -> None:
    result = _run(
        r"""
const hass = mkHass([["a", "Deepal S05"]]);
const rows = {};
for (const layout of ["grid", "fit", "scroll", "split"]) {
  const html = mk(hass, { device_id: "a", button_layout: layout, button_primary: 3 }).shadowRoot.innerHTML;
  rows[layout] = {
    wrap: html.includes(`actions-${layout}`),
    orbs: (html.match(/class="action-orb"/g) || []).length,
    values: (html.match(/class="action-value"/g) || []).length,
  };
}
const css = ctx.X.PANEL_CSS;
out({ rows, small: /\.action\.size-s \{ --orb: 44px; \}/.test(css), touch: /min-height: var\(--dp-touch\)/.test(css) });
"""
    )
    for layout in ("grid", "fit", "scroll"):
        row = result["rows"][layout]
        assert row["wrap"] and row["orbs"] >= 5 and row["values"] >= 5
    # The split layout keeps the secondary buttons behind the "more" toggle.
    assert result["rows"]["split"]["wrap"] and result["rows"]["split"]["orbs"] == 3
    assert result["small"] and result["touch"]


def test_a_tone_change_re_renders_and_an_unrelated_update_does_not() -> None:
    result = _run(
        r"""
const hass = mkHass([["a", "Deepal S05"]]);
const card = mk(hass, { device_id: "a" });
const before = card.shadowRoot.innerHTML;
const unrelated = { state: "1", last_updated: "1", attributes: {} };
card.hass = { ...hass, states: { ...hass.states, "sensor.unrelated": unrelated } };
const same = card.shadowRoot.innerHTML === before;
card.hass = withState(hass, "cover.a_windows", { state: "open", last_updated: "5" });
const after = card.shadowRoot.innerHTML;
out({ same, changed: after !== before, warn: after.includes('class="action warn size-m"') });
"""
    )
    assert result == {"same": True, "changed": True, "warn": True}


def test_battery_tile_uses_a_ring_toned_by_the_level() -> None:
    result = _run(
        r"""
const tile = (level) => {
  const hass = mkHass([["a", "Deepal S05"]]);
  hass.states["sensor.a_battery_level"].state = level;
  hass.states["sensor.a_battery_level"].attributes = { unit_of_measurement: "%" };
  const html = mk(hass, { device_id: "a" }).shadowRoot.innerHTML;
  const m = new RegExp(
    '<button class="info-tile ([a-z]*)" data-action="more-info" data-entity="[^"]*">' +
    '\\s*<svg class="ring ([^"]*)"[\\s\\S]*?stroke-dasharray="([\\d.]+) 100"',
  ).exec(html);
  return m ? [m[1], m[3]] : null;
};
const unavailable = mkHass([["a", "Deepal S05"]]);
unavailable.states["sensor.a_battery_level"].state = "unavailable";
const html = mk(unavailable, { device_id: "a" }).shadowRoot.innerHTML;
const tiles = html.slice(html.indexOf('class="info-tile'));
out({ ok: tile("79"), low: tile("18"), critical: tile("7"), missingFill: !/stroke-dasharray/.test(tiles) });
"""
    )
    assert result["ok"] == ["", "79.0"]
    assert result["low"] == ["warn", "18.0"]
    assert result["critical"] == ["bad", "7.0"]
    assert result["missingFill"] is True


def test_status_tiles_open_the_home_assistant_more_info_dialog() -> None:
    result = _run(
        r"""
const hass = mkHass([["a", "Deepal S05"]]);
hass.states["sensor.a_battery_level"].state = "64";
hass.states["sensor.a_battery_level"].attributes = { unit_of_measurement: "%" };
hass.states["sensor.custom"] = { state: "on", last_updated: "1", attributes: {} };
const card = mk(hass, {
  device_id: "a",
  info: ["battery"],
  info_order: ["battery"],
  info_custom: [{ entity: "sensor.custom", label: "Custom" }],
});
const html = card.shadowRoot.innerHTML;
const builtIn = /<button class="info-tile ([a-z]*)" data-action="more-info" data-entity="([^"]+)">/.exec(html);
const custom = /<button class="info-tile" data-action="more-info" data-entity="([^"]+)">/.exec(html);
const entity = builtIn ? builtIn[2] : "";
card._onClick({ target: { closest: () => ({ dataset: { action: "more-info", entity } }) } });
const event = card.events && card.events[0];
out({
  builtIn: builtIn ? [builtIn[1], builtIn[2]] : null,
  custom: custom ? custom[1] : null,
  event: event
    ? { type: event.type, bubbles: event.bubbles, composed: event.composed, entityId: event.detail.entityId }
    : null,
  dispatches: (card.events || []).length,
});
"""
    )
    assert result["builtIn"] == ["", "sensor.a_battery_level"]
    assert result["custom"] == "sensor.custom"
    assert result["event"] == {
        "type": "hass-more-info",
        "bubbles": True,
        "composed": True,
        "entityId": "sensor.a_battery_level",
    }
    assert result["dispatches"] == 1


def test_energy_section_is_hidden_by_default_and_renders_for_electric_vehicles_once_enabled() -> None:
    result = _run(
        r"""
const electric = mkHass([["a", "Deepal S05"]], { skip: [] });
for (const id of Object.keys(electric.entities)) {
  if (/_fuel_/.test(id)) { delete electric.entities[id]; delete electric.states[id]; }
}
electric.states["sensor.a_battery_level"].state = "64";
electric.states["sensor.a_battery_level"].attributes = { unit_of_measurement: "%" };
const phev = mkHass([["b", "Deepal S05"]]);
const section = (hass, device, config) => {
  const html = mk(hass, { device_id: device, ...config }).shadowRoot.innerHTML;
  return {
    has: html.includes('class="energy '), gauge: html.includes('class="gauge"'),
    fuel: html.includes("Fuel range"), now: html.includes('class="energy-now"'),
  };
};
const charging = withState(electric, "binary_sensor.a_charging", { state: "on", last_updated: "2" });
const empty = mkHass([["c", "Deepal S05"]]);
empty.states["sensor.c_battery_level"].state = "unknown";
out({
  defaults: section(electric, "a", {}),
  electric: section(electric, "a", { hidden: [] }),
  phev: section(phev, "b", { hidden: [] }),
  charging: section(charging, "a", { hidden: [] }),
  unknown: mk(empty, { device_id: "c", hidden: [] }).shadowRoot.innerHTML.includes('class="centre">—'),
  centre: mk(electric, { device_id: "a", hidden: [] }).shadowRoot.innerHTML.includes("64<small>%</small>"),
});
"""
    )
    assert result["defaults"]["has"] is False
    assert result["electric"] == {"has": True, "gauge": True, "fuel": False, "now": False}
    assert result["phev"]["has"] and result["phev"]["gauge"] and result["phev"]["fuel"]
    assert result["charging"]["now"] is True
    assert result["unknown"] is True and result["centre"] is True


def test_climate_dial_shows_the_state_and_the_knob_toggles_the_climate() -> None:
    result = _run(
        r"""
const hass = mkHass([["a", "Deepal S05"]]);
const off = mk(hass, { device_id: "a", hidden: [] }).shadowRoot.innerHTML;
const onHass = withState(hass, "climate.a_cabin_climate", { state: "heat_cool", last_updated: "2" });
onHass.states["climate.a_cabin_climate"].attributes = { temperature: 21, min_temp: 18, max_temp: 32 };
const card = mk(onHass, { device_id: "a", hidden: [] });
const on = card.shadowRoot.innerHTML;
card._onClick({ target: { closest: () => ({ dataset: { action: "climate-mode", mode: "off" } }) } });
const cardOff = mk(hass, { device_id: "a", hidden: [] });
cardOff._onClick({ target: { closest: () => ({ dataset: { action: "temp-set", temp: "22" } }) } });
await tick();
const climateSection = (html) => {
  const start = html.indexOf('class="section-title">Climate<');
  if (start < 0) return "";
  const end = html.indexOf('class="section"', start + 1);
  return html.slice(start, end < 0 ? undefined : end);
};
out({
  offDial: off.includes('class="dial "') && off.includes('data-mode="heat_cool"'),
  onDial: on.includes('class="dial on"') && on.includes('data-mode="off"') && on.includes("Target temperature 21°C"),
  humidity: climateSection(off).includes("Humidity") || climateSection(on).includes("Humidity"),
  calls: calls.map((call) => [call[1], call[2].hvac_mode || call[2].temperature]),
});
"""
    )
    assert result["offDial"] and result["onDial"]
    assert result["humidity"] is False
    # The knob changes the mode; adjusting the target only sets the temperature.
    assert result["calls"] == [["set_hvac_mode", "off"], ["set_temperature", 22]]


def test_light_scheme_has_its_own_neutral_fallback_and_touch_sized_controls() -> None:
    result = _run(
        r"""
const css = ctx.X.PANEL_CSS;
const light = css.slice(css.indexOf(':host([data-scheme="light"]) {'));
out({
  lightFallback: light.slice(0, light.indexOf("}")).includes("--rgb-primary-text-color, 33, 33, 33"),
  split: css.includes("minmax(var(--dp-touch), 1fr)"),
  moreToggle: /actions-more-toggle \{[^}]*min-height: var\(--dp-touch\)/.test(css),
  minWidth: /min-width: var\(--dp-touch\);\s*min-height: var\(--dp-touch\)/.test(css),
});
"""
    )
    assert result == {"lightFallback": True, "split": True, "moreToggle": True, "minWidth": True}


def test_charging_keeps_the_battery_ring_in_the_ok_tone() -> None:
    result = _run(
        r"""
const mkLow = (charging) => {
  let hass = mkHass([["a", "Deepal S05"]]);
  hass.states["sensor.a_battery_level"].state = "8";
  if (charging) hass = withState(hass, "binary_sensor.a_charging", { state: "on", last_updated: "2" });
  return mk(hass, { device_id: "a", hidden: [] }).shadowRoot.innerHTML;
};
const tone = (html) => [
  /<button class="info-tile ([a-z]*)" data-action="more-info" data-entity="[^"]*">\s*<svg class="ring/.exec(html)[1],
  /<div class="energy ([a-z]*)">/.exec(html)[1],
];
out({ idle: tone(mkLow(false)), charging: tone(mkLow(true)) });
"""
    )
    assert result == {"idle": ["bad", "bad"], "charging": ["", ""]}


def test_hero_reports_the_lock_when_the_actions_section_is_hidden() -> None:
    result = _run(
        r"""
const hass = mkHass([["a", "Deepal S05"]]);
const line = (config) => {
  const html = mk(hass, { device_id: "a", ...config }).shadowRoot.innerHTML;
  const m = /<span class="st-main">([^<]*)<\/span>/.exec(html);
  return m ? m[1] : null;
};
out({ withActions: line({}), hiddenSection: line({ hidden: ["actions", "climate", "tires", "driving", "energy"] }) });
"""
    )
    assert result == {"withActions": "All closed", "hiddenSection": "Locked"}


def test_dial_shows_the_inside_temperature_when_off_and_trunk_tone_follows_the_cover() -> None:
    result = _run(
        r"""
const hass = mkHass([["a", "Deepal S05"]]);
const html = mk(hass, { device_id: "a", hidden: [] }).shadowRoot.innerHTML;
const open = withState(hass, "cover.a_trunk", { state: "open", last_updated: "2" });
const card = mk(open, { device_id: "a" });
const def = (id) => card._actionDefs(card._vehicle).find((item) => item.id === id);
out({
  dial: /class="dial "[\s\S]*?dial-value">42/.test(html),
  trunk: [def("trunk").tone, def("trunk").value],
});
"""
    )
    assert result == {"dial": True, "trunk": ["warn", "Open"]}


def test_age_badge_moves_with_the_clock_without_an_entity_update() -> None:
    result = _run(
        r"""
const hass = mkHass([["a", "Deepal S05"]]);
const card = mk(hass, { device_id: "a" });
const first = card._renderKey();
const clock = vm.runInContext("Date", ctx);
const real = clock.now;
clock.now = () => real() + 120000;
const later = card._renderKey();
clock.now = real;
out({ moved: first !== later });
"""
    )
    assert result == {"moved": True}


def test_settings_and_editor_follow_the_theme_scheme_on_their_own() -> None:
    result = _run(
        r"""
const hass = mkHass([["a", "Deepal S05"]]);
const seen = {};
const track = (name, element) => {
  element.setAttribute = (key, value) => { if (key === "data-scheme") seen[name] = value; };
};
const background = (value) => { ctx.getComputedStyle = () => ({ getPropertyValue: () => value }); };
const settings = new DeepalCardSettings();
track("settings", settings);
const editor = new DeepalCardEditor();
track("editor", editor);
editor.shadowRoot.querySelector = (selector) =>
  selector === "[data-device]" ? { addEventListener() {} } : new DeepalCardSettings();
const run = () => {
  settings.connectedCallback();
  editor.connectedCallback();
  settings.hass = hass;
  editor.hass = hass;
  return { ...seen };
};
background("#ffffff");
const light = run();
background("rgb(17, 17, 17)");
const dark = run();
// Without a resolvable background the theme flag decides.
background("var(--missing)");
settings.hass = { ...hass, themes: { darkMode: false } };
out({ light, dark, flag: seen.settings });
"""
    )
    assert result["light"] == {"settings": "light", "editor": "light"}
    assert result["dark"] == {"settings": "dark", "editor": "dark"}
    assert result["flag"] == "light"


def test_vehicle_dialog_selects_one_tab_and_the_climate_tab_uses_the_dial() -> None:
    result = _run(
        r"""
const hass = mkHass([["a", "Deepal S05"]]);
const onHass = withState(hass, "climate.a_cabin_climate", { state: "heat_cool", last_updated: "2" });
onHass.states["climate.a_cabin_climate"].attributes = { temperature: 21, min_temp: 18, max_temp: 32 };
const card = mk(onHass, { device_id: "a", hidden: [] });
card._openVehicleDialog("climate");
const html = card.shadowRoot.innerHTML;
const body = html.slice(html.indexOf('class="modal-panel"'));
const tabs = [...body.matchAll(/role="tab" aria-selected="(true|false)"[^>]*data-tab="(\w+)"/g)];
card._onClick({ target: { closest: () => ({ dataset: { action: "climate-mode", mode: "off" } }) } });
card._onClick({ target: { closest: () => ({ dataset: { action: "temp-set", temp: "22" } }) } });
await tick();
out({
  selected: tabs.filter((m) => m[1] === "true").map((m) => m[2]),
  count: tabs.length,
  dial: /class="dial on"/.test(body) && body.includes('data-mode="off"'),
  oldControl: body.includes('aria-pressed="true" data-action="climate-mode"'),
  wheel: body.includes("temp-wheel"),
  humidity: body.includes("Humidity"),
  calls: calls.map((call) => [call[1], call[2].hvac_mode || call[2].temperature]),
});
"""
    )
    assert result["selected"] == ["climate"] and result["count"] >= 2
    assert result["dial"] and result["wheel"] and not result["oldControl"]
    assert result["humidity"] is False
    assert result["calls"] == [["set_hvac_mode", "off"], ["set_temperature", 22]]


def test_seat_hotspots_and_fallback_carry_their_function_tones() -> None:
    result = _run(
        r"""
const hass = mkHass([["a", "Deepal S05"]]);
const lit = { ...hass, states: { ...hass.states } };
for (const id of Object.keys(lit.states)) {
  if (/seat_(heating|ventilation)_level_front/.test(id)) lit.states[id] = { ...lit.states[id], state: "2" };
  if (/steering_wheel_heating/.test(id)) lit.states[id] = { ...lit.states[id], state: "on" };
}
const card = mk(lit, { device_id: "a", hidden: [] });
card._openVehicleDialog("seats");
const html = card.shadowRoot.innerHTML;
const spots = [...html.matchAll(/class="seat-spot (hot|cool|steer)( on)?"[^>]*aria-pressed="(true|false)"/g)]
  .map((m) => [m[1], Boolean(m[2]), m[3]]);
// The list fallback is what the dialog renders when the artwork has no seat map.
const vehicle = card._vehicle;
const fallback = ctx.X.seatFallbackBodyHtml(card, vehicle);
const idleHtml = (() => {
  const quiet = { ...hass, states: { ...hass.states } };
  for (const id of Object.keys(quiet.states)) {
    if (/seat_(heating|ventilation)_level_front/.test(id)) quiet.states[id] = { ...quiet.states[id], state: "0" };
  }
  const idle = mk(quiet, { device_id: "a", hidden: [] });
  idle._openVehicleDialog("seats");
  return idle.shadowRoot.innerHTML;
})();
out({
  spots,
  idle: [...idleHtml.matchAll(/class="seat-spot (?:hot|cool|steer)( on)? ?"[^>]*aria-pressed="(true|false)"/g)]
    .map((m) => Boolean(m[1]) || m[2] === "true"),
  hot: fallback.includes('class="control hot on"'),
  cool: fallback.includes('class="control cool on"'),
  steering: fallback.includes('class="tile heat on"'),
  noArt: !fallback.includes("stage-seat-map"),
});
"""
    )
    kinds = {kind for kind, _on, _pressed in result["spots"]}
    assert kinds == {"hot", "cool", "steer"}
    assert all(on and pressed == "true" for _kind, on, pressed in result["spots"])
    assert result["idle"] == [False] * len(result["idle"]) and result["idle"]
    assert result["hot"] and result["cool"] and result["steering"] and result["noArt"]


def test_tyre_readings_have_no_boxes_and_warnings_use_the_alert_tone() -> None:
    result = _run(
        r"""
const hass = mkHass([["a", "Deepal S05"]]);
const warn = { ...hass, states: { ...hass.states } };
for (const id of Object.keys(warn.states)) {
  if (/_tire_front_left$/.test(id)) warn.states[id] = { ...warn.states[id], state: "1.1" };
}
const card = mk(warn, { device_id: "a", hidden: [] });
card._openVehicleDialog("tyres");
const html = card.shadowRoot.innerHTML;
const css = ctx.X.PANEL_CSS;
const bare = css.replace(/\/\*[\s\S]*?\*\//g, "");
// The stage backdrop is the artwork surface; only the readings must stay unboxed.
const rules = [...bare.matchAll(/(^|\n)(\.tire-(?:annotation|text)[^{]*)\{([^}]*)\}/g)].map((m) => [m[2].trim(), m[3]]);
out({
  warnClass: /class="tire-(annotation|text) warn"/.test(html),
  boxed: rules.filter(([, body]) => /background|border|box-shadow|padding/.test(body.replace(/background:\s*none/, "")))
    .map(([selector]) => selector),
});
"""
    )
    assert result["warnClass"] is True
    assert result["boxed"] == []


def test_every_boolean_setting_is_a_switch_with_its_original_hook_and_patch() -> None:
    result = _run(
        r"""
const hass = mkHass([["a", "Deepal S05"]]);
const settings = new DeepalCardSettings();
settings.hass = hass;
const patches = [];
settings.dispatchEvent = (event) => patches.push(event.detail);
const inputs = {};
for (const tab of ["hero", "sections", "actions", "sensors", "appearance"]) {
  settings.config = { type: "custom:deepal-card", device_id: "a", hidden: [] };
  settings.tab = tab;
  const html = settings.shadowRoot.innerHTML;
  inputs[tab] = [...html.matchAll(/<input type="checkbox"([^>]*)>/g)].map((m) => m[1]);
}
const all = Object.values(inputs).flat();
const emit = (attrs, checked) => {
  settings._onChange({ target: { type: "checkbox", checked, dataset: attrs } });
};
settings.config = { type: "custom:deepal-card", device_id: "a", hidden: [], toasts: true };
emit({ setting: "toasts" }, false);
emit({ array: "hero_items", value: "lock" }, true);
emit({ hide: "hidden", value: "tires" }, false);
out({
  count: all.length,
  switches: all.filter((attrs) => attrs.includes('role="switch"')).length,
  hooks: all.every((attrs) => /data-(setting|array|hide)=/.test(attrs)),
  patches,
});
"""
    )
    assert result["count"] > 10
    assert result["switches"] == result["count"] and result["hooks"]
    assert result["patches"][0] == {"toasts": False}
    assert result["patches"][1] == {"hero_items": ["lock"]}
    assert result["patches"][2] == {"hidden": ["tires"]}


def test_embedded_settings_render_without_the_dialog_chrome() -> None:
    result = _run(
        r"""
const hass = mkHass([["a", "Deepal S05"]]);
const settings = new DeepalCardSettings();
settings.hass = hass;
settings.setAttribute = () => {};
settings.hasAttribute = (name) => name === "embedded";
settings.config = { type: "custom:deepal-card", device_id: "a", hidden: [] };
const html = settings.shadowRoot.innerHTML;
const css = ctx.X.PANEL_CSS;
out({
  panel: /class="settings-panel embedded"/.test(html),
  dialog: html.includes('role="dialog"'),
  close: html.includes("data-settings-close"),
  headHidden: css.includes(".settings-panel.embedded .settings-head { display: none; }"),
  rowMin: /\.setting-row \{[^}]*min-height: var\(--dp-touch\)/.test(css),
  touch: /--dp-touch: 44px/.test(css),
});
"""
    )
    assert result == {
        "panel": True,
        "dialog": False,
        "close": False,
        "headHidden": True,
        "rowMin": True,
        "touch": True,
    }


def test_settings_scheme_is_refreshed_on_a_theme_change_but_not_on_every_state_update() -> None:
    result = _run(
        r"""
const hass = mkHass([["a", "Deepal S05"]]);
const settings = new DeepalCardSettings();
let applied = 0;
settings.setAttribute = (key) => { if (key === "data-scheme") applied += 1; };
ctx.getComputedStyle = () => ({ getPropertyValue: () => "#ffffff" });
const themes = { darkMode: false };
settings.hass = { ...hass, themes };
const first = applied;
settings.hass = { ...hass, themes, states: { ...hass.states } };
const sameTheme = applied - first;
settings.hass = { ...hass, themes: { darkMode: true } };
const newTheme = applied - first - sameTheme;
settings.config = { type: "custom:deepal-card", device_id: "a", hidden: [] };
settings.hass = null;
out({ first, sameTheme, newTheme, afterConfig: applied - first - sameTheme - newTheme });
"""
    )
    assert result == {"first": 1, "sameTheme": 0, "newTheme": 1, "afterConfig": 1}
