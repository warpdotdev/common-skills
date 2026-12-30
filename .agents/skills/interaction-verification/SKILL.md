---
name: interaction-verification
description: "Verify and debug dynamic UI interactions frame-by-frame with minimal tokens and wall time: animations, CSS/FLIP transitions, page navigations, click/toggle/disclosure feedback, loading/streaming transitions, and flicker, jank, or layout-shift bugs. Do not use for static UI layout or non-UI tasks."
---

# interaction-verification

Discrete screenshots cannot perceive 16–300ms transitions, 1-frame flashes, jank, or layout shifts. Run the three tiers below in order so defects are caught deterministically with near-zero vision tokens before recording a human-facing demo.

## Tier 1 — `rAF` + Browser-Native Telemetry (Default First Pass)

Run first on any DOM/browser surface. Catches 1-frame opacity flashes, bystander wobble, post-settle layout jumps, CLS, and dropped/long frames in `<1s` and `~100` text tokens (zero vision tokens). Skip to Tier 2 only when no JS evaluation hook exists (e.g., native desktop/mobile).

Start `window.__animProbe` immediately before triggering the interaction (`durationMs` covers the expected transition/navigation; `settleWindowMs` catches post-settle jumps):

```js
window.__animProbe = ({
  targetSel,
  bystanderSels = [],
  durationMs = 450,
  settleWindowMs = 150,
}) => new Promise((resolve) => {
  const start = performance.now();
  const rect = (el) => {
    const r = el.getBoundingClientRect();
    return { x: r.left, y: r.top, w: r.width, h: r.height };
  };
  const maxRectDiff = (a, b) =>
    Math.max(Math.abs(a.x - b.x), Math.abs(a.y - b.y), Math.abs(a.w - b.w), Math.abs(a.h - b.h));

  const baselines = bystanderSels.map((s) => {
    const el = document.querySelector(s);
    return el ? rect(el) : null;
  });

  let cls = 0;
  let loafFrames = 0;
  let loafSupported = false;
  const observers = [];
  const tryObserve = (type, onEntries) => {
    try {
      if (typeof PerformanceObserver === "undefined") return false;
      const supported = PerformanceObserver.supportedEntryTypes;
      if (supported && !supported.includes(type)) return false;
      const obs = new PerformanceObserver((list) => onEntries(list.getEntries()));
      obs.observe({ type, buffered: false });
      observers.push(obs);
      return true;
    } catch {
      return false;
    }
  };
  const clsSupported = tryObserve("layout-shift", (entries) => {
    for (const e of entries) if (!e.hadRecentInput) cls += e.value;
  });
  loafSupported = tryObserve("long-animation-frame", (entries) => {
    loafFrames += entries.length;
  });

  const frames = [];
  let maxBystanderDriftPx = 0;
  let missingFrames = 0;
  let prevNow = null;
  let rafLongFrames = 0;

  const step = (now) => {
    if (prevNow !== null && now - prevNow > 25) rafLongFrames++;
    prevNow = now;
    const t = now - start;
    const el = document.querySelector(targetSel);
    if (!el) {
      missingFrames++;
    } else {
      const cs = getComputedStyle(el);
      frames.push({
        t,
        r: rect(el),
        op: parseFloat(cs.opacity),
        tf: cs.transform,
        mask: cs.maskPosition || cs.webkitMaskPosition || "",
      });
    }
    bystanderSels.forEach((s, i) => {
      const b = document.querySelector(s);
      if (b && baselines[i]) {
        maxBystanderDriftPx = Math.max(maxBystanderDriftPx, maxRectDiff(rect(b), baselines[i]));
      }
    });
    if (t < durationMs + settleWindowMs) {
      requestAnimationFrame(step);
      return;
    }
    observers.forEach((o) => o.disconnect());

    const active = frames.filter((f) => f.t <= durationMs);
    const settled = frames.filter((f) => f.t >= durationMs);
    const isMonotonic = (vals, eps) => {
      let dir = 0;
      for (let i = 1; i < vals.length; i++) {
        const d = vals[i] - vals[i - 1];
        if (Math.abs(d) <= eps) continue;
        const s = Math.sign(d);
        if (dir === 0) dir = s;
        else if (s !== dir) return false;
      }
      return true;
    };

    const axes = [
      { vals: active.map((f) => f.r.x), eps: 0.5 },
      { vals: active.map((f) => f.r.y), eps: 0.5 },
      { vals: active.map((f) => f.r.w), eps: 0.5 },
      { vals: active.map((f) => f.r.h), eps: 0.5 },
      { vals: active.map((f) => f.op), eps: 0.01 },
    ];
    const monotonic = axes.every((a) => isMonotonic(a.vals, a.eps));

    let opacityDips = 0;
    for (let i = 1; i < frames.length - 1; i++) {
      if (frames[i - 1].op - frames[i].op > 0.05 && frames[i + 1].op - frames[i].op > 0.05) {
        opacityDips++;
      }
    }

    const postSettleShiftPx = settled.length > 1
      ? Math.max(...settled.slice(1).map((f) => maxRectDiff(f.r, settled[0].r)))
      : 0;

    const masks = new Set(active.map((f) => f.mask));
    resolve({
      frames: frames.length,
      activeDurationMs: active.length ? Math.round(active[active.length - 1].t - active[0].t) : 0,
      monotonic,
      maxBystanderDriftPx: +maxBystanderDriftPx.toFixed(2),
      opacityDips,
      missingFrames,
      postSettleShiftPx: +postSettleShiftPx.toFixed(2),
      cls: +cls.toFixed(4),
      longFrames: loafSupported ? Math.max(loafFrames, rafLongFrames) : rafLongFrames,
      clsSupported,
      loafSupported,
      maskChanged: masks.size > 1,
    });
  };
  requestAnimationFrame(step);
});
```

