// Run by test_dashboard_page_node.py: `node eyes_tab_behaviour.js <eyes.js> <eyes_tab.js> <case>`.
// Loads the page's modules in a bare context (no DOM: fakes for what they touch) and
// checks behaviour. Throws (exit 1) on a failure; prints "ok" otherwise.
"use strict";
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const [eyesPath, tabPath, which] = process.argv.slice(2);

function load(path, extra = {}) {
  const window = {};
  const document = { hidden: false, addEventListener() {}, removeEventListener() {} };
  const context = {
    window,
    document,
    performance: { now: () => 0 },
    requestAnimationFrame: () => 1,
    cancelAnimationFrame: () => {},
    Math,
    Number,
    Object,
    Array,
    JSON,
    Map,
    Promise,
    console,
    ...extra,
  };
  vm.runInNewContext(fs.readFileSync(path, "utf8"), context, { filename: path });
  return window;
}

const flush = async () => {
  for (let i = 0; i < 10; i++) await new Promise((r) => setImmediate(r));
};

const SHAPE = (left, extra = {}) => ({
  kind: "shape",
  color: "#2ee6e6",
  ms: 300,
  blinks: true,
  left: { upper: -1, lower: 1, radius: 70, thickness: 14, gaze_x: 0, gaze_y: 0, tilt: 0, fill: 0, cut: 0, cut_x: 0, cut_y: 0, ...left },
  right: null,
  ...extra,
});
const ANIM = (kind, anim = {}) => ({ kind, color: "#2ee6e6", anim: { size: 1, speed: 1, detail: 0.55, ...anim } });

// ------------------------------------------------------------------ the animator

function animator() {
  const { CarlEyes } = load(eyesPath);
  return new CarlEyes.Animator(null, null);
}

const cases = {};

cases.first_set_snaps_a_shape = () => {
  const a = animator();
  a.set(SHAPE({ upper: -0.6, lower: -0.6 }, { blinks: false }), 1000);
  const p = a._tweens[0].at(1000);
  assert.strictEqual(p.upper, -0.6); // no blend from the placeholder
  assert.ok(a._tweens[0].idle() && a._tweens[1].idle());
  assert.strictEqual(a._special, null);
  assert.strictEqual(a._switchPending, false);
  assert.strictEqual(a._blinker.amount(1000), 0); // no blink, now or later
  assert.strictEqual(a._blinker.amount(3100), 0);
  assert.strictEqual(a._blinker._armed, false); // the look doesn't blink
};

cases.first_set_snaps_an_animation = () => {
  const a = animator();
  a.set(ANIM("thinking"), 1000);
  assert.strictEqual(a._special.kind, "thinking");
  assert.strictEqual(a._switchPending, false);
  assert.strictEqual(a._specialStart, 1000 - 250); // already grown in
};

cases.a_later_set_blends_but_a_snap_on_a_steady_shape_jumps = () => {
  const a = animator();
  a.set(SHAPE({ upper: -1 }), 1000);
  a.set(SHAPE({ upper: 0.5 }), 2000); // a normal set: a 300 ms blend
  assert.strictEqual(a._tweens[0].at(2000).upper, -1);
  assert.ok(!a._tweens[0].idle());
  a._tweens[0].settle(2400);
  a.set(SHAPE({ upper: 0.2 }), 3000, { snap: true });
  assert.strictEqual(a._tweens[0].at(3000).upper, 0.2); // at once
  assert.ok(a._tweens[0].idle());
  const target = a._tweens[0].at(3000);
  assert.strictEqual(a._tweens[0].at(3500), target); // settled: the same object, nothing made
};

cases.a_snap_retunes_the_same_animation_in_place = () => {
  const a = animator();
  a.set(ANIM("thinking"), 1000);
  a.set(ANIM("thinking", { size: 0.8, speed: 2 }), 2000, { snap: true });
  assert.strictEqual(a._special.anim.size, 0.8);
  assert.strictEqual(a._special.anim.speed, 2);
  assert.strictEqual(a._specialStart, 750); // no regrow: the phase carries on
  assert.strictEqual(a._switchPending, false);
};

cases.a_snap_that_changes_kind_takes_the_normal_way = () => {
  const a = animator();
  a.set(ANIM("thinking"), 1000);
  a.set(ANIM("surprised", { detail: 14 }), 2000, { snap: true }); // animation to animation
  assert.strictEqual(a._switchPending, true);
  assert.strictEqual(a._pending.kind, "surprised");
  assert.strictEqual(a._switchAt, 2000); // just regrow
  assert.strictEqual(a._special.kind, "thinking"); // until the next frame
  a.set(SHAPE({ upper: 0.3 }), 3000, { snap: true }); // animation to shape: reopens
  assert.strictEqual(a._special, null);
  assert.strictEqual(a._switchPending, false);
  assert.ok(a._blinker.amount(3000) > 0); // shown mid-blink, opening
  const b = animator();
  b.set(SHAPE({}), 1000);
  b.set(ANIM("excited", { detail: 2.2 }), 2000, { snap: true }); // shape to animation
  assert.strictEqual(b._switchPending, true);
  assert.strictEqual(b._switchAt, 2000 + 90); // behind a blink
};

