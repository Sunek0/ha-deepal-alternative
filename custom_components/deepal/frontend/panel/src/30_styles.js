// Card styles: one design-system layer shared by the hero, the sections,
// the settings panel and the editor. Everything is scoped to the shadow root and built on Home
// Assistant theme variables, so it follows light and dark themes.
//
// Views only compose these components; they must not add their own styles:
//   .hero      configurable vehicle image with its overlays
//   .segmented segmented control used by the vehicle dialog tabs
//   .section   titled card group
//   .chip      state pill (neutral, on / warn for active or alert)
//   .tile      touch target for controls and compact readouts
//   .metric    label + value readout
//   .stepper   minus / value / plus control
//   .stage     layered vehicle picture

const PANEL_CSS = `
:host {
  /* Spacing, radii and type tokens: the single source for the whole UI. */
  --dp-space-xs: 4px;
  --dp-space-sm: 8px;
  --dp-space-md: 12px;
  --dp-space-lg: 16px;
  --dp-space-xl: 24px;
  --dp-radius: var(--ha-card-border-radius, 16px);
  --dp-radius-sm: 12px;
  --dp-radius-pill: 999px;
  --dp-surface: var(--card-background-color);
  --dp-surface-2: var(--secondary-background-color);
  --dp-line: var(--divider-color);
  --dp-text: var(--primary-text-color);
  --dp-text-2: var(--secondary-text-color);
  --dp-accent: var(--primary-color);
  --dp-warn: var(--error-color);
  --dp-on-text: var(--text-primary-color, white);
  --dp-touch: 44px;

  /* Semantic colours as r, g, b triplets: a component sets --c to one of them
     and derives its tint, border and glow with rgba(var(--c), alpha). */
  --dp-c-ok: 52, 211, 153;
  --dp-c-warn: 251, 191, 36;
  --dp-c-bad: 248, 113, 113;
  --dp-c-info: 56, 189, 248;
  /* Seat and steering heating: a warm orange apart from the alert amber. */
  --dp-c-heat: 251, 146, 60;
  /* Neutral veil and hairline derived from the theme text colour: light on
     dark themes, dark on light themes. */
  --dp-fg-rgb: var(--rgb-primary-text-color, 255, 255, 255);
  --dp-soft: rgba(var(--dp-fg-rgb), 0.06);
  --dp-soft-2: rgba(var(--dp-fg-rgb), 0.1);
  --dp-hair: rgba(var(--dp-fg-rgb), 0.12);
  --dp-radius-md: 22px;
  --dp-radius-lg: 28px;
  --dp-radius-tile: 18px;
  /* Icon colour on a filled semantic surface. */
  --dp-on-tone: #06140e;
  /* Shared surface of the card, the dialogs and the settings. */
  --dp-panel-bg: var(--ha-card-background, var(--card-background-color, var(--dp-surface)));
  --dp-scrim: rgba(0, 0, 0, 0.58);
  --dp-shadow-panel: 0 18px 60px rgba(0, 0, 0, 0.45);

  color-scheme: dark;
  display: block;
  height: auto;
  background: transparent;
  color: var(--dp-text);
  font-family: var(--ha-font-family-body, Roboto, sans-serif);
}

/* Light themes need deeper tones for the same meanings; the card sets the
   attribute from the luminance of the theme card background. */
:host([data-scheme="light"]) {
  color-scheme: light;
  --dp-fg-rgb: var(--rgb-primary-text-color, 33, 33, 33);
  --dp-on-tone: #fff;
  --dp-c-ok: 5, 150, 105;
  --dp-c-warn: 180, 83, 9;
  --dp-c-bad: 220, 38, 38;
  --dp-c-info: 2, 132, 199;
  --dp-c-heat: 194, 65, 12;
  --dp-scrim: rgba(15, 23, 42, 0.42);
  --dp-shadow-panel: 0 18px 50px rgba(15, 23, 42, 0.22);
}

:focus-visible {
  outline: 2px solid var(--dp-accent);
  outline-offset: 2px;
}

/* --- Segmented tabs ---------------------------------------------------- */

.segmented {
  display: flex;
  gap: var(--dp-space-xs);
  padding: var(--dp-space-xs);
  background: var(--dp-soft);
  border: 1px solid var(--dp-hair);
  border-radius: var(--dp-radius-pill);
}

.segment {
  flex: 1 1 0;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-height: 36px;
  padding: var(--dp-space-sm);
  border: none;
  border-radius: var(--dp-radius-pill);
  background: none;
  color: var(--dp-text-2);
  font-size: 14px;
  cursor: pointer;
  touch-action: manipulation;
}

.segment:hover { color: var(--dp-text); }

.segment[aria-selected="true"],
.segment[aria-pressed="true"] {
  background: var(--dp-soft-2);
  box-shadow: inset 0 0 0 1px var(--dp-hair);
  color: var(--dp-text);
  font-weight: 600;
}

.segment ha-icon { --mdc-icon-size: 18px; }


/* --- Sections ---------------------------------------------------------- */


.section {
  display: flex;
  flex-direction: column;
  gap: var(--dp-space-md);
  padding: var(--dp-space-md) 14px;
  background: var(--dp-soft);
  border: 1px solid var(--dp-hair);
  border-radius: var(--dp-radius-md);
}

.section-head {
  display: flex;
  align-items: center;
  gap: var(--dp-space-sm);
}

.section-head ha-icon { color: var(--dp-text-2); --mdc-icon-size: 18px; }

.section-title {
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.06em;
  color: var(--dp-text-2);
  text-transform: uppercase;
}

/* --- Chips ------------------------------------------------------------- */

.chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.chip {
  --c: var(--dp-fg-rgb);
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  border: 1px solid rgba(var(--c), 0.18);
  border-radius: var(--dp-radius-pill);
  background: rgba(var(--c), 0.08);
  color: var(--dp-text);
  font-size: 13px;
  white-space: nowrap;
}

.chip ha-icon { --mdc-icon-size: 16px; }
.chip.on { --c: var(--dp-c-ok); border-color: rgba(var(--c), 0.5); color: rgb(var(--c)); }
.chip.warn { --c: var(--dp-c-bad); border-color: rgba(var(--c), 0.5); color: rgb(var(--c)); }

/* --- Tiles ------------------------------------------------------------- */

.tiles {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(148px, 1fr));
  gap: var(--dp-space-sm);
}

.tile {
  display: flex;
  align-items: center;
  gap: var(--dp-space-sm);
  min-height: var(--dp-touch);
  padding: 10px var(--dp-space-md);
  border: none;
  border-radius: var(--dp-radius-sm);
  background: var(--dp-surface-2);
  color: var(--dp-text);
  font-family: inherit;
  font-size: 14px;
  text-align: left;
  cursor: pointer;
  touch-action: manipulation;
}

.tile:hover { filter: brightness(1.06); }
.tile.static { cursor: default; }
.tile.static:hover { filter: none; }
.tile ha-icon { --mdc-icon-size: 20px; }
.tile.on { background: var(--dp-accent); color: var(--dp-on-text); }
.tile.warn { background: var(--dp-warn); color: var(--dp-on-text); }
.tile:disabled { opacity: 0.5; cursor: default; }

.tile-body {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.tile-label { font-size: 12px; color: var(--dp-text-2); }
.tile-value { font-size: 15px; font-weight: 600; }
.tile.on .tile-label, .tile.warn .tile-label { color: var(--dp-on-text); }

/* --- Metrics ----------------------------------------------------------- */

.metrics {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(132px, 1fr));
  gap: var(--dp-space-sm);
}

.metric {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 10px var(--dp-space-md);
  border-radius: var(--dp-radius-sm);
  background: var(--dp-surface-2);
}

.metric .label { font-size: 12px; color: var(--dp-text-2); }
.metric .value { font-size: 17px; font-weight: 600; }
.metric.warn .value { color: var(--dp-warn); }

/* --- Steppers ---------------------------------------------------------- */

/* Seat list fallback: the function tone colours the level and the active tile. */
.modal-section .control {
  --c: var(--dp-c-heat);
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 10px var(--dp-space-md);
  border: 1px solid var(--dp-hair);
  border-radius: var(--dp-radius-tile);
  background: var(--dp-soft);
}
.modal-section .control.cool { --c: var(--dp-c-info); }
.modal-section .control .label { font-size: 12px; color: var(--dp-text-2); }
.modal-section .control.on { border-color: rgba(var(--c), 0.45); background: rgba(var(--c), 0.1); }
.modal-section .control.on .stepper .value { color: rgb(var(--c)); }
.modal-section .tile.heat { --c: var(--dp-c-heat); border: 1px solid var(--dp-hair); background: var(--dp-soft); }
.modal-section .tile.heat.on { border-color: rgba(var(--c), 0.45); background: rgba(var(--c), 0.12); color: var(--dp-text); }
.modal-section .tile.heat.on ha-icon { color: rgb(var(--c)); }
.modal-section .tile.heat.on .tile-label { color: var(--dp-text-2); }

.steppers {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(168px, 1fr));
  gap: var(--dp-space-sm);
}

.stepper {
  display: inline-flex;
  align-items: center;
  gap: var(--dp-space-sm);
}

.stepper button {
  width: 32px;
  height: 32px;
  border: 1px solid var(--dp-hair);
  border-radius: 50%;
  background: var(--dp-soft);
  color: var(--dp-text);
  font-size: 16px;
  cursor: pointer;
  touch-action: manipulation;
}

.stepper button:hover { background: var(--dp-soft-2); }
/* The seat list is a touch control: full-size steppers inside the dialog. */
.modal-section .stepper button { width: 40px; height: 40px; }
.stepper .value {
  min-width: 44px;
  text-align: center;
  font-size: 16px;
  font-weight: 600;
}

.stepper.large button { width: var(--dp-touch); height: var(--dp-touch); }
.stepper.large .value { font-size: 28px; min-width: 84px; }

/* --- Temperature wheel ------------------------------------------------ */

.temp-wheel {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  padding: 2px 0;
}

.temp-wheel-step,
.temp-wheel-slot {
  flex: none;
  width: 44px;
  height: 44px;
  border-radius: 50%;
}

.temp-wheel-step {
  border: 0;
  background: transparent;
  color: var(--dp-text-2);
  font-family: inherit;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  font-variant-numeric: tabular-nums;
}

.temp-wheel-step.near { opacity: 0.82; }
.temp-wheel-step.far { opacity: 0.55; }
.temp-wheel-step:hover {
  background: var(--dp-surface-2);
  color: var(--dp-text);
}

.temp-wheel-current {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 68px;
  height: 68px;
  border-radius: 50%;
  background: var(--dp-accent);
  color: var(--dp-on-text);
  font-variant-numeric: tabular-nums;
}

.temp-wheel-current .value {
  font-size: 21px;
  font-weight: 700;
  line-height: 1;
}

.temp-wheel-current small {
  margin-left: 1px;
  font-size: 11px;
  font-weight: 600;
  opacity: 0.85;
}

.temp-wheel-slot { display: block; }

.control {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.control .label { font-size: 12px; color: var(--dp-text-2); }

.field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.field label { font-size: 12px; color: var(--dp-text-2); }

.field input[type="time"] {
  min-height: 40px;
  padding: 8px 10px;
  background: var(--dp-surface-2);
  color: var(--dp-text);
  border: 1px solid var(--dp-line);
  border-radius: var(--dp-radius-sm);
  font-family: inherit;
  font-size: 14px;
}

/* --- Vehicle stage ----------------------------------------------------- */

.stage {
  position: relative;
  width: 100%;
  overflow: hidden;
  border-radius: var(--dp-radius);
}

.stage-status { aspect-ratio: 1 / 1; }
/* The rotated status picture is cropped top and bottom to a 750:550 frame;
   the square source stays centred and is not scaled down. */
.stage-status.stage-rotated { aspect-ratio: 750 / 550; }
.stage-status.stage-rotated img {
  inset: auto 0;
  top: 50%;
  height: auto;
  aspect-ratio: 1 / 1;
  transform: translateY(-50%) rotate(-90deg);
}
.stage-compact { aspect-ratio: 3 / 2; }
.stage-climate {
  aspect-ratio: 1125 / 642;
  background: radial-gradient(ellipse at 50% 42%, #20242c 0%, #07080b 78%);
}
.stage-climate .air { animation: dp-air 3.2s ease-in-out infinite; }
@keyframes dp-air {
  0%, 100% { opacity: 0.55; }
  50% { opacity: 1; }
}
@media (prefers-reduced-motion: reduce) {
  .stage-climate .air,
  .ring.charging .fill,
  .hero-actions .icon-button.pending ha-icon { animation: none; }
  .action-orb,
  .dial-power,
  .ring .fill,
  .hero-actions .icon-button { transition: none; }
}
.stage-charging { aspect-ratio: 3 / 2; }
/* Front-seat crop used by the vehicle dialog. The image is larger than the
   stage and offset so the front seats and the steering wheel fill it. */
.stage-seat-map {
  container-type: inline-size;
  background: radial-gradient(ellipse at 50% 45%, #2e3642 0%, #0b0d12 80%);
}
.stage-seat-map .seats-base {
  inset: auto;
  max-width: none;
  height: auto;
  width: var(--seat-img-width);
  left: var(--seat-img-left);
  top: var(--seat-img-top);
}

/* --- Animation layer --------------------------------------------------- */

.anim-host {
  display: none;
}

.anim-slot {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
  pointer-events: none;
}

.anim-slot video.anim {
  width: 100%;
  height: 100%;
  object-fit: contain;
}

.stage img {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: contain;
}

/* The isometric angle can hide an open front door behind its own panel; the
   pre-rendered outline piece is stacked on top of the open door. */
.stage .open-door-outline {
  opacity: 0.92;
}

/* --- Seat hotspots ------------------------------------------------------ */

.seat-spot {
  position: absolute;
  z-index: 2;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 3px;
  width: clamp(32px, 9.8cqw, 62px);
  height: clamp(32px, 9.8cqw, 62px);
  padding: 0;
  box-sizing: border-box;
  transform: translate(-50%, -50%);
  border: 1px solid rgba(255, 255, 255, 0.18);
  border-radius: 50%;
  background: var(--seat-base);
  color: #fff;
  cursor: pointer;
  -webkit-backdrop-filter: blur(8px);
  backdrop-filter: blur(8px);
  transition: transform 0.12s ease, background 0.2s ease, border-color 0.2s ease;
}

/* The hotspots sit on the dark artwork in both themes, so they take the bright
   tones of the dark scheme: heating and steering warm, ventilation cool. */
.seat-spot {
  --heat: 251, 146, 60;
  --cool: 56, 189, 248;
  --c: var(--heat);
  --seat-fg: rgba(255, 255, 255, 0.82);
  --seat-base: rgba(10, 11, 15, 0.68);
}
.seat-spot.hot, .seat-spot.steer { --c: var(--heat); }
.seat-spot.cool { --c: var(--cool); }

.seat-spot ha-icon { --mdc-icon-size: clamp(17px, 4.4cqw, 28px); color: var(--seat-fg); }
.seat-spot.on {
  border-color: rgba(var(--c), 0.72);
  background: linear-gradient(rgba(var(--c), 0.24), rgba(var(--c), 0.24)), var(--seat-base);
  box-shadow: 0 0 16px rgba(var(--c), 0.35);
}
.seat-spot.on ha-icon { color: rgb(var(--c)); }
.seat-spot:active { transform: translate(-50%, -50%) scale(0.94); }

.seat-level { display: flex; gap: 3px; }
.seat-level i {
  width: clamp(7px, 1.6cqw, 10px);
  height: 3px;
  border-radius: 2px;
  background: rgba(255, 255, 255, 0.28);
}
.seat-level i.on { background: rgb(var(--c)); }
.seat-spot.steer .seat-level { display: none; }

.vehicle-photo {
  display: block;
  width: 100%;
  border-radius: var(--dp-radius);
}

/* --- Sessions and feedback -------------------------------------------- */

.session {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(132px, 1fr));
  gap: var(--dp-space-sm);
}

.alert {
  background: color-mix(in srgb, var(--dp-warn) 12%, transparent);
  border: 1px solid var(--dp-warn);
  border-radius: var(--dp-radius-sm);
  padding: var(--dp-space-sm) var(--dp-space-md);
  font-size: 14px;
}

.empty {
  padding: var(--dp-space-xl);
  text-align: center;
  color: var(--dp-text-2);
}

/* --- Dashboard card ---------------------------------------------------- */

.card-root {
  position: relative;
  display: flex;
  flex-direction: column;
  gap: var(--dp-space-md);
  overflow: hidden;
  padding: 14px 14px var(--dp-space-sm);
  border-radius: var(--dp-radius-lg);
  background:
    radial-gradient(90% 55% at 0% 0%, rgba(var(--dp-c-ok), 0.09), transparent 62%),
    radial-gradient(90% 55% at 100% 0%, rgba(var(--dp-c-info), 0.07), transparent 62%),
    var(--dp-panel-bg);
  color: var(--dp-text);
}

.card-root[data-pad="half"] { padding: var(--dp-space-sm); gap: var(--dp-space-sm); }
.card-root[data-pad="none"] { padding: 0 0 var(--dp-space-sm); gap: var(--dp-space-sm); }
.card-root[data-pad="none"] .hero { border-radius: 0; }
.card-root[data-pad="none"] > .section { margin-inline: var(--dp-space-sm); }

.card-footer {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-height: 36px;
  border: 0;
  border-radius: var(--dp-radius-sm);
  background: transparent;
  color: var(--dp-text-2);
  font-size: 13px;
  cursor: pointer;
}

.card-footer:hover { background: var(--dp-soft); color: var(--dp-text); }
.card-footer ha-icon { --mdc-icon-size: 18px; }

/* --- Hero -------------------------------------------------------------- */

.hero {
  /* The picture is always dark, so the hero keeps the dark-theme tones. */
  --h-ok: 52, 211, 153;
  --h-warn: 251, 191, 36;
  --h-bad: 248, 113, 113;
  position: relative;
  overflow: hidden;
  isolation: isolate;
  border-radius: var(--dp-radius-md);
  background: radial-gradient(ellipse 85% 75% at 58% 64%, #2c3440 0%, #161a21 58%, #0a0b0e 100%);
  color: #fff;
  aspect-ratio: var(--hero-aspect, 3 / 2);
  min-height: 200px;
}

.hero-stage,
.hero-stage .stage {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  aspect-ratio: auto;
  border-radius: 0;
}

.hero-stage .stage img {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  transform: scale(var(--hero-scale, 1));
  transform-origin: center center;
}

.hero-stage .stage-status.stage-rotated {
  aspect-ratio: auto;
}

.hero-stage .stage-status.stage-rotated img {
  inset: auto 0;
  top: 50%;
  width: 100%;
  height: auto;
  aspect-ratio: 1 / 1;
  object-fit: cover;
  transform: translateY(-50%) rotate(-90deg) scale(var(--hero-scale, 1));
  transform-origin: center center;
}

.hero-stage .vehicle-photo {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  transform: scale(var(--hero-scale, 1));
  transform-origin: center center;
}

.hero-shade {
  position: absolute;
  inset: 0;
  pointer-events: none;
  background:
    linear-gradient(180deg, rgba(0, 0, 0, 0.7), transparent 46%),
    linear-gradient(90deg, rgba(0, 0, 0, 0.5), transparent 58%),
    linear-gradient(0deg, rgba(0, 0, 0, 0.62), transparent 40%);
}

.hero-top,
.hero-bottom {
  position: absolute;
  left: 0;
  right: 0;
  z-index: 2;
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--dp-space-sm);
  padding: 14px 16px;
  color: #fff;
}

.hero-top { top: 0; }
.hero-bottom { bottom: 0; align-items: flex-end; }

.hero-main {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.hero-title {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 0 8px;
  min-width: 0;
  text-shadow: 0 1px 8px rgba(0, 0, 0, 0.55);
}

.hero-name {
  overflow: hidden;
  font-size: 15px;
  font-weight: 600;
  letter-spacing: -0.01em;
  line-height: 1.2;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.hero-model,
.hero-plate {
  font-size: 12px;
  font-weight: 500;
  letter-spacing: 0.05em;
  opacity: 0.8;
}

.hero-range {
  display: flex;
  flex-direction: column;
  margin-top: 10px;
  padding-left: 12px;
  border-left: 3px solid rgb(var(--h-ok));
  text-shadow: 0 2px 14px rgba(0, 0, 0, 0.55);
}

.hero-range .figure {
  display: flex;
  align-items: baseline;
  gap: 4px;
}

.hero-range .big {
  font-size: 44px;
  font-weight: 700;
  letter-spacing: -0.03em;
  line-height: 0.95;
}

.hero-range .unit {
  font-size: 17px;
  font-weight: 300;
  opacity: 0.82;
}

.hero-range .caption {
  margin-top: 5px;
  font-size: 12px;
  font-style: italic;
  font-weight: 400;
  letter-spacing: 0.02em;
  opacity: 0.9;
}

.hero-range .split {
  display: flex;
  gap: 10px;
  margin-top: 4px;
  font-size: 12px;
  opacity: 0.9;
}

.hero-range .split span {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.hero-range ha-icon { --mdc-icon-size: 15px; }

/* One translucent capsule holds the cloud, refresh and age controls. */
.hero-actions {
  display: flex;
  align-items: center;
  gap: 2px;
  flex: none;
  padding: 3px;
  border: 1px solid rgba(255, 255, 255, 0.18);
  border-radius: var(--dp-radius-pill);
  background: rgba(10, 11, 15, 0.42);
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.35);
  -webkit-backdrop-filter: blur(8px);
  backdrop-filter: blur(8px);
}

.hero-actions:empty { display: none; }

.hero-actions .icon-button {
  position: relative;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  padding: 0;
  box-sizing: border-box;
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: rgba(255, 255, 255, 0.86);
  cursor: pointer;
  -webkit-tap-highlight-color: transparent;
  transition: transform 0.14s ease, background 0.2s ease;
}

.hero-actions .icon-button ha-icon { --mdc-icon-size: 20px; }
.hero-actions .icon-button:active { transform: scale(0.92); }
.hero-actions .icon-button[disabled] { opacity: 0.75; cursor: default; }
.hero-actions .icon-button.pending ha-icon { animation: dp-spin 1s linear infinite; }
@keyframes dp-spin { to { transform: rotate(360deg); } }

.hero-actions .age {
  --c: var(--h-ok);
  position: absolute;
  top: -2px;
  right: -4px;
  min-width: 18px;
  height: 16px;
  padding: 0 4px;
  box-sizing: border-box;
  border-radius: 8px;
  background: linear-gradient(rgba(var(--c), 0.26), rgba(var(--c), 0.26)), rgba(10, 11, 15, 0.88);
  box-shadow: 0 0 0 1px rgba(var(--c), 0.5);
  color: rgb(var(--c));
  font-size: 10px;
  font-style: normal;
  font-variant-numeric: tabular-nums;
  font-weight: 800;
  line-height: 16px;
  text-align: center;
  pointer-events: none;
}

.hero-actions .age-text {
  --c: var(--h-ok);
  padding: 0 8px 0 6px;
  color: rgb(var(--c));
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  font-weight: 700;
  white-space: nowrap;
}

.hero-actions .age-text.warn { --c: var(--h-warn); }
.hero-actions .age-text.bad { --c: var(--h-bad); }
.hero-actions .age.warn { --c: var(--h-warn); }
.hero-actions .age.bad { --c: var(--h-bad); }

.hero-actions .hero-cloud {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  color: rgba(255, 255, 255, 0.86);
}

.hero-actions .hero-cloud ha-icon { --mdc-icon-size: 19px; }
.hero-actions .hero-cloud.ok { color: rgb(var(--h-ok)); }
.hero-actions .hero-cloud.bad { color: rgb(var(--h-bad)); }

.hero-status {
  --c: 255, 255, 255;
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  text-shadow: 0 1px 8px rgba(0, 0, 0, 0.6);
}

.hero-status.ok { --c: var(--h-ok); }
.hero-status.warn { --c: var(--h-warn); }
.hero-status.bad { --c: var(--h-bad); }
.hero-status > ha-icon { --mdc-icon-size: 26px; flex: none; color: rgb(var(--c)); }
.hero-status .st-text { display: flex; flex-direction: column; min-width: 0; }
.hero-status .st-main { font-size: 15px; font-weight: 600; line-height: 1.2; }
.hero-status .st-sub { --sc: var(--c); font-size: 12px; font-weight: 500; line-height: 1.3; color: rgb(var(--sc)); }
.hero-status .st-sub[data-tone="ok"] { --sc: var(--h-ok); }
.hero-status .st-sub[data-tone="warn"] { --sc: var(--h-warn); }

.hero-updated {
  font-size: 11px;
  opacity: 0.72;
  white-space: nowrap;
}

/* --- Actions ----------------------------------------------------------- */

.actions-grid,
.actions-fit {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(72px, 1fr));
  gap: var(--dp-space-md) var(--dp-space-xs);
}

.actions-scroll {
  display: flex;
  gap: var(--dp-space-sm);
  overflow-x: auto;
  padding-bottom: 2px;
  scrollbar-width: thin;
}

.actions-scroll .action { flex: 0 0 76px; }

.actions-split .actions-main {
  display: grid;
  grid-template-columns: repeat(var(--primary, 4), minmax(var(--dp-touch), 1fr));
  gap: var(--dp-space-md) var(--dp-space-xs);
}

.actions-split .actions-more {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(72px, 1fr));
  gap: var(--dp-space-md) var(--dp-space-xs);
  margin-top: var(--dp-space-md);
}

.action {
  --c: var(--dp-fg-rgb);
  --orb: 52px;
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 5px;
  min-width: var(--dp-touch);
  min-height: var(--dp-touch);
  padding: 0;
  border: 0;
  background: none;
  color: var(--dp-text);
  font-family: inherit;
  cursor: pointer;
  touch-action: manipulation;
  -webkit-tap-highlight-color: transparent;
}

.action.size-s { --orb: 44px; }
.action.size-l { --orb: 62px; }
.action.static { cursor: default; }

.action-orb {
  position: relative;
  display: grid;
  place-items: center;
  width: var(--orb);
  height: var(--orb);
  box-sizing: border-box;
  border: 1px solid var(--dp-hair);
  border-radius: 50%;
  background: var(--dp-soft);
  color: var(--dp-text);
  transition: transform 0.14s ease, background 0.25s ease, box-shadow 0.25s ease, color 0.25s ease;
}

.action:not(.static):active .action-orb { transform: scale(0.94); }
.action:not(.static):hover .action-orb { background: var(--dp-soft-2); }

.action.ok { --c: var(--dp-c-ok); }
.action.warn { --c: var(--dp-c-warn); }
.action.on { --c: var(--dp-c-info); }

.action.ok .action-orb,
.action.warn .action-orb,
.action.on .action-orb {
  border-color: transparent;
  background: rgb(var(--c));
  color: var(--dp-on-tone);
  box-shadow: 0 6px 18px rgba(var(--c), 0.35);
}

.action .dot {
  position: absolute;
  top: 1px;
  right: 1px;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: #fff;
  box-shadow: 0 0 0 2px rgb(var(--c));
}

.action ha-icon { --mdc-icon-size: calc(var(--orb) * 0.46); }
.action .action-icon { width: calc(var(--orb) * 0.46); height: calc(var(--orb) * 0.46); flex: none; color: currentColor; }
.action:disabled { opacity: 0.45; cursor: default; }

.action .action-value,
.action .action-label {
  max-width: 100%;
  overflow: hidden;
  text-align: center;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.action .action-label {
  display: -webkit-box;
  font-size: 11px;
  font-weight: 600;
  line-height: 1.2;
  white-space: normal;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
}
.action .action-value { font-size: 12px; font-weight: 600; color: var(--dp-text); }
.action.ok .action-value,
.action.warn .action-value,
.action.on .action-value { color: rgb(var(--c)); }
.action .action-value + .action-label { font-size: 10px; font-weight: 500; color: var(--dp-text-2); }

.actions-more-toggle {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  margin: var(--dp-space-md) auto 0;
  padding: 4px 14px;
  min-height: var(--dp-touch);
  border: 1px solid var(--dp-hair);
  border-radius: var(--dp-radius-pill);
  background: var(--dp-soft);
  color: var(--dp-text-2);
  font-size: 12px;
  cursor: pointer;
}

/* --- Info tiles -------------------------------------------------------- */

.info-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
  gap: var(--dp-space-sm);
}

.info-tile {
  /* Decorative accent of the tile icon, not a state: warn and bad override it. */
  --c: var(--dp-c-ok);
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 58px;
  padding: 10px 12px;
  box-sizing: border-box;
  border: 1px solid var(--dp-hair);
  border-radius: var(--dp-radius-tile);
  background: var(--dp-soft);
  color: var(--dp-text);
  font-family: inherit;
  text-align: left;
  cursor: pointer;
}

.info-tile:hover { background: var(--dp-soft-2); }
.info-tile:active { transform: scale(0.98); }
.info-tile.warn { --c: var(--dp-c-warn); }
.info-tile.bad { --c: var(--dp-c-bad); }
.info-tile ha-icon { --mdc-icon-size: 22px; flex: none; color: rgb(var(--c)); }
.info-tile .info-value { font-size: 16px; font-weight: 600; letter-spacing: -0.01em; }
.info-tile .info-label { font-size: 12px; color: var(--dp-text-2); }

.ring {
  flex: none;
  width: 34px;
  height: 34px;
  color: rgb(var(--c));
  transform: rotate(-90deg);
}

.ring .track { stroke: var(--dp-hair); }
.ring .fill { stroke: currentColor; transition: stroke-dasharray 0.5s ease; }
.ring.charging .fill { animation: dp-ring 2.4s ease-in-out infinite; }
@keyframes dp-ring { 0%, 100% { opacity: 1; } 50% { opacity: 0.55; } }

/* --- Energy gauge ------------------------------------------------------ */

.energy {
  --c: var(--dp-c-ok);
  display: grid;
  grid-template-columns: 1fr auto;
  align-items: center;
  gap: var(--dp-space-md);
}

.energy.warn { --c: var(--dp-c-warn); }
.energy.bad { --c: var(--dp-c-bad); }

.energy-figures {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.energy-now { font-size: 13px; font-weight: 600; color: rgb(var(--dp-c-ok)); }

.energy-figure {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 14px;
  font-weight: 600;
}

.energy-figure small { font-size: 12px; font-weight: 500; color: var(--dp-text-2); }

.gauge {
  position: relative;
  width: 116px;
  height: 116px;
}

.gauge .ring { width: 100%; height: 100%; }
.gauge .centre {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
  font-size: 28px;
  font-weight: 700;
  letter-spacing: -0.03em;
  font-variant-numeric: tabular-nums;
}

.gauge .centre small { font-size: 14px; font-weight: 600; }

/* --- Climate dial ------------------------------------------------------ */

.dial {
  --c: var(--dp-fg-rgb);
  display: grid;
  grid-template-columns: 1fr auto;
  align-items: center;
  gap: var(--dp-space-md);
  padding: 14px;
  border: 1px solid var(--dp-hair);
  border-radius: var(--dp-radius-md);
  background: var(--dp-soft);
}

.dial.on { --c: var(--dp-c-info); }

.dial-read { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.dial-label { font-size: 12px; color: var(--dp-text-2); }
.dial-value { font-size: 34px; font-weight: 300; letter-spacing: -0.03em; line-height: 1.05; font-variant-numeric: tabular-nums; }
.dial-target { font-size: 13px; color: var(--dp-text-2); }
.dial.on .dial-target { color: rgb(var(--c)); font-weight: 600; }

.dial-power {
  display: grid;
  place-items: center;
  width: 76px;
  height: 76px;
  padding: 0;
  border: 1px solid var(--dp-hair);
  border-radius: 50%;
  background: var(--dp-soft-2);
  color: var(--dp-text-2);
  cursor: pointer;
  touch-action: manipulation;
  -webkit-tap-highlight-color: transparent;
  transition: transform 0.14s ease, background 0.25s ease, box-shadow 0.25s ease, color 0.25s ease;
}

.dial-power ha-icon { --mdc-icon-size: 34px; }
.dial-power:active { transform: scale(0.94); }
.dial.on .dial-power {
  border-color: transparent;
  background: rgb(var(--c));
  color: var(--dp-on-tone);
  box-shadow: 0 8px 22px rgba(var(--c), 0.4);
}

.section .temp-wheel-current { background: rgb(var(--dp-c-info)); color: var(--dp-on-tone); }
.section .metric {
  border: 1px solid var(--dp-hair);
  border-radius: var(--dp-radius-tile);
  background: var(--dp-soft);
}

}

/* --- Settings ---------------------------------------------------------- */

deepal-card-settings { display: block; width: 100%; }

.settings-sheet {
  position: fixed;
  inset: 0;
  z-index: 20;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--dp-space-md);
  background: var(--dp-scrim);
}

/* The host stretches over the sheet, so it must stay transparent to taps:
   a click outside the panel then lands on the settings sheet and closes it. */
.settings-sheet > deepal-card-settings {
  width: min(680px, 100%);
  pointer-events: none;
}

.settings-panel {
  display: flex;
  flex-direction: column;
  width: min(680px, 100%);
  max-height: 88vh;
  overflow: hidden;
  box-sizing: border-box;
  border: 1px solid var(--dp-hair);
  border-radius: var(--dp-radius-lg);
  background: var(--dp-panel-bg);
  color: var(--dp-text);
  box-shadow: var(--dp-shadow-panel);
  pointer-events: auto;
}

.settings-panel.embedded {
  position: static;
  width: 100%;
  max-height: none;
  border: 0;
  border-radius: 0;
  background: transparent;
  box-shadow: none;
}

/* Embedded in the card editor the panel has no title or dialog chrome. */
.settings-panel.embedded .settings-head { display: none; }
.settings-panel.embedded .settings-tabs { padding-inline: 0; }
.settings-panel.embedded .settings-body { padding-inline: 0; padding-bottom: var(--dp-space-md); overflow: visible; }

.settings-head {
  display: flex;
  align-items: center;
  gap: var(--dp-space-sm);
  padding: var(--dp-space-md) var(--dp-space-lg) 0;
}

.settings-head h3 {
  flex: 1;
  margin: 0;
  font-size: 18px;
  font-weight: 600;
}

.settings-close {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 36px;
  height: 36px;
  border: 0;
  border-radius: 50%;
  background: var(--dp-soft-2);
  color: var(--dp-text);
  cursor: pointer;
}

/* The in-card settings dialog is a touch-first surface: 44 px minimum. */
.settings-panel .settings-close { width: 44px; height: 44px; }

.settings-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: var(--dp-space-xs);
  padding: var(--dp-space-md) var(--dp-space-md) var(--dp-space-sm);
}

.settings-tab {
  flex: none;
  min-height: var(--dp-touch);
  padding: 7px 14px;
  border: 0;
  border-radius: var(--dp-radius-pill);
  background: transparent;
  color: var(--dp-text-2);
  font-family: inherit;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
}

.settings-tab:hover { color: var(--dp-text); }
.settings-tab.on {
  background: var(--dp-soft-2);
  box-shadow: inset 0 0 0 1px var(--dp-hair);
  color: var(--dp-text);
}

.settings-body {
  display: flex;
  flex-direction: column;
  gap: var(--dp-space-md);
  padding: var(--dp-space-sm) var(--dp-space-lg) var(--dp-space-xl);
  overflow-y: auto;
}

.settings-group {
  display: flex;
  flex-direction: column;
  gap: var(--dp-space-xs);
  padding: var(--dp-space-md);
  border: 1px solid var(--dp-hair);
  border-radius: var(--dp-radius-md);
  background: var(--dp-soft);
}

.settings-group h4 {
  margin: 0 0 var(--dp-space-xs);
  font-size: 12px;
  color: var(--dp-text-2);
  text-transform: uppercase;
  letter-spacing: 0.06em;
}

.setting-row {
  display: flex;
  align-items: center;
  gap: var(--dp-space-sm);
  min-height: var(--dp-touch);
  font-size: 14px;
}

.setting-row > span { flex: 1; min-width: 0; }
.setting-row.sub { padding-left: var(--dp-space-lg); }
.setting-row small { display: block; color: var(--dp-text-2); font-size: 11px; }

/* One field style for the settings and the editor. */
.setting-row select,
.setting-row input[type="text"],
.setting-row input[type="number"],
.card-editor select {
  min-height: 40px;
  box-sizing: border-box;
  padding: 8px 12px;
  border: 1px solid var(--dp-hair);
  border-radius: var(--dp-radius-sm);
  background: var(--dp-soft-2);
  color: var(--dp-text);
  font-family: inherit;
  font-size: 14px;
}
.setting-row select,
.setting-row input[type="text"],
.setting-row input[type="number"] { min-width: 120px; max-width: 190px; }

/* Booleans are drawn as switches; the input keeps its checkbox semantics. */
.setting-row input[type="checkbox"] {
  flex: none;
  appearance: none;
  -webkit-appearance: none;
  width: 44px;
  height: 26px;
  margin: 0;
  border: 1px solid var(--dp-hair);
  border-radius: var(--dp-radius-pill);
  background-color: rgba(var(--dp-fg-rgb), 0.22);
  background-image: radial-gradient(circle at 50% 50%, #fff 0 9px, transparent 9.5px);
  background-size: 24px 24px;
  background-repeat: no-repeat;
  background-position: 0 50%;
  cursor: pointer;
  transition: background-color 0.2s ease, background-position 0.2s ease;
}
.setting-row input[type="checkbox"]:checked {
  border-color: rgba(var(--dp-c-ok), 0.6);
  background-color: rgb(var(--dp-c-ok));
  background-position: 100% 50%;
}

.setting-row .move { display: inline-flex; align-items: center; gap: var(--dp-space-sm); }
.setting-row .move button {
  width: 40px;
  height: 40px;
  border: 1px solid var(--dp-hair);
  border-radius: 50%;
  background: var(--dp-soft);
  color: var(--dp-text);
  cursor: pointer;
}
.setting-row .move button:hover:not(:disabled) { background: var(--dp-soft-2); }
.setting-row .move button:disabled { opacity: 0.35; cursor: default; }
.setting-row.off > span { opacity: 0.55; }
.settings-hint { margin: 0; color: var(--dp-text-2); font-size: 12px; }

/* --- Confirm sheet ----------------------------------------------------- */

.confirm-sheet {
  position: fixed;
  inset: 0;
  z-index: 21;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--dp-space-md);
  background: var(--dp-scrim);
}

.confirm-box {
  width: min(420px, 100%);
  padding: var(--dp-space-lg);
  border: 1px solid var(--dp-hair);
  border-radius: var(--dp-radius-lg);
  background: var(--dp-panel-bg);
  color: var(--dp-text);
  box-shadow: var(--dp-shadow-panel);
}

.confirm-box h3 { margin: 0 0 6px; font-size: 17px; }
.confirm-box p { margin: 0 0 var(--dp-space-md); color: var(--dp-text-2); font-size: 13px; }
.confirm-actions { display: flex; gap: var(--dp-space-sm); }
.confirm-actions button {
  flex: 1;
  min-height: var(--dp-touch);
  border: 1px solid var(--dp-hair);
  border-radius: var(--dp-radius-pill);
  background: var(--dp-soft-2);
  color: var(--dp-text);
  font-family: inherit;
  font-weight: 600;
  cursor: pointer;
}
.confirm-actions button:hover { filter: brightness(1.08); }
/* The confirming button is the alert tone: the action cannot be undone by the card. */
.confirm-actions .go {
  --c: var(--dp-c-bad);
  border-color: rgba(var(--c), 0.6);
  background: rgba(var(--c), 0.9);
  color: var(--dp-on-tone);
}
.confirm-actions .go:hover { filter: brightness(1.06); }

.card-toast {
  --c: var(--dp-fg-rgb);
  padding: 10px 14px;
  border: 1px solid var(--dp-hair);
  border-radius: var(--dp-radius-tile);
  background: var(--dp-soft);
  color: var(--dp-text);
  font-size: 13px;
}

.card-toast.pos-top { order: -1; }
.card-toast.ok { --c: var(--dp-c-ok); }
.card-toast.warn { --c: var(--dp-c-bad); }
.card-toast.ok, .card-toast.warn {
  border-color: rgba(var(--c), 0.4);
  background: rgba(var(--c), 0.14);
}

.hero-empty {
  display: grid;
  place-items: center;
  width: 100%;
  height: 100%;
  min-height: 180px;
  color: rgba(255, 255, 255, 0.55);
}

.hero-empty ha-icon { --mdc-icon-size: 52px; }

/* --- Modal dialogs ----------------------------------------------------- */

.modal-sheet {
  position: fixed;
  inset: 0;
  z-index: 22;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--dp-space-md);
  background: var(--dp-scrim);
}

.modal-panel {
  display: flex;
  flex-direction: column;
  width: min(820px, 100%);
  max-height: 88vh;
  overflow: hidden;
  border: 1px solid var(--dp-hair);
  border-radius: var(--dp-radius-lg);
  background: var(--dp-panel-bg);
  color: var(--dp-text);
  box-shadow: var(--dp-shadow-panel);
}

.modal-head {
  display: flex;
  align-items: center;
  gap: var(--dp-space-sm);
  padding: var(--dp-space-md) var(--dp-space-lg) 0;
}

.modal-head h3 {
  flex: 1;
  margin: 0;
  font-size: 18px;
  font-weight: 600;
}

/* The dialog close control is touch-sized like the settings one. */
.modal-head .settings-close {
  width: var(--dp-touch);
  height: var(--dp-touch);
  background: var(--dp-soft-2);
}

.modal-tabs {
  flex: none;
  margin: var(--dp-space-md) var(--dp-space-lg) 0;
}

.modal-tabs .segment { min-width: 0; min-height: var(--dp-touch); }
.modal-tabs .segment span {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.modal-body {
  flex: 1 1 auto;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: var(--dp-space-md);
  padding: var(--dp-space-md) var(--dp-space-lg) var(--dp-space-xl);
  overflow-y: auto;
}

.modal-section {
  display: flex;
  flex-direction: column;
  gap: var(--dp-space-md);
  padding: var(--dp-space-md);
  border: 1px solid var(--dp-hair);
  border-radius: var(--dp-radius-md);
  background: var(--dp-soft);
}

.modal-section h4 {
  margin: 0;
  font-size: 13px;
  color: var(--dp-text-2);
  text-transform: uppercase;
  letter-spacing: 0.02em;
}

.tire-stage-overlay {
  position: relative;
  width: 100%;
}

.tire-stage-overlay .stage {
  width: 100%;
  background: radial-gradient(ellipse at 50% 50%, #20242c 0%, #07080b 82%);
}

.tire-annotations {
  position: absolute;
  inset: 0;
  pointer-events: none;
}

.tire-annotation {
  /* The readings sit over the artwork with a dark halo, so they use the
     bright tones of the dark scheme in both themes. No box, no background. */
  --tone-ok: 52, 211, 153;
  --tone-bad: 248, 113, 113;
  position: absolute;
  transform: translate(-50%, -50%);
  text-align: center;
  line-height: 1.15;
}

.tire-annotation .tire-label,
.tire-annotation .tire-value {
  color: #fff;
  text-shadow:
    0 1px 6px rgba(0, 0, 0, 0.92),
    0 0 2px rgba(0, 0, 0, 0.92);
}

.tire-annotation .tire-label {
  font-size: clamp(10px, 1.6vw, 13px);
  font-weight: 600;
  color: rgba(255, 255, 255, 0.82);
}

.tire-annotation .tire-value {
  font-size: clamp(13px, 2.2vw, 18px);
  font-weight: 700;
  white-space: nowrap;
  color: rgb(var(--tone-ok));
}

.tire-annotation .tire-value small {
  font-size: 0.72em;
  font-weight: 500;
  color: rgba(255, 255, 255, 0.82);
}

.tire-annotation.warn .tire-label,
.tire-annotation.warn .tire-value {
  color: rgb(var(--tone-bad));
}

.tire-text-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--dp-space-md);
  text-align: center;
}

.tire-text {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 2px;
}

.tire-text .tire-label {
  font-size: 13px;
  color: var(--dp-text-2);
}

.tire-text .tire-value {
  font-size: 18px;
  font-weight: 700;
  white-space: nowrap;
  color: rgb(var(--dp-c-ok));
}

.tire-text .tire-value small {
  font-size: 0.72em;
  font-weight: 500;
  color: var(--dp-text-2);
}

.tire-text.warn .tire-label,
.tire-text.warn .tire-value {
  color: rgb(var(--dp-c-bad));
}

/* --- Editor ------------------------------------------------------------ */

.card-editor {
  display: flex;
  flex-direction: column;
  gap: var(--dp-space-md);
  padding: var(--dp-space-sm);
  color: var(--dp-text);
}

.card-editor .editor-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  font-size: 13px;
  color: var(--dp-text-2);
}

.card-editor select { color: var(--dp-text); }

/* --- Narrow layouts ---------------------------------------------------- */

@media (max-width: 600px) {
  .tiles { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .steppers { grid-template-columns: 1fr; }
  .card-root { padding: var(--dp-space-md); }
  .card-root[data-pad="none"] { padding: 0 0 var(--dp-space-sm); }
  .hero { aspect-ratio: var(--hero-aspect, 4 / 3); }
  .hero-range .big { font-size: 38px; }
  deepal-card-settings { display: block; width: 100%; }

  .modal-sheet { align-items: flex-end; padding: 0; }
  .modal-panel {
    width: 100%;
    max-height: 92dvh;
    border-radius: var(--dp-radius) var(--dp-radius) 0 0;
    border-bottom: 0;
  }
  .modal-head { padding-top: max(var(--dp-space-md), env(safe-area-inset-top, 0px)); }
  .modal-tabs { margin-inline: var(--dp-space-md); }
  .modal-tabs .segment { gap: 4px; padding: 6px 4px; font-size: 12px; }
  .modal-tabs .segment ha-icon { --mdc-icon-size: 16px; }
  .modal-body { padding-bottom: calc(var(--dp-space-xl) + env(safe-area-inset-bottom, 0px)); }

.settings-sheet { padding: 0; align-items: stretch; }
  .settings-panel { width: 100%; max-height: 100vh; max-height: 100dvh; border-radius: 0; }
  .settings-head { padding-top: max(var(--dp-space-md), env(safe-area-inset-top, 0px)); }
  .settings-body { padding-bottom: calc(48px + env(safe-area-inset-bottom, 0px)); }
}

:host([narrow]) .tiles { grid-template-columns: repeat(2, minmax(0, 1fr)); }
:host([narrow]) .metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
:host([narrow]) .steppers { grid-template-columns: 1fr; }
`;

