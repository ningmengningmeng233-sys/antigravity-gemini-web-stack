/**
 * CSS stylesheet for the Gemini Web Quota Monitor sidecar UI.
 * Zero external CDN dependencies, pure neutral obsidian/paper token system.
 */
export const MONITOR_STYLES = `
    /* Hallmark · scope: app · theme: neutral-obsidian-paper · redesign: full · v2.0.0 */
    /* Critique: replaced blue-tinted slate card-in-card layout with pure neutral surfaces, dual 5h/7d remaining quota hero, hatched inline SVG chart, and GPU scaleX meters. */
    :root {
      --bg: #0b0b0c;
      --surface: #141416;
      --surface-elevated: #1c1c20;
      --surface-hover: #222227;
      --rule: oklch(1 0 0 / 0.07);
      --rule-strong: oklch(1 0 0 / 0.13);
      --shadow-border: 0 0 0 1px oklch(1 0 0 / 0.08);
      --shadow-border-hover: 0 0 0 1px oklch(1 0 0 / 0.14);
      --shadow-float: 0 12px 32px oklch(0 0 0 / 0.45), 0 0 0 1px oklch(1 0 0 / 0.1);
      --fg: #f4f4f5;
      --fg-muted: #a1a1aa;
      --fg-dim: #71717a;
      --accent: #60a5fa;
      --accent-fill: #2563eb;
      --accent-fill-hover: #1d4ed8;
      --accent-on-fill: oklch(0.985 0.004 256);
      --accent-soft: oklch(0.68 0.15 256 / 0.15);
      --accent-ring: oklch(0.68 0.15 256 / 0.45);
      --ok: #34d399;
      --ok-soft: oklch(0.76 0.13 162 / 0.12);
      --warn: #fbbf24;
      --warn-soft: oklch(0.82 0.14 82 / 0.12);
      --bad: #f87171;
      --bad-soft: oklch(0.71 0.16 22 / 0.12);
      --hatch: oklch(1 0 0 / 0.09);
      --track: #1f1f24;
      --thumb: oklch(0.97 0.003 256);
      --transparent: transparent;
      --radius-lg: 16px;
      --radius-md: 10px;
      --radius-sm: 8px;
      --radius-xs: 6px;
      --radius-bar: 4px;
      --radius-pill: 999px;
      --font-sans: "Plus Jakarta Sans", "Inter", "MiSans", "PingFang SC", "HarmonyOS Sans SC", "Microsoft YaHei", system-ui, -apple-system, sans-serif;
      --font-mono: "JetBrains Mono", "Cascadia Mono", ui-monospace, monospace;
      --ease-out: cubic-bezier(0.2, 0, 0, 1);
    }

    @media (prefers-color-scheme: light) {
      :root {
        --bg: #f3f4f6;
        --surface: #fbfbfd;
        --surface-elevated: #eceef2;
        --surface-hover: #e2e5eb;
        --rule: oklch(0 0 0 / 0.07);
        --rule-strong: oklch(0 0 0 / 0.14);
        --shadow-border:
          0px 0px 0px 1px oklch(0 0 0 / 0.06),
          0px 1px 2px -1px oklch(0 0 0 / 0.06),
          0px 2px 4px 0px oklch(0 0 0 / 0.04);
        --shadow-border-hover:
          0px 0px 0px 1px oklch(0 0 0 / 0.09),
          0px 2px 4px -1px oklch(0 0 0 / 0.08),
          0px 4px 8px 0px oklch(0 0 0 / 0.05);
        --shadow-float:
          0px 10px 28px oklch(0 0 0 / 0.12),
          0px 0px 0px 1px oklch(0 0 0 / 0.08);
        --fg: #111827;
        --fg-muted: #4b5563;
        --fg-dim: #6b7280;
        --accent: #2563eb;
        --accent-fill: #2563eb;
        --accent-fill-hover: #1d4ed8;
        --accent-on-fill: oklch(0.985 0.004 256);
        --accent-soft: oklch(0.55 0.19 262 / 0.1);
        --accent-ring: oklch(0.55 0.19 262 / 0.35);
        --ok: #059669;
        --ok-soft: oklch(0.58 0.14 162 / 0.1);
        --warn: #b45309;
        --warn-soft: oklch(0.62 0.15 70 / 0.12);
        --bad: #dc2626;
        --bad-soft: oklch(0.57 0.2 25 / 0.1);
        --hatch: oklch(0 0 0 / 0.08);
        --track: #e6e8ee;
        --thumb: oklch(0.985 0.004 256);
      }
    }

    *, *::before, *::after { box-sizing: border-box; }

    html, body {
      margin: 0;
      padding: 0;
      background: var(--bg);
      color: var(--fg);
      font-family: var(--font-sans);
      font-size: 0.875rem;
      line-height: 1.5;
      overflow-x: clip;
      overscroll-behavior: contain;
      -webkit-font-smoothing: antialiased;
      -moz-osx-font-smoothing: grayscale;
    }

    h1, h2, h3, p { margin: 0; }
    h1, h2 { text-wrap: balance; }
    button, input { font-family: inherit; }

    .num {
      font-variant-numeric: tabular-nums lining-nums;
    }

    .icon {
      width: 15px;
      height: 15px;
      flex: none;
      display: inline-block;
      color: currentColor;
    }

    .icon-sm {
      width: 13px;
      height: 13px;
    }

    .app {
      width: 100%;
      max-width: 960px;
      margin: 0 auto;
      padding: 16px 16px 32px;
      display: flex;
      flex-direction: column;
      gap: 16px;
    }

    @media (min-width: 720px) {
      .app {
        padding: 24px 24px 40px;
        gap: 20px;
      }
    }

    /* Header */
    .topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }

    .topbar-left {
      display: flex;
      flex-direction: column;
      gap: 4px;
      min-width: 0;
    }

    .title-row {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      min-width: 0;
    }

    .page-title {
      font-size: 1.125rem;
      font-weight: 600;
      line-height: 1.25;
      letter-spacing: -0.015em;
      text-wrap: balance;
      overflow-wrap: break-word;
      min-width: 0;
    }

    .meta-strip {
      display: flex;
      align-items: center;
      gap: 12px;
      flex-wrap: wrap;
      font-size: 0.75rem;
      color: var(--fg-dim);
      line-height: 1.35;
    }

    .meta-item {
      display: inline-flex;
      align-items: center;
      gap: 4px;
    }

    .meta-item.is-warn {
      color: var(--warn);
      font-weight: 500;
    }

    .meta-item.is-bad {
      color: var(--bad);
      font-weight: 500;
    }

    .topbar-actions {
      display: flex;
      align-items: center;
      gap: 8px;
      flex: none;
    }

    /* Buttons */
    .btn {
      appearance: none;
      border: 1px solid var(--transparent);
      box-shadow: var(--shadow-border);
      background: var(--surface);
      color: var(--fg);
      border-radius: var(--radius-sm);
      padding: 8px 12px;
      font-size: 0.8125rem;
      font-weight: 500;
      line-height: 1.25;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 4px;
      white-space: nowrap;
      -webkit-tap-highlight-color: var(--transparent);
      transition-property: background-color, box-shadow, color, transform;
      transition-duration: 150ms;
      transition-timing-function: var(--ease-out);
    }

    .btn.has-leading-icon {
      padding-inline-start: 8px;
      padding-inline-end: 12px;
    }

    .btn.sm {
      padding: 4px 12px;
      font-size: 0.75rem;
      line-height: 1.4;
    }

    .btn.sm.has-leading-icon {
      padding-inline-start: 8px;
      padding-inline-end: 12px;
    }

    .btn.outline {
      background: var(--transparent);
      border-color: var(--rule-strong);
      box-shadow: none;
      color: var(--fg-muted);
    }

    .btn.ghost {
      background: var(--surface-elevated);
      box-shadow: none;
      color: var(--fg-muted);
    }

    .btn.primary {
      background: var(--accent-fill);
      color: var(--accent-on-fill);
      box-shadow: none;
    }

    .btn.active {
      background: var(--accent-soft);
      color: var(--accent);
      box-shadow: 0 0 0 1px var(--accent-ring);
    }

    .btn:focus-visible,
    .seg-btn:focus-visible,
    .field-input:focus-visible {
      outline: 2px solid var(--accent);
      outline-offset: 2px;
    }

    .btn:not(:disabled):active {
      transform: scale(0.96);
    }

    .btn:disabled {
      background: var(--bg);
      color: var(--fg-muted);
      border-color: var(--rule);
      box-shadow: none;
      cursor: not-allowed;
    }

    @media (hover: hover) {
      .btn:hover:not(:disabled) {
        background: var(--surface-elevated);
        box-shadow: var(--shadow-border-hover);
      }
      .btn.outline:hover:not(:disabled) {
        background: var(--surface-elevated);
        color: var(--fg);
        box-shadow: none;
      }
      .btn.ghost:hover:not(:disabled) {
        background: var(--surface-hover);
        color: var(--fg);
        box-shadow: none;
      }
      .btn.primary:hover:not(:disabled) {
        background: var(--accent-fill-hover);
        color: var(--accent-on-fill);
        box-shadow: none;
      }
      .btn.active:hover:not(:disabled) {
        background: var(--accent-soft);
        box-shadow: 0 0 0 1px var(--accent);
      }
    }

    /* Status chips */
    .tag {
      display: inline-flex;
      align-items: center;
      padding: 2px 8px;
      border-radius: var(--radius-xs);
      font-size: 0.75rem;
      font-weight: 500;
      line-height: 1.35;
      background: var(--surface-elevated);
      color: var(--fg-muted);
      white-space: nowrap;
    }

    .tag.ok { background: var(--ok-soft); color: var(--ok); }
    .tag.warn { background: var(--warn-soft); color: var(--warn); }
    .tag.bad { background: var(--bad-soft); color: var(--bad); }
    .tag.accent { background: var(--accent-soft); color: var(--accent); }

    /* Surface panel */
    .surface {
      background: var(--surface);
      border: 1px solid var(--transparent);
      box-shadow: var(--shadow-border);
      border-radius: var(--radius-lg);
      padding: 16px;
      display: flex;
      flex-direction: column;
      gap: 16px;
      min-width: 0;
      transition-property: box-shadow;
      transition-duration: 150ms;
      transition-timing-function: var(--ease-out);
    }

    @media (min-width: 720px) {
      .surface {
        padding: 20px;
      }
    }

    .alert-banner {
      border-radius: var(--radius-md);
      padding: 12px 16px;
      font-size: 0.8125rem;
      line-height: 1.5;
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 12px;
      border: 1px solid var(--transparent);
    }

    .alert-banner.bad {
      background: var(--bad-soft);
      color: var(--fg);
      box-shadow: 0 0 0 1px var(--bad-soft);
    }

    .alert-banner.warn {
      background: var(--warn-soft);
      color: var(--fg);
      box-shadow: 0 0 0 1px var(--warn-soft);
    }

    /* Hero Dual Quota Cards (5h + Weekly) */
    .hero-grid {
      display: grid;
      grid-template-columns: minmax(0, 1fr);
      gap: 16px;
    }

    @media (min-width: 560px) {
      .hero-grid {
        grid-template-columns: repeat(2, minmax(0, 1fr));
      }
    }

    .quota-hero {
      gap: 12px;
    }

    .quota-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }

    .quota-title {
      font-size: 0.875rem;
      font-weight: 500;
      color: var(--fg-muted);
      text-wrap: balance;
    }

    .quota-figure-row {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }

    .quota-figure-main {
      display: inline-flex;
      align-items: baseline;
      gap: 8px;
      flex-wrap: wrap;
    }

    .delta-chip {
      font-size: 0.75rem;
      font-weight: 500;
    }

    .meter-pct-group {
      display: inline-flex;
      align-items: baseline;
      gap: 6px;
    }

    .delta-inline {
      font-size: 0.75rem;
      font-weight: 500;
    }

    .delta-inline.is-neg { color: var(--warn); }
    .delta-inline.is-pos { color: var(--ok); }

    [hidden] {
      display: none !important;
    }

    .quota-big {
      display: inline-flex;
      align-items: baseline;
      gap: 4px;
      font-size: 2.375rem;
      font-weight: 600;
      line-height: 1.08;
      letter-spacing: -0.03em;
      color: var(--fg);
    }

    .quota-pct-sign {
      font-size: 1.125rem;
      font-weight: 500;
      color: var(--fg-dim);
    }

    .quota-caption {
      font-size: 0.75rem;
      color: var(--fg-muted);
    }

    /* GPU-composited scaleX progress meter (never animates width) */
    .meter-track {
      position: relative;
      height: 8px;
      border-radius: var(--radius-bar);
      background: var(--track);
      overflow: hidden;
    }

    .meter-track.sm {
      height: 6px;
    }

    .meter-track::before {
      content: "";
      position: absolute;
      inset: 0;
      background-image: repeating-linear-gradient(
        -45deg,
        var(--transparent) 0px,
        var(--transparent) 5px,
        var(--hatch) 5px,
        var(--hatch) 7px
      );
      pointer-events: none;
    }

    .meter-fill {
      position: relative;
      width: 100%;
      height: 100%;
      border-radius: var(--radius-bar);
      background: var(--ok);
      transform-origin: left center;
      transform: scaleX(var(--p, 0));
      transition-property: transform, background-color;
      transition-duration: 240ms;
      transition-timing-function: var(--ease-out);
    }

    .meter-fill.accent { background: var(--accent); }
    .meter-fill.warn { background: var(--warn); }
    .meter-fill.bad { background: var(--bad); }

    .quota-stats {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 8px;
      padding-top: 12px;
      border-top: 1px solid var(--rule);
    }

    .stat-col {
      display: flex;
      flex-direction: column;
      gap: 2px;
      min-width: 0;
    }

    .stat-label {
      font-size: 0.75rem;
      color: var(--fg-dim);
      line-height: 1.3;
    }

    .stat-val {
      font-size: 0.8125rem;
      font-weight: 500;
      color: var(--fg);
      line-height: 1.35;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    .basis-note {
      font-size: 0.75rem;
      color: var(--fg-dim);
      line-height: 1.45;
      padding: 0 2px;
    }

    /* Calibration drawer */
    .drawer {
      display: none;
    }

    .drawer.open {
      display: flex;
    }

    .drawer-grid {
      display: grid;
      grid-template-columns: minmax(0, 1fr);
      gap: 12px;
    }

    @media (min-width: 600px) {
      .drawer-grid {
        grid-template-columns: repeat(2, minmax(0, 1fr));
      }
    }

    .field {
      display: flex;
      flex-direction: column;
      gap: 4px;
    }

    .field label {
      font-size: 0.75rem;
      color: var(--fg-muted);
    }

    .field-input {
      width: 100%;
      padding: 8px 12px;
      border-radius: var(--radius-sm);
      border: 1px solid var(--rule-strong);
      background: var(--surface-elevated);
      color: var(--fg);
      font-size: 1rem;
      line-height: 1.3;
    }

    @media (min-width: 560px) {
      .field-input {
        font-size: 0.875rem;
      }
    }

    .drawer-foot {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
      padding-top: 12px;
      border-top: 1px solid var(--rule);
    }

    /* Section header */
    .section-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }

    .section-title-group {
      display: flex;
      align-items: baseline;
      gap: 8px;
      min-width: 0;
    }

    .section-title {
      font-size: 0.9375rem;
      font-weight: 600;
      line-height: 1.3;
      text-wrap: balance;
      color: var(--fg);
    }

    .section-sub {
      font-size: 0.75rem;
      color: var(--fg-dim);
    }

    /* Segmented control */
    .segmented {
      display: inline-flex;
      align-items: center;
      padding: 4px;
      border-radius: var(--radius-pill);
      background: var(--surface-elevated);
      gap: 4px;
    }

    .seg-btn {
      appearance: none;
      border: 0;
      background: var(--transparent);
      color: var(--fg-muted);
      font-size: 0.75rem;
      font-weight: 500;
      line-height: 1.25;
      padding: 4px 12px;
      border-radius: var(--radius-pill);
      cursor: pointer;
      white-space: nowrap;
      transition-property: background-color, color;
      transition-duration: 150ms;
      transition-timing-function: var(--ease-out);
    }

    .seg-btn[aria-pressed="true"] {
      background: var(--surface);
      color: var(--fg);
      box-shadow: var(--shadow-border);
    }

    @media (hover: hover) {
      .seg-btn:hover:not([aria-pressed="true"]) {
        color: var(--fg);
      }
    }

    /* Account grid */
    .account-grid {
      display: grid;
      grid-template-columns: minmax(0, 1fr);
      gap: 12px;
    }

    @media (min-width: 680px) {
      .account-grid {
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 16px;
      }
    }

    .account-card {
      background: var(--surface);
      border: 1px solid var(--transparent);
      box-shadow: var(--shadow-border);
      border-radius: var(--radius-lg);
      padding: 16px;
      display: flex;
      flex-direction: column;
      gap: 12px;
      min-width: 0;
      transition-property: box-shadow, opacity;
      transition-duration: 150ms;
      transition-timing-function: var(--ease-out);
    }

    @media (hover: hover) {
      .account-card:hover {
        box-shadow: var(--shadow-border-hover);
      }
    }

    .account-card.is-disabled {
      opacity: 0.66;
    }

    .acc-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      min-width: 0;
    }

    .acc-identity {
      display: flex;
      flex-direction: column;
      gap: 4px;
      min-width: 0;
    }

    .acc-name-line {
      display: flex;
      align-items: center;
      gap: 8px;
      min-width: 0;
    }

    .acc-name {
      font-size: 0.9375rem;
      font-weight: 600;
      line-height: 1.3;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      color: var(--fg);
    }

    .acc-sub-line {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 0.75rem;
      color: var(--fg-dim);
    }

    .acc-controls {
      display: flex;
      align-items: center;
      gap: 8px;
      flex: none;
    }

    /* Native accessible switch */
    .switch {
      position: relative;
      display: inline-flex;
      align-items: center;
      width: 36px;
      height: 20px;
      flex: none;
      cursor: pointer;
    }

    .switch input {
      position: absolute;
      opacity: 0;
      width: 1px;
      height: 1px;
      margin: 0;
    }

    .switch-track {
      width: 36px;
      height: 20px;
      border-radius: var(--radius-pill);
      background: var(--track);
      box-shadow: inset 0 0 0 1px var(--rule-strong);
      position: relative;
      transition-property: background-color, box-shadow;
      transition-duration: 150ms;
      transition-timing-function: var(--ease-out);
    }

    .switch-track::after {
      content: "";
      position: absolute;
      top: 2px;
      left: 2px;
      width: 16px;
      height: 16px;
      border-radius: var(--radius-pill);
      background: var(--fg-muted);
      transform: translateX(0);
      transition-property: transform, background-color;
      transition-duration: 180ms;
      transition-timing-function: var(--ease-out);
    }

    .switch input:checked + .switch-track {
      background: var(--accent-fill);
      box-shadow: none;
    }

    .switch input:checked + .switch-track::after {
      transform: translateX(16px);
      background: var(--accent-on-fill);
    }

    .switch input:focus-visible + .switch-track {
      outline: 2px solid var(--accent);
      outline-offset: 2px;
    }

    .switch input:disabled + .switch-track {
      opacity: 0.5;
      cursor: not-allowed;
    }

    /* Dual meter inside each account */
    .dual-meters {
      display: flex;
      flex-direction: column;
      gap: 12px;
    }

    .meter-block {
      display: flex;
      flex-direction: column;
      gap: 4px;
    }

    .meter-row {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 8px;
      font-size: 0.75rem;
    }

    .meter-name {
      color: var(--fg-muted);
      font-weight: 500;
    }

    .meter-pct {
      font-weight: 600;
      color: var(--fg);
    }

    .meter-detail {
      display: flex;
      align-items: baseline;
      justify-content: space-between;
      gap: 8px;
      font-size: 0.75rem;
      color: var(--fg-dim);
      flex-wrap: wrap;
    }

    .model-row {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      padding-top: 12px;
      border-top: 1px solid var(--rule);
    }

    .model-chip {
      font-size: 0.75rem;
      padding: 2px 8px;
      border-radius: var(--radius-xs);
      background: var(--surface-elevated);
      color: var(--fg-muted);
    }

    .acc-error {
      font-size: 0.75rem;
      color: var(--bad);
      background: var(--bad-soft);
      border-radius: var(--radius-sm);
      padding: 8px 12px;
      line-height: 1.45;
      overflow-wrap: break-word;
    }

    /* Inline SVG Chart */
    .chart-shell {
      position: relative;
      width: 100%;
    }

    .chart-svg {
      width: 100%;
      height: 148px;
      display: block;
      overflow: visible;
    }

    .chart-grid-line {
      stroke: var(--rule);
      stroke-width: 1;
    }

    .chart-axis-text {
      fill: var(--fg-dim);
      font-size: 10px;
      font-family: var(--font-sans);
      font-variant-numeric: tabular-nums;
    }

    .chart-cap-bar {
      fill: url(#capHatch);
    }

    .chart-ok-bar {
      fill: var(--accent);
      transition-property: opacity;
      transition-duration: 150ms;
      transition-timing-function: var(--ease-out);
    }

    .chart-fail-bar {
      fill: var(--bad);
    }

    .chart-hit {
      fill: var(--transparent);
      cursor: pointer;
    }

    .chart-hit:focus-visible {
      outline: 2px solid var(--accent);
      outline-offset: -2px;
    }

    .section-head-spaced {
      margin-bottom: 12px;
    }

    .video-meta {
      display: inline-flex;
      align-items: center;
      gap: 8px;
    }

    .video-rem {
      color: var(--fg-muted);
    }

    .video-foot {
      margin-top: 8px;
    }

    .chart-tooltip {
      position: absolute;
      top: 4px;
      right: 0;
      padding: 8px 12px;
      border-radius: var(--radius-sm);
      background: var(--surface-elevated);
      box-shadow: var(--shadow-float);
      font-size: 0.75rem;
      color: var(--fg);
      pointer-events: none;
      opacity: 0;
      transform: translateY(-4px);
      transition-property: opacity, transform;
      transition-duration: 150ms;
      transition-timing-function: var(--ease-out);
      white-space: nowrap;
      z-index: 10;
    }

    .chart-tooltip.visible {
      opacity: 1;
      transform: translateY(0);
    }

    .legend-row {
      display: flex;
      align-items: center;
      gap: 16px;
      font-size: 0.75rem;
      color: var(--fg-dim);
      flex-wrap: wrap;
    }

    .legend-item {
      display: inline-flex;
      align-items: center;
      gap: 8px;
    }

    .swatch {
      width: 8px;
      height: 8px;
      border-radius: 2px;
      display: inline-block;
      background: var(--accent);
    }

    .swatch.bad { background: var(--bad); }
    .swatch.hatch {
      background-color: var(--track);
      background-image: repeating-linear-gradient(
        -45deg,
        var(--transparent) 0px,
        var(--transparent) 2px,
        var(--hatch) 2px,
        var(--hatch) 4px
      );
    }

    /* Operations 2-column grid */
    .ops-grid {
      display: grid;
      grid-template-columns: minmax(0, 1fr);
      gap: 16px;
    }

    @media (min-width: 680px) {
      .ops-grid {
        grid-template-columns: repeat(2, minmax(0, 1fr));
      }
    }

    .rate-list {
      display: flex;
      flex-direction: column;
      gap: 12px;
    }

    .action-group {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      padding-top: 12px;
      border-top: 1px solid var(--rule);
    }

    .video-list {
      display: flex;
      flex-direction: column;
      gap: 8px;
    }

    .video-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 8px 0;
      border-bottom: 1px solid var(--rule);
      font-size: 0.8125rem;
    }

    .video-row:last-child {
      border-bottom: 0;
      padding-bottom: 0;
    }

    .empty-state {
      font-size: 0.8125rem;
      color: var(--fg-muted);
      line-height: 1.5;
    }

    /* Hero toolbar & tier distribution */
    .hero-toolbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
      padding: 12px 16px;
      border-radius: var(--radius-md);
      background: var(--surface);
      box-shadow: var(--shadow-border);
    }

    .hero-toolbar-left,
    .hero-toolbar-right {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      min-width: 0;
    }

    .tier-pills,
    .cap-row,
    .sync-line {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 0.75rem;
      color: var(--fg-dim);
    }

    .cap-row {
      padding-top: 8px;
      border-top: 1px solid var(--rule);
    }

    .account-card.is-selected {
      box-shadow: 0 0 0 1px var(--accent), var(--shadow-border-hover);
    }

    .account-card[data-acc-card] {
      cursor: pointer;
    }

    .quota-badge-row {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }

    /* Toast */
    .toast {
      position: fixed;
      bottom: 16px;
      left: 50%;
      transform: translate(-50%, 8px);
      background: var(--surface-elevated);
      color: var(--fg);
      box-shadow: var(--shadow-float);
      border-radius: var(--radius-pill);
      padding: 8px 16px;
      font-size: 0.8125rem;
      opacity: 0;
      pointer-events: none;
      transition-property: opacity, transform;
      transition-duration: 180ms;
      transition-timing-function: var(--ease-out);
      z-index: 50;
      max-width: calc(100% - 32px);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }

    .toast.show {
      opacity: 1;
      transform: translate(-50%, 0);
    }

    .proxy-badge {
      font-size: 0.6875rem;
      padding: 1px 6px;
      max-width: 160px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      display: inline-block;
      vertical-align: middle;
    }

    .proxy-badge.is-unbound {
      background: var(--transparent);
      box-shadow: inset 0 0 0 1px var(--rule);
      color: var(--fg-dim);
    }

    .proxy-pool-strip {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      align-items: center;
    }

    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after {
        transition-duration: 0.01ms !important;
        animation-duration: 0.01ms !important;
      }
      .btn:not(:disabled):active {
        transform: none;
      }
    }`;

export function renderMonitorStyles() {
  return MONITOR_STYLES;
}
