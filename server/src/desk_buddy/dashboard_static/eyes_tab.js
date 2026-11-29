"use strict";
// The Eyes tab's pure parts, kept out of app.js so they can be tested in node: no DOM,
// every outside thing (the requests, the clock, the timers) is handed in.
//
// window.CarlEyesTab:
//   clone(value), canon(value)     a deep copy; a JSON text that ignores key order
//   routeErrors(errors, prefix, hasField)
//                                  the server's "where: problem" sentences: those whose
//                                  where is `${prefix} <field>` for a field we show, by
//                                  field; the rest in `general`
//   mergeItems(items, entries, newKey)
//                                  the editor's items after a fresh library (see below)
//   mergeHead(prior, saved)        the head editor's state after a fresh library (see below)
//   createPreview(deps)            Show on robot's (and Move on robot's) queue (see below)

(() => {
  const PREVIEW_PATH = "/api/expressions/preview";
  const STOP_PATH = "/api/expressions/preview/stop";
  const PREVIEW_MS = 100; // at most 10 previews a second
  const STOP_GRACE_MS = 500; // a stop's own look event may come after its answer

  function clone(value) {
    return JSON.parse(JSON.stringify(value));
  }

  function canon(value) {
    if (Array.isArray(value)) return `[${value.map(canon).join(",")}]`;
    if (value && typeof value === "object") {
      const keys = Object.keys(value).sort();
      return `{${keys.map((k) => `${JSON.stringify(k)}:${canon(value[k])}`).join(",")}}`;
    }
    return JSON.stringify(value);
  }

  function routeErrors(errors, prefix, hasField) {
    const fields = new Map();
    const general = [];
    for (const text of errors) {
      const cut = text.indexOf(": ");
      const where = cut > 0 ? text.slice(0, cut) : "";
      const field = where.startsWith(`${prefix} `) ? where.slice(prefix.length + 1) : null;
      if (field !== null && hasField(field)) {
        if (!fields.has(field)) fields.set(field, []);
        fields.get(field).push(text);
      } else {
        general.push(text);
      }
    }
    return { fields, general };
  }

  // An item: { key, saved (the saved entry, or null), base (what Revert goes back to),
  // draft (the working copy), stash }. A saved entry is taken as it is now, unless its
  // item has unsaved edits: then the draft stays (and Revert goes to the new entry). An
  // item added on the page stays at the end; so does an edited one whose entry was
  // deleted elsewhere, as a new unsaved item (`newKey()` gives its key).
  function isDirty(item) {
    return item.saved === null || canon(item.draft) !== canon(item.base);
  }

  function mergeItems(items, entries, newKey) {
    const old = new Map(items.map((item) => [item.key, item]));
    const merged = [];
    for (const entry of entries) {
      const prior = old.get(entry.name);
      old.delete(entry.name);
      if (prior && prior.saved !== null && isDirty(prior)) {
        prior.saved = entry;
        prior.base = entry;
        merged.push(prior);
      } else {
        merged.push({ key: entry.name, saved: entry, base: entry, draft: clone(entry), stash: null });
      }
    }
    for (const item of old.values()) {
      if (item.saved === null) merged.push(item);
      else if (isDirty(item)) {
        // Deleted in another tab while edited here: keep the edits, as a new one.
        item.saved = null;
        item.key = newKey();
        merged.push(item);
      }
    }
    return merged;
  }

  // The head's poses: { saved (the saved poses), base (what Revert goes back to), draft
  // (the working copy) }. Like an item: the saved poses are taken as they are now, unless
  // the draft has unsaved edits: then it stays (and Revert goes to the new poses).
  function mergeHead(prior, saved) {
    if (prior && canon(prior.draft) !== canon(prior.base)) {
      return { saved, base: saved, draft: prior.draft };
    }
    return { saved, base: saved, draft: clone(saved) };
  }

  // Show on robot (and Move on robot). deps: api(method, path, body, extra), now(),
  // setTimeout, clearTimeout, look() (the look to show, or null), onOk(), onError(error)
  // (a 409 means refused), timeout() (fetch options that end a request, or {}). Optional,
  // for another preview: path and stopPath (the eyes' by default), key (the body's key,
  // "look" by default) and value() (what to send, or null; look() by default).
  //
  // - edited() sends the newest look, at most once per 100 ms and one request at a time.
  // - off(ordered, now) stops: `ordered` queues a stop behind any preview on its way,
  //   `now` sends one at once (keepalive, for a page going away). Every stop bumps the
  //   generation, so a preview queued before it is never sent.
  // - ended(event): a look event that isn't a preview, while on, with no stop of ours
  //   outstanding and no preview on its way, means the server ended the preview.
  function createPreview(deps) {
    const s = {
      on: false,
      busy: false, // a preview is queued or on its way
      again: false, // an edit came meanwhile: send the newest when it's done
      lastSent: -Infinity,
      timer: null,
      gen: 0,
      stops: 0, // our stops not yet answered (plus a short grace)
      queue: Promise.resolve(),
    };
    const options = (extra) => ({ ...(deps.timeout ? deps.timeout() : {}), ...extra });
    const path = deps.path || PREVIEW_PATH;
    const stopPath = deps.stopPath || STOP_PATH;
    const key = deps.key || "look";
    const value = deps.value || deps.look;

    function clearTimer() {
      if (s.timer !== null) deps.clearTimeout(s.timer);
      s.timer = null;
    }

    function stopRequest(extra) {
      s.stops += 1;
      const settled = () => {
        deps.setTimeout(() => {
          s.stops -= 1;
        }, STOP_GRACE_MS);
      };
      return deps
        .api("POST", stopPath, undefined, options(extra))
        .catch(() => {})
        .then(settled);
    }

    function edited() {
      if (!s.on || s.timer !== null) return;
      const wait = PREVIEW_MS - (deps.now() - s.lastSent);
      if (wait <= 0) send();
      else {
        s.timer = deps.setTimeout(() => {
          s.timer = null;
          send();
        }, wait);
      }
    }

    function send() {
      if (!s.on) return;
      if (s.busy) {
        s.again = true;
        return;
      }
      const shown = value();
      if (!shown) return;
      const body = { [key]: shown };
      s.busy = true;
      s.lastSent = deps.now();
      const gen = s.gen;
      s.queue = s.queue.then(async () => {
        try {
          if (gen !== s.gen) return; // a stop came after it was queued: never sent
          await deps.api("POST", path, body, options({}));
          if (gen === s.gen) deps.onOk();
        } catch (error) {
          if (gen === s.gen && s.on) deps.onError(error);
        } finally {
          s.busy = false;
          if (s.again) {
            // An edit while this one was queued (off() clears it; a new start's edits
            // count): edited() sends nothing while off.
            s.again = false;
            edited();
          }
        }
      });
    }

    function start() {
      if (s.on) return;
      s.on = true;
      s.again = false;
      s.lastSent = -Infinity;
      edited();
    }

    // Returns whether it was on.
    function off(ordered, now = false) {
      const was = s.on;
      s.on = false;
      s.again = false;
      s.gen += 1;
      clearTimer();
      if (!was) return false;
      if (ordered) s.queue = s.queue.then(() => stopRequest({}));
      if (now) stopRequest({ keepalive: true });
      return true;
    }

    function ended(event) {
      // Not while a preview is on its way: the look event of the moment before it (a
      // starting preview's own, not yet shown) mustn't turn the switch off.
      return Boolean(event) && event.preview === false && s.on && s.stops === 0 && !s.busy;
    }

    return {
      start,
      off,
      edited,
      ended,
      get on() {
        return s.on;
      },
      get lastSent() {
        return s.lastSent;
      },
      state: s,
    };
  }

  window.CarlEyesTab = Object.freeze({
    clone,
    canon,
    isDirty,
    routeErrors,
    mergeItems,
    mergeHead,
    createPreview,
  });
})();