const PANEL_ICONS = {
  car: "mdi:car",
  car_electric: "mdi:car-electric",
  refresh: "mdi:refresh",
  lock: "mdi:lock",
  unlock: "mdi:lock-open-variant",
  flash: "mdi:car-light-alert",
  horn: "mdi:bullhorn",
  flash_and_honk: "mdi:car-light-alert",
  window: "mdi:window-closed-variant",
  trunk: "deepal:car-trunk",
  hood: "mdi:car",
  doors: "mdi:car-door",
  door_lock: "mdi:car-door-lock",
  climate: "mdi:air-conditioner",
  charging: "mdi:battery-charging",
  battery: "mdi:car-battery",
  bolt: "mdi:lightning-bolt",
  tire: "mdi:tire",
  odometer: "mdi:counter",
  range: "mdi:map-marker-distance",
  seat_heating: "mdi:car-seat-heater",
  seat_ventilation: "mdi:car-seat-cooler",
  seat: "mdi:car-seat",
  steering: "mdi:steering",
  cloud: "mdi:cloud-check",
  cloud_off: "mdi:cloud-off-outline",
  clock: "mdi:clock-outline",
  alert: "mdi:alert",
  fuel: "mdi:gas-station",
  schedule: "mdi:calendar-clock",
  charge_limit: "mdi:battery-lock",
  plug_ac: "mdi:ev-plug-type2",
  plug_dc: "mdi:ev-plug-ccs2",
  current_ac: "mdi:current-ac",
  current_dc: "mdi:current-dc",
  mode: "mdi:lightning-bolt",
  temperature: "mdi:thermometer",
  humidity: "mdi:water-percent",
  pm25: "mdi:blur",
  driving: "mdi:steering",
  ambience: "mdi:air-filter",
  settings: "mdi:tune-variant",
  info: "mdi:information-outline",
  close: "mdi:close",
  up: "mdi:chevron-up",
  down: "mdi:chevron-down",
  more: "mdi:chevron-down",
  speed: "mdi:speedometer",
  gear: "mdi:car-shift-pattern",
  battery_level: "mdi:battery",
  lock_state: "mdi:lock-check",
  power: "mdi:power",
  open_alert: "mdi:alert-circle-outline",
  all_closed: "mdi:shield-check-outline",
};

// Custom line icons that the bundled MDI set does not provide.
// Trunk: Atlas Icons "Open Car Trunk" (MIT).
const PANEL_ICON_SVGS = {
  "deepal:car-trunk": `<g fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
    <path d="M13.89 7.28H8.15a1.92 1.92 0 0 0-1.53.77L4.33 11.11l-2.87 1V17.8H4.33a1.91 1.91 0 1 1 3.82 0h6.7a1.91 1.91 0 0 1 3.82 0H22.5V13l-4.78-1.91-2.3-3.06a1.92 1.92 0 0 0-1.53-.75Z"/>
    <circle cx="16.76" cy="17.8" r="1.91"/>
    <circle cx="6.24" cy="17.8" r="1.91"/>
    <line x1="20.1" y1="12.07" x2="7.2" y2="12.07"/>
    <line x1="20.59" y1="14.93" x2="22.5" y2="14.93"/>
    <line x1="11.98" y1="12.07" x2="11.98" y2="9.2"/>
    <polyline points="0.5 7.28 2.41 7.28 4.33 11.11"/>
  </g>`,
};
