"use strict";
// CARL's eyes on a canvas, drawn with the firmware's own maths so the page shows what the
// robot shows. Ported, line for line where it matters, from:
// - firmware/src/eyes.cpp: drawLid, fitInSprite, draw() (the fill and the cut), ring, gap,
//   drawThinking, drawSurprised, drawExcited, drawSpecial's grow-in, and the blink and
//   animation-switch logic of apply() and update();
// - firmware/include/eye_model.h: lerp, closedLike, Tween and Blinker (180 ms);
// - firmware/include/ease.h: inOutCubic.
// One eye is a round 240 px panel with the 200 px sprite in its middle, and everything is
// drawn in sprite coordinates; a canvas of any size is scaled to fit. The right eye mirrors
// the left (only its tilt negated, as draw() does) unless the look gives its own `right`.
// Plain JS, no DOM beyond the canvases it is given, and it never renders any text.
//
// window.CarlEyes:
//   drawLook(ctx, look, side, t)  one eye (side 0 left, 1 right); t = ms since the look
//                                 started (an animation grows in over its first 250 ms)
//   lidPoints(params, bulge)      drawLid's 17 points, [[x, y], ...], after fitInSprite
//   sideParams(look, side)        the params one eye draws
//   Animator(canvasLeft, canvasRight)  .set(look) blends to a look (the first set() snaps:
//                                 no blend or blink); .set(look, undefined, {snap: true})
//                                 jumps to a shape, or retunes the animation shown, at
//                                 once (the editor's sliders); .stop(); either canvas may
//                                 be null
//   DEFAULTS, DETAIL              eye::Params' defaults; each animation's default detail
//   ASLEEP                        the built-in asleep look, for when nothing else is known