// ------------------------------------------------------------------ the preview queue

function harness(overrides = {}) {
  const clock = { now: 0 };
  const timers = [];
  const calls = [];
  const deferred = [];
  const api = (method, path, body, extra) => {
    const call = { method, path, body, extra };
    calls.push(call);
    return new Promise((resolve, reject) => deferred.push({ call, resolve, reject }));
  };
  let look = { kind: "shape", n: 0 };
  const events = { ok: 0, errors: [] };
  const { CarlEyesTab } = load(tabPath);
  const p = CarlEyesTab.createPreview({
    api,
    now: () => clock.now,
    setTimeout: (fn, ms) => {
      timers.push({ fn, at: clock.now + ms });
      return timers.length;
    },
    clearTimeout: (id) => {
      if (timers[id - 1]) timers[id - 1].fn = null;
    },
    look: () => look,
    onOk: () => (events.ok += 1),
    onError: (e) => events.errors.push(e),
    ...overrides,
  });
  const run = async (ms) => {
    clock.now += ms;
    for (const t of timers) {
      if (t.fn && t.at <= clock.now) {
        const fn = t.fn;
        t.fn = null;
        fn();
      }
    }
    await flush();
  };
  const answer = async (i, value = { ok: true }) => {
    deferred[i].resolve(value);
    await flush();
  };
  const reject = async (i, error) => {
    deferred[i].reject(error);
    await flush();
  };
  const paths = () => calls.map((c) => (c.path.endsWith("/stop") ? "stop" : `preview ${c.body.look.n}`));
  return { p, calls, clock, run, answer, reject, paths, events, setLook: (n) => (look = { kind: "shape", n }), CarlEyesTab };
}

cases.a_stop_goes_after_the_preview_on_its_way = async () => {
  const h = harness();
  h.p.start();
  await flush();
  assert.deepStrictEqual(h.paths(), ["preview 0"]);
  h.p.off(true);
  await flush();
  assert.deepStrictEqual(h.paths(), ["preview 0"]); // waits for the preview's answer
  await h.answer(0);
  assert.deepStrictEqual(h.paths(), ["preview 0", "stop"]);
  assert.strictEqual(h.events.ok, 0); // its answer came after the stop: not reported
};

cases.a_preview_queued_before_a_stop_is_never_sent = async () => {
  const h = harness();
  h.p.start();
  await flush();
  await h.answer(0);
  h.p.off(true); // stop 1, on its way and slow
  await flush();
  assert.deepStrictEqual(h.paths(), ["preview 0", "stop"]);
  await h.run(200);
  h.setLook(1);
  h.p.start(); // preview 1 is queued behind stop 1
  await flush();
  h.p.off(true); // ...and a stop comes after it
  await h.answer(1); // stop 1 answers: preview 1's turn
  await flush();
  assert.deepStrictEqual(h.paths(), ["preview 0", "stop", "stop"]); // preview 1 never went
};

cases.previews_are_throttled_and_the_newest_edit_wins = async () => {
  const h = harness();
  h.p.start();
  await flush();
  for (let n = 1; n <= 5; n++) {
    h.setLook(n);
    h.p.edited(); // while preview 0 is on its way
  }
  await flush();
  assert.deepStrictEqual(h.paths(), ["preview 0"]);
  await h.run(20);
  await h.answer(0);
  assert.deepStrictEqual(h.paths(), ["preview 0"]); // within 100 ms of the last: waits
  await h.run(100);
  assert.deepStrictEqual(h.paths(), ["preview 0", "preview 5"]);
  await h.answer(1);
  h.setLook(6);
  h.p.edited();
  h.p.edited();
  await h.run(100);
  assert.deepStrictEqual(h.paths(), ["preview 0", "preview 5", "preview 6"]);
};

cases.off_clears_the_timer_and_stop_now_is_keepalive_at_once = async () => {
  const h = harness();
  h.p.start();
  await flush();
  await h.answer(0);
  h.setLook(1);
  h.p.edited(); // waits for its 100 ms
  assert.strictEqual(h.p.off(false, true), true);
  await flush();
  assert.deepStrictEqual(h.paths(), ["preview 0", "stop"]);
  assert.strictEqual(h.calls[1].extra.keepalive, true);
  await h.run(500);
  assert.deepStrictEqual(h.paths(), ["preview 0", "stop"]); // the timed preview never went
  assert.strictEqual(h.p.off(true, true), false); // already off: nothing more
  await flush();
  assert.strictEqual(h.calls.length, 2);
};

