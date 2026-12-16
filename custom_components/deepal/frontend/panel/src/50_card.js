// Shared card base: vehicle discovery, service dispatch, state guards and
// render-key handling. The single dashboard card (70_card.js) provides the
// hero, the configurable sections and the settings panel.

/** Whether an element is a text, time or selection field. */
function isEditableField(element) {
  const tag = element && element.tagName ? String(element.tagName).toUpperCase() : "";
  return tag === "INPUT" || tag === "SELECT" || tag === "TEXTAREA";
}

class DeepalCardBase extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = {};
    this._deviceId = null;
    this._error = "";
    this._vehicles = [];
    this._settingsOpen = false;
    this._animHost = null;
    this._animVideos = {};
    this._animStates = {};
    this._animSupported = null;
    this._animProbeStarted = false;
    installPointerFreeze(this);
    this.shadowRoot.addEventListener("click", (event) => this._onClick(event));
    this.shadowRoot.addEventListener("change", (event) => this._onChange(event));
    this.shadowRoot.addEventListener("focusout", (event) => {
      // Focus moving to another field of the card keeps the update deferred.
      if (isEditableField(event.relatedTarget)) return;
      this._flushPendingRender(true);
    });
  }

  connectedCallback() {
    this._attachPointerFreeze();
  }

  disconnectedCallback() {
    this._removePointerFreeze();
  }

  set hass(hass) {
    this._hass = hass;
    this._syncVehicles();
    // Rebuilding the card on every global state change would replace the
    // buttons under the pointer and swallow clicks.
    if (
      this.shadowRoot.innerHTML &&
      this._renderKey() === this._renderKeyCache
    ) {
      return;
    }
    // Replacing the DOM under a pressed pointer swallows the click, and under
    // a focused input it drops the focus and the partial value.
    if (this._pointerDown || this._editingField()) {
      this._renderPending = true;
      return;
    }
    this._render();
  }

  /** True while one of the card's inputs or selectors has focus. */
  _editingField() {
    return isEditableField(this.shadowRoot.activeElement);
  }

  /** Apply a deferred update once no pointer is pressed and no field is edited. */
  _flushPendingRender(focusLeft = false) {
    if (!this._renderPending || this._pointerDown) return;
    if (!focusLeft && this._editingField()) return;
    this._renderPending = false;
    this._render();
  }

  set narrow(narrow) {
    this._narrow = Boolean(narrow);
    this.toggleAttribute("narrow", this._narrow);
    if (this._hass) this._render();
  }

  /** The card offers the combined flash-and-horn action. */
  get _showsFlashAndHonk() {
    return true;
  }

  _syncVehicles() {
    this._vehicles = discoverVehicles(this._hass || {});
    const configured = this._config && this._config.device_id;
    if (configured) {
      // A configured vehicle that is not discovered selects nothing: the card
      // must never show or control another car in its place.
      this._deviceId = configured;
      return;
    }
    if (!this._vehicles.some((vehicle) => vehicle.deviceId === this._deviceId)) {
      this._deviceId = this._vehicles.length
        ? this._vehicles[0].deviceId
        : null;
    }
  }

  get _vehicle() {
    return (
      this._vehicles.find((vehicle) => vehicle.deviceId === this._deviceId) ||
      null
    );
  }

  get _language() {
    const configured = this._config && this._config.language;
    if (configured && configured !== "auto") {
      return panelLanguage({ locale: { language: configured } });
    }
    return panelLanguage(this._hass || {});
  }

  _t(key, values) {
    return translate(this._language, key, values);
  }

  async _callService(domain, service, data) {
    try {
      await this._hass.callService(domain, service, data);
      this._error = "";
      this._render();
      return true;
    } catch (error) {
      const message = error && (error.message || error.error || String(error));
      this._error =
        (await this._translatedError(error)) ||
        message ||
        this._t("command_failed");
      this._render();
      return false;
    }
  }

  /**
   * Home Assistant translation of a service error, or "" when it has none.
   *
   * The backend sends the English message plus the translation domain, key
   * and placeholders; the exceptions category may need loading first.
   */
  async _translatedError(error) {
    const key = error && error.translation_key;
    const hass = this._hass;
    if (!key || !hass) return "";
    const domain = error.translation_domain || "deepal";
    let localize = hass.localize;
    try {
      if (typeof hass.loadBackendTranslation === "function") {
        const loaded = await hass.loadBackendTranslation("exceptions", domain);
        if (typeof loaded === "function") localize = loaded;
      }
    } catch (loadError) {
      // Keep the current translations; the message is the fallback.
    }
    if (typeof localize !== "function") return "";
    try {
      return (
        localize(
          `component.${domain}.exceptions.${key}.message`,
          error.translation_placeholders || {},
        ) || ""
      );
    } catch (localizeError) {
      return "";
    }
  }

  _handleCustomClick() {
    return false;
  }

  _onClick(event) {
    const target = event.target.closest("[data-action]");
    if (!target || target.disabled) return;
    if (this._handleCustomClick(target)) return;
    this._executeAction(target.dataset.action, target.dataset);
  }

  _executeAction(action, data = {}) {
    const target = { dataset: data };
    const vehicle = this._vehicle;
    if (!vehicle) return;
    const hass = this._hass;
    const entity = (domain, key) => entityFor(vehicle, domain, key);
    switch (action) {
      case "refresh": {
        const id = entity("button", "refresh");
        if (id) this._callService("button", "press", { entity_id: id });
        return;
      }
      case "press": {
        const id = entity("button", target.dataset.key);
        if (id) this._callService("button", "press", { entity_id: id });
        return;
      }
      case "lock-toggle": {
        const id = entity("lock", "doors");
        if (!id) return;
        // The action definition decides the direction when it is shown, so a
        // confirmation dialog sends what it described.
        const service =
          target.dataset.service ||
          (stateFor(hass, id)?.state === "locked" ? "unlock" : "lock");
        this._callService("lock", service, { entity_id: id });
        return;
      }
      case "cover-toggle": {
        const id = entity("cover", target.dataset.key);
        if (!id) return;
        const service =
          target.dataset.service ||
          (stateFor(hass, id)?.state === "open" ? "close_cover" : "open_cover");
        this._callService("cover", service, { entity_id: id });
        return;
      }
      case "climate-mode": {
        const id = entity("climate", "cabin");
        if (id) {
          this._callService("climate", "set_hvac_mode", {
            entity_id: id,
            hvac_mode: target.dataset.mode,
          });
        }
        return;
      }
      case "temp-step": {
        const id = entity("climate", "cabin");
        if (!id) return;
        const state = stateFor(hass, id);
        const current = Number(
          state?.attributes?.temperature ??
            state?.attributes?.current_temperature ??
            22,
        );
        const min = Number(state?.attributes?.min_temp ?? 16);
        const max = Number(state?.attributes?.max_temp ?? 32);
        const delta = Number(target.dataset.delta || 0);
        const value = Math.min(
          max,
          Math.max(min, Math.round((current + delta) * 2) / 2),
        );
        this._callService("climate", "set_temperature", {
          entity_id: id,
          temperature: value,
        });
        return;
      }
      case "temp-set": {
        const id = entity("climate", "cabin");
        if (!id) return;
        const value = Number(target.dataset.temp);
        if (!Number.isFinite(value)) return;
        this._callService("climate", "set_temperature", {
          entity_id: id,
          temperature: value,
        });
        return;
      }
      case "number-step": {
        const id = entity("number", target.dataset.key);
        if (!id) return;
        const state = stateFor(hass, id);
        if (!state) return;
        const min = Number(state.attributes.min ?? 0);
        const max = Number(state.attributes.max ?? 3);
        const step = Number(state.attributes.step ?? 1) || 1;
        const delta = Number(target.dataset.delta || 0) * step;
        const value = Math.min(
          max,
          Math.max(min, Number(state.state) + delta),
        );
        this._callService("number", "set_value", { entity_id: id, value });
        return;
      }
      case "seat-cycle": {
        const id = entity("number", target.dataset.key);
        if (!id) return;
        const state = stateFor(hass, id);
        const current = state ? Number(state.state) : 0;
        const max = Number(state?.attributes?.max ?? 3) || 3;
        const value = Number.isFinite(current)
          ? current >= max
            ? 0
            : current + 1
          : 1;
        this._callService("number", "set_value", { entity_id: id, value });
        return;
      }
      case "toggle-switch": {
        const id = entity("switch", target.dataset.key);
        if (!id) return;
        this._callService("switch", isOn(hass, id) ? "turn_off" : "turn_on", {
          entity_id: id,
        });
        return;
      }
    }
  }

  _onChange(event) {
    if (this._handleCustomChange && this._handleCustomChange(event)) return;
    const target = event.target.closest("[data-action]");
    if (!target) return;
    if (target.dataset.action === "time-set") {
      const vehicle = this._vehicle;
      if (!vehicle) return;
      const id = entityFor(vehicle, "time", target.dataset.key);
      if (id && target.value) {
        this._callService("time", "set_value", {
          entity_id: id,
          time: target.value,
        });
      }
    }
  }

  /** Cheap signature of everything the card currently shows. */
  _renderKey() {
    const hass = this._hass || {};
    const vehicle = this._vehicle;
    const parts = [
      this._deviceId || "",
      this._error,
      this._narrow ? "1" : "0",
      this._settingsOpen ? "settings" : "",
      panelLanguage(hass),
      this._language,
      JSON.stringify(this._config || {}),
      this._vehicles
        .map((candidate) => `${candidate.deviceId}:${candidate.name}`)
        .join("|"),
    ];
    if (vehicle && hass.states) {
      for (const [domain, keys] of Object.entries(PANEL_KEYS)) {
        const ids = vehicle.entities[domain];
        if (!ids) continue;
        for (const key of Object.values(keys)) {
          const entityId = ids[key];
          if (!entityId) continue;
          const state = hass.states[entityId];
          // last_updated bumps on any state or attribute change, so the key
          // detects what the card displays without serializing attributes.
          parts.push(
            state
              ? `${entityId}=${state.state};${state.last_updated || ""}`
              : `${entityId}=missing`,
          );
        }
      }
      for (const entry of [
        ...(this._config.info_custom || []),
        ...(this._config.diag_custom || []),
      ]) {
        const state = hass.states[entry.entity];
        parts.push(
          state
            ? `${entry.entity}=${state.state};${state.last_updated || ""}`
            : `${entry.entity}=missing`,
        );
      }
    }
    return parts.join("\n");
  }

  _render() {
    if (!this._hass) return;
    try {
      this.shadowRoot.innerHTML = this._renderHtml();
      this._syncAnimations();
    } catch (error) {
      // A render error must never leave the card stuck on the old view.
      console.error("Deepal card render failed", error);
      this.shadowRoot.innerHTML = `
        <style>${PANEL_CSS}</style>
        <div class="card-root">
          <div class="alert">${escapeHtml(
            String((error && error.message) || error),
          )}</div>
        </div>`;
    }
    this._renderKeyCache = this._renderKey();
  }

  _renderHtml() {
    return `<style>${PANEL_CSS}</style><div class="card-root"><div class="empty">${escapeHtml(this._t("no_vehicle"))}</div></div>`;
  }
}