(() => {
  const PANEL = 240; // eyes.cpp kSize
  const SPRITE = 200; // kSprite
  const SC = SPRITE / 2; // kSpriteCenter
  const OFFSET = (PANEL - SPRITE) / 2; // kSpriteOffset
  const SEGMENTS = 16; // kSegments
  const BLINK_MS = 180; // eye::Blinker::kMs
  const GROW_MS = 250; // kGrowMs
  const BLACK = "#000000";
  const CYAN = "#2ee6e6";
  const ANIMATIONS = ["thinking", "surprised", "excited"];
  const DETAIL = { thinking: 0.55, surprised: 14, excited: 2.2 }; // expressions.DETAIL_DEFAULTS
  const DEFAULTS = Object.freeze({
    upper: -1,
    lower: 1,
    radius: 70,
    thickness: 14,
    gaze_x: 0,
    gaze_y: 0,
    tilt: 0,
    fill: 0,
    cut: 0,
    cut_x: 0,
    cut_y: 0,
  });
  const FIELDS = Object.keys(DEFAULTS);
  const BLENDED = [...FIELDS, "r", "g", "b"]; // the colour blends with the shape
  // expressions.BUILTINS "asleep" (show("sleep")): used when the server can't be asked.
  const ASLEEP = Object.freeze({
    kind: "shape",
    color: CYAN,
    ms: 600,
    blinks: false,
    left: Object.freeze({ ...DEFAULTS, upper: 0.35, lower: 0.35 }),
    right: null,
  });

  // ---------------------------------------------------------------- ease.h

  function clamp01(t) {
    return t < 0 ? 0 : t > 1 ? 1 : t;
  }

  function lerp(a, b, t) {
    return a + (b - a) * t;
  }

  function inOutCubic(t) {
    t = clamp01(t);
    return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
  }

  function progress(now, start, duration) {
    if (duration <= 0) return 1;
    return clamp01((now - start) / duration);
  }

  // ---------------------------------------------------------------- reading a look

  function num(value, fallback) {
    return typeof value === "number" && Number.isFinite(value) ? value : fallback;
  }

  function params(raw) {
    const src = raw && typeof raw === "object" ? raw : {};
    const p = {};
    for (const f of FIELDS) p[f] = num(src[f], DEFAULTS[f]);
    return p;
  }

  function sideParams(look, side) {
    const left = params(look && look.left);
    if (side !== 1) return left;
    if (look && look.right && typeof look.right === "object") return params(look.right);
    // eyes.cpp draw(): only the tilt turns the other way, so both eyes still look (and their
    // crescents open) the same way.
    return { ...left, tilt: -left.tilt };
  }

  function rgb(color) {
    const m = /^#([0-9a-fA-F]{6})$/.exec(typeof color === "string" ? color : "");
    const v = parseInt(m ? m[1] : CYAN.slice(1), 16);
    return { r: (v >> 16) & 255, g: (v >> 8) & 255, b: v & 255 };
  }

  function css(c) {
    return `rgb(${Math.round(c.r)}, ${Math.round(c.g)}, ${Math.round(c.b)})`;
  }

  function animOf(look) {
    const a = look && look.anim && typeof look.anim === "object" ? look.anim : {};
    const speed = num(a.speed, 1);
    return {
      size: num(a.size, 1),
      speed: speed > 0 ? speed : 1,
      detail: num(a.detail, DETAIL[look.kind]),
    };
  }

  // ---------------------------------------------------------------- eye_model.h

  function lerpState(a, b, t) {
    const p = {};
    for (const f of BLENDED) p[f] = lerp(a[f], b[f], t);
    return p;
  }

  function same(a, b) {
    return BLENDED.every((f) => Math.abs(a[f] - b[f]) < 0.01);
  }

  // The same eye with both lids shut into a gentle downward curve (the bottom of a blink).
  function closedLike(p) {
    return { ...p, upper: 0.3, lower: 0.3, fill: 0, cut: 0 };
  }

  class Tween {
    constructor(p) {
      this.set(p);
    }
    set(p) {
      this._from = this._to = p;
      this._start = 0;
      this._duration = 0;
    }
    to(target, now, duration) {
      this._from = this.at(now);
      this._to = target;
      this._start = now;
      this._duration = duration;
    }
    at(now) {
      if (this._duration <= 0) return this._to; // settled: the target itself, nothing made
      return lerpState(this._from, this._to, inOutCubic(progress(now, this._start, this._duration)));
    }
    idle() {
      return this._duration <= 0;
    }
    settle(now) {
      if (this._duration > 0 && now - this._start >= this._duration) {
        this._from = this._to;
        this._duration = 0;
      }
    }
  }

  class Blinker {
    constructor() {
      this._next = 0;
      this._armed = false;
    }
    schedule(now, delay) {
      this._next = now + delay;
      this._armed = true;
    }
    blinkNow(now) {
      this._next = now;
      this._armed = true;
    }
    amount(now) {
      if (!this._armed) return 0;
      const dt = now - this._next;
      if (dt < 0 || dt >= BLINK_MS) return 0;
      const t = dt / BLINK_MS;
      return t < 0.5 ? inOutCubic(t * 2) : inOutCubic((1 - t) * 2);
    }
    finished(now) {
      return !this._armed || now - this._next >= BLINK_MS;
    }
  }

  // ---------------------------------------------------------------- eyes.cpp: the lids

  // Moves the gaze back so the whole shape (stroke included) stays inside the sprite.
  function fitInSprite(p) {
    const w = p.thickness / 2 + 1;
    const t = p.radius * Math.abs(Math.sin(p.tilt));
    const maxX = Math.max(0, SC - p.radius - w);
    const up = -Math.min(0, Math.min(p.upper, p.lower)) * p.radius + w + t; // above cy
    const down = Math.max(0, Math.max(p.upper, p.lower)) * p.radius + w + t; // below cy
    return {
      ...p,
      gaze_x: Math.min(Math.max(p.gaze_x, -maxX), maxX),
      gaze_y: Math.min(Math.max(p.gaze_y, up - SC), SC - down),
    };
  }

  // drawLid's points for an already fitted eye: a half-ellipse from the left corner to the
  // right, turned by p.tilt about the eye's centre (a positive tilt lowers the left corner).
  function fittedLidPoints(p, bulge) {
    const cx = SC + p.gaze_x;
    const cy = SC + p.gaze_y;
    const c = Math.cos(p.tilt);
    const sn = Math.sin(p.tilt);
    const points = [];
    for (let i = 0; i <= SEGMENTS; i++) {
      const th = Math.PI * (1 - i / SEGMENTS);
      const dx = p.radius * Math.cos(th);
      const dy = bulge * p.radius * Math.sin(th); // screen y grows downwards
      points.push([cx + dx * c + dy * sn, cy - dx * sn + dy * c]);
    }
    return points;
  }

  function lidPoints(raw, bulge) {
    return fittedLidPoints(fitInSprite(params(raw)), num(bulge, 0));
  }

  function disc(ctx, x, y, r, style) {
    if (!(r > 0)) return;
    ctx.fillStyle = style;
    ctx.beginPath();
    ctx.arc(x, y, r, 0, 2 * Math.PI);
    ctx.fill();
  }

  // drawWedgeLine's ends are radii: a lid of thickness T is segments of radius T/2, so a
  // line T wide with round caps and joins.
  function strokeLid(ctx, p, bulge) {
    const points = fittedLidPoints(p, bulge);
    ctx.beginPath();
    ctx.moveTo(points[0][0], points[0][1]);
    for (let i = 1; i < points.length; i++) ctx.lineTo(points[i][0], points[i][1]);
    ctx.stroke();
  }

  // draw(): the lids (the lower one only if it differs), then the fill, then the cut.
  function drawShape(ctx, state) {
    const p = fitInSprite(state);
    const color = css(state);
    ctx.strokeStyle = color;
    ctx.lineWidth = Math.max(p.thickness, 0.01);
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    strokeLid(ctx, p, p.upper);
    if (Math.abs(p.lower - p.upper) > 0.02) strokeLid(ctx, p, p.lower);
    const cx = SC + p.gaze_x;
    const cy = SC + p.gaze_y;
    if (p.fill > 0.01) disc(ctx, cx, cy, p.fill * p.radius, color); // a solid disc inside
    if (p.cut > 0.01) {
      // carve the crescent: a black disc over ring and fill
      disc(ctx, cx + p.cut_x * p.radius, cy + p.cut_y * p.radius, p.cut * p.radius, BLACK);
    }
  }

  // ---------------------------------------------------------------- eyes.cpp: animations

  function ring(ctx, r, th, color) {
    disc(ctx, SC, SC, r, color);
    disc(ctx, SC, SC, r - th, BLACK);
  }

  // A black wedge from the centre, angle a (radians), width w, reaching past radius r.
  function gap(ctx, a, w, r) {
    const reach = (r + 2) / Math.cos(w / 2);
    ctx.fillStyle = BLACK;
    ctx.beginPath();
    ctx.moveTo(SC, SC);
    ctx.lineTo(SC + reach * Math.cos(a - w / 2), SC + reach * Math.sin(a - w / 2));
    ctx.lineTo(SC + reach * Math.cos(a + w / 2), SC + reach * Math.sin(a + w / 2));
    ctx.closePath();
    ctx.fill();
  }

  // Two rings with gaps spinning opposite ways. detail: the outer gap (rad); the inner one
  // keeps the firmware's ratio (0.7 to 0.55).
  function drawThinking(ctx, t, k, anim, color) {
    const period = 1600 / anim.speed;
    const phase = (2 * Math.PI * (t % period)) / period;
    const outer = 70 * k;
    ring(ctx, outer, 12 * k, color);
    gap(ctx, phase, anim.detail, outer);
    gap(ctx, phase + Math.PI, anim.detail, outer);
    const inner = 36 * k;
    ring(ctx, inner, 10 * k, color);
    gap(ctx, -1.4 * phase + 0.7, (anim.detail * 0.7) / 0.55, inner);
  }

  // A small ring with eight pulsing rays. detail: the ray length (14 = 60 - 46), scaled
  // with the rest by k.
  function drawSurprised(ctx, t, k, anim, color) {
    ring(ctx, 30 * k, 9 * k, color);
    const period = 900 / anim.speed;
    const pulse = 3 * Math.sin((2 * Math.PI * (t % period)) / period);
    ctx.strokeStyle = color;
    ctx.lineWidth = 2 * 3 * k; // drawWedgeLine radius 3k
    ctx.lineCap = "round";
    for (let i = 0; i < 8; i++) {
      const a = (i * Math.PI) / 4;
      const r0 = 46 * k + pulse;
      const r1 = r0 + anim.detail * k;
      ctx.beginPath();
      ctx.moveTo(SC + r0 * Math.cos(a), SC + r0 * Math.sin(a));
      ctx.lineTo(SC + r1 * Math.cos(a), SC + r1 * Math.sin(a));
      ctx.stroke();
    }
  }

  // A four-point sparkle (a superellipse star with concave sides) that twinkles.
  // detail: the pinch (> 1 bends the sides inwards).
  function drawExcited(ctx, t, k, anim, color) {
    const twinkle = 700 / anim.speed;
    const wobble = 1900 / anim.speed;
    const s = k * (1 + 0.07 * Math.sin((2 * Math.PI * (t % twinkle)) / twinkle));
    const rot = 0.12 * Math.sin((2 * Math.PI * (t % wobble)) / wobble);
    const r = 66 * s;
    const points = 40;
    const pinch = anim.detail;
    // The firmware fans triangles out from the centre; the star is the same polygon.
    ctx.fillStyle = color;
    ctx.beginPath();
    for (let i = 0; i < points; i++) {
      const a = (2 * Math.PI * i) / points;
      const c = Math.cos(a);
      const sn = Math.sin(a);
      const px = r * Math.sign(c) * Math.pow(Math.abs(c), pinch);
      const py = r * Math.sign(sn) * Math.pow(Math.abs(sn), pinch);
      const x = SC + px * Math.cos(rot) - py * Math.sin(rot);
      const y = SC + px * Math.sin(rot) + py * Math.cos(rot);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }
    ctx.closePath();
    ctx.fill();
  }

  // drawSpecial: grows in from the centre over 250 ms; size scales it, speed its periods.
  function drawAnimation(ctx, kind, anim, color, t) {
    const k = (0.2 + 0.8 * inOutCubic(t / GROW_MS)) * anim.size;
    const style = css(color);
    if (kind === "thinking") drawThinking(ctx, t, k, anim, style);
    else if (kind === "surprised") drawSurprised(ctx, t, k, anim, style);
    else if (kind === "excited") drawExcited(ctx, t, k, anim, style);
  }

  // ---------------------------------------------------------------- one panel

  // A black round panel, then the sprite's square inside it, in sprite coordinates.
  function begin(ctx) {
    const canvas = ctx.canvas;
    const scale = Math.min(canvas.width, canvas.height) / PANEL;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
    disc(ctx, PANEL / 2, PANEL / 2, PANEL / 2, BLACK);
    ctx.save();
    ctx.beginPath();
    ctx.arc(PANEL / 2, PANEL / 2, PANEL / 2, 0, 2 * Math.PI);
    ctx.clip();
    ctx.beginPath();
    ctx.rect(OFFSET, OFFSET, SPRITE, SPRITE);
    ctx.clip();
    ctx.translate(OFFSET, OFFSET);
  }

  function withColor(p, color) {
    return { ...p, r: color.r, g: color.g, b: color.b };
  }

  function drawLook(ctx, look, side, t) {
    begin(ctx);
    try {
      const color = rgb(look && look.color);
      if (look && ANIMATIONS.includes(look.kind)) {
        drawAnimation(ctx, look.kind, animOf(look), color, Math.max(0, num(t, 0)));
      } else {
        drawShape(ctx, withColor(sideParams(look, side), color));
      }
    } finally {
      ctx.restore();
    }
  }

  // ---------------------------------------------------------------- the animator

  // Both eyes, as the firmware's update() runs them: shapes blend over the look's ms, blink
  // every 3-6 s when the look blinks, and a switch to or from an animation hides behind a
  // blink, the animation growing in. Driven by requestAnimationFrame, paused while the page
  // is hidden.
  class Animator {
    constructor(canvasLeft, canvasRight) {
      this._ctxs = [canvasLeft, canvasRight].map((c) => (c ? c.getContext("2d") : null));
      const now = performance.now();
      const start = withColor(params(DEFAULTS), rgb(CYAN));
      this._tweens = [new Tween(start), new Tween(start)];
      this._blinker = new Blinker();
      this._blinker.schedule(now, 2000);
      this._autoBlink = true;
      this._special = null; // {kind, anim, color} while an animation shows
      this._pending = null;
      this._switchPending = false;
      this._switchAt = 0;
      this._specialStart = 0;
      this._drawn = [null, null];
      this._dirty = true;
      this._quiet = false; // the last frame drew a settled, open pair: nothing moves
      this._raf = null;
      this._stopped = false;
      this.look = null;
      this._tick = (time) => {
        this._raf = null;
        this.frame(time);
        this._sync();
      };
      this._onVisibility = () => {
        this._dirty = true;
        this._sync();
      };
      document.addEventListener("visibilitychange", this._onVisibility);
      this._sync();
    }

    set(look, now = performance.now(), options = {}) {
      if (!look || typeof look !== "object") return;
      const color = rgb(look.color);
      // The very first look snaps into place: a page that loads mustn't blend (or blink)
      // from the constructor's placeholder eyes.
      const first = this.look === null;
      const snap = options && options.snap === true;
      const steady = this._special === null && !this._switchPending; // a shape shows now
      if (ANIMATIONS.includes(look.kind)) {
        const next = { kind: look.kind, anim: animOf(look), color };
        this._autoBlink = false;
        if (first) {
          this._special = next; // already grown in
          this._pending = null;
          this._switchPending = false;
          this._specialStart = now - GROW_MS;
        } else if (snap && !this._switchPending && this._special && this._special.kind === look.kind) {
          this._special = next; // retuned in place: no regrow, the phase carries on
        } else if (this._special === null) {
          // startSpecial: blink the lids shut, then swap at the blink's midpoint.
          this._blinker.blinkNow(now);
          this._switchAt = now + BLINK_MS / 2;
        } else {
          this._switchAt = now; // from one animation to another: just regrow
        }
        if (this._special !== next) {
          this._pending = next;
          this._switchPending = true;
        }
      } else if (look.kind === "shape") {
        const left = withColor(sideParams(look, 0), color);
        const right = withColor(sideParams(look, 1), color);
        let reopening = false;
        if (first || (snap && steady)) {
          // Straight to the shape; a blink already under way finishes on its own, and
          // frame() schedules the next one if the look blinks.
          this._special = null;
          this._pending = null;
          this._switchPending = false;
          this._tweens[0].set(left);
          this._tweens[1].set(right);
          this._autoBlink = look.blinks === true;
          if (first) {
            this._blinker = new Blinker(); // not the placeholder's blink: none if it doesn't blink
            if (this._autoBlink) this._blinker.schedule(now, 3000 + Math.random() * 3000);
          }
          this.look = look;
          this._dirty = true;
          this._quiet = false;
          this._sync();
          return;
        }
        if (this._special !== null || this._switchPending) {
          // Leaving an animation: the lids appear mid-blink (shut) and open into the look.
          this._special = null;
          this._pending = null;
          this._switchPending = false;
          this._blinker.blinkNow(now - BLINK_MS / 2);
          this._tweens[0].set(left); // no blend from the old lids
          this._tweens[1].set(right);
          reopening = true;
        }
        const blinks = look.blinks === true;
        this._autoBlink = blinks;
        if (blinks && !reopening) this._blinker.schedule(now, 3000 + Math.random() * 3000);
        const ms = Math.max(0, num(look.ms, 250));
        this._tweens[0].to(left, now, ms);
        this._tweens[1].to(right, now, ms);
      } else {
        return;
      }
      this.look = look;
      this._dirty = true;
      this._quiet = false;
      this._sync();
    }

    frame(now) {
      if (this._switchPending && now >= this._switchAt) {
        this._special = this._pending;
        this._pending = null;
        this._switchPending = false;
        this._specialStart = now;
      }
      if (this._special !== null) {
        const s = this._special;
        for (const ctx of this._ctxs) {
          if (!ctx) continue;
          begin(ctx);
          try {
            drawAnimation(ctx, s.kind, s.anim, s.color, now - this._specialStart);
          } finally {
            ctx.restore();
          }
        }
        this._drawn = [null, null];
        this._dirty = false;
        this._quiet = false;
        return;
      }
      if (this._autoBlink && this._blinker.finished(now)) {
        this._blinker.schedule(now, 3000 + Math.random() * 3000);
      }
      const b = this._blinker.amount(now);
      for (const tween of this._tweens) tween.settle(now);
      const still = b === 0 && this._tweens[0].idle() && this._tweens[1].idle();
      if (still && this._quiet && !this._dirty) return; // nothing moves: skip the frame
      for (let side = 0; side < 2; side++) {
        let p = this._tweens[side].at(now);
        if (b > 0) p = lerpState(p, closedLike(p), b);
        const ctx = this._ctxs[side];
        if (!ctx || (!this._dirty && this._drawn[side] && same(p, this._drawn[side]))) continue;
        begin(ctx);
        try {
          drawShape(ctx, p);
        } finally {
          ctx.restore();
        }
        this._drawn[side] = p;
      }
      this._dirty = false;
      this._quiet = still;
    }

    stop() {
      this._stopped = true;
      document.removeEventListener("visibilitychange", this._onVisibility);
      this._sync();
    }

    _sync() {
      const run = !this._stopped && !document.hidden;
      if (run && this._raf === null) this._raf = requestAnimationFrame(this._tick);
      else if (!run && this._raf !== null) {
        cancelAnimationFrame(this._raf);
        this._raf = null;
      }
    }
  }

  window.CarlEyes = Object.freeze({
    drawLook,
    lidPoints,
    sideParams,
    Animator,
    ASLEEP,
    DEFAULTS,
    DETAIL: Object.freeze({ ...DETAIL }),
  });
})();