cases.ended_only_while_on_and_no_stop_of_ours_is_outstanding = async () => {
  const h = harness();
  const notPreview = { type: "look", preview: false };
  h.p.start();
  await flush();
  await h.answer(0);
  assert.strictEqual(h.p.ended(notPreview), true); // the server ended it
  assert.strictEqual(h.p.ended({ type: "look", preview: true }), false);
  h.p.off(true);
  await flush();
  h.p.start(); // back on while our stop is answered
  await flush();
  assert.strictEqual(h.p.ended(notPreview), false); // that look is our own stop's
  await h.answer(1); // the stop's answer
  assert.strictEqual(h.p.ended(notPreview), false); // a short grace after it
  await h.run(600);
  assert.deepStrictEqual(h.paths(), ["preview 0", "stop", "preview 0"]); // the restart's
  assert.strictEqual(h.p.ended(notPreview), false); // ...still on its way
  await h.answer(2);
  assert.strictEqual(h.p.ended(notPreview), true);
  h.p.off(false);
  assert.strictEqual(h.p.ended(notPreview), false); // off: nothing to end
};

cases.not_ended_while_a_starting_preview_is_unanswered = async () => {
  const h = harness();
  h.p.start();
  await flush();
  assert.deepStrictEqual(h.paths(), ["preview 0"]); // sent, not answered yet
  assert.strictEqual(h.p.ended({ preview: false }), false);
  await h.answer(0);
  assert.strictEqual(h.p.ended({ preview: false }), true); // answered: now it would be
};

cases.a_refused_preview_is_reported_only_while_on = async () => {
  const refused = () => Object.assign(new Error("CARL is busy"), { status: 409 });
  const h = harness();
  h.p.start();
  await flush();
  await h.reject(0, refused());
  assert.strictEqual(h.events.errors.length, 1); // on: the page turns the switch off
  assert.strictEqual(h.events.errors[0].status, 409);
  const late = harness();
  late.p.start();
  await flush();
  late.p.off(false); // off before the answer came
  await late.reject(0, refused());
  assert.strictEqual(late.events.errors.length, 0); // nothing to report any more
};

const POSE_PATHS = {
  path: "/api/expressions/pose-preview",
  stopPath: "/api/expressions/pose-preview/stop",
  key: "pose",
};

cases.a_pose_preview_posts_its_own_path_and_key = async () => {
  let pose = { pan: 10, tilt: 8, speed: 90 };
  const h = harness({ ...POSE_PATHS, value: () => pose, look: () => assert.fail("look() asked") });
  h.p.start();
  await flush();
  assert.strictEqual(h.calls.length, 1);
  assert.strictEqual(h.calls[0].method, "POST");
  assert.strictEqual(h.calls[0].path, "/api/expressions/pose-preview");
  assert.deepStrictEqual(Object.keys(h.calls[0].body), ["pose"]);
  assert.deepStrictEqual(h.calls[0].body.pose, { pan: 10, tilt: 8, speed: 90 });
  await h.answer(0);
  assert.strictEqual(h.events.ok, 1);
  pose = { pan: -20, tilt: 0, speed: 45 };
  h.p.edited();
  await h.run(100);
  assert.strictEqual(h.calls[1].path, "/api/expressions/pose-preview");
  assert.deepStrictEqual(h.calls[1].body.pose, { pan: -20, tilt: 0, speed: 45 }); // the newest
};

cases.a_pose_stop_goes_to_its_own_path = async () => {
  const h = harness({ ...POSE_PATHS, value: () => ({ pan: 0, tilt: 0, speed: 90 }) });
  h.p.start();
  await flush();
  await h.answer(0);
  h.p.off(true);
  await flush();
  assert.strictEqual(h.calls[1].path, "/api/expressions/pose-preview/stop");
  assert.strictEqual(h.calls[1].body, undefined);
  h.p.start();
  await flush();
  h.p.off(false, true); // a page going away
  await flush();
  const last = h.calls[h.calls.length - 1];
  assert.strictEqual(last.path, "/api/expressions/pose-preview/stop");
  assert.strictEqual(last.extra.keepalive, true);
};

cases.the_default_preview_still_posts_a_look = async () => {
  const h = harness();
  h.p.start();
  await flush();
  assert.strictEqual(h.calls[0].path, "/api/expressions/preview");
  assert.deepStrictEqual(Object.keys(h.calls[0].body), ["look"]);
  assert.deepStrictEqual(h.calls[0].body.look, { kind: "shape", n: 0 });
  await h.answer(0);
  h.p.off(true);
  await flush();
  assert.strictEqual(h.calls[1].path, "/api/expressions/preview/stop");
};

// ------------------------------------------------------------------ the merge and errors

