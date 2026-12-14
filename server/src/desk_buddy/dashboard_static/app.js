"use strict";
// CARL's dashboard. Plain JS, no build step, no outside scripts.
// Everything from CARL's world (what you said, what CARL said, song names) is untrusted
// text: it is only ever put on the page with textContent, never parsed as HTML.

(() => {
  const TOKEN = document.querySelector('meta[name="carl-token"]').content;
  const MAX_ITEMS = 200;
  const $ = (id) => document.getElementById(id);

  // Build an element. Text always goes in as text nodes.
  function el(tag, opts = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(opts)) {
      if (value === undefined || value === null) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = String(value);
      else if (key === "on") for (const [ev, fn] of Object.entries(value)) node.addEventListener(ev, fn);
      else if (key in node) node[key] = value;
      else node.setAttribute(key, String(value));
    }
    for (const child of children) if (child !== null && child !== undefined) node.append(child);
    return node;
  }

  async function api(method, path, body, extra = {}) {
    // Every request carries the token: changes need it, and so do listing the apps and
    // the camera's snapshots. `raw: true` hands back the response itself (a picture),
    // whatever its status.
    const { raw = false, ...rest } = extra;
    const options = { method, headers: { "X-CARL-Token": TOKEN }, ...rest };
    if (body !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    const response = await fetch(path, options);
    if (raw) return response;
    let data = null;
    try {
      data = await response.json();
    } catch (_) {
      data = null;
    }
    if (!response.ok) {
      const error = new Error((data && data.error) || `${response.status} ${response.statusText}`);
      error.data = data;
      error.status = response.status;
      throw error;
    }
    return data;
  }

  function time(ts) {
    const d = ts ? new Date(ts) : new Date();
    return Number.isNaN(d.getTime()) ? "" : d.toLocaleTimeString();
  }

  // ---------------------------------------------------------------- banner

  const banners = new Map();
  function setBanner(source, message) {
    if (message) banners.set(source, message);
    else banners.delete(source);
    const banner = $("banner");
    banner.textContent = [...banners.values()].join(" ");
    banner.hidden = banners.size === 0;
  }

  // ---------------------------------------------------------------- tabs

  const loaders = { settings: loadSettings, personality: loadPersonality, apps: loadApps, eyes: loadEyes };
  const leavers = { eyes: leaveEyes }; // run when a tab is left for another
  let currentTab = null;
  function showTab(name) {
    if (!["live", "settings", "personality", "apps", "eyes"].includes(name)) name = "live";
    if (currentTab !== null && currentTab !== name && leavers[currentTab]) leavers[currentTab]();
    currentTab = name;
    for (const button of document.querySelectorAll("[data-tab]")) {
      button.setAttribute("aria-selected", String(button.dataset.tab === name));
    }
    for (const section of document.querySelectorAll(".tab")) {
      section.hidden = section.id !== `tab-${name}`;
    }
    if (location.hash !== `#${name}`) history.replaceState(null, "", `#${name}`);
    if (loaders[name]) loaders[name]();
  }
  for (const button of document.querySelectorAll("[data-tab]")) {
    button.addEventListener("click", () => showTab(button.dataset.tab));
  }

  // ---------------------------------------------------------------- the eyes

  // The server works out the look (look_driver.py) and sends it as a `look` event; eyes.js
  // draws it with the firmware's maths. Offline, the eyes show the library's asleep look
  // (or eyes.js's built-in copy, if the server was never reached).
  const eye = { online: false, asleep: CarlEyes.ASLEEP, looks: 0, retry: null };
  const eyes = new CarlEyes.Animator($("eye-left"), $("eye-right"));

  function showLook(look) {
    eye.looks += 1; // a newer look than any GET still on its way
    eyes.set(look);
  }

  // The asleep look and the current one, at load and at every reconnect. A look event
  // that arrives while this is on its way wins over the answer's `current`.
  async function loadLook() {
    const seen = eye.looks;
    try {
      const view = await api("GET", "/api/expressions");
      const lib = view && view.library;
      const asleep = lib && lib.states && lib.expressions.find((e) => e.name === lib.states.asleep);
      if (asleep && asleep.look) eye.asleep = asleep.look;
      if (!eye.online) eyes.set(eye.asleep);
      else if (eye.looks === seen && view.current && view.current.look) showLook(view.current.look);
    } catch (_) {
      // Keep what we have. Offline, the socket's reconnect asks again; online (the
      // socket is up but the GET failed), ask again in 5 s, one retry per failure.
      if (eye.online && eye.retry === null) {
        eye.retry = setTimeout(() => {
          eye.retry = null;
          loadLook();
        }, 5000);
      }
    }
  }

  function setState(name) {
    $("state").textContent = name;
    $("state").className = `state ${name}`;
  }

  function setEmotion(name) {
    $("emotion").textContent = name ? `[${name}]` : "";
  }

  // ---------------------------------------------------------------- live lists

  function addItem(listId, emptyId, item) {
    const list = $(listId);
    const stick = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
    list.append(item);
    while (list.children.length > MAX_ITEMS) dropItem(list.firstElementChild);
    $(emptyId).hidden = true;
    if (stick) list.scrollTop = list.scrollHeight;
  }

  // Remove a line, letting go of any snapshot it shows (its blob URL).
  function dropItem(item) {
    for (const img of item.querySelectorAll("img.snapshot-img")) {
      if (img.src.startsWith("blob:")) URL.revokeObjectURL(img.src);
    }
    item.remove();
  }

  function clearLists() {
    $("transcript").replaceChildren();
    for (const item of [...$("actions").children]) dropItem(item);
    $("transcript-empty").hidden = false;
    $("actions-empty").hidden = false;
  }

  function say(who, text, meta, ts, label) {
    addItem(
      "transcript",
      "transcript-empty",
      el(
        "li",
        { class: `msg ${who}` },
        el("span", { class: "who", text: who === "you" ? "You" : who === "note" ? "" : "CARL" }),
        el("span", { class: "text", text }),
        el(
          "span",
          { class: "meta", text: [time(ts), meta].filter(Boolean).join(" · ") },
          label ? el("span", { class: "model", text: label }) : null,
        ),
      ),
    );
  }

  // Which model answered, for a reply that used (or tried) the smart model:
  // "sonnet-5-5 · asked". Nothing for a plain Haiku reply.
  function modelLabel(event) {
    if (typeof event.model !== "string" || typeof event.route !== "string") return null;
    return `${event.model.replace(/^claude-/, "")} · ${event.route}`;
  }

  function ms(value) {
    return typeof value === "number" ? `${(value / 1000).toFixed(1)} s` : "–";
  }

  // The id of the picture an ok `look` took, for its snapshot to find this line.
  function lookSnapshotId(event) {
    const id = event.snapshot_id;
    const ok = event.tool === "look" && event.outcome === "ok";
    return ok && Number.isInteger(id) && id >= 1 ? String(id) : undefined;
  }

  function action(event) {
    addItem(
      "actions",
      "actions-empty",
      el(
        "li",
        { class: `action ${event.outcome}`, "data-snapshot-id": lookSnapshotId(event) },
        el(
          "div",
          { class: "head" },
          el("span", { class: "tool", text: event.tool }),
          el("span", { class: "outcome", text: event.outcome }),
          el("span", { class: "meta", text: time(event.ts) }),
        ),
        el("code", { class: "args", text: event.args }),
        el("div", { class: "result", text: event.result }),
      ),
    );
  }

  // The look tool's picture, under the ok `look` line with its snapshot_id (else the newest
  // ok `look` line without a picture; never a failed or refused one, and no such line means
  // no picture). Fetched with the token and shown through a blob URL, revoked when the line
  // goes. The server keeps only the last few: an older id is a 404.
  function snapshot(event) {
    const id = event.snapshot_id;
    if (!Number.isInteger(id) || id < 1) return;
    const lines = [...$("actions").children].reverse();
    const isOkLook = (li) => {
      const tool = li.querySelector(".tool");
      return li.classList.contains("ok") && tool !== null && tool.textContent === "look";
    };
    const free = (li) => !li.querySelector(".snapshot");
    const line =
      lines.find((li) => isOkLook(li) && free(li) && li.getAttribute("data-snapshot-id") === String(id)) ||
      lines.find((li) => isOkLook(li) && free(li) && !li.hasAttribute("data-snapshot-id"));
    if (!line) return;
    const holder = el("div", { class: "snapshot", text: "(loading the picture)" });
    line.append(holder);
    api("GET", `/api/camera/snapshot/${id}`, undefined, { raw: true, cache: "no-store" })
      .then(async (response) => {
        if (!response.ok) {
          holder.textContent =
            response.status === 404
              ? "(no longer kept)"
              : response.status === 403
                ? "(reload the page to see it)" // a restarted server has a new token
                : "(couldn't load the picture)";
          return;
        }
        const blob = await response.blob();
        if (!holder.isConnected) return; // the line went meanwhile: no URL to leak
        if (blob.type !== "image/jpeg") {
          holder.textContent = "(couldn't load the picture)";
          return;
        }
        const url = URL.createObjectURL(blob);
        holder.replaceChildren(el("img", { class: "snapshot-img", src: url, alt: "What CARL saw" }));
      })
      .catch(() => {
        holder.textContent = "(couldn't load the picture)";
      });
  }

  function handle(event) {
    switch (event.type) {
      case "state":
        setState(event.name);
        break;
      case "emotion":
        setEmotion(event.name);
        break;
      case "look":
        if (event.look && typeof event.look === "object") showLook(event.look);
        eyesLookEvent(event);
        break;
      case "pose":
        // The head's pose: only whether a Move on robot preview ended; never the Live lists.
        headPoseEvent(event);
        break;
      case "heard":
        say("you", event.text, `heard in ${ms(event.stt_ms)}`, event.ts);
        break;
      case "reply":
        say(
          "carl",
          event.text,
          `[${event.emotion}] · first word ${ms(event.first_token_ms)} · first sound ${ms(event.first_audio_ms)}`,
          event.ts,
          modelLabel(event),
        );
        break;
      case "line":
        say("carl line", event.text, `[${event.emotion}] signature line`, event.ts);
        break;
      case "interrupted":
        say("note", "Interrupted", "", event.ts);
        break;
      case "wake":
        say("note", "Heard “Hey CARL”", `score ${Number(event.score).toFixed(2)}`, event.ts);
        break;
      case "false_wake":
        say("note", "False wake: no question followed", "", event.ts);
        break;
      case "follow_up":
        if (event.active) {
          say("note", "Listening for a follow-up", `${Number(event.seconds)} s`, event.ts);
        } else {
          say("note", event.heard ? "Follow-up question heard" : "Follow-up ended", "", event.ts);
        }
        break;
      case "action":
        action(event);
        break;
      case "snapshot":
        snapshot(event);
        break;
      case "control":
        if (event.action === "stop") say("note", "Stopped from the dashboard", "", event.ts);
        else if (event.action === "forget") say("note", "Forgot everything (dashboard)", "", event.ts);
        break;
      case "robot":
        loadStatus();
        refreshRobotLooks();
        break;
      case "camera":
        // Not kept: only open pages get it, and loadStatus covers a page opened later.
        cameraStatus.connected = event.connected === true;
        cameraStatus.sensor = typeof event.sensor === "string" ? event.sensor : "";
        renderCameraChip();
        break;
      case "builder":
        // The skill builder's progress and its "done": for the Apps tab, never the Live lists.
        builderEvent(event);
        break;
      default:
        break;
    }
  }

  // ---------------------------------------------------------------- events socket

  let socket = null;
  let delay = 1000;
  let lastId = 0;

  function setOnline(online) {
    eye.online = online;
    const conn = $("conn");
    conn.textContent = online ? "live" : "offline, retrying";
    conn.className = `conn ${online ? "on" : "off"}`;
    if (!online) {
      $("state").textContent = "not connected";
      eyes.set(eye.asleep);
    }
  }

  function connect() {
    socket = new WebSocket(`ws://${location.host}/api/events`);
    socket.addEventListener("open", () => {
      delay = 1000;
      lastId = 0;
      clearLists(); // the server re-sends its recent history
      setOnline(true);
      setControls(true);
      loadStatus();
      loadLook();
    });
    socket.addEventListener("message", (message) => {
      let event;
      try {
        event = JSON.parse(message.data);
      } catch (_) {
        return;
      }
      if (typeof event.id === "number") {
        if (event.id <= lastId) return; // already shown
        lastId = event.id;
      }
      handle(event);
    });
    socket.addEventListener("close", () => {
      releaseTalk();
      previewOff("Preview ended: CARL disconnected.", true);
      headPreviewOff("Preview ended: CARL disconnected.", true);
      setControls(false);
      setOnline(false);
      setTimeout(connect, delay);
      delay = Math.min(delay * 2, 30000);
    });
  }

  // ---------------------------------------------------------------- controls
  // Stop, Forget and Talk (hold), for when the CARL window isn't in front. They work
  // only while the event socket is open. The server lets go of a Talk held over 60 s.

  const talk = $("control-talk");
  let talkHeld = false; // the pointer (or key) is holding Talk on this page
  let talkPressed = false; // the server took the press, and no release was sent yet
  let talkQueue = Promise.resolve(); // presses and releases are sent in order

  function setControls(on) {
    for (const name of ["talk", "stop", "forget"]) $(`control-${name}`).disabled = !on;
  }

  // A 403 after the user pressed a button means the page is stale (CARL restarted with
  // a new token): reload it once to get the new one. Never for a release, so it can't loop.
  function controlFailed(what, error, byUser) {
    if (byUser && error.status === 403) {
      location.reload();
      return;
    }
    setBanner("control", `${what} didn't work: ${error.message}`);
  }

  // keepalive: the release still goes out if the page is closing.
  function talkRequest(action) {
    return api("POST", "/api/control/talk", { action }, { keepalive: true });
  }

  function pressTalk(event) {
    if (talk.disabled || talkHeld) return;
    if (event.type === "pointerdown") {
      if (event.button !== 0) return;
      event.preventDefault(); // no text selection or focus dance on a long press
      try {
        talk.setPointerCapture(event.pointerId);
      } catch (_) {
        // the release triggers below still catch the end
      }
    }
    talkHeld = true;
    talk.classList.add("held");
    talkQueue = talkQueue.then(async () => {
      try {
        await talkRequest("down");
        talkPressed = true; // only a press the server took ever gets a release
        setBanner("control", null);
      } catch (error) {
        talkHeld = false;
        talk.classList.remove("held");
        controlFailed("Talk", error, true);
      }
    });
  }

  function releaseTalk() {
    if (!talkHeld) return;
    talkHeld = false;
    talk.classList.remove("held");
    talkQueue = talkQueue.then(async () => {
      if (!talkPressed) return; // the press failed: nothing to release
      talkPressed = false;
      try {
        await talkRequest("up");
      } catch (error) {
        controlFailed("Talk", error, false);
      }
    });
  }

  // The page is going away: send the release now, not behind the queue. If the press
  // is still in flight, the server releases it when this page's event socket closes.
  function releaseNow() {
    if (!talkHeld && !talkPressed) return;
    talkHeld = false;
    talkPressed = false;
    talk.classList.remove("held");
    talkRequest("up").catch(() => {});
  }

  talk.addEventListener("pointerdown", pressTalk);
  for (const trigger of ["pointerup", "pointercancel", "lostpointercapture", "pointerleave"]) {
    talk.addEventListener(trigger, releaseTalk);
  }
  talk.addEventListener("contextmenu", (event) => event.preventDefault());
  talk.addEventListener("keydown", (event) => {
    if ((event.key === " " || event.key === "Enter") && !event.repeat) {
      event.preventDefault();
      pressTalk(event);
    }
  });
  talk.addEventListener("keyup", (event) => {
    if (event.key === " " || event.key === "Enter") releaseTalk();
  });
  talk.addEventListener("blur", releaseTalk);
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") releaseTalk();
  });
  window.addEventListener("pagehide", releaseNow);
  window.addEventListener("blur", releaseTalk);

  $("control-stop").addEventListener("click", () => {
    api("POST", "/api/control/stop")
      .then(() => setBanner("control", null))
      .catch((error) => controlFailed("Stop", error, true));
  });
  $("control-forget").addEventListener("click", () => {
    api("POST", "/api/control/forget")
      .then(() => setBanner("control", null))
      .catch((error) => controlFailed("Forget", error, true));
  });

  // ---------------------------------------------------------------- status bar

  function chip(label, on, title) {
    return el("li", { class: `chip ${on ? "on" : "off"}`, text: label, title });
  }

  // The camera's chip, next to the robot's: hidden unless CAMERA_TOKEN is set.
  const cameraStatus = { enabled: false, connected: false, sensor: "" };
  let cameraChip = null;

  function renderCameraChip() {
    if (cameraChip === null) return;
    const on = cameraStatus.connected;
    cameraChip.hidden = !cameraStatus.enabled;
    cameraChip.className = `chip ${on ? "on" : "off"}`;
    cameraChip.textContent = on
      ? `camera linked${cameraStatus.sensor ? ` (${cameraStatus.sensor})` : ""}`
      : "camera not linked";
  }

  async function loadStatus() {
    try {
      const s = await api("GET", "/api/status");
      const camera = s.camera || {};
      cameraStatus.enabled = camera.enabled === true;
      cameraStatus.connected = camera.connected === true;
      cameraStatus.sensor = typeof camera.sensor === "string" ? camera.sensor : "";
      cameraChip = chip("", false);
      const robot = s.robot || {};
      const robotText = !robot.enabled
        ? "robot off"
        : robot.connected
          ? `robot linked${robot.fw_version ? ` (${robot.fw_version})` : ""}`
          : "robot not linked";
      $("status").replaceChildren(
        chip(`voice: ${s.voice}`, true),
        chip(s.music ? "music on" : "music off", s.music),
        chip(s.notes ? "notes on" : "notes off", s.notes),
        chip(s.computer_control ? "computer control on" : "computer control off", s.computer_control),
        chip(robotText, robot.connected),
        cameraChip,
        chip(`v${s.version}`, true),
      );
      renderCameraChip();
      setBanner("expressions", s.expressions_error || null); // a corrupt expressions file
      if (s.state && eye.online) setState(s.state);
    } catch (_) {
      // offline: the socket's retry brings it back
    }
  }

  // ---------------------------------------------------------------- settings

  const SOURCE_TEXT = {
    dashboard: "set here",
    env: "from .env",
    default: "default",
    invalid: "saved value not usable",
  };

  async function loadSettings() {
    try {
      renderSettings(await api("GET", "/api/settings"));
    } catch (error) {
      setBanner("settings", `Couldn't load the settings: ${error.message}`);
    }
  }

  function settingInput(item) {
    if (item.kind === "switch") {
      return el("input", { type: "checkbox", checked: Boolean(item.value), "aria-label": item.label });
    }
    if (item.kind === "choice") {
      const select = el("select", { "aria-label": item.label });
      for (const choice of item.choices) {
        select.append(el("option", { value: choice, text: choice, selected: choice === item.value }));
      }
      return select;
    }
    const number = item.kind === "int" || item.kind === "float";
    return el("input", {
      type: number ? "number" : "text",
      step: item.kind === "float" ? "0.05" : number ? "1" : undefined,
      value: item.value === null || item.value === undefined ? "" : String(item.value),
      maxLength: 300,
      spellcheck: false,
      "aria-label": item.label,
    });
  }

  function settingValue(item, input) {
    if (item.kind === "switch") return input.checked;
    if (item.kind === "int") return input.value === "" ? "" : Number.parseInt(input.value, 10);
    if (item.kind === "float") return input.value === "" ? "" : Number.parseFloat(input.value);
    return input.value;
  }

  function renderSettings(data) {
    setBanner("settings", data.error);
    const groups = new Map();
    for (const item of data.settings) {
      if (!groups.has(item.group)) groups.set(item.group, []);
      groups.get(item.group).push(item);
    }
    const container = $("settings");
    container.replaceChildren();
    for (const [group, items] of groups) {
      const fieldset = el("fieldset", { class: "panel" }, el("legend", { text: group }));
      for (const item of items) fieldset.append(settingRow(item));
      container.append(fieldset);
    }
  }

  function settingRow(item) {
    const input = settingInput(item);
    // A saved value that no longer works (say, a deleted folder): CARL uses the fallback
    // shown, and says why; fix it or reset it.
    const message = el("span", { class: item.error ? "msg error" : "msg", text: item.error || "" });
    const reset = el("button", {
      type: "button",
      class: "secondary",
      text: "Reset",
      hidden: item.source !== "dashboard" && item.source !== "invalid",
      title: "Back to .env or the default",
    });
    const save = async () => {
      message.textContent = "Saving…";
      message.className = "msg";
      try {
        renderSettings(await api("PUT", "/api/settings", { [item.key]: settingValue(item, input) }));
      } catch (error) {
        const errors = (error.data && error.data.errors) || {};
        message.textContent = errors[item.key] || error.message;
        message.className = "msg error";
      }
    };
    input.addEventListener("change", save);
    reset.addEventListener("click", async () => {
      try {
        renderSettings(await api("DELETE", `/api/settings/${encodeURIComponent(item.key)}`));
      } catch (error) {
        message.textContent = error.message;
        message.className = "msg error";
      }
    });
    return el(
      "div",
      { class: "setting" },
      el("label", { class: "label", text: item.label, title: item.key }),
      input,
      el("span", { class: `source ${item.source}`, text: SOURCE_TEXT[item.source] || item.source }),
      el("span", { class: "applies", text: `applies: ${item.applies}` }),
      reset,
      message,
    );
  }

  // ---------------------------------------------------------------- personality

  const LINE_LABELS = {
    greeting: "Greeting (startup, robot connect)",
    farewell: "Farewell (on Ctrl+C)",
    pondering: "Pondering (a slow reply)",
    task_done: "Task done (sometimes, after an action)",
    error: "Error (no reply possible)",
    refusal: "Refusal",
    forget: "Fresh start (after “forget that”)",
    welcome_back: "Welcome back (after you've been away)",
  };
  const ABOUT_LABELS = {
    name: "Name",
    city: "Town or city",
    region: "Region or state",
    country: "Country (two letters, like GB)",
    notes: "About me",
  };
  let personality = null;

  async function loadPersonality() {
    try {
      renderPersonality(await api("GET", "/api/personality"));
    } catch (error) {
      setBanner("personality", `Couldn't load the personality: ${error.message}`);
    }
  }

  // `saved`: the About field just saved or cleared. Other About fields keep any edits
  // that weren't saved yet, so saving one field never loses another.
  function renderPersonality(data, saved = null) {
    personality = data;
    const unsaved = {};
    for (const input of $("about").querySelectorAll("[data-about]")) {
      const name = input.getAttribute("data-about");
      if (name !== saved && input.value !== input.getAttribute("data-saved")) unsaved[name] = input.value;
    }
    setBanner("personality", data.error);
    const character = $("character");
    character.maxLength = data.limits.character;
    character.value = data.character.value;
    $("character-reset").hidden = !data.character.custom;
    $("character-msg").textContent = data.character.custom ? "custom" : "default";
    $("character-msg").className = "msg";
    updateCount();
    const about = $("about");
    about.replaceChildren();
    for (const [name, label] of Object.entries(ABOUT_LABELS)) {
      about.append(aboutRow(name, label, data.about[name] || "", data.limits.about[name], unsaved[name]));
    }
    const lines = $("lines");
    lines.replaceChildren();
    for (const [name, line] of Object.entries(data.lines)) lines.append(lineRow(name, line, data));
    $("preview").textContent = data.preview;
  }

  function updateCount() {
    if (!personality) return;
    const n = $("character").value.length;
    $("character-count").textContent = `${n} / ${personality.limits.character}`;
  }

  function aboutRow(name, label, value, limit, unsaved) {
    const shown = unsaved === undefined ? value : unsaved;
    const attrs = { value: shown, maxLength: limit, "aria-label": label, "data-about": name, "data-saved": value };
    const input =
      name === "notes"
        ? el("textarea", { rows: 4, spellcheck: true, ...attrs })
        : el("input", { type: "text", spellcheck: false, ...attrs });
    const status = unsaved !== undefined ? "not saved yet" : value ? "" : "not set";
    const message = el("span", { class: "msg", text: status });
    const save = el("button", { type: "button", text: "Save" });
    const reset = el("button", { type: "button", class: "secondary", text: "Clear", hidden: !value });
    save.addEventListener("click", async () => {
      try {
        renderPersonality(await api("PUT", "/api/personality", { about: { [name]: input.value } }), name);
      } catch (error) {
        const errors = (error.data && error.data.errors) || {};
        message.textContent = errors[`about.${name}`] || error.message;
        message.className = "msg error";
      }
    });
    reset.addEventListener("click", async () => {
      try {
        renderPersonality(await api("DELETE", `/api/personality/${encodeURIComponent(`about.${name}`)}`), name);
      } catch (error) {
        message.textContent = error.message;
        message.className = "msg error";
      }
    });
    return el(
      "div",
      { class: `about-field${name === "notes" ? " notes" : ""}` },
      el("label", { class: "label", text: label }),
      input,
      save,
      reset,
      message,
    );
  }

  function lineRow(name, line, data) {
    const text = el("input", {
      type: "text",
      value: line.text,
      maxLength: data.limits.line,
      "aria-label": LINE_LABELS[name] || name,
    });
    const emotion = el("select", { "aria-label": `${name} emotion` });
    for (const e of data.emotions) emotion.append(el("option", { value: e, text: e, selected: e === line.emotion }));
    const message = el("span", { class: "msg", text: line.custom ? "custom" : "" });
    const save = el("button", { type: "button", text: "Save" });
    const reset = el("button", { type: "button", class: "secondary", text: "Reset", hidden: !line.custom });
    save.addEventListener("click", async () => {
      try {
        renderPersonality(
          await api("PUT", "/api/personality", { lines: { [name]: { text: text.value, emotion: emotion.value } } }),
        );
      } catch (error) {
        const errors = (error.data && error.data.errors) || {};
        message.textContent = errors[`lines.${name}`] || error.message;
        message.className = "msg error";
      }
    });
    reset.addEventListener("click", async () => {
      try {
        renderPersonality(await api("DELETE", `/api/personality/${encodeURIComponent(name)}`));
      } catch (error) {
        message.textContent = error.message;
        message.className = "msg error";
      }
    });
    return el(
      "div",
      { class: "line" },
      el("label", { class: "label", text: LINE_LABELS[name] || name }),
      text,
      emotion,
      save,
      reset,
      message,
      el("span", { class: "default", text: `default: ${line.default.text}` }),
    );
  }

  $("character").addEventListener("input", updateCount);
  $("character-save").addEventListener("click", async () => {
    const message = $("character-msg");
    try {
      renderPersonality(await api("PUT", "/api/personality", { character: $("character").value }));
      message.textContent = "saved: applies at the next question";
    } catch (error) {
      const errors = (error.data && error.data.errors) || {};
      message.textContent = errors.character || error.message;
      message.className = "msg error";
    }
  });
  $("character-reset").addEventListener("click", async () => {
    try {
      renderPersonality(await api("DELETE", "/api/personality/character"));
    } catch (error) {
      $("character-msg").textContent = error.message;
      $("character-msg").className = "msg error";
    }
  });

  // ---------------------------------------------------------------- apps and websites

  // Working copies, edited on the page until saved. App titles come from Windows and
  // bookmark names from the user: all of it is shown as text only.
  const apps = { chosen: [], found: null, dirty: false, limits: { apps: 50, names: 3, name: 40 } };
  const sites = { list: [], dirty: false, limits: { bookmarks: 50, name: 40, url: 500 } };

  async function loadApps() {
    try {
      const [appsView, sitesView] = await Promise.all([api("GET", "/api/apps"), api("GET", "/api/bookmarks")]);
      setBanner("apps", appsView.error);
      if (!apps.dirty) setChosen(appsView);
      else apps.limits = appsView.limits;
      if (!sites.dirty) setSites(sitesView);
    } catch (error) {
      setBanner("apps", `Couldn't load the apps: ${error.message}`);
    }
    if (skills.busy === null) loadSkills();
    if (!builder.inFlight) loadBuilder();
  }

  function setChosen(view) {
    setBanner("apps", view.error);
    apps.limits = view.limits;
    apps.chosen = view.apps.map((a) => ({ app_id: a.app_id, title: a.title, names: a.names.join(", "), error: "" }));
    apps.dirty = false;
    renderChosen();
    renderFound();
  }

  function setSites(view) {
    setBanner("apps", view.error);
    sites.limits = view.limits;
    sites.list = view.bookmarks.map((b) => ({ name: b.name, url: b.url, error: "" }));
    sites.dirty = false;
    renderSites();
  }

  // A first spoken name from an app's title: lowercase, only the allowed characters.
  function spokenName(title) {
    const name = title
      .toLowerCase()
      .replace(/[^\p{L}0-9 \-'.]+/gu, " ")
      .replace(/\s+/g, " ")
      .trim();
    return name.slice(0, apps.limits.name).trim();
  }

  function splitNames(text) {
    return text
      .split(",")
      .map((n) => n.trim())
      .filter(Boolean);
  }

  function appsChanged() {
    apps.dirty = true;
    $("apps-msg").textContent = "not saved yet";
    $("apps-msg").className = "msg";
  }

  function renderChosen() {
    const list = $("apps-chosen");
    list.replaceChildren();
    apps.chosen.forEach((app) => {
      const names = el("input", {
        type: "text",
        value: app.names,
        spellcheck: false,
        maxLength: (apps.limits.name + 2) * apps.limits.names,
        "aria-label": `Spoken names for ${app.title}`,
      });
      names.addEventListener("input", () => {
        app.names = names.value;
        appsChanged();
      });
      const remove = el("button", { type: "button", class: "secondary", text: "Remove" });
      remove.addEventListener("click", () => {
        apps.chosen = apps.chosen.filter((a) => a !== app);
        appsChanged();
        renderChosen();
        renderFound();
      });
      list.append(
        el(
          "li",
          { class: "app" },
          el("span", { class: "label", text: app.title, title: app.app_id }),
          names,
          remove,
          el("span", { class: app.error ? "msg error" : "msg", text: app.error }),
        ),
      );
    });
    $("apps-empty").hidden = apps.chosen.length > 0;
    $("apps-count").textContent = `${apps.chosen.length} / ${apps.limits.apps}`;
  }

  function renderFound() {
    const list = $("apps-found");
    if (apps.found === null) return;
    const filter = $("apps-filter").value.trim().toLowerCase();
    const ticked = new Set(apps.chosen.map((a) => a.app_id));
    list.replaceChildren();
    for (const app of apps.found) {
      if (filter && !app.name.toLowerCase().includes(filter)) continue;
      const box = el("input", { type: "checkbox", checked: ticked.has(app.app_id), "aria-label": app.name });
      box.addEventListener("change", () => {
        if (box.checked) {
          if (apps.chosen.length >= apps.limits.apps) {
            box.checked = false;
            $("apps-msg").textContent = `At most ${apps.limits.apps} apps.`;
            $("apps-msg").className = "msg error";
            return;
          }
          apps.chosen.push({ app_id: app.app_id, title: app.name, names: spokenName(app.name), error: "" });
        } else {
          apps.chosen = apps.chosen.filter((a) => a.app_id !== app.app_id);
        }
        appsChanged();
        renderChosen();
      });
      list.append(el("li", { class: "found-app" }, el("label", {}, box, el("span", { text: app.name }))));
    }
  }

  $("apps-find").addEventListener("click", async () => {
    const message = $("apps-find-msg");
    const button = $("apps-find");
    message.textContent = "Asking Windows…";
    message.className = "msg";
    button.disabled = true;
    try {
      apps.found = (await api("GET", "/api/apps/available")).apps;
      message.textContent = `${apps.found.length} apps found. Tick the ones CARL may open.`;
      $("apps-filter").hidden = false;
      $("apps-found").hidden = false;
      renderFound();
    } catch (error) {
      message.textContent = error.message;
      message.className = "msg error";
    } finally {
      button.disabled = false;
    }
  });
  $("apps-filter").addEventListener("input", renderFound);

  $("apps-save").addEventListener("click", async () => {
    const message = $("apps-msg");
    for (const app of apps.chosen) app.error = "";
    try {
      const body = { apps: apps.chosen.map((a) => ({ app_id: a.app_id, names: splitNames(a.names) })) };
      setChosen(await api("PUT", "/api/apps", body));
      message.textContent = "saved: applies at the next question";
      message.className = "msg";
    } catch (error) {
      const errors = (error.data && error.data.errors) || {};
      apps.chosen.forEach((app, i) => {
        app.error = errors[`apps.${i}`] || "";
      });
      renderChosen();
      message.textContent = errors.apps || (error.data && error.data.errors ? "Not saved: see above." : error.message);
      message.className = "msg error";
    }
  });

  function sitesChanged() {
    sites.dirty = true;
    $("bookmarks-msg").textContent = "not saved yet";
    $("bookmarks-msg").className = "msg";
  }

  function renderSites() {
    const list = $("bookmarks");
    list.replaceChildren();
    sites.list.forEach((site) => {
      const name = el("input", {
        type: "text",
        value: site.name,
        placeholder: "spoken name",
        spellcheck: false,
        maxLength: sites.limits.name,
        "aria-label": "Spoken name",
      });
      const url = el("input", {
        type: "text",
        value: site.url,
        placeholder: "https://…",
        spellcheck: false,
        maxLength: sites.limits.url,
        "aria-label": "Address",
      });
      name.addEventListener("input", () => {
        site.name = name.value;
        sitesChanged();
      });
      url.addEventListener("input", () => {
        site.url = url.value;
        sitesChanged();
      });
      const remove = el("button", { type: "button", class: "secondary", text: "Remove" });
      remove.addEventListener("click", () => {
        sites.list = sites.list.filter((s) => s !== site);
        sitesChanged();
        renderSites();
      });
      list.append(
        el(
          "li",
          { class: "site" },
          name,
          url,
          remove,
          el("span", { class: site.error ? "msg error" : "msg", text: site.error }),
        ),
      );
    });
    $("bookmarks-empty").hidden = sites.list.length > 0;
    $("bookmarks-count").textContent = `${sites.list.length} / ${sites.limits.bookmarks}`;
    $("bookmark-add").disabled = sites.list.length >= sites.limits.bookmarks;
  }

  $("bookmark-add").addEventListener("click", () => {
    sites.list.push({ name: "", url: "", error: "" });
    sitesChanged();
    renderSites();
    const inputs = $("bookmarks").querySelectorAll("input");
    if (inputs.length >= 2) inputs[inputs.length - 2].focus();
  });

  $("bookmarks-save").addEventListener("click", async () => {
    const message = $("bookmarks-msg");
    for (const site of sites.list) site.error = "";
    try {
      const body = { bookmarks: sites.list.map((s) => ({ name: s.name, url: s.url.trim() })) };
      setSites(await api("PUT", "/api/bookmarks", body));
      message.textContent = "saved: applies at the next question";
      message.className = "msg";
    } catch (error) {
      const errors = (error.data && error.data.errors) || {};
      sites.list.forEach((site, i) => {
        site.error = errors[`bookmarks.${i}`] || "";
      });
      renderSites();
      message.textContent =
        errors.bookmarks || (error.data && error.data.errors ? "Not saved: see above." : error.message);
      message.className = "msg error";
    }
  });

  // ---------------------------------------------------------------- skills

  // The user's own scripts in SKILLS_DIR. Names, descriptions, errors and a failed
  // setup's output are shown as text only.
  const SKILL_STATUS = {
    available: "available",
    approved: "on",
    changed: "changed: re-approve",
    invalid: "invalid",
  };
  const skills = { view: null, busy: null, results: new Map() };

  async function loadSkills() {
    const message = $("skills-msg");
    try {
      renderSkills(await api("GET", "/api/skills"));
      if (message.classList.contains("error")) {
        message.textContent = "";
        message.className = "msg";
      }
    } catch (error) {
      message.textContent = `Couldn't load the skills: ${error.message}`;
      message.className = "msg error";
    }
  }

  function renderSkills(view) {
    skills.view = view;
    setBanner("skills", view.error);
    const note = $("skills-note");
    note.textContent = !view.enabled
      ? "Skills are off. Set SKILLS_DIR on the Settings tab."
      : !view.uv_found
        ? "uv wasn't found on PATH, so skills can't be set up or run. Install uv and restart CARL."
        : "";
    note.hidden = !note.textContent;
    const list = $("skills");
    list.replaceChildren(...view.skills.map((skill) => skillRow(skill, view)));
    $("skills-empty").hidden = view.skills.length > 0 || !view.enabled;
    const on = view.skills.filter((s) => s.status === "approved").length;
    $("skills-count").textContent = view.enabled ? `${on} on / at most ${view.limits.approved}` : "";
  }

  function skillInputs(skill) {
    const parts = skill.choices.map(
      (c) => `${c.name}: ${c.options.join(" | ")}${c.default === null ? " (required)" : ` (default ${c.default})`}`,
    );
    if (skill.text) {
      parts.push(
        `text: ${skill.text.description} (up to ${skill.text.max_length} characters${skill.text.required ? ", required" : ""})`,
      );
    }
    return parts.join(" · ");
  }

  function skillRow(skill, view) {
    const canSetUp = view.enabled && view.uv_found && skill.status !== "invalid";
    const busy = skills.busy === skill.slug;
    const box = el("input", {
      type: "checkbox",
      checked: skill.status === "approved",
      disabled: !canSetUp || skills.busy !== null,
      "aria-label": `Let CARL run ${skill.name || skill.slug}`,
    });
    const result = skills.results.get(skill.slug) || { message: "", error: false, output: "" };
    const message = el("span", {
      class: result.error ? "msg error" : "msg",
      text: busy ? "Setting up…" : result.message,
    });
    const output = el("pre", { class: "preview skill-output", text: result.output, hidden: !result.output });
    box.addEventListener("change", () => (box.checked ? approveSkill(skill) : disableSkill(skill)));
    const off = el("button", {
      type: "button",
      class: "secondary",
      text: "Turn off",
      hidden: skill.status !== "changed",
      disabled: skills.busy !== null,
    });
    off.addEventListener("click", () => disableSkill(skill));
    // A recipe skill (made by the skill builder) can be changed there: its files go back
    // into the builder's draft, and the new version needs Install again.
    let change = null;
    if (skill.recipe) {
      change = el("button", {
        type: "button",
        class: "secondary",
        text: "Change",
        disabled: builderLocked() || skills.busy !== null,
        title: "Change it in Build a skill",
      });
      change.addEventListener("click", () => changeSkill(skill));
    }
    const head = el(
      "div",
      { class: "skill-head" },
      box,
      el("span", { class: "label", text: skill.name || skill.slug }),
      el("code", { class: "slug", text: skill.slug }),
      el("span", { class: `badge ${skill.status}`, text: SKILL_STATUS[skill.status] || skill.status }),
      skill.recipe ? el("span", { class: "badge recipe", text: "recipe" }) : null,
      skill.needs_yes ? el("span", { class: "badge asks", text: "asks first" }) : null,
      el("span", { class: "skill-actions" }, off, change),
    );
    const details = el("div", { class: "skill-details" });
    if (skill.recipe && Array.isArray(skill.sites) && skill.sites.length) {
      details.append(el("p", { class: "skill-meta", text: `Reaches: ${skill.sites.join(", ")}` }));
    }
    if (skill.description) details.append(el("p", { class: "skill-description", text: skill.description }));
    if (skill.spoken_names.length) {
      details.append(el("p", { class: "skill-meta", text: `Spoken names: ${skill.spoken_names.join(", ")}` }));
    }
    const inputs = skillInputs(skill);
    if (inputs) details.append(el("p", { class: "skill-meta", text: `Inputs: ${inputs}` }));
    if (skill.errors.length) {
      details.append(
        el("ul", { class: "skill-errors" }, ...skill.errors.map((e) => el("li", { text: `${e.field}: ${e.reason}` }))),
      );
    }
    return el("li", { class: `skill ${skill.status}` }, head, details, message, output);
  }

  async function approveSkill(skill) {
    skills.busy = skill.slug;
    skills.results.delete(skill.slug);
    renderSkills(skills.view);
    try {
      const view = await api("POST", `/api/skills/${encodeURIComponent(skill.slug)}/approve`, {});
      skills.results.set(skill.slug, { message: "on: CARL can use it from the next question", error: false, output: "" });
      skills.busy = null;
      renderSkills(view);
    } catch (error) {
      const output = (error.data && error.data.output) || "";
      skills.results.set(skill.slug, { message: error.message, error: true, output });
      skills.busy = null;
      await loadSkills();
    }
  }

  async function disableSkill(skill) {
    skills.results.delete(skill.slug);
    try {
      const view = await api("POST", `/api/skills/${encodeURIComponent(skill.slug)}/disable`, {});
      skills.results.set(skill.slug, { message: "turned off", error: false, output: "" });
      renderSkills(view);
    } catch (error) {
      skills.results.set(skill.slug, { message: error.message, error: true, output: "" });
      await loadSkills();
    }
  }

  $("skills-refresh").addEventListener("click", () => {
    skills.results.clear();
    $("skills-msg").textContent = "";
    $("skills-msg").className = "msg";
    loadSkills();
  });

  // ---------------------------------------------------------------- build a skill

  // A chat with the smart model that writes a look-up-only skill, then a card the server
  // builds from the checked manifest. Everything in it (the chat, the card's text, a
  // try's output, page titles) is untrusted text: shown with textContent only, sites as
  // plain text, never links. A key typed here is sent once and never shown again.
  const CANT = "Can't: send anything, see your files or run programs.";
  const builder = {
    view: null, // the last GET /api/builder
    loadError: "",
    inFlight: false, // a request from this page is running
    pending: "", // the message being sent, shown until the chat comes back
    progress: "", // the latest progress line from the event socket
    local: null, // { text, error }: this page's own note (an error, Install's answer)
    tryValues: { slug: null, values: {} }, // the Try inputs, kept across re-renders
  };

  // Every builder button waits while any builder request runs (here or in another tab).
  function builderBusy() {
    const view = builder.view;
    return builder.inFlight || !view || Boolean(view.busy);
  }

  // Talking to the model, trying and installing also need the builder to be available.
  // Start over and saving a key don't (the server allows them either way).
  function builderLocked() {
    return builderBusy() || !builder.view.available;
  }

  async function loadBuilder() {
    try {
      builder.view = await api("GET", "/api/builder");
      builder.loadError = "";
    } catch (error) {
      builder.view = null;
      builder.loadError = error.message;
    }
    renderBuilder();
  }

  function builderEvent(event) {
    if (event.done) {
      builder.progress = "";
      // Only once the Apps tab has loaded them (the socket also replays old events).
      if (builder.view !== null && !builder.inFlight) loadBuilder();
      if (skills.view !== null && skills.busy === null) loadSkills();
    } else if (typeof event.text === "string") {
      builder.progress = event.text;
      if (!builder.inFlight && builder.view !== null && !builder.view.busy) {
        // Another tab started something: lock the buttons until its "done" refreshes.
        builder.view.busy = true;
        renderBuilder();
      } else {
        renderStatus();
      }
    }
  }

  // A 403 means the page is stale (CARL restarted with a new token): reload it to get the
  // new one. Only after the user pressed a button, so it can't loop.
  function builderFailed(error) {
    if (error.status === 403) {
      location.reload();
      return;
    }
    builder.local = { text: error.message, error: true };
  }

  // One POST; `info` turns a success into this page's note: a string, { text, error } or
  // null for none. `locked` says whether it may start. Returns the answer, or null after a
  // failure (shown as a note).
  async function builderRequest(path, body, info, locked = builderLocked) {
    if (locked()) return null;
    builder.inFlight = true;
    builder.progress = "";
    builder.local = null;
    renderBuilder();
    let result = null;
    try {
      result = await api("POST", path, body);
      const note = info ? info(result) : null;
      if (typeof note === "string" && note) builder.local = { text: note, error: false };
      else if (note && note.text) builder.local = note;
    } catch (error) {
      builderFailed(error);
    } finally {
      builder.inFlight = false;
      builder.pending = "";
      builder.progress = "";
    }
    await loadBuilder();
    if (skills.view !== null && skills.busy === null) loadSkills();
    return result;
  }

  function chatLine(entry) {
    const who = entry.role === "user" ? "you" : entry.role === "assistant" ? "carl" : "note";
    return el(
      "li",
      { class: `msg ${who}` },
      el("span", { class: "who", text: who === "you" ? "You" : who === "carl" ? "CARL" : "" }),
      el("span", { class: "text", text: entry.text }),
    );
  }

  function costText(usd) {
    const cents = Number(usd) * 100;
    if (!Number.isFinite(cents) || cents <= 0) return "nothing spent yet";
    if (cents < 1) return "under 1¢ so far";
    if (cents >= 100) return `about $${(cents / 100).toFixed(2)} so far`;
    return `about ${Math.round(cents)}¢ so far`;
  }

  // The one live region: "Working…" with the latest progress line while busy, else this
  // page's last note (an error, or Install's answer). The chat itself isn't announced.
  function renderStatus() {
    const status = $("builder-status");
    const busy = builder.inFlight || Boolean(builder.view && builder.view.busy);
    if (busy) {
      status.textContent = `Working…${builder.progress ? ` ${builder.progress}` : ""}`;
      status.className = "builder-status working";
    } else if (builder.local) {
      status.textContent = builder.local.text;
      status.className = `builder-status ${builder.local.error ? "error" : "info"}`;
    } else {
      status.textContent = "";
      status.className = "builder-status"; // empty, but kept in the page: a live region
    }
  }

  function renderBuilder() {
    const view = builder.view;
    const available = Boolean(view && view.available);
    const locked = builderLocked();
    const reason = $("builder-reason");
    reason.textContent = !view
      ? builder.loadError
      : available
        ? ""
        : view.reason || "The skill builder isn't available.";
    reason.hidden = !reason.textContent;

    const chat = $("builder-chat");
    const lines = (view ? view.chat : []).map(chatLine);
    if (builder.pending) {
      const line = chatLine({ role: "user", text: builder.pending });
      line.classList.add("pending");
      lines.push(line);
    }
    chat.replaceChildren(...lines);
    chat.scrollTop = chat.scrollHeight;
    $("builder-chat-empty").hidden = lines.length > 0;
    renderStatus();

    const turnsLeft = view ? view.turns_left : 0;
    $("builder-text").disabled = locked || turnsLeft <= 0;
    $("builder-send").disabled = locked || turnsLeft <= 0;
    const discard = $("builder-discard");
    discard.disabled = builderBusy() || !(view.draft || view.chat.length);
    if (discard.disabled) resetDiscard();

    const usage = [];
    if (view) {
      if (view.changing) usage.push(`changing ${view.changing}`);
      else if (view.draft) usage.push(`draft ${view.draft}`);
      usage.push(turnsLeft > 0 ? `${turnsLeft} messages left` : "no messages left: Start over");
      usage.push(costText(view.usage && view.usage.cost_usd));
    }
    $("builder-usage").textContent = usage.join(" · ");

    renderCard(view ? view.card : null, locked);
    if (skills.view !== null) renderSkills(skills.view); // the Change buttons follow the lock
  }

  function fact(label, text) {
    return el("p", { class: "card-fact" }, el("span", { class: "card-label", text: label }), ` ${text}`);
  }

  function renderCard(card, locked) {
    const box = $("builder-card");
    if (!card) {
      box.hidden = true;
      box.replaceChildren();
      return;
    }
    box.hidden = false;
    const parts = [el("h3", { class: "card-name", text: card.name || card.slug })];
    if (!card.valid) {
      parts.push(
        el("p", { class: "card-label", text: "Problems:" }),
        el("ul", { class: "skill-errors" }, ...(card.problems || []).map((p) => el("li", { text: p }))),
        el("p", { class: "hint", text: "Tell the builder what's wrong, or press Start over." }),
      );
      box.replaceChildren(...parts);
      return;
    }
    parts.push(
      fact("You say:", card.spoken_names.join(", ")),
      fact("What it does:", card.description),
      fact("Reaches:", card.sites.join(", ")),
    );
    // What the recipe does, in plain lines from the server: text only, one per line.
    const summary = Array.isArray(card.summary) ? card.summary : [];
    if (summary.length) {
      parts.push(
        el("p", { class: "card-label", text: "How it works:" }),
        el("ul", { class: "card-summary" }, ...summary.map((line) => el("li", { text: line }))),
      );
    }
    parts.push(el("p", { class: "card-fact cant", text: CANT }));
    if (card.text_note) parts.push(el("p", { class: "card-fact", text: card.text_note }));
    for (const key of card.keys) parts.push(keyRow(key, builderBusy()));
    parts.push(tryInputs(card, locked));
    if (card.last_try) parts.push(lastTry(card.last_try));
    box.replaceChildren(...parts);
  }

  // A write-only key box: the value is sent once and never comes back; the page only
  // knows "key saved" or "no key yet". A text box masked by CSS rather than a password
  // box, and marked for password managers to leave alone: they'd offer to save it, or
  // fill in the user's own password.
  function keyRow(key, locked) {
    const input = el("input", {
      type: "text",
      class: "key-input",
      autocomplete: "off",
      autocapitalize: "off",
      maxLength: 200,
      spellcheck: false,
      placeholder: "paste the key",
      "aria-label": `Key ${key.name}`,
    });
    for (const [name, value] of [
      ["data-lpignore", "true"],
      ["data-1p-ignore", ""],
      ["data-bwignore", ""],
      ["data-form-type", "other"],
    ]) {
      input.setAttribute(name, value);
    }
    const save = el("button", { type: "button", text: "Save", disabled: locked });
    const status = el("span", {
      class: key.saved ? "key-status saved" : "key-status",
      text: key.saved ? "key saved" : "no key yet",
    });
    const send = () => {
      const value = input.value;
      input.value = ""; // cleared at once: the key never stays on the page
      if (!value.trim()) {
        builder.local = { text: "Paste the key first.", error: true };
        renderBuilder();
        return;
      }
      const saved = () => `Saved the key ${key.name}.`;
      builderRequest("/api/builder/key", { name: key.name, value }, saved, builderBusy);
    };
    save.addEventListener("click", send);
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        if (!save.disabled) send();
      }
    });
    return el(
      "div",
      { class: "builder-key" },
      el("p", { class: "card-fact" }, el("span", { class: "card-label", text: key.name }), ` goes to ${key.site}`),
      el("p", { class: "skill-meta", text: key.where }),
      el("div", { class: "row" }, input, save, status),
    );
  }

  function tryInputs(card, locked) {
    if (builder.tryValues.slug !== card.slug) builder.tryValues = { slug: card.slug, values: {} };
    const values = builder.tryValues.values;
    const examples = card.example_inputs || {};
    const fields = el("div", { class: "builder-inputs" });
    card.inputs.choices.forEach((choice, i) => {
      const options = choice.options;
      const pick = [values[choice.name], examples[choice.name], choice.default, options[0]].find((v) =>
        options.includes(v),
      );
      values[choice.name] = pick;
      const id = `builder-try-${i}`;
      const select = el("select", { id, disabled: locked });
      for (const option of options) {
        select.append(el("option", { value: option, text: option, selected: option === pick }));
      }
      select.addEventListener("change", () => {
        values[choice.name] = select.value;
      });
      const label = el("label", { class: "label", htmlFor: id, text: choice.name, title: choice.description });
      fields.append(label, select);
    });
    const spec = card.inputs.text;
    if (spec) {
      if (typeof values.text !== "string") values.text = typeof examples.text === "string" ? examples.text : "";
      const text = el("input", {
        type: "text",
        id: "builder-try-text",
        value: values.text,
        maxLength: spec.max_length,
        spellcheck: true,
        placeholder: spec.description,
        disabled: locked,
      });
      text.addEventListener("input", () => {
        values.text = text.value;
      });
      fields.append(el("label", { class: "label", htmlFor: "builder-try-text", text: "text" }), text);
    }
    const tryButton = el("button", { type: "button", text: "Try it", disabled: locked });
    tryButton.addEventListener("click", () => {
      const inputs = {};
      for (const choice of card.inputs.choices) inputs[choice.name] = values[choice.name];
      if (spec) inputs.text = values.text || "";
      // A run that failed comes back as the result (shown on the card); `error` is why
      // it couldn't run at all.
      builderRequest("/api/builder/try", { inputs }, (r) => (r && r.error ? { text: r.error, error: true } : null));
    });
    // Install is the approval: only after a Try that worked, with nothing changed since.
    const install = el("button", {
      type: "button",
      text: builder.view && builder.view.changing ? "Install the new version" : "Install",
      disabled: locked || !card.tried,
    });
    install.addEventListener("click", () => {
      builderRequest("/api/builder/install", {}, (r) => (r && r.message) || "Installed.");
    });
    const hint = el("span", { class: "try-hint", text: card.tried ? "" : "Press Try it first" });
    return el(
      "div",
      { class: "builder-try" },
      el("h3", { text: "Try it" }),
      fields,
      el("div", { class: "row" }, tryButton, install, hint),
    );
  }

  function lastTry(last) {
    if (!last.ok) {
      const why = el("p", { class: "card-fact", text: `It didn't work: ${last.summary}` });
      return el("div", { class: "builder-result failed" }, why);
    }
    const result = el(
      "div",
      { class: "builder-result" },
      el("p", { class: "card-label", text: "Result:" }),
      el("pre", { class: "preview", text: last.text }),
    );
    if (Array.isArray(last.pages) && last.pages.length) {
      result.append(
        el("p", { class: "card-label", text: "Pages:" }),
        el("ul", { class: "builder-pages" }, ...last.pages.map((title) => el("li", { text: title }))),
      );
    }
    return result;
  }

  function sendBuilder() {
    const box = $("builder-text");
    const text = box.value.trim();
    if (!text || builderLocked()) return;
    builder.pending = text;
    box.value = "";
    builderRequest("/api/builder/message", { text }, null).then((r) => {
      if (r === null && !$("builder-text").value) $("builder-text").value = text; // keep it to retry
    });
  }

  async function changeSkill(skill) {
    $("builder").scrollIntoView({ behavior: "smooth", block: "start" });
    const result = await builderRequest("/api/builder/change", { slug: skill.slug }, (r) => r && r.message);
    if (result) $("builder-text").focus();
  }

  $("builder-send").addEventListener("click", sendBuilder);
  $("builder-text").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      sendBuilder();
    }
  });

  // Start over throws the draft away: a second press within 5 s confirms it (no dialog).
  const discardButton = $("builder-discard");
  let discardTimer = null;
  function resetDiscard() {
    if (discardTimer !== null) clearTimeout(discardTimer);
    discardTimer = null;
    discardButton.textContent = "Start over";
    discardButton.classList.remove("confirm");
  }
  discardButton.addEventListener("click", () => {
    if (discardTimer === null) {
      discardButton.textContent = "Sure? Throw the draft away";
      discardButton.classList.add("confirm");
      discardTimer = setTimeout(resetDiscard, 5000);
      return;
    }
    resetDiscard();
    builderRequest("/api/builder/discard", {}, (r) => (r && r.message) || null, builderBusy);
  });
  discardButton.addEventListener("blur", resetDiscard);

  // ---------------------------------------------------------------- the eyes tab

  // The expression library: each expression's look, drawn by eyes.js with the firmware's
  // maths, edited here and saved as a whole library (one PUT). Unsaved edits stay per
  // expression, in memory only, until Save or Revert (switching expressions or tabs keeps
  // them). Names are lowercase letters; hints are the user's text, shown as text only.
  // The pure parts (the merge, the error routing, the preview queue) are in eyes_tab.js.
  const { clone, canon, isDirty, routeErrors, mergeItems, mergeHead, createPreview } = CarlEyesTab;
  const NAME_RULE = /^[a-z]{2,20}$/; // expressions._NAME
  const REQUEST_MS = 5000; // a preview or a stop that takes longer is given up
  const KINDS = ["shape", "thinking", "surprised", "excited"];
  const KIND_LABELS = {
    shape: "Shape",
    thinking: "Thinking (spinning rings)",
    surprised: "Surprised (rays)",
    excited: "Excited (a sparkle)",
  };
  const PARAM_LABELS = {
    upper: "Upper lid",
    lower: "Lower lid",
    radius: "Size",
    thickness: "Line width",
    gaze_x: "Look across",
    gaze_y: "Look up or down",
    tilt: "Tilt",
    fill: "Fill",
    cut: "Cut",
    cut_x: "Cut across",
    cut_y: "Cut up or down",
  };
  const DETAIL_LABELS = { thinking: "Gap", surprised: "Ray length", excited: "Pinch" };
  const EYE_STATES = ["idle", "listening", "thinking", "asleep"];

  // items: { key, saved (the saved entry, or null for one added here), base (what Revert
  // goes back to), draft (the working copy), stash (the last shape, while an animation) }.
  // A saved entry's key is its saved name; an added one's is "new:N" until it's saved.
  const ex = {
    view: null, // the last GET /api/expressions
    items: [],
    selected: null,
    added: 0,
    busy: false, // a save, reset, delete or states change from this page is running
    fields: new Map(), // an error's field ("left radius", "hint") -> its message
    thumbs: new Map(), // key -> { left, right, dot, name }
    editor: null, // the big eyes' Animator, while the tab shows
    thumb: null, // the selected thumbnail's Animator; the others are still frames
    deleteTimer: null,
  };
  // Show on robot: previews and stops in order, at most 10 previews a second.
  const preview = createPreview({
    api,
    now: () => performance.now(),
    setTimeout: (fn, ms) => setTimeout(fn, ms),
    clearTimeout: (id) => clearTimeout(id),
    timeout: () => (typeof AbortSignal.timeout === "function" ? { signal: AbortSignal.timeout(REQUEST_MS) } : {}),
    look: () => {
      const item = selectedItem();
      return item ? clone(item.draft.look) : null;
    },
    onOk: previewOk,
    onError: previewFailed,
  });

  // The head's poses (one per state in view.head_states): saved, base (what Revert goes
  // back to) and draft, from mergeHead; `active` is the state last edited, the one Move
  // on robot sends.
  const hd = {
    saved: null,
    base: null,
    draft: null,
    active: "idle",
    busy: false, // a head save or reset from this page is running
    fields: new Map(), // an error's field ("thinking pan") -> its message
    inputs: new Map(), // "thinking pan" -> { state, field, slider, box }
    shape: null, // the states and ranges the rows were built for
  };
  // Move on robot: the same queue as Show on robot, with the pose endpoints.
  const headPreview = createPreview({
    api,
    now: () => performance.now(),
    setTimeout: (fn, ms) => setTimeout(fn, ms),
    clearTimeout: (id) => clearTimeout(id),
    timeout: () => (typeof AbortSignal.timeout === "function" ? { signal: AbortSignal.timeout(REQUEST_MS) } : {}),
    path: "/api/expressions/pose-preview",
    stopPath: "/api/expressions/pose-preview/stop",
    key: "pose",
    value: () => (hd.draft && hd.draft[hd.active] ? clone(hd.draft[hd.active]) : null),
    onOk: headPreviewOk,
    onError: headPreviewFailed,
  });

  function newKey() {
    ex.added += 1;
    return `new:${ex.added}`;
  }

  function exItem(key) {
    return ex.items.find((item) => item.key === key) || null;
  }

  function selectedItem() {
    return exItem(ex.selected);
  }

  function isBuiltin(item) {
    return Boolean(ex.view && item.saved && ex.view.builtins.includes(item.saved.name));
  }

  function eyesShown() {
    return currentTab === "eyes" && !document.hidden;
  }

  async function loadEyes() {
    if (!ex.editor) ex.editor = new CarlEyes.Animator($("eyes-edit-left"), $("eyes-edit-right"));
    if (ex.view) renderEyes(); // what we have, while the GET runs
    try {
      setEyesView(await api("GET", "/api/expressions"));
      setBanner("eyes", null);
    } catch (error) {
      setBanner("eyes", `Couldn't load the expressions: ${error.message}`);
    }
  }

  // Leaving the tab: the preview stops; the edits stay in memory.
  function leaveEyes() {
    previewOff("", true);
    headPreviewOff("", true);
    if (ex.editor) ex.editor.stop();
    if (ex.thumb) ex.thumb.stop();
    ex.editor = null;
    ex.thumb = null;
  }

  // A fresh view from the server, keeping this page's unsaved edits (mergeItems).
  function setEyesView(view) {
    ex.view = view;
    setBanner("expressions", view.error || null);
    const selected = selectedItem();
    ex.items = mergeItems(ex.items, view.library.expressions, newKey);
    if (selected && ex.items.includes(selected)) ex.selected = selected.key; // re-keyed
    if (!selectedItem()) ex.selected = ex.items.length ? ex.items[0].key : null;
    const head = mergeHead(hd.draft ? hd : null, view.library.head);
    hd.saved = head.saved;
    hd.base = head.base;
    hd.draft = head.draft;
    renderEyes();
  }

  function renderEyes() {
    const view = ex.view;
    if (!view) return;
    renderExpressionList();
    renderStates();
    renderEditor();
    $("eyes-count").textContent = `${ex.items.length} / ${view.limit}`;
    $("eyes-add").disabled = ex.items.length >= view.limit;
    const invalid = Array.isArray(view.invalid) ? view.invalid : [];
    const note = $("eyes-note");
    note.textContent = invalid.length
      ? `Skipped from the saved file, so the default is used: ${invalid
          .map((i) => i.errors.join(" "))
          .join(" ")}`
      : "";
    note.hidden = !note.textContent;
    renderRobotSwitch();
    renderHead();
  }

  function renderRobotSwitch() {
    const robot = $("eyes-robot");
    const able = Boolean(ex.view && ex.view.robot_looks);
    robot.disabled = !able;
    robot.checked = preview.on;
    $("eyes-robot-label").title = able ? "Show the edits on the robot's eyes while CARL is idle" : "";
    const msg = $("eyes-robot-msg");
    if (!able) {
      if (preview.on) previewOff("Preview ended: the robot isn't connected.", false);
      else if (!msg.textContent || msg.dataset.robot === "none") {
        setPreviewMsg("Connect the robot (with firmware that takes looks) to show it there.", false, "none");
      }
    } else if (msg.dataset.robot === "none") {
      setPreviewMsg("", false);
    }
  }

  function drawStill(thumb, look) {
    CarlEyes.drawLook(thumb.left.getContext("2d"), look, 0, 1000);
    CarlEyes.drawLook(thumb.right.getContext("2d"), look, 1, 1000);
  }

  // Every row gets a still frame, except the selected one: its own Animator moves it.
  function renderExpressionList() {
    if (ex.thumb) ex.thumb.stop();
    ex.thumb = null;
    ex.thumbs.clear();
    const rows = ex.items.map((item) => {
      const left = el("canvas", { class: "eye thumb", width: 64, height: 64 });
      const right = el("canvas", { class: "eye thumb", width: 64, height: 64 });
      const name = el("span", { class: "expr-name", text: item.draft.name || "(no name)" });
      const dot = el("span", { class: "dot", text: "●", title: "Not saved yet", hidden: !isDirty(item) });
      const tags = el("span", { class: "expr-tags", text: item.draft.usable ? "" : "states only" });
      const button = el(
        "button",
        {
          type: "button",
          class: "expr",
          "aria-pressed": String(item.key === ex.selected),
          on: { click: () => selectExpression(item.key) },
        },
        el("span", { class: "thumbs" }, left, right),
        name,
        dot,
        tags,
      );
      const thumb = { left, right, dot, name };
      ex.thumbs.set(item.key, thumb);
      return el("li", {}, button);
    });
    $("eyes-list").replaceChildren(...rows);
    for (const item of ex.items) {
      const thumb = ex.thumbs.get(item.key);
      if (item.key === ex.selected && eyesShown()) {
        ex.thumb = new CarlEyes.Animator(thumb.left, thumb.right);
        ex.thumb.set(item.draft.look);
      } else {
        drawStill(thumb, item.draft.look);
      }
    }
  }

  function renderStates() {
    const lib = ex.view.library;
    for (const state of EYE_STATES) {
      const select = $(`eyes-state-${state}`);
      select.replaceChildren(
        ...lib.expressions.map((e) => el("option", { value: e.name, text: e.name, selected: e.name === lib.states[state] })),
      );
      select.disabled = ex.busy;
    }
  }

  function selectExpression(key) {
    if (key === ex.selected) return;
    ex.selected = key;
    resetDelete();
    clearEyesMessages();
    renderExpressionList();
    renderEditor();
    queuePreview();
  }

  function clearEyesMessages() {
    for (const msg of ex.fields.values()) {
      msg.textContent = "";
      msg.className = "msg";
    }
    $("eyes-msg").textContent = "";
    $("eyes-msg").className = "msg";
  }

  // One row: label, its controls, and a message line for this field's errors (`key` is
  // the error's field, as the server words it after the expression's name).
  function fieldRow(key, label, id, controls, wide = false) {
    const msg = el("span", { class: "msg" });
    ex.fields.set(key, msg);
    return el(
      "div",
      { class: `eye-field${wide ? " wide" : ""}` },
      el("label", { class: "label", htmlFor: id, text: label }),
      ...controls,
      msg,
    );
  }

  function fieldId(key) {
    return `eyes-f-${key.replace(/[^a-z0-9]+/g, "-")}`;
  }

  function rangeText(n) {
    return String(Number(n.toFixed(2)));
  }

  // A slider and a number box for obj[prop], with its range from the server's RANGES.
  // A typed value outside the range is kept, so Save shows the server's reason.
  function numberRow(key, label, obj, prop, range, integer = false) {
    const [lo, hi] = range;
    const step = integer ? 10 : hi - lo > 20 ? 1 : 0.01;
    const id = fieldId(key);
    const slider = el("input", {
      type: "range",
      min: lo,
      max: hi,
      step,
      value: obj[prop],
      "aria-label": `${label} (slider)`,
    });
    const box = el("input", { type: "number", id, min: lo, max: hi, step: integer ? 1 : step, value: obj[prop] });
    slider.addEventListener("input", () => {
      box.value = slider.value;
      obj[prop] = Number(slider.value);
      edited();
    });
    box.addEventListener("input", () => {
      const value = Number(box.value);
      if (box.value.trim() === "" || !Number.isFinite(value)) return;
      obj[prop] = value;
      slider.value = String(value);
      edited();
    });
    const span = el("span", { class: "range", text: `${rangeText(lo)} to ${rangeText(hi)}` });
    return fieldRow(key, label, id, [slider, box, span]);
  }

  function paramRows(side, params) {
    const ranges = ex.view.ranges;
    return Object.keys(PARAM_LABELS).map((f) => numberRow(`${side} ${f}`, PARAM_LABELS[f], params, f, ranges[f]));
  }

  function renderEditor() {
    const item = selectedItem();
    ex.fields.clear();
    const box = $("eyes-fields");
    const buttons = ["eyes-save", "eyes-revert", "eyes-reset", "eyes-delete"];
    if (!item || !ex.view) {
      box.replaceChildren();
      $("eyes-title").textContent = "Editor";
      for (const id of buttons) $(id).disabled = true;
      return;
    }
    const d = item.draft;
    const look = d.look;
    const builtin = isBuiltin(item);
    $("eyes-title").textContent = `${d.name || "(no name)"}${builtin ? " (built-in)" : ""}`;
    const parts = [];

    const name = el("input", {
      type: "text",
      id: "eyes-name",
      value: d.name,
      maxLength: 20,
      spellcheck: false,
      autocomplete: "off",
      readOnly: builtin,
      title: builtin ? "A built-in expression keeps its name." : "2 to 20 lowercase letters: the emotion tag",
    });
    name.addEventListener("input", () => {
      d.name = name.value;
      edited({ eyes: false });
    });
    parts.push(fieldRow("name", "Name (its tag)", "eyes-name", [name], true));

    const hint = el("input", {
      type: "text",
      id: "eyes-hint",
      value: d.hint,
      maxLength: 80,
      spellcheck: true,
      placeholder: "when it fits, like: pleased with itself",
    });
    hint.addEventListener("input", () => {
      d.hint = hint.value;
      edited({ eyes: false });
    });
    parts.push(fieldRow("hint", "Hint for CARL", "eyes-hint", [hint], true));

    const usable = el("input", {
      type: "checkbox",
      id: "eyes-usable",
      checked: d.usable,
      disabled: d.name === "neutral" && builtin, // the default: always usable
    });
    usable.addEventListener("change", () => {
      d.usable = usable.checked;
      edited({ eyes: false });
    });
    parts.push(fieldRow("usable", "CARL may use it", "eyes-usable", [usable], true));

    const kind = el("select", { id: "eyes-kind" });
    for (const k of KINDS) kind.append(el("option", { value: k, text: KIND_LABELS[k], selected: k === look.kind }));
    kind.addEventListener("change", () => changeKind(item, kind.value));
    parts.push(fieldRow("kind", "Kind", "eyes-kind", [kind], true));

    const color = el("input", { type: "color", id: "eyes-color", value: look.color });
    color.addEventListener("input", () => {
      look.color = color.value.toLowerCase();
      edited();
    });
    parts.push(fieldRow("color", "Colour", "eyes-color", [color], true));

    const ranges = ex.view.ranges;
    if (look.kind === "shape") {
      const differs = Boolean(look.right);
      parts.push(el("h3", { text: differs ? "Left eye" : "Both eyes (the right one mirrors the tilt)" }));
      parts.push(...paramRows("left", look.left));
      const right = el("input", { type: "checkbox", id: "eyes-right", checked: differs });
      right.addEventListener("change", () => {
        // A copy of the left eye as the right one draws it now (its tilt mirrored), so
        // nothing jumps; unticked, the right eye mirrors the left again.
        look.right = right.checked ? CarlEyes.sideParams(look, 1) : null;
        renderEditor();
        edited({ eyes: false });
      });
      parts.push(fieldRow("right", "Right eye differs", "eyes-right", [right], true));
      if (differs) {
        parts.push(el("h3", { text: "Right eye" }));
        parts.push(...paramRows("right", look.right));
      }
      parts.push(el("h3", { text: "Moving into it" }));
      parts.push(numberRow("ms", "Blend (ms)", look, "ms", ranges.ms, true));
      const blinks = el("input", { type: "checkbox", id: "eyes-blinks", checked: look.blinks });
      blinks.addEventListener("change", () => {
        look.blinks = blinks.checked;
        edited();
      });
      parts.push(fieldRow("blinks", "Blinks", "eyes-blinks", [blinks], true));
    } else {
      parts.push(el("h3", { text: "The animation" }));
      parts.push(numberRow("anim size", "Size", look.anim, "size", ranges["anim.size"]));
      parts.push(numberRow("anim speed", "Speed", look.anim, "speed", ranges["anim.speed"]));
      parts.push(
        numberRow("anim detail", DETAIL_LABELS[look.kind], look.anim, "detail", ranges[`detail.${look.kind}`]),
      );
    }
    box.replaceChildren(...parts);
    if (ex.editor) ex.editor.set(look);
    updateEditorButtons(item);
  }

  // Shape to animation keeps the shape aside (back to it, it returns); an animation
  // takes the saved detail for its kind, else the default (each kind has its own range).
  function changeKind(item, kind) {
    const look = item.draft.look;
    if (look.kind === kind) return;
    const base = item.base.look;
    if (look.kind === "shape") item.stash = look;
    if (kind === "shape") {
      item.draft.look = item.stash
        ? { ...clone(item.stash), color: look.color }
        : base.kind === "shape"
          ? { ...clone(base), color: look.color }
          : { kind: "shape", color: look.color, ms: 250, blinks: true, left: { ...CarlEyes.DEFAULTS }, right: null };
    } else {
      const anim = look.anim || (base.anim && base.kind === kind ? base.anim : { size: 1, speed: 1 });
      const detail = base.kind === kind ? base.anim.detail : CarlEyes.DETAIL[kind];
      item.draft.look = { kind, color: look.color, anim: { size: anim.size, speed: anim.speed, detail } };
    }
    renderEditor();
    edited({ eyes: false });
  }

  function updateEditorButtons(item) {
    const builtin = isBuiltin(item);
    const dirty = isDirty(item);
    $("eyes-save").disabled = ex.busy || !dirty;
    $("eyes-revert").disabled = ex.busy || canon(item.draft) === canon(item.base);
    $("eyes-reset").hidden = !builtin;
    $("eyes-reset").disabled = ex.busy;
    $("eyes-delete").hidden = builtin;
    $("eyes-delete").disabled = ex.busy;
    for (const state of EYE_STATES) $(`eyes-state-${state}`).disabled = ex.busy;
  }

  // After every edit: the dot, the thumbnail and the big eyes (at once, no blend), and
  // the robot when Show on robot is on.
  function edited(options = {}) {
    const item = selectedItem();
    if (!item) return;
    const thumb = ex.thumbs.get(item.key);
    if (thumb) {
      thumb.dot.hidden = !isDirty(item);
      thumb.name.textContent = item.draft.name || "(no name)";
    }
    const builtin = isBuiltin(item);
    $("eyes-title").textContent = `${item.draft.name || "(no name)"}${builtin ? " (built-in)" : ""}`;
    if (options.eyes !== false && ex.editor) ex.editor.set(item.draft.look, undefined, { snap: true });
    if (ex.thumb) ex.thumb.set(item.draft.look, undefined, { snap: true });
    updateEditorButtons(item);
    queuePreview();
  }

  // The server's "where: problem" sentences: one starting with this expression's name
  // (or "look", for a preview) and a field shown here goes under that field; the rest
  // go in the general line.
  function showEyesErrors(errors, prefix, fallback) {
    const { fields, general } = routeErrors(errors, prefix, (field) => ex.fields.has(field));
    for (const [field, texts] of fields) {
      const msg = ex.fields.get(field);
      msg.textContent = [msg.textContent, ...texts].filter(Boolean).join(" ");
      msg.className = "msg error";
    }
    const line = $("eyes-msg");
    line.textContent = general.length ? general.join(" ") : fallback;
    line.className = "msg error";
  }

  // A 403 on the Eyes tab means the page is stale (CARL restarted with a new token).
  // Not reloaded for the user, unlike the other tabs: that would drop unsaved edits.
  const STALE_PAGE =
    "This page is out of date: CARL has restarted since it was opened. Reload the page (F5) and make the change again.";

  function eyesFailed(error, prefix, fallback) {
    const errors = error.data && Array.isArray(error.data.errors) ? error.data.errors : null;
    if (error.status === 403) {
      $("eyes-msg").textContent = STALE_PAGE;
      $("eyes-msg").className = "msg error";
    } else if (errors) showEyesErrors(errors, prefix, fallback);
    else {
      $("eyes-msg").textContent = error.message;
      $("eyes-msg").className = "msg error";
    }
  }

  function eyesSaved(text) {
    $("eyes-msg").textContent = text;
    $("eyes-msg").className = "msg";
  }

  // One change to the whole library, with the version this page last read: a change
  // made in another tab since is refused (409), and the page reloads the library,
  // keeping its drafts. `done(view)` runs before the view is shown. A save that went
  // through but couldn't send the view back ({ok, saved}) loads it again.
  async function putLibrary(body, done) {
    ex.busy = true;
    const item = selectedItem();
    if (item) updateEditorButtons(item);
    updateHeadButtons();
    try {
      let view;
      try {
        view = await api("PUT", "/api/expressions", { ...body, version: ex.view.version });
      } catch (error) {
        if (error.status === 409) {
          try {
            setEyesView(await api("GET", "/api/expressions"));
          } catch (_) {
            // the message still says what happened; the next load brings it back
          }
        }
        throw error;
      }
      if (!view || !view.library) view = await api("GET", "/api/expressions");
      if (done) done(view);
      setEyesView(view);
      return true;
    } finally {
      ex.busy = false;
      const now = selectedItem();
      if (now) updateEditorButtons(now);
      if (ex.view) renderStates();
      updateHeadButtons();
    }
  }

  async function saveExpression() {
    const item = selectedItem();
    if (!item || ex.busy) return;
    clearEyesMessages();
    const d = item.draft;
    const taken = ex.items.some((other) => other !== item && (other.draft.name === d.name || (other.saved && other.saved.name === d.name)));
    if (!NAME_RULE.test(d.name) || taken) {
      const msg = ex.fields.get("name");
      msg.textContent = taken ? `There's already an expression called ${d.name}.` : "Use 2 to 20 lowercase letters, a to z.";
      msg.className = "msg error";
      return;
    }
    // The saved library with this one expression's draft in its place (other drafts
    // stay unsaved). `sent` is what goes: edits made while the save runs aren't in it.
    const sent = clone(d);
    const expressions = [];
    for (const other of ex.items) {
      if (other === item) expressions.push(sent);
      else if (other.saved) expressions.push(other.saved);
    }
    try {
      await putLibrary({ expressions, states: ex.view.library.states }, () => {
        if (canon(item.draft) === canon(sent)) {
          ex.items = ex.items.filter((other) => other !== item); // its draft is saved now
        } else {
          // Edited during the save: keep the newer edits, under the saved name, so the
          // merge keeps them as unsaved changes to it.
          item.key = sent.name;
          item.saved = sent;
          item.base = sent;
        }
        ex.selected = sent.name;
      });
      eyesSaved("Saved: the eyes use it at once, and CARL's tags from the next question.");
    } catch (error) {
      eyesFailed(error, d.name, "Not saved: see above.");
    }
  }

  function revertExpression() {
    const item = selectedItem();
    if (!item) return;
    item.draft = clone(item.base);
    item.stash = null;
    clearEyesMessages();
    renderEditor();
    edited({ eyes: false });
  }

  async function resetExpression() {
    const item = selectedItem();
    if (!item || !isBuiltin(item) || ex.busy) return;
    clearEyesMessages();
    ex.busy = true;
    updateEditorButtons(item);
    updateHeadButtons();
    try {
      let view = await api("DELETE", `/api/expressions/${encodeURIComponent(item.saved.name)}`);
      if (!view || !view.library) view = await api("GET", "/api/expressions");
      ex.items = ex.items.filter((other) => other !== item);
      ex.selected = item.saved.name;
      ex.busy = false;
      setEyesView(view);
      eyesSaved("Back to the default.");
    } catch (error) {
      eyesFailed(error, item.saved.name, "Not reset.");
    } finally {
      ex.busy = false;
      const now = selectedItem();
      if (now) updateEditorButtons(now);
      updateHeadButtons();
    }
  }

  // Delete asks twice on the page (no dialog): a second press within 5 s.
  function resetDelete() {
    if (ex.deleteTimer !== null) clearTimeout(ex.deleteTimer);
    ex.deleteTimer = null;
    $("eyes-delete").textContent = "Delete";
    $("eyes-delete").classList.remove("confirm");
  }

  async function deleteExpression() {
    const item = selectedItem();
    if (!item || isBuiltin(item) || ex.busy) return;
    if (item.saved === null) {
      // Never saved: it only lives on this page.
      ex.items = ex.items.filter((other) => other !== item);
      ex.selected = ex.items.length ? ex.items[0].key : null;
      resetDelete();
      clearEyesMessages();
      renderEyes();
      return;
    }
    if (ex.deleteTimer === null) {
      $("eyes-delete").textContent = `Sure? Delete ${item.saved.name}`;
      $("eyes-delete").classList.add("confirm");
      ex.deleteTimer = setTimeout(resetDelete, 5000);
      return;
    }
    resetDelete();
    clearEyesMessages();
    const expressions = ex.items.filter((other) => other !== item && other.saved).map((other) => other.saved);
    try {
      await putLibrary({ expressions, states: ex.view.library.states }, () => {
        ex.items = ex.items.filter((other) => other !== item);
        ex.selected = null;
      });
      eyesSaved(`Deleted ${item.saved.name}.`);
    } catch (error) {
      eyesFailed(error, item.saved.name, "Not deleted.");
    }
  }

  async function saveState(state, value) {
    const message = $("eyes-states-msg");
    if (!ex.view || ex.busy) return;
    const states = { ...ex.view.library.states, [state]: value };
    try {
      await putLibrary({ expressions: ex.view.library.expressions, states });
      message.textContent = "Saved: the eyes use it at once.";
      message.className = "msg";
    } catch (error) {
      const errors = error.data && Array.isArray(error.data.errors) ? error.data.errors : [error.message];
      message.textContent = error.status === 403 ? STALE_PAGE : errors.join(" ");
      message.className = "msg error";
      if (ex.view) renderStates(); // back to what's saved
    }
  }

  function addExpression() {
    const input = $("eyes-add-name");
    const message = $("eyes-add-msg");
    const name = input.value.trim();
    const fail = (text) => {
      message.textContent = text;
      message.className = "msg error";
    };
    if (!ex.view) return;
    if (!NAME_RULE.test(name)) return fail("Use 2 to 20 lowercase letters, a to z.");
    if (ex.items.some((item) => item.draft.name === name || (item.saved && item.saved.name === name))) {
      return fail(`There's already an expression called ${name}.`);
    }
    if (ex.items.length >= ex.view.limit) return fail(`At most ${ex.view.limit} expressions.`);
    // It starts as a copy of the look in the editor.
    const from = selectedItem() || exItem("neutral");
    const look = from ? clone(from.draft.look) : clone(CarlEyes.ASLEEP);
    const base = { name, hint: "", usable: true, look };
    const item = { key: newKey(), saved: null, base, draft: clone(base), stash: null };
    ex.items.push(item);
    ex.selected = item.key;
    input.value = "";
    message.textContent = "Added: give it a hint, shape it, then Save.";
    message.className = "msg";
    $("eyes-add-row").hidden = true;
    $("eyes-add").hidden = false;
    clearEyesMessages();
    renderEyes();
    queuePreview();
  }

  // ---- Show on robot

  function setPreviewMsg(text, error, robot) {
    const msg = $("eyes-robot-msg");
    msg.textContent = text;
    msg.className = error ? "msg error" : "msg";
    msg.dataset.robot = robot || "";
  }

  const PREVIEW_ON = "On: edits show on the robot while CARL is idle.";

  function previewOn() {
    $("eyes-robot").checked = true;
    setPreviewMsg(PREVIEW_ON, false);
    preview.start();
  }

  // `stop`: queue a stop behind any preview on its way (not needed when the server
  // ended it); `now`: also send one at once, keepalive (the page is hiding or going).
  function previewOff(message, stop, now = false) {
    if (!preview.off(stop, now)) return;
    $("eyes-robot").checked = false;
    setPreviewMsg(message, false);
  }

  // The page is going away: only the stop sent at once (keepalive: it still goes).
  function stopPreviewNow() {
    if (!preview.off(false, true)) return;
    $("eyes-robot").checked = false;
  }

  // After an edit: the newest look, at most 10 a second (eyes_tab.js).
  function queuePreview() {
    preview.edited();
  }

  function previewOk() {
    if (preview.on && $("eyes-robot-msg").className.includes("error")) setPreviewMsg(PREVIEW_ON, false);
  }

  function previewFailed(error) {
    if (error.status === 403) {
      // A stale page (CARL restarted with a new token): reload it. Only while the user
      // has the switch on, so it can't loop.
      previewOff("", false);
      location.reload();
    } else if (error.status === 409) previewOff(error.message, false);
    else if (error.data && Array.isArray(error.data.errors)) {
      setPreviewMsg("Not shown on the robot: fix the values marked below.", true);
      showEyesErrors(error.data.errors, "look", "Not shown on the robot.");
    } else setPreviewMsg(error.message, true);
  }

  // Another page's socket closing, a wake, the 60 s cap: the server ended the preview
  // and says so with a look that isn't one (ignored while a stop of ours is answered).
  function eyesLookEvent(event) {
    if (preview.ended(event)) previewOff("Preview ended.", false);
  }

  // A robot came or went: only whether it takes looks; the library isn't reloaded.
  async function refreshRobotLooks() {
    if (ex.view === null) return;
    try {
      const view = await api("GET", "/api/expressions");
      ex.view.robot_looks = Boolean(view && view.robot_looks);
      ex.view.robot_poses = Boolean(view && view.robot_poses);
      renderRobotSwitch();
      renderHeadSwitch();
    } catch (_) {
      // the next load tries again
    }
  }

  $("eyes-robot").addEventListener("change", () => {
    if ($("eyes-robot").checked) previewOn();
    else previewOff("", true);
  });
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") {
      previewOff("Stopped: the page was hidden.", true, true);
      headPreviewOff("Stopped: the page was hidden.", true, true);
    }
  });
  window.addEventListener("pagehide", stopPreviewNow);
  window.addEventListener("pagehide", stopHeadPreviewNow);

  $("eyes-save").addEventListener("click", saveExpression);
  $("eyes-revert").addEventListener("click", revertExpression);
  $("eyes-reset").addEventListener("click", resetExpression);
  $("eyes-delete").addEventListener("click", deleteExpression);
  $("eyes-delete").addEventListener("blur", resetDelete);
  for (const state of EYE_STATES) {
    const select = $(`eyes-state-${state}`);
    select.addEventListener("change", () => saveState(state, select.value));
  }
  $("eyes-add").addEventListener("click", () => {
    $("eyes-add").hidden = true;
    $("eyes-add-row").hidden = false;
    $("eyes-add-msg").textContent = "";
    $("eyes-add-name").focus();
  });
  $("eyes-add-ok").addEventListener("click", addExpression);
  $("eyes-add-cancel").addEventListener("click", () => {
    $("eyes-add-row").hidden = true;
    $("eyes-add").hidden = false;
    $("eyes-add-msg").textContent = "";
  });
  $("eyes-add-name").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      addExpression();
    } else if (event.key === "Escape") {
      $("eyes-add-cancel").click();
    }
  });

  // ---- The head: a pose (pan, tilt, speed) per state, saved with the library

  const HEAD_STATE_LABELS = {
    idle: "Idle",
    thinking: "Thinking",
    speaking: "Speaking",
    asleep: "Asleep (the robot keeps a copy)",
  };
  const HEAD_FIELD_LABELS = { pan: "Turn (left/right)", tilt: "Tilt (up/down)", speed: "Speed (°/s)" };
  const HEAD_FIELDS = ["pan", "tilt", "speed"];

  function headDirty() {
    return Boolean(hd.draft) && canon(hd.draft) !== canon(hd.base);
  }

  // The rows are built once per set of states and ranges. Any other library load (an
  // expression's save, a 409 reload) only sets the values from the draft in place,
  // skipping the input being used, so a drag in progress and the rows' error messages
  // stay (a head save, reset or revert clears those itself).
  function renderHead() {
    const view = ex.view;
    const box = $("head-fields");
    if (!view || !hd.draft || !view.head_ranges) {
      hd.fields.clear();
      hd.inputs.clear();
      hd.shape = null;
      box.replaceChildren();
      updateHeadButtons();
      return;
    }
    const shape = JSON.stringify([view.head_states, HEAD_FIELDS.map((field) => view.head_ranges[field])]);
    if (shape === hd.shape && box.firstChild) {
      updateHeadInputs();
      updateHeadButtons();
      renderHeadSwitch();
      return;
    }
    hd.shape = shape;
    hd.fields.clear();
    hd.inputs.clear();
    const groups = view.head_states.map((state) =>
      el(
        "div",
        { class: "head-state" },
        el("h3", { text: HEAD_STATE_LABELS[state] || state }),
        ...HEAD_FIELDS.map((field) => headRow(state, field)),
      ),
    );
    box.replaceChildren(...groups);
    updateHeadButtons();
    renderHeadSwitch();
  }

  // A slider and a number box for one state's field, its range from the server's
  // HEAD_RANGES. A typed value outside the range is kept, so Save shows the reason.
  function headRow(state, field) {
    const [lo, hi] = ex.view.head_ranges[field];
    const id = `head-f-${state}-${field}`;
    const label = HEAD_FIELD_LABELS[field];
    const current = hd.draft[state][field];
    const slider = el("input", {
      type: "range",
      min: lo,
      max: hi,
      step: 1,
      value: current,
      "aria-label": `${HEAD_STATE_LABELS[state] || state}: ${label} (slider)`,
    });
    const box = el("input", { type: "number", id, min: lo, max: hi, step: 1, value: current });
    const set = (value) => {
      hd.draft[state][field] = value;
      hd.active = state;
      updateHeadButtons();
      headPreview.edited();
    };
    slider.addEventListener("input", () => {
      box.value = slider.value;
      set(Number(slider.value));
    });
    box.addEventListener("input", () => {
      const value = Number(box.value);
      if (box.value.trim() === "" || !Number.isFinite(value)) return;
      slider.value = String(value);
      set(value);
    });
    const msg = el("span", { class: "msg" });
    hd.fields.set(`${state} ${field}`, msg);
    hd.inputs.set(`${state} ${field}`, { state, field, slider, box });
    return el("div", { class: "eye-field" }, el("label", { class: "label", htmlFor: id, text: label }), slider, box, msg);
  }

  // The draft's values into the existing rows, never into the input in use.
  function updateHeadInputs() {
    const focused = document.activeElement;
    for (const { state, field, slider, box } of hd.inputs.values()) {
      const pose = hd.draft && hd.draft[state];
      if (!pose || pose[field] === undefined) continue;
      const value = String(pose[field]);
      if (slider !== focused && slider.value !== value) slider.value = value;
      if (box !== focused && box.value !== value) box.value = value;
    }
  }

  // While a head save or reset (or any library change from this page) runs, the rows
  // wait too, so no edit made meanwhile is dropped when its answer comes back.
  function updateHeadButtons() {
    const busy = hd.busy || ex.busy;
    for (const { slider, box } of hd.inputs.values()) {
      slider.disabled = busy;
      box.disabled = busy;
    }
    const ready = Boolean(ex.view && hd.draft);
    const atDefaults = ready && canon(hd.saved) === canon(ex.view.head_defaults) && !headDirty();
    $("head-save").disabled = busy || !ready || !headDirty();
    $("head-revert").disabled = busy || !ready || !headDirty();
    $("head-reset").disabled = busy || !ready || atDefaults;
  }

  function clearHeadMessages() {
    for (const msg of hd.fields.values()) {
      msg.textContent = "";
      msg.className = "msg";
    }
    $("head-msg").textContent = "";
    $("head-msg").className = "msg";
  }

  // The server's "where: problem" sentences: "head thinking pan: …" from a save, or
  // "pose pan: …" from a preview (then `state` says whose row it is).
  function showHeadErrors(errors, prefix, fallback, state = null) {
    const key = (field) => (state ? `${state} ${field}` : field);
    const { fields, general } = routeErrors(errors, prefix, (field) => hd.fields.has(key(field)));
    for (const [field, texts] of fields) {
      const msg = hd.fields.get(key(field));
      msg.textContent = [msg.textContent, ...texts].filter(Boolean).join(" ");
      msg.className = "msg error";
    }
    const line = $("head-msg");
    line.textContent = general.length ? general.join(" ") : fallback;
    line.className = "msg error";
  }

  function headFailed(error, fallback) {
    if (error.status !== 403 && error.data && Array.isArray(error.data.errors)) {
      showHeadErrors(error.data.errors, "head", fallback);
    } else {
      $("head-msg").textContent = error.status === 403 ? STALE_PAGE : error.message;
      $("head-msg").className = "msg error";
    }
  }

  function headSaved(text) {
    $("head-msg").textContent = text;
    $("head-msg").className = "msg";
  }

  // The saved library with the head's draft in it. `sent` is what goes: edits made
  // while the save runs stay unsaved (mergeHead keeps a draft that differs from it).
  async function saveHead() {
    if (!ex.view || !hd.draft || hd.busy || ex.busy) return;
    clearHeadMessages();
    const sent = clone(hd.draft);
    hd.busy = true;
    updateHeadButtons();
    try {
      await putLibrary({ expressions: ex.view.library.expressions, states: ex.view.library.states, head: sent }, () => {
        hd.base = sent;
      });
      headSaved("Saved: the robot uses it at once.");
    } catch (error) {
      headFailed(error, "Not saved: see above.");
    } finally {
      hd.busy = false;
      updateHeadButtons();
    }
  }

  // A copy: mergeHead's base is the view's own object, which edits must never touch.
  function revertHead() {
    if (!hd.base) return;
    hd.draft = clone(hd.base);
    clearHeadMessages();
    renderHead();
    headPreview.edited();
  }

  // Saved at once, like a built-in's reset; a PUT, never a DELETE (`head` is also a
  // legal expression name).
  async function resetHead() {
    if (!ex.view || hd.busy || ex.busy) return;
    clearHeadMessages();
    hd.busy = true;
    updateHeadButtons();
    try {
      await putLibrary(
        { expressions: ex.view.library.expressions, states: ex.view.library.states, head: clone(ex.view.head_defaults) },
        () => {
          hd.draft = clone(hd.base); // no unsaved edits left: the merge takes the defaults
        },
      );
      headSaved("Back to the defaults.");
      headPreview.edited();
    } catch (error) {
      headFailed(error, "Not reset.");
    } finally {
      hd.busy = false;
      updateHeadButtons();
    }
  }

  // ---- Move on robot

  const HEAD_PREVIEW_ON = "On: the head moves while CARL is idle.";

  function setHeadPreviewMsg(text, error, robot) {
    const msg = $("head-robot-msg");
    msg.textContent = text;
    msg.className = error ? "msg error" : "msg";
    msg.dataset.robot = robot || "";
  }

  function renderHeadSwitch() {
    const robot = $("head-robot");
    const able = Boolean(ex.view && ex.view.robot_poses && hd.draft);
    robot.disabled = !able;
    robot.checked = headPreview.on;
    $("head-robot-label").title = able ? "Move the robot's head to the pose being edited while CARL is idle" : "";
    const msg = $("head-robot-msg");
    if (!able) {
      if (headPreview.on) headPreviewOff("Preview ended: the robot isn't connected.", false);
      else if (!msg.textContent || msg.dataset.robot === "none") {
        setHeadPreviewMsg("Connect the robot (with firmware that takes poses) to move it there.", false, "none");
      }
    } else if (msg.dataset.robot === "none") {
      setHeadPreviewMsg("", false);
    }
  }

  function headPreviewOn() {
    $("head-robot").checked = true;
    setHeadPreviewMsg(HEAD_PREVIEW_ON, false);
    headPreview.start();
  }

  // As previewOff: `stop` queues a stop behind any preview on its way; `now` also sends
  // one at once, keepalive.
  function headPreviewOff(message, stop, now = false) {
    if (!headPreview.off(stop, now)) return;
    $("head-robot").checked = false;
    setHeadPreviewMsg(message, false);
  }

  // The page is going away: only the stop sent at once (keepalive: it still goes).
  function stopHeadPreviewNow() {
    if (!headPreview.off(false, true)) return;
    $("head-robot").checked = false;
  }

  function headPreviewOk() {
    if (headPreview.on && $("head-robot-msg").className.includes("error")) setHeadPreviewMsg(HEAD_PREVIEW_ON, false);
  }

  function headPreviewFailed(error) {
    if (error.status === 403) {
      // A stale page (CARL restarted with a new token): reload it. Only while the user
      // has the switch on, so it can't loop.
      headPreviewOff("", false);
      location.reload();
    } else if (error.status === 409) headPreviewOff(error.message, false);
    else if (error.data && Array.isArray(error.data.errors)) {
      setHeadPreviewMsg("Not moved on the robot: fix the values marked below.", true);
      showHeadErrors(error.data.errors, "pose", "Not moved on the robot.", hd.active);
    } else setHeadPreviewMsg(error.message, true);
  }

  // Leaving idle, the 60 s cap, another page closing: the server ended the preview and
  // says so with a pose event that isn't one.
  function headPoseEvent(event) {
    if (headPreview.ended(event)) headPreviewOff("Preview ended.", false);
  }

  $("head-robot").addEventListener("change", () => {
    if ($("head-robot").checked) headPreviewOn();
    else headPreviewOff("", true);
  });
  $("head-save").addEventListener("click", saveHead);
  $("head-revert").addEventListener("click", revertHead);
  $("head-reset").addEventListener("click", resetHead);

  // ---------------------------------------------------------------- start

  setOnline(false);
  showTab(location.hash.slice(1));
  loadLook(); // the asleep look, even if the event socket never opens
  connect();
  setInterval(() => {
    if (!document.hidden) loadStatus();
  }, 10000);
})();
