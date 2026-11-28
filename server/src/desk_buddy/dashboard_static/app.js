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
    // Every request carries the token: changes need it, and so does listing the apps.
    const options = { method, headers: { "X-CARL-Token": TOKEN }, ...extra };
    if (body !== undefined) {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    const response = await fetch(path, options);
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

  const loaders = { settings: loadSettings, personality: loadPersonality, apps: loadApps };
  function showTab(name) {
    if (!["live", "settings", "personality", "apps"].includes(name)) name = "live";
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

  // ---------------------------------------------------------------- the eye

  // Lids: how far each closes (0 open .. 50 shut); gaze in eye units; pupil scale.
  const LOOKS = {
    idle: { top: 8, bottom: 6, x: 0, y: 0, pupil: 1 },
    listening: { top: 0, bottom: 0, x: 0, y: 0, pupil: 1.3 },
    thinking: { top: 14, bottom: 4, x: 9, y: -13, pupil: 0.9 },
    sleep: { top: 47, bottom: 6, x: 0, y: 6, pupil: 0.8 },
    neutral: { top: 8, bottom: 6, x: 0, y: 0, pupil: 1 },
    happy: { top: 10, bottom: 24, x: 0, y: -2, pupil: 1.1 },
    sad: { top: 22, bottom: 4, x: 0, y: 9, pupil: 0.9 },
    surprised: { top: 0, bottom: 0, x: 0, y: 0, pupil: 1.4 },
    sleepy: { top: 32, bottom: 8, x: 0, y: 4, pupil: 0.9 },
    curious: { top: 4, bottom: 4, x: 7, y: -11, pupil: 1.15 },
  };
  LOOKS.thinking_emotion = { top: 16, bottom: 4, x: -10, y: -9, pupil: 0.9 };

  const eye = { state: "idle", emotion: "neutral", online: false, blinking: false };

  function currentLook() {
    if (!eye.online) return LOOKS.sleep;
    if (eye.state === "speaking") {
      return eye.emotion === "thinking" ? LOOKS.thinking_emotion : LOOKS[eye.emotion] || LOOKS.idle;
    }
    return LOOKS[eye.state] || LOOKS.idle;
  }

  function drawEye() {
    const look = currentLook();
    const top = eye.blinking ? 50 : look.top;
    const bottom = eye.blinking ? 0 : look.bottom;
    $("lid-top").style.transform = `translateY(${top}px)`;
    $("lid-bottom").style.transform = `translateY(${-bottom}px)`;
    $("gaze").style.transform = `translate(${look.x}px, ${look.y}px)`;
    $("pupil").style.transform = `scale(${look.pupil})`;
    $("eye").classList.toggle("speaking", eye.online && eye.state === "speaking");
  }

  function blink() {
    if (eye.online && eye.state === "idle" && !eye.blinking) {
      eye.blinking = true;
      drawEye();
      setTimeout(() => {
        eye.blinking = false;
        drawEye();
      }, 140);
    }
    setTimeout(blink, 2500 + Math.random() * 4000);
  }

  function setState(name) {
    eye.state = name;
    $("state").textContent = name;
    $("state").className = `state ${name}`;
    drawEye();
  }

  function setEmotion(name) {
    eye.emotion = name;
    $("emotion").textContent = name ? `[${name}]` : "";
    drawEye();
  }

  // ---------------------------------------------------------------- live lists

  function addItem(listId, emptyId, item) {
    const list = $(listId);
    const stick = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
    list.append(item);
    while (list.children.length > MAX_ITEMS) list.firstElementChild.remove();
    $(emptyId).hidden = true;
    if (stick) list.scrollTop = list.scrollHeight;
  }

  function clearLists() {
    $("transcript").replaceChildren();
    $("actions").replaceChildren();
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

  function action(event) {
    addItem(
      "actions",
      "actions-empty",
      el(
        "li",
        { class: `action ${event.outcome}` },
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

  function handle(event) {
    switch (event.type) {
      case "state":
        setState(event.name);
        break;
      case "emotion":
        setEmotion(event.name);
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
      case "control":
        if (event.action === "stop") say("note", "Stopped from the dashboard", "", event.ts);
        else if (event.action === "forget") say("note", "Forgot everything (dashboard)", "", event.ts);
        break;
      case "robot":
        loadStatus();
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
    if (!online) $("state").textContent = "not connected";
    drawEye();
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

  async function loadStatus() {
    try {
      const s = await api("GET", "/api/status");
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
        chip(`v${s.version}`, true),
      );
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

  // ---------------------------------------------------------------- start

  setOnline(false);
  showTab(location.hash.slice(1));
  connect();
  setTimeout(blink, 3000);
  setInterval(() => {
    if (!document.hidden) loadStatus();
  }, 10000);
})();