const HEAD = (thinkingPan = 10) => ({
  idle: { pan: 0, tilt: 0, speed: 90 },
  thinking: { pan: thinkingPan, tilt: 8, speed: 90 },
  speaking: { pan: 0, tilt: 5, speed: 90 },
  asleep: { pan: 0, tilt: -15, speed: 90 },
});

cases.merge_head_takes_the_saved_poses_when_not_edited = () => {
  const { CarlEyesTab: T } = load(tabPath);
  const first = T.mergeHead(null, HEAD());
  assert.strictEqual(T.canon(first.saved), T.canon(HEAD()));
  assert.strictEqual(T.canon(first.base), T.canon(HEAD()));
  assert.strictEqual(T.canon(first.draft), T.canon(HEAD()));
  first.draft.idle.pan = 5; // the draft is a copy: the saved poses are untouched
  assert.strictEqual(first.saved.idle.pan, 0);
  first.draft.idle.pan = 0; // back as it was: not dirty
  const second = T.mergeHead(first, HEAD(30)); // saved elsewhere
  assert.strictEqual(second.draft.thinking.pan, 30);
  assert.strictEqual(second.base.thinking.pan, 30);
  assert.strictEqual(second.saved.thinking.pan, 30);
  assert.strictEqual(T.mergeHead(undefined, HEAD()).draft.thinking.pan, 10);
};

cases.merge_head_keeps_edits_and_moves_revert_to_the_new_save = () => {
  const { CarlEyesTab: T } = load(tabPath);
  const prior = T.mergeHead(null, HEAD());
  prior.draft.speaking.tilt = 12; // an unsaved edit
  const merged = T.mergeHead(prior, HEAD(30));
  assert.strictEqual(merged.draft.speaking.tilt, 12); // kept
  assert.strictEqual(merged.draft.thinking.pan, 10); // the draft as it was
  assert.strictEqual(merged.base.thinking.pan, 30); // Revert goes to the newest
  assert.strictEqual(merged.saved.thinking.pan, 30);
};

cases.the_merge_keeps_drafts_and_remote_deletes = () => {
  const { CarlEyesTab: T } = load(tabPath);
  const entry = (name, hint) => ({ name, hint, usable: true, look: SHAPE({}) });
  const item = (e, draft) => ({ key: e.name, saved: e, base: e, draft: draft || T.clone(e), stash: null });
  const happy = entry("happy", "a");
  const smug = entry("smug", "s");
  const gone = entry("gone", "g");
  const items = [
    item(happy, { ...T.clone(happy), hint: "edited" }), // dirty, still saved
    item(smug, { ...T.clone(smug), hint: "edited too" }), // dirty, deleted elsewhere
    item(gone), // clean, deleted elsewhere
    { key: "new:1", saved: null, base: entry("zany", ""), draft: entry("zany", ""), stash: null },
  ];
  let n = 1;
  const merged = T.mergeItems(items, [entry("happy", "b"), entry("neutral", "n")], () => `new:${++n}`);
  assert.deepStrictEqual(
    Array.from(merged, (i) => i.key), // an array of this realm, not the module's
    ["happy", "neutral", "new:2", "new:1"], // the leftovers in their old order
  );
  assert.strictEqual(merged[0].draft.hint, "edited"); // kept...
  assert.strictEqual(merged[0].base.hint, "b"); // ...and Revert goes to the new one
  assert.strictEqual(merged[2].saved, null); // smug: now an unsaved new one
  assert.strictEqual(merged[2].draft.hint, "edited too");
  assert.ok(!merged.some((i) => i.draft.name === "gone"));
  assert.ok(T.isDirty(merged[2]) && !T.isDirty(merged[1]));
};

cases.errors_go_to_shown_fields_by_their_where = () => {
  const { CarlEyesTab: T } = load(tabPath);
  const shown = new Set(["left radius", "hint"]);
  const { fields, general } = T.routeErrors(
    [
      "happy left radius: must be from 20 to 90.",
      "happy hint: can be at most 80 characters.",
      "happy right radius: must be from 20 to 90.", // a field not shown
      "states idle: idle uses smug, which isn't in the library.",
      "happy: a built-in expression can't be removed or renamed.",
    ],
    "happy",
    (f) => shown.has(f),
  );
  assert.deepStrictEqual([...fields.keys()], ["left radius", "hint"]);
  assert.strictEqual(general.length, 3);
  assert.strictEqual(T.canon({ b: 1, a: [1, { d: 2, c: 3 }] }), T.canon({ a: [1, { c: 3, d: 2 }], b: 1 }));
};

(async () => {
  if (!cases[which]) throw new Error(`no case ${which}`);
  await cases[which]();
  process.stdout.write("ok");
})().catch((error) => {
  process.stderr.write(String(error && error.stack ? error.stack : error));
  process.exit(1);
});