**Pass thresholds:** `monotonic === true` (unless spring overshoot is intentional), `maxBystanderDriftPx <= 0.5`, `opacityDips === 0`, `missingFrames === 0`, `postSettleShiftPx <= 0.5`, `cls === 0`, `longFrames === 0`.

## Tier 2 — Full-Rate Capture + Anomaly Localization → Contact Sheets

Use when visual paint qualities matter (overflow clipping, feathered masks, easing feel, blank route flashes, paint artifacts) or when Tier 1 is unavailable.

**Capture window is event-driven and adaptive** — never hardcode a fixed `0.4–1.0s` / `20fps` slice, because a 16ms 1-frame flash slips between 50ms samples. Capture at full frame rate (`30–60fps` video, or Chromium CDP `Page.startScreencast({ format: "png", everyNthFrame: 1 })`) spanning from before the trigger through settle + 150ms.

Write all scratch outputs outside the repository:

```bash
OUT=$(mktemp -d)
# 1. Localize anomaly frames (blank/white route flashes, opacity/brightness inversions, motion spikes).
#    Prepend crop=W:H:X:Y, before scdet to isolate a bystander region.
ffmpeg -v error -i "$VIDEO" \
  -vf "scdet=threshold=10,signalstats,metadata=print:file=$OUT/stats.txt" -f null -
awk '
  /^frame:/ { pts=$NF; sub(/pts_time:/,"",pts) }
  /lavfi\.scd\.score=/ { sub(/.*=/,""); scd=$0+0 }
  /lavfi\.signalstats\.YAVG=/ {
    sub(/.*=/,""); y=$0+0
    if (scd >= 8 || y >= 235 || y <= 12) printf "t=%.3fs scd=%.1f yavg=%.1f\n", pts, scd, y
  }
' "$OUT/stats.txt"

# 2. Tile 1-2 contact sheets around flagged anomaly timestamps + key milestones
#    (trigger, mid-transition, settle, +150ms post-settle). Adjust -ss, -t, fps, crop, and tile (4x3 or 5x2).
ffmpeg -v error -ss "$START" -t "$WINDOW" -i "$VIDEO" \
  -vf "fps=30,crop=iw*0.50:ih*0.40:iw*0.25:ih*0.30,scale=360:-2,drawtext=text='%{pts\:flt}s':x=6:y=6:fontsize=14:fontcolor=white:box=1:boxcolor=black@0.65,tile=4x3" \
  -q:v 3 "$OUT/sheet_%02d.jpg"
```

Read only the 1–2 generated sheet(s) (`sheet_01.jpg`, `sheet_02.jpg`): 10–12 consecutive frames cost one image read instead of 15–20 full-screen PNGs. If `ffmpeg` lacks `drawtext` (no libfreetype), drop `drawtext=...` and compute each tile's timestamp as `START + index / fps`.

## Tier 3 — Human-Facing Demo Recording

Only after Tiers 1–2 confirm zero defects, capture the clean demo video for PR descriptions and human review (following the environment's UI verification policy, such as `ui-verification`). Never commit scratch frames or recordings to the branch.

## Failure-Mode Checklist

Check every applicable bucket before declaring an interaction clean:

- **Animations & FLIP:** overflow clipping (`overflow: hidden` / `overflow-y: auto` clipping FLIP flights or shadows), bystander wobble (`maxBystanderDriftPx > 0.5`), easing/monotonicity (`monotonic === false`), drag-resize & initial-mount leaks, `prefers-reduced-motion` handling.
- **Page navigations & loading:** blank/white flash frames (`YAVG` spike or `missingFrames > 0`), CLS on route swap (`cls > 0`), skeleton→content height jump, scroll-restoration glitch, stale-content flicker.
- **Click, toggle & disclosure:** immediate press/focus feedback, double-render flash (`opacityDips > 0`), hard-clip shutter edge, post-settle jump (e.g., `"Sending…"` unmounting, `postSettleShiftPx > 0.5`), hover/target hijacking.
- **Streaming & live updates:** monotonic reveal, zero full-line re-mount/keyframe flashes (`opacityDips > 0` / `missingFrames > 0`), scroll-pinning stability, StrictMode/re-render safety.

## Reporting

Report concisely:
- Tier 1 summary JSON and checklist pass/fail by bucket.
- Tier 2 anomaly timestamps and contact-sheet findings, when run.
- Tier 3 demo capture link, when required for the PR or handoff.
