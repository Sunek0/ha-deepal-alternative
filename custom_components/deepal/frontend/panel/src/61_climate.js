// Climate view, built from the shared design system: cabin climate (target
// temperature and on/off). Seat and steering-wheel controls live in the seats
// section. Every control hides itself when the vehicle does not expose its
// entity.

DeepalCardBase.prototype._renderClimate = function (vehicle) {
  const hass = this._hass;
  const entity = (domain, key) => entityFor(vehicle, domain, key);
  const t = (key) => this._t(key);

  // --- Cabin climate ------------------------------------------------------

  const climateId = entity("climate", "cabin");
  const climateState = climateId ? stateFor(hass, climateId) : null;
  const climateOn = climateState ? climateState.state !== "off" : false;

  let climateSection = "";
  if (climateId) {
    const layout = layoutFor(vehicle)?.climate;
    const stageHtml = layout
      ? `<div class="stage stage-climate">
          <img src="${assetUrl(layout.base, vehicle)}" alt="">
          ${climateOn ? `<img src="${assetUrl(layout.layers.climate_on, vehicle)}" alt="">` : ""}
          <span class="anim-slot" data-anim="climate_on"></span>
        </div>`
      : "";
    climateSection = `
      <div class="section">
        <div class="section-head">
          <ha-icon icon="${PANEL_ICONS.climate}"></ha-icon>
          <span class="section-title">${escapeHtml(t("climate"))}</span>
        </div>
        ${stageHtml}
        ${climateDialHtml(this, vehicle, climateOn)}
        ${climateWheelHtml(this, vehicle)}
      </div>`;
  }

  return climateSection;
};

function climateWheelHtml(card, vehicle) {
  const climateId = entityFor(vehicle, "climate", "cabin");
  const state = stateFor(card._hass, climateId);
  if (!state) return "";
  const attributes = state.attributes || {};
  // Number(null) is 0: an unknown target must hide the wheel, not show 0.0.
  if (attributes.temperature === null || attributes.temperature === undefined) {
    return "";
  }
  const current = Number(attributes.temperature);
  if (!Number.isFinite(current)) return "";
  const unit = temperatureUnit(card._hass);
  const step =
    Number(attributes.target_temp_step ?? attributes.step ?? 0.5) || 0.5;
  const min = Number(attributes.min_temp ?? 16);
  const max = Number(attributes.max_temp ?? 32);
  const values = [
    current - step * 2,
    current - step,
    current,
    current + step,
    current + step * 2,
  ];
  const cells = values.map((value, index) => {
    const rounded = Math.round(value * 10) / 10;
    if (index === 2) {
      return `<div class="temp-wheel-current" aria-live="polite"><span class="value">${rounded.toFixed(
        1,
      )}<small>${escapeHtml(unit)}</small></span></div>`;
    }
    if (value < min - 0.001 || value > max + 0.001) {
      return `<span class="temp-wheel-slot" aria-hidden="true"></span>`;
    }
    const distance = index === 1 || index === 3 ? "near" : "far";
    return `<button class="temp-wheel-step ${distance}" data-action="temp-set" data-temp="${rounded}" aria-label="${escapeHtml(
      `${rounded.toFixed(1)} ${unit}`,
    )}">${rounded.toFixed(1)}</button>`;
  });
  return `<div class="temp-wheel" role="group" aria-label="${escapeHtml(
    card._t("target_temperature"),
  )}">${cells.join("")}</div>`;
}


/** Inside and target temperature with the power knob, tinted by the climate state. */
function climateDialHtml(card, vehicle, on) {
  const hass = card._hass;
  const state = stateFor(hass, entityFor(vehicle, "climate", "cabin"));
  const inside = formatState(hass, entityFor(vehicle, "sensor", "inside_temperature"));
  const target = climateTarget(state);
  const unit = temperatureUnit(hass);
  const label = card._t(on ? "climate_off" : "climate_on");
  return `<div class="dial ${on ? "on" : ""}">
    <div class="dial-read">
      <span class="dial-label">${escapeHtml(card._t("inside_temperature"))}</span>
      <span class="dial-value">${escapeHtml(inside ?? "—")}</span>
      ${target === null ? "" : `<span class="dial-target">${escapeHtml(card._t("target_temperature"))} ${escapeHtml(String(target))}${escapeHtml(unit)}</span>`}
    </div>
    <button class="dial-power" data-action="climate-mode" data-mode="${on ? "off" : "heat_cool"}" aria-pressed="${on}" aria-label="${escapeHtml(card._t("climate"))}" title="${escapeHtml(label)}">
      <ha-icon icon="${PANEL_ICONS.power}"></ha-icon>
    </button>
  </div>`;
}
