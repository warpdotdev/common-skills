---
name: animation-verification
description: "Verify and debug UI animations, CSS transitions, keyframes, FLIP motion, and streaming reveal cadence with minimal tokens and wall time. Use when building, tuning, or checking motion—especially 100–300ms transitions, 1-frame flashes, overflow clipping, post-settle layout jumps, bystander wobble, or prefers-reduced-motion behavior. Do not use for static UI layout or non-animation tasks."
---

# animation-verification

Discrete screenshots cannot inspect 100–300ms transitions frame-by-frame. Run the three tiers below in order so defects are caught cheaply before recording a human-facing demo.

## Tier 1 — `rAF` Frame Telemetry (Default First Pass)

Run this first on any DOM/browser surface. It catches flashes, wobble, and post-settle layout jumps deterministically in `<1s` and `~100` text tokens (zero vision tokens). Skip to Tier 2 only when no JS evaluation hook exists (e.g., native desktop/mobile).

Start the probe right before triggering the transition (`durationMs` covers the transition; `settleWindowMs` catches post-settle jumps):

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

  const frames = [];
  let maxBystanderDriftPx = 0;
  let missingFrames = 0;

  const step = (now) => {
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
      maskChanged: masks.size > 1,
    });
  };
  requestAnimationFrame(step);
});
```

**Pass thresholds:** `monotonic === true` (unless spring overshoot is intentional), `maxBystanderDriftPx <= 0.5`, `opacityDips === 0`, `missingFrames === 0`, `postSettleShiftPx <= 0.5`.

## Tier 2 — `ffmpeg` Contact-Sheet Inspection (Visual Pass)

Use when paint qualities matter (overflow clipping, feathered mask sweep, easing feel, z-order/paint glitches) or when Tier 1 is unavailable.

Extract only the transition window (`0.4–1.0s` at `15–30fps`), crop to the region of interest, and tile into 1–2 contact sheets (`tile=4x3` or `tile=5x2`). One contact sheet shows 10–12 consecutive frames for the token cost of a single image instead of 15–20 full-screen PNGs.

Write scratch outputs outside the repository:

```bash
OUT=$(mktemp -d)
# Adjust -ss (start), -t (window), fps (15-30), crop=W:H:X:Y (or omit crop for full frame), and tile (4x3 or 5x2).
ffmpeg -v error -ss 1.20 -t 0.60 -i "$VIDEO" \
  -vf "fps=20,crop=iw*0.50:ih*0.40:iw*0.25:ih*0.30,scale=360:-2,drawtext=text='%{pts\:flt}s':x=6:y=6:fontsize=14:fontcolor=white:box=1:boxcolor=black@0.65,tile=4x3" \
  -q:v 3 "$OUT/sheet_%02d.jpg"
```

Read only the generated sheet(s) (`sheet_01.jpg`, `sheet_02.jpg`). If `ffmpeg` lacks `drawtext` (no libfreetype), remove the `drawtext=...` segment and compute each tile's timestamp as `start + index / fps`.

## Tier 3 — Human-Facing Demo Recording

Only after Tiers 1–2 confirm zero defects, capture the clean demo video for PR descriptions and human review (following the environment's UI verification policy, such as `ui-verification`). Never commit scratch frames or recordings to the branch.

## Failure-Mode Checklist

Check every applicable item before declaring an animation clean:

1. **Overflow clipping:** Ancestors with `overflow: hidden` or `overflow-y: auto` clipping cross-container FLIP flights, shadows, or elevated transforms.
2. **Bystander wobble:** Adjacent panels, headers, or sibling lines resizing or shifting passively when a sidebar, drawer, or banner animates (`maxBystanderDriftPx > 0.5`).
3. **Post-settle layout jump:** Transient indicators (e.g., `"Sending…"`, spinners, placeholders) unmounting right as an entrance animation finishes (`postSettleShiftPx > 0.5`).
4. **Streaming / DOM re-mount flashes:** Key changes or conditional swaps re-triggering CSS `@keyframes` or shifting offsets on already-settled text (`opacityDips > 0` or `missingFrames > 0`).
5. **Initial-mount & drag-resize leaks:** Transitions firing on first paint or when releasing a drag-resize handle instead of only on intentional state changes.
6. **Reduced motion:** `@media (prefers-reduced-motion: reduce)` disables or collapses motion to an instant or minimal opacity transition.

## Reporting

Report concisely:
- Tier 1 summary JSON and checklist pass/fail.
- Tier 2 contact-sheet observations (frame timestamps and any clipping/mask/easing findings), when run.
- Tier 3 demo capture link (when required for the PR or handoff).
