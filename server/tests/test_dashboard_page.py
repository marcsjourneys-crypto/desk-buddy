"""The page itself: no CDN or other outside URL, nothing inline (the CSP forbids it), and
untrusted text (transcripts, Spotify names) only ever rendered with textContent."""

import re

from desk_buddy.dashboard import STATIC_DIR, STATIC_FILES, TOKEN_PLACEHOLDER

HTML = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
JS = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
CSS = (STATIC_DIR / "style.css").read_text(encoding="utf-8")
EYES = (STATIC_DIR / "eyes.js").read_text(encoding="utf-8")
TAB = (STATIC_DIR / "eyes_tab.js").read_text(encoding="utf-8")
END = "\n  }\n"  # the end of a function inside app.js's IIFE


def test_no_outside_urls_anywhere():
    for text in (HTML, JS, CSS, EYES, TAB):
        assert not re.search(
            r"(https?:)?//(?!127\.0\.0\.1|localhost|www\.w3\.org/2000/svg)[\w.-]+\.\w", text
        )
        assert "@import" not in text


def test_the_html_has_nothing_inline():
    assert TOKEN_PLACEHOLDER in HTML
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", HTML)  # only external scripts
    assert "<style" not in HTML
    assert not re.search(r"\sstyle=", HTML)
    assert not re.search(r"\son[a-z]+=", HTML)  # no inline event handlers
    for name in STATIC_FILES:
        assert f"/static/{name}" in HTML


def test_the_script_never_renders_text_as_html():
    for sink in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "Function(",
    ):
        assert sink not in JS
    assert "textContent" in JS
    assert 'setAttribute("style"' not in JS and "setAttribute('style'" not in JS
    assert not re.search(r"\.on[a-z]+\s*=\s*['\"]", JS)  # no handlers built from strings


def test_eyes_js_is_a_served_script_loaded_before_app_js():
    assert STATIC_FILES["eyes.js"].startswith("text/javascript")
    eyes = HTML.index('<script src="/static/eyes.js" defer></script>')
    assert eyes < HTML.index('<script src="/static/app.js" defer></script>')
    assert "window.CarlEyes" in EYES
    for name in ("drawLook", "lidPoints", "Animator", "ASLEEP"):
        assert name in EYES.split("window.CarlEyes", 1)[1]


def test_eyes_js_never_renders_text_or_builds_code():
    for sink in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "Function(",
        'setTimeout("',
        "fillText",
        "strokeText",
    ):
        assert sink not in EYES
    assert "setAttribute" not in EYES and ".style" not in EYES  # no inline styles either
    assert not re.search(r"\.on[a-z]+\s*=", EYES)  # no inline handlers
    assert "requestAnimationFrame" in EYES and "document.hidden" in EYES


def test_the_live_tab_has_two_canvas_eyes_and_the_old_svg_eye_is_gone():
    assert re.search(r'<canvas id="eye-left" class="eye" width="\d+" height="\d+">', HTML)
    assert re.search(r'<canvas id="eye-right" class="eye" width="\d+" height="\d+">', HTML)
    assert "<svg" not in HTML
    for old in ('id="lid-top"', 'id="lid-bottom"', 'id="gaze"', 'id="pupil"', 'id="iris"'):
        assert old not in HTML
    for old in ("const LOOKS", "function drawEye", "function blink", '$("lid-top")'):
        assert old not in JS
    for old in (".eye-lid", ".eye-iris", "#gaze", "@keyframes talk"):
        assert old not in CSS


def test_the_look_event_and_the_expressions_get_drive_the_eyes():
    assert 'new CarlEyes.Animator($("eye-left"), $("eye-right"))' in JS
    assert 'case "look":' in JS
    assert '"/api/expressions"' in JS and "view.current" in JS
    # Offline: the library's asleep look, or eyes.js's own copy when the GET fails.
    assert "lib.states.asleep" in JS and "CarlEyes.ASLEEP" in JS
    assert "eyes.set(eye.asleep)" in JS
    # The state and emotion text still show.
    assert '$("state").textContent = name' in JS
    assert '$("emotion").textContent' in JS


def test_every_change_sends_the_token_and_reconnects_with_back_off():
    assert 'meta[name="carl-token"]' in JS
    assert "X-CARL-Token" in JS
    assert "/api/events" in JS
    assert "30000" in JS  # back-off cap


def test_the_tabs_are_there():
    for tab in ("live", "settings", "personality", "apps", "eyes"):
        assert f'id="tab-{tab}"' in HTML
        assert f'data-tab="{tab}"' in HTML
        assert f'"{tab}"' in JS  # showTab knows it


def test_the_apps_tab_finds_filters_ticks_and_saves():
    tab = HTML[HTML.index('id="tab-apps"') :]
    for part in (
        'id="apps-find"',
        'id="apps-filter"',
        'id="apps-found"',
        'id="apps-chosen"',
        'id="apps-save"',
        'id="bookmarks"',
        'id="bookmark-add"',
        'id="bookmarks-save"',
    ):
        assert part in tab
    for call in (
        '"/api/apps/available"',
        'api("PUT", "/api/apps"',
        'api("PUT", "/api/bookmarks"',
        "apps.${i}",
        "bookmarks.${i}",
        'type: "checkbox"',
    ):
        assert call in JS
    # Listing the apps is a GET that needs the token: every request sends it.
    assert 'headers: { "X-CARL-Token": TOKEN }' in JS


def test_the_about_you_card_is_first_on_the_personality_tab_with_its_privacy_note():
    tab = HTML[HTML.index('id="tab-personality"') :]
    assert tab.index("About you") < tab.index("Character")
    assert 'id="about"' in tab
    assert "goes to Anthropic with every question" in tab
    assert "search provider" in tab
    for name in ("name", "city", "region", "country", "notes"):
        assert f"{name}:" in JS  # a label for every field
    assert "about.${name}" in JS  # per-field errors and reset


def test_saving_one_about_field_keeps_unsaved_edits_in_the_others():
    # Rows remember their saved value; a re-render carries over edits that differ from
    # it, except in the field that was just saved or cleared.
    assert '"data-saved": value' in JS
    assert "unsaved[name] = input.value" in JS
    assert JS.count("renderPersonality(await api(") >= 2
    assert "{ about: { [name]: input.value } }), name)" in JS
    assert "about.${name}`)}`), name)" in JS


def test_the_apps_tab_has_a_skills_section_with_its_safety_line():
    tab = HTML[HTML.index('id="tab-apps"') :]
    assert tab.index("Websites") < tab.index("Skills")
    for part in ('id="skills"', 'id="skills-refresh"', 'id="skills-note"', 'id="skills-empty"'):
        assert part in tab
    assert (
        "A skill runs your own script on this PC. Only tick skills you wrote or trust. "
        "Editing a skill switches it off until you tick it again."
    ) in tab
    for call in (
        'api("GET", "/api/skills")',
        "/approve`",
        "/disable`",
        "encodeURIComponent(skill.slug)",
        "Set SKILLS_DIR on the Settings tab",
        '"asks first"',
        "Setting up…",
        'changed: "changed: re-approve"',
        '"pre"',  # a failed setup's output, as text
        "${e.field}: ${e.reason}",
    ):
        assert call in JS
    assert "loadSkills()" in JS[JS.index("async function loadApps") :]


def test_a_smart_reply_shows_its_model_and_route_as_plain_text():
    assert "function modelLabel(event)" in JS
    assert 'event.model.replace(/^claude-/, "")' in JS
    assert "${event.route}" in JS
    assert 'el("span", { class: "model", text: label })' in JS  # textContent via el()
    assert "modelLabel(event)" in JS.split('case "reply":', 1)[1].split("break;", 1)[0]
    assert ".msg .meta .model" in CSS


def test_the_live_controls_sit_under_the_state_line_and_start_disabled():
    title = HTML[HTML.index('class="title"') : HTML.index('id="status"')]
    assert title.index('id="state"') < title.index('id="controls"')
    for name in ("stop", "forget", "talk"):
        button = re.search(rf'<button[^>]*id="control-{name}"[^>]*>', title)
        assert button, name
        assert "disabled" in button.group(0) and 'type="button"' in button.group(0)


def test_the_controls_post_with_the_token():
    for call in (
        'api("POST", "/api/control/stop")',
        'api("POST", "/api/control/forget")',
        'api("POST", "/api/control/talk", { action }, { keepalive: true })',
    ):
        assert call in JS


def test_a_failed_press_is_never_released_and_a_stale_token_reloads_the_page():
    press = JS.split("function pressTalk", 1)[1].split(END, 1)[0]
    assert press.index('await talkRequest("down")') < press.index("talkPressed = true")
    assert "error.status = response.status" in JS
    failed = JS.split("function controlFailed", 1)[1].split(END, 1)[0]
    assert "error.status === 403" in failed and "location.reload()" in failed
    # Only there, in the builder's failure path and in Move on robot's (its switch off
    # first), each after a user's action.
    builder = JS.split("function builderFailed", 1)[1].split(END, 1)[0]
    assert "error.status === 403" in builder and "location.reload()" in builder
    head = JS.split("function headPreviewFailed", 1)[1].split(END, 1)[0]
    assert head.index('headPreviewOff("", false)') < head.index("location.reload()")
    # Show on robot's (the eyes) does the same.
    eyes = JS.split("function previewFailed", 1)[1].split(END, 1)[0]
    assert "error.status === 403" in eyes
    assert eyes.index('previewOff("", false)') < eyes.index("location.reload()")
    assert JS.count("location.reload()") == 4


def test_leaving_the_page_sends_the_release_at_once_not_through_the_queue():
    assert 'window.addEventListener("pagehide", releaseNow)' in JS
    now = JS.split("function releaseNow", 1)[1].split(END, 1)[0]
    assert "talkQueue" not in now and 'talkRequest("up")' in now


def test_every_talk_release_trigger_is_listened_to():
    for trigger in (
        '"pointerdown"',
        '"pointerup"',
        '"pointercancel"',
        '"lostpointercapture"',
        '"pointerleave"',
        '"visibilitychange"',
        '"pagehide"',
        '"blur"',
        '"contextmenu"',
    ):
        assert trigger in JS, trigger
    assert "setPointerCapture" in JS
    assert "talkPressed" in JS  # a release is sent only if a press was sent
    # The socket closing releases it too, and the buttons follow the socket.
    close = JS[JS.index('socket.addEventListener("close"') :].split("});", 1)[0]
    assert "releaseTalk(" in close and "setControls(false)" in close
    opened = JS[JS.index('socket.addEventListener("open"') :].split("});", 1)[0]
    assert "setControls(true)" in opened
    assert "touch-action: none" in CSS and "user-select: none" in CSS


def test_control_events_are_rendered_as_text():
    case = JS.split('case "control":', 1)[1].split("break;", 1)[0]
    assert "Stopped from the dashboard" in case
    assert "Forgot everything (dashboard)" in case
    assert "say(" in case  # say() renders with textContent via el()


# --- Build a skill ---

APPS_TAB = HTML[HTML.index('id="tab-apps"') :]
BUILDER = APPS_TAB[APPS_TAB.index('id="builder"') : APPS_TAB.index("<h2>Apps</h2>")]


def _fn(name: str) -> str:
    return JS.split(f"function {name}(", 1)[1].split(END, 1)[0]


def test_the_build_a_skill_panel_is_first_on_the_apps_tab():
    assert APPS_TAB.index('id="builder"') < APPS_TAB.index("<h2>Apps</h2>")
    assert APPS_TAB.index('id="builder"') < APPS_TAB.index('id="skills"')
    assert "<h2>Build a skill</h2>" in BUILDER
    for part in (
        'id="builder-reason"',
        'id="builder-chat"',
        'id="builder-status"',
        'id="builder-usage"',
        'id="builder-card"',
    ):
        assert part in BUILDER
    textarea = re.search(r'<textarea[^>]*id="builder-text"[^>]*>', BUILDER)
    assert textarea and 'maxlength="2000"' in textarea.group(0)
    for name in ("send", "discard"):
        button = re.search(rf'<button[^>]*id="builder-{name}"[^>]*>([^<]*)<', BUILDER)
        assert button and 'type="button"' in button.group(0) and "disabled" in button.group(0)
    assert ">Send<" in BUILDER and ">Start over<" in BUILDER
    assert (
        "Your messages and the pages the builder reads go to Anthropic. "
        "A skill usually costs 5 to 25 cents to build."
    ) in BUILDER


def test_only_the_status_line_is_a_live_region_not_the_chat():
    chat = re.search(r'<ol[^>]*id="builder-chat"[^>]*>', BUILDER).group(0)
    assert "aria-live" not in chat
    status = re.search(r'<p[^>]*id="builder-status"[^>]*>', BUILDER).group(0)
    assert 'aria-live="polite"' in status and 'role="status"' in status
    assert "hidden" not in status  # always in the page, so changes are announced
    render = _fn("renderStatus")
    assert "Working…" in render and "builder.local.text" in render


def test_the_builder_is_disabled_when_unavailable_and_says_why():
    busy = _fn("builderBusy")
    for part in ("builder.inFlight", "!view", "view.busy"):
        assert part in busy
    assert "builderBusy() || !builder.view.available" in _fn("builderLocked")
    render = _fn("renderBuilder")
    assert "view.reason" in render
    assert '$("builder-text").disabled = locked' in render
    assert '$("builder-send").disabled = locked' in render
    assert "turns_left" in render and "costText(" in render
    assert "¢ so far" in _fn("costText")


def test_start_over_and_saving_a_key_only_wait_for_a_request_not_availability():
    # The server allows both while the builder is unavailable (say, computer control off).
    assert "discard.disabled = builderBusy()" in _fn("renderBuilder")
    assert '"/api/builder/discard", {}, (r) => (r && r.message) || null, builderBusy)' in JS
    assert "keyRow(key, builderBusy())" in _fn("renderCard")
    assert '"/api/builder/key", { name: key.name, value }, saved, builderBusy)' in _fn("keyRow")
    assert "locked = builderLocked" in JS and "if (locked()) return null" in _fn("builderRequest")


def test_the_chat_is_rendered_as_text_with_roles_and_enter_sends():
    line = _fn("chatLine")
    for role in ('"user"', '"assistant"'):
        assert role in line
    assert "msg ${who}" in line and "text: entry.text" in line
    assert 'api("POST", path, body)' in _fn("builderRequest")
    assert '"/api/builder/message", { text }' in JS
    assert 'event.key === "Enter" && !event.shiftKey' in JS


def test_every_builder_request_goes_through_api_and_sends_the_token():
    for path in ("message", "try", "key", "install", "change", "discard"):
        assert f'"/api/builder/{path}"' in JS
    assert 'api("GET", "/api/builder")' in JS
    # Nothing calls fetch() directly but api(), which always sets the token header.
    assert JS.count("fetch(") == 1 and "await fetch(path, options)" in JS
    assert 'headers: { "X-CARL-Token": TOKEN }' in JS


def test_builder_events_show_progress_and_refresh_on_done_never_in_the_live_lists():
    case = JS.split('case "builder":', 1)[1].split("break;", 1)[0]
    assert "builderEvent(event)" in case and "say(" not in case and "action(" not in case
    handler = _fn("builderEvent")
    assert "event.done" in handler and "loadBuilder()" in handler and "loadSkills()" in handler
    assert "builder.progress = event.text" in handler and "renderStatus()" in handler
    assert "addItem" not in handler
    # Progress from another tab's request locks this page's buttons until its "done".
    assert "!builder.inFlight" in handler and "builder.view.busy = true" in handler
    assert "renderBuilder()" in handler


def test_start_over_asks_twice_on_the_page_never_with_a_dialog():
    for dialog in ("confirm(", "alert(", "prompt("):
        assert dialog not in JS
    start = JS[JS.index('discardButton.addEventListener("click"') :].split("});", 1)[0]
    assert "discardTimer === null" in start and "/api/builder/discard" in start


def test_the_card_shows_what_the_skill_reaches_and_cant_do():
    card = _fn("renderCard")
    for part in ('"You say:"', '"What it does:"', '"Reaches:"', "card.sites.join", "CANT"):
        assert part in card
    assert "Can't: send anything, see your files or run programs." in JS
    assert "card.text_note" in card
    assert '"Problems:"' in card and "card.problems" in card
    # Sites are plain text: the page never makes a link.
    assert '"a"' not in JS and "href" not in JS


def test_a_key_box_is_write_only_and_password_managers_leave_it_alone():
    key = _fn("keyRow")
    # Masked by CSS, not a password box (managers would offer to save or fill it).
    assert 'type: "text"' in key and 'type: "password"' not in JS
    assert 'class: "key-input"' in key and ".key-input { -webkit-text-security: disc; }" in CSS
    for part in ('autocomplete: "off"', 'autocapitalize: "off"', "spellcheck: false"):
        assert part in key
    for attribute in (
        '["data-lpignore", "true"]',
        '["data-1p-ignore", ""]',
        '["data-bwignore", ""]',
        '["data-form-type", "other"]',
    ):
        assert attribute in key
    assert "input.setAttribute(name, value)" in key
    assert "maxLength: 200" in key
    assert 'input.value = ""' in key
    assert '"key saved"' in key and '"no key yet"' in key
    assert "key.where" in key and "goes to ${key.site}" in key
    assert '"/api/builder/key", { name: key.name, value }' in key
    # The value never goes back into the page: no input's value is set from the key.
    assert "value: key" not in key and "key.value" not in key


def test_try_it_and_install_only_after_a_try():
    inputs = _fn("tryInputs")
    assert '"Try it"' in inputs and '"/api/builder/try", { inputs }' in inputs
    assert '"select"' in inputs and "examples[choice.name]" in inputs and "choice.default" in inputs
    assert "examples.text" in inputs and "maxLength: spec.max_length" in inputs
    # Each label is tied to its input.
    assert "const id = `builder-try-${i}`" in inputs and "htmlFor: id" in inputs
    assert 'id: "builder-try-text"' in inputs and 'htmlFor: "builder-try-text"' in inputs
    assert "disabled: locked || !card.tried" in inputs
    assert '"Press Try it first"' in inputs
    assert '"/api/builder/install"' in inputs
    result = _fn("lastTry")
    assert "last.text" in result and "last.pages" in result and "last.summary" in result


def test_recipe_skills_get_a_tag_their_sites_and_a_change_button():
    row = _fn("skillRow")
    assert 'class: "badge recipe", text: "recipe"' in row and "skill.recipe" in row
    assert "skill.built" not in row and "badge built" not in row
    assert "skill.sites.join" in row
    assert 'text: "Change"' in row and "changeSkill(skill)" in row
    assert "builderLocked()" in row
    change = _fn("changeSkill")
    assert '"/api/builder/change", { slug: skill.slug }' in change
    assert "scrollIntoView" in change
    assert ".badge.recipe" in CSS and ".badge.built" not in CSS


def test_the_builder_styles_are_in_the_stylesheet_and_fit_a_phone():
    for rule in (".builder-chat", ".builder-card", ".builder-inputs", "#builder-discard.confirm"):
        assert rule in CSS
    phone = CSS[CSS.rindex("@media (max-width: 800px)") :]
    assert ".builder-inputs { grid-template-columns: 1fr; }" in phone


# --- The Eyes tab ---

EYES_TAB = HTML[HTML.index('id="tab-eyes"') : HTML.index("</main>")]


def test_the_eyes_tab_is_a_hidden_tabpanel_and_whitelisted():
    assert re.search(r'<button type="button" role="tab" data-tab="eyes"[^>]*>Eyes</button>', HTML)
    assert '<section id="tab-eyes" class="tab" role="tabpanel" hidden>' in HTML
    show = _fn("showTab")
    assert '["live", "settings", "personality", "apps", "eyes"].includes(name)' in show
    assert "eyes: loadEyes" in JS
    # Leaving the tab runs its leaver (the preview stops, the animators stop).
    assert "eyes: leaveEyes" in JS and "leavers[currentTab]()" in show
    # The grid isn't on the section, where it would beat .tab[hidden].
    assert ".tab.eyes" not in CSS and ".eyes-layout {" in CSS


def test_the_eyes_tab_has_its_list_states_editor_and_buttons():
    for part in (
        'id="eyes-list"',
        'id="eyes-add"',
        'id="eyes-add-name"',
        'id="eyes-add-ok"',
        'id="eyes-edit-left"',
        'id="eyes-edit-right"',
        'id="eyes-fields"',
        'id="eyes-robot"',
        'id="eyes-msg"',
    ):
        assert part in EYES_TAB, part
    for state in ("idle", "listening", "thinking", "asleep"):
        assert f'<select id="eyes-state-{state}"></select>' in EYES_TAB
        assert f'for="eyes-state-{state}"' in EYES_TAB
    for name, text in (
        ("save", "Save"),
        ("revert", "Revert"),
        ("reset", "Reset to default"),
        ("delete", "Delete"),
    ):
        button = re.search(rf'<button[^>]*id="eyes-{name}"[^>]*>([^<]*)<', EYES_TAB)
        assert button and button.group(1) == text and 'type="button"' in button.group(0)
    # Show on robot starts disabled; robot_looks turns it on.
    assert re.search(r'<input type="checkbox" id="eyes-robot" disabled>', EYES_TAB)
    assert "robot.disabled = !able" in _fn("renderRobotSwitch")
    assert "ex.view.robot_looks" in _fn("renderRobotSwitch")


def test_the_editor_builds_every_control_from_the_view():
    editor = _fn("renderEditor")
    for part in (
        "readOnly: builtin",  # a built-in keeps its name
        'id: "eyes-hint"',
        "maxLength: 80",
        '"CARL may use it"',
        'el("select", { id: "eyes-kind" })',
        'type: "color"',
        '"Right eye differs"',
        "CarlEyes.sideParams(look, 1)",  # the copy starts as the right eye draws now
        "ranges.ms",
        '"Blinks"',
        'ranges["anim.size"]',
        'ranges["anim.speed"]',
        "ranges[`detail.${look.kind}`]",  # the detail range per kind
    ):
        assert part in editor, part
    row = _fn("numberRow")
    assert 'type: "range"' in row and 'type: "number"' in row and "min: lo" in row
    assert "ranges[f]" in _fn("paramRows")
    assert "const NAME_RULE = /^[a-z]{2,20}$/" in JS  # the server's rule
    assert "NAME_RULE.test(name)" in _fn("addExpression")


def test_thumbnails_are_still_frames_except_the_selected_one():
    rows = _fn("renderExpressionList")
    assert "item.key === ex.selected" in rows
    assert "new CarlEyes.Animator(thumb.left, thumb.right)" in rows
    assert "drawStill(thumb, item.draft.look)" in rows
    assert "CarlEyes.drawLook(" in _fn("drawStill")


def test_unsaved_edits_are_kept_per_expression_and_marked_with_a_dot():
    assert "thumb.dot.hidden = !isDirty(item)" in _fn("edited")
    assert 'class: "dot"' in _fn("renderExpressionList")
    # A fresh view keeps drafts with unsaved edits (eyes_tab.js mergeItems; run in node
    # by test_dashboard_page_node.py).
    assert "mergeItems(ex.items, view.library.expressions, newKey)" in _fn("setEyesView")
    # Save sends the saved library with only this expression's draft, as it was sent.
    save = _fn("saveExpression")
    assert "const sent = clone(d)" in save
    assert "if (other === item) expressions.push(sent)" in save
    assert "else if (other.saved) expressions.push(other.saved)" in save
    # Edits made during the save are kept, under the saved name.
    assert "canon(item.draft) === canon(sent)" in save and "item.key = sent.name" in save
    assert "ex.selected = sent.name" in save
    assert "item.draft = clone(item.base)" in _fn("revertExpression")


def test_every_put_sends_the_version_and_a_409_reloads_keeping_the_drafts():
    put = _fn("putLibrary")
    assert "{ ...body, version: ex.view.version }" in put
    assert "error.status === 409" in put
    assert 'setEyesView(await api("GET", "/api/expressions"))' in put
    # The resets are DELETEs, with no version.
    assert 'api("DELETE", `/api/expressions/${encodeURIComponent(item.saved.name)}`)' in JS


def test_every_eyes_request_goes_through_api_with_the_token():
    for call in (
        'api("GET", "/api/expressions")',
        'api("PUT", "/api/expressions", { ...body, version: ex.view.version })',
        'api("DELETE", `/api/expressions/${encodeURIComponent(item.saved.name)}`)',
    ):
        assert call in JS, call
    # Both preview queues (the eyes' and the head's) get app.js's api(), which sets the
    # token, and nothing else.
    assert JS.count("createPreview({\n    api,") == 2
    assert JS.count("createPreview(") == 2
    assert 'path: "/api/expressions/pose-preview",' in JS
    assert 'stopPath: "/api/expressions/pose-preview/stop",' in JS
    for script in STATIC_DIR.glob("*.js"):
        text = script.read_text(encoding="utf-8")
        assert "sendBeacon" not in text and "XMLHttpRequest" not in text, script.name
    assert 'deps.api("POST", path, body, options({}))' in TAB
    assert '.api("POST", stopPath, undefined, options(extra))' in TAB
    assert "const path = deps.path || PREVIEW_PATH;" in TAB
    assert "const stopPath = deps.stopPath || STOP_PATH;" in TAB
    assert "stopRequest({ keepalive: true })" in TAB
    assert 'PREVIEW_PATH = "/api/expressions/preview"' in TAB
    assert 'STOP_PATH = "/api/expressions/preview/stop"' in TAB
    # Both time out after 5 s.
    assert "AbortSignal.timeout(REQUEST_MS)" in JS and "const REQUEST_MS = 5000" in JS
    assert JS.count("fetch(") == 1 and 'headers: { "X-CARL-Token": TOKEN }' in JS
    assert "fetch(" not in TAB and "fetch(" not in EYES


def test_errors_go_under_their_field_by_the_where_prefix_and_the_rest_in_one_line():
    show = _fn("showEyesErrors")
    assert "routeErrors(errors, prefix, (field) => ex.fields.has(field))" in show
    assert 'general.join(" ")' in show
    route = TAB.split("function routeErrors(", 1)[1].split(END, 1)[0]
    assert 'text.indexOf(": ")' in route and "where.startsWith(`${prefix} `)" in route
    assert "general.push(text)" in route
    assert 'eyesFailed(error, d.name, "Not saved: see above.")' in _fn("saveExpression")
    # A preview's errors start with "look".
    assert 'showEyesErrors(error.data.errors, "look"' in _fn("previewFailed")
    # The field keys match the server's wording: "left radius", "anim detail", "hint".
    assert "`${side} ${f}`" in _fn("paramRows")
    editor = _fn("renderEditor")
    for key in ('"anim detail"', '"anim size"', 'fieldRow("hint"', 'fieldRow("name"', '"ms"'):
        assert key in editor, key


def test_previews_are_throttled_to_ten_a_second_one_at_a_time():
    # The behaviour is run in node (test_dashboard_page_node.py); here, the wiring.
    assert "const PREVIEW_MS = 100" in TAB
    assert "PREVIEW_MS - (deps.now() - s.lastSent)" in TAB
    assert "s.again = true" in TAB and "s.queue = s.queue.then(" in TAB
    assert "if (gen !== s.gen) return; // a stop came after it was queued" in TAB
    assert "preview.edited()" in _fn("queuePreview")
    assert "queuePreview()" in _fn("edited")


def test_every_preview_release_trigger_is_listened_to():
    # The switch going off, the page hiding, leaving the tab, pagehide and the socket.
    assert 'else previewOff("", true)' in JS[JS.index('$("eyes-robot").addEventListener') :]
    hidden = JS[JS.rindex('document.addEventListener("visibilitychange"') :].split("});", 1)[0]
    # Hidden: the ordered stop and one at once (keepalive).
    assert 'previewOff("Stopped: the page was hidden.", true, true)' in hidden
    assert '"hidden"' in hidden
    assert 'previewOff("", true)' in _fn("leaveEyes")
    assert 'window.addEventListener("pagehide", stopPreviewNow)' in JS
    now = _fn("stopPreviewNow")
    assert "preview.off(false, true)" in now and '$("eyes-robot").checked = false' in now
    close = JS[JS.index('socket.addEventListener("close"') :].split("});", 1)[0]
    assert "previewOff(" in close
    assert "preview.off(stop, now)" in _fn("previewOff")
    off = TAB.split("    function off(", 1)[1].split("\n    }\n", 1)[0]
    for part in (
        "s.gen += 1",
        "clearTimer()",
        "if (ordered)",
        "if (now) stopRequest({ keepalive: true })",
    ):
        assert part in off, part


def test_a_refused_or_ended_preview_turns_the_switch_off():
    failed = _fn("previewFailed")
    assert "error.status === 409" in failed and "previewOff(error.message, false)" in failed
    ended = _fn("eyesLookEvent")
    assert "preview.ended(event)" in ended and 'previewOff("Preview ended.", false)' in ended
    # Ended: not a preview, while on, and no stop of ours outstanding.
    assert "event.preview === false && s.on && s.stops === 0 && !s.busy" in TAB
    assert "PREVIEW_QUIET_MS" not in JS
    assert "eyesLookEvent(event)" in JS.split('case "look":', 1)[1].split("break;", 1)[0]


def test_eyes_tab_js_is_served_before_app_js_and_never_touches_the_page():
    assert STATIC_FILES["eyes_tab.js"].startswith("text/javascript")
    tab = HTML.index('<script src="/static/eyes_tab.js" defer></script>')
    assert tab < HTML.index('<script src="/static/app.js" defer></script>')
    assert "window.CarlEyesTab" in TAB
    for sink in ("document", "innerHTML", "eval(", "Function(", "fetch(", "localStorage"):
        assert sink not in TAB, sink


def test_the_eyes_tab_renders_text_only():
    tab_js = JS[JS.index("-- the eyes tab") :]
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "Function("):
        assert sink not in tab_js
    assert ".style." not in tab_js and 'setAttribute("style"' not in tab_js
    assert not re.search(r"\.on[a-z]+\s*=", tab_js)
    assert not re.search(r"\son[a-z]+=", EYES_TAB)
    for dialog in ("confirm(", "alert(", "prompt("):
        assert dialog not in tab_js


# --- The Head section (head poses) ---

HEAD = EYES_TAB.split('class="panel eyes-head"', 1)[-1]


def test_the_head_section_follows_the_editor_with_its_controls():
    assert EYES_TAB.index('class="eyes-layout"') < EYES_TAB.index('class="panel eyes-head"')
    assert "<h2>Head</h2>" in HEAD
    assert "It holds still while CARL listens, then turns to the thinking pose." in HEAD
    for part in ('id="head-fields"', 'id="head-msg"', 'id="head-robot-msg"'):
        assert part in HEAD, part
    assert '<p id="head-msg" class="msg" role="status" aria-live="polite"></p>' in HEAD
    assert re.search(
        r'<label id="head-robot-label" class="switch">'
        r'<input type="checkbox" id="head-robot" disabled> Move on robot</label>',
        HEAD,
    )
    for name, text in (("save", "Save"), ("revert", "Revert"), ("reset", "Reset to default")):
        button = re.search(rf'<button[^>]*id="head-{name}"[^>]*>([^<]*)<', HEAD)
        assert button and button.group(1) == text and 'type="button"' in button.group(0)
    # Move on robot is enabled only when the robot takes poses.
    switch = _fn("renderHeadSwitch")
    assert "ex.view.robot_poses" in switch and "robot.disabled = !able" in switch
    assert ".eyes-head {" in CSS and ".head-fields {" in CSS


def test_the_head_fields_are_built_from_the_view():
    render = _fn("renderHead")
    assert "view.head_states" in render and 'el("h3"' in render
    assert '"Asleep (the robot keeps a copy)"' in JS
    row = _fn("headRow")
    for part in (
        'type: "range"',
        'type: "number"',
        "min: lo",
        "max: hi",
        "step: 1",
        "`head-f-${state}-${field}`",
        "ex.view.head_ranges[field]",
        "hd.active = state",
        "headPreview.edited()",
    ):
        assert part in row, part
    for label in ('"Turn (left/right)"', '"Tilt (up/down)"', '"Speed (°/s)"'):
        assert label in JS, label
    # A fresh view keeps the head's unsaved edits (eyes_tab.js mergeHead).
    assert "mergeHead(" in _fn("setEyesView")


def test_the_head_saves_through_put_library_with_the_version_and_token():
    save = _fn("saveHead")
    assert "const sent = clone(hd.draft)" in save
    assert (
        "putLibrary({ expressions: ex.view.library.expressions, "
        "states: ex.view.library.states, head: sent }" in save
    )
    assert '"Saved: the robot uses it at once."' in save
    reset = _fn("resetHead")
    assert "head: clone(ex.view.head_defaults)" in reset and "putLibrary(" in reset
    assert '"Back to the defaults."' in reset
    # Never a DELETE: `head` is also a legal expression name.
    assert "/api/expressions/head" not in JS
    # Busy: the head's buttons wait for any library change from this page.
    assert "hd.busy || ex.busy" in _fn("updateHeadButtons")
    assert "updateHeadButtons()" in _fn("putLibrary")


def test_revert_copies_the_saved_poses_so_edits_never_touch_them():
    # mergeHead's base is the view's own object: the draft must be a copy of it.
    assert "hd.draft = clone(hd.base)" in _fn("revertHead")
    assert not re.search(r"\bdraft\s*=\s*hd\.(base|saved)\b", JS)


def test_the_head_rows_wait_while_a_save_or_reset_runs():
    # A reset's answer replaces the draft: the rows are disabled meanwhile, so no edit
    # made during it can be dropped.
    buttons = _fn("updateHeadButtons")
    assert "const busy = hd.busy || ex.busy" in buttons
    assert "for (const { slider, box } of hd.inputs.values())" in buttons
    assert "slider.disabled = busy" in buttons and "box.disabled = busy" in buttons
    assert "hd.inputs.set(`${state} ${field}`, { state, field, slider, box })" in _fn("headRow")
    # Disabled before the request, enabled again on every path (finally, after busy).
    for name in ("saveHead", "resetHead"):
        body = _fn(name)
        assert body.index("hd.busy = true;\n    updateHeadButtons();") < body.index("putLibrary(")
        finally_ = body.split("} finally {", 1)[1]
        assert finally_.index("hd.busy = false") < finally_.index("updateHeadButtons()")
    put = _fn("putLibrary")
    assert put.index("updateHeadButtons()") < put.index("try {")
    assert "updateHeadButtons()" in put.split("} finally {", 1)[1]
    # A 409 reloads inside putLibrary; its finally and the caller's still re-enable.
    reset_expr = _fn("resetExpression")
    assert "updateHeadButtons()" in reset_expr.split("} finally {", 1)[1]


def test_a_library_load_updates_the_head_rows_in_place():
    render = _fn("renderHead")
    # Rebuilt only for a new set of states or ranges (or no rows yet).
    assert (
        "JSON.stringify([view.head_states, HEAD_FIELDS.map((field) => view.head_ranges[field])])"
        in render
    )
    assert "if (shape === hd.shape && box.firstChild) {" in render
    in_place = render.split("if (shape === hd.shape && box.firstChild) {", 1)[1].split("}", 1)[0]
    assert "updateHeadInputs();" in in_place and "return;" in in_place
    assert "hd.fields.clear()" not in in_place and "replaceChildren" not in in_place
    assert render.index("hd.shape = shape;") > render.index("updateHeadInputs();")
    # The values come from the draft, never into the input being used.
    inputs = _fn("updateHeadInputs")
    assert "const focused = document.activeElement" in inputs
    assert "slider !== focused" in inputs and "box !== focused" in inputs
    assert "hd.draft[state]" in inputs
    # The rows' error messages are cleared only by the head's own save, reset or revert.
    assert "clearHeadMessages()" not in render
    for name in ("saveHead", "resetHead", "revertHead"):
        assert "clearHeadMessages()" in _fn(name), name
    assert "inputs: new Map()" in JS and "shape: null" in JS


def test_head_errors_go_under_their_row():
    show = _fn("showHeadErrors")
    assert "routeErrors(errors, prefix" in show and "hd.fields" in show
    assert 'showHeadErrors(error.data.errors, "head"' in JS  # "head thinking pan: …"
    assert 'showHeadErrors(error.data.errors, "pose"' in _fn("headPreviewFailed")  # "pose pan: …"


def test_every_head_preview_release_trigger_is_listened_to():
    listener = JS[JS.index('$("head-robot").addEventListener("change"') :].split("});", 1)[0]
    assert 'headPreviewOff("", true)' in listener and "headPreviewOn()" in listener
    hidden = JS[JS.rindex('document.addEventListener("visibilitychange"') :].split("});", 1)[0]
    assert 'headPreviewOff("Stopped: the page was hidden.", true, true)' in hidden
    assert 'headPreviewOff("", true)' in _fn("leaveEyes")
    assert 'window.addEventListener("pagehide", stopHeadPreviewNow)' in JS
    now = _fn("stopHeadPreviewNow")
    assert "headPreview.off(false, true)" in now and '$("head-robot").checked = false' in now
    close = JS[JS.index('socket.addEventListener("close"') :].split("});", 1)[0]
    assert 'headPreviewOff("Preview ended: CARL disconnected.", true)' in close
    assert "headPreview.off(stop, now)" in _fn("headPreviewOff")
    # The server ending it (leaving idle, the 60 s cap, another page): a pose event.
    assert 'case "pose":' in JS
    assert "headPoseEvent(event)" in JS.split('case "pose":', 1)[1].split("break;", 1)[0]
    ended = _fn("headPoseEvent")
    assert (
        "headPreview.ended(event)" in ended and 'headPreviewOff("Preview ended.", false)' in ended
    )
    failed = _fn("headPreviewFailed")
    assert "error.status === 409" in failed and "headPreviewOff(error.message, false)" in failed
    assert "error.status === 403" in failed and "location.reload()" in failed
    assert '"On: the head moves while CARL is idle."' in JS
    # A robot coming or going re-reads robot_poses too.
    refresh = _fn("refreshRobotLooks")
    assert "ex.view.robot_poses = Boolean(view && view.robot_poses)" in refresh
    assert "renderHeadSwitch()" in refresh


def test_the_head_preview_sends_the_active_states_pose():
    block = JS[JS.index("const headPreview = createPreview({") :].split("});", 1)[0]
    assert 'key: "pose",' in block
    assert "clone(hd.draft[hd.active])" in block and block.count("value: () =>") == 1
    assert "onError: headPreviewFailed" in block


# --- Task 6 review follow-ups ---


def test_a_failed_look_load_while_online_retries_once_after_five_seconds():
    load = JS.split("async function loadLook(", 1)[1].split(END, 1)[0]
    assert "eye.online && eye.retry === null" in load
    assert "eye.retry = null;" in load and "}, 5000)" in load


def test_the_animators_first_set_snaps():
    setter = EYES.split("    set(look, now = performance.now(), options = {}) {", 1)[1]
    setter = setter.split("\n    frame(now) {", 1)[0]
    assert "const first = this.look === null" in setter
    assert "this._specialStart = now - GROW_MS" in setter  # an animation: already grown
    assert "if (first || (snap && steady))" in setter
    assert "this._tweens[0].set(left)" in setter


def test_a_settled_tween_returns_its_target_and_still_frames_are_skipped():
    at = EYES.split("    at(now) {", 1)[1].split("\n    }\n", 1)[0]
    assert "if (this._duration <= 0) return this._to;" in at
    frame = EYES.split("    frame(now) {", 1)[1]
    assert "if (still && this._quiet && !this._dirty) return;" in frame


def test_every_canned_line_has_a_label():
    from desk_buddy.brain.personality import LINE_NAMES

    start = JS.index("const LINE_LABELS = {")
    labels = JS[start : JS.index("};", start)]
    for name in LINE_NAMES:
        assert re.search(rf"\n\s+{name}: \"", labels), name
    assert 'welcome_back: "Welcome back (after you\'ve been away)"' in labels


def test_a_snapshot_is_fetched_with_the_token_and_shown_through_a_blob_url():
    body = _fn("snapshot")
    assert "event.snapshot_id" in body  # never `id`: the bus sets that on every event
    assert 'api("GET", `/api/camera/snapshot/${id}`, undefined, { raw: true' in body
    assert "if (raw) return response;" in _fn("api")  # api() sends the token
    assert "URL.createObjectURL(blob)" in body
    assert '"(no longer kept)"' in body and "404" in body
    assert "isConnected" in body  # a line removed meanwhile never gets a URL
    assert 'case "snapshot":' in JS
    assert '"(reload the page to see it)"' in body and "403" in body  # no reload by itself
    assert "location.reload" not in body
    assert 'blob.type !== "image/jpeg"' in body
    assert body.index('blob.type !== "image/jpeg"') < body.index("URL.createObjectURL")


def test_a_snapshot_goes_under_its_own_ok_look_line_or_nowhere():
    body = _fn("snapshot")
    assert 'li.classList.contains("ok")' in body and 'tool.textContent === "look"' in body
    assert 'li.getAttribute("data-snapshot-id") === String(id)' in body
    assert "lines[0]" not in body  # no guessing: no matching line, no picture
    line = _fn("action")
    assert '"data-snapshot-id": lookSnapshotId(event)' in line
    ids = _fn("lookSnapshotId")
    assert 'event.tool === "look" && event.outcome === "ok"' in ids


def test_every_removed_line_lets_go_of_its_snapshot():
    drop = _fn("dropItem")
    assert "URL.revokeObjectURL" in drop
    # Trimming and clearing both go through dropItem; nothing else removes a line.
    assert "dropItem(list.firstElementChild)" in _fn("addItem")
    assert "dropItem(item)" in _fn("clearLists")
    assert 'replaceChildren();\n    for (const item of [...$("actions")' in JS
    assert '$("actions").replaceChildren()' not in JS


def test_the_camera_chip_sits_next_to_the_robots_and_follows_camera_events():
    status = _fn("loadStatus")
    assert status.index("chip(robotText") < status.index("cameraChip,")
    assert "renderCameraChip()" in status
    chip = _fn("renderCameraChip")
    assert "cameraStatus.enabled" in chip and ".hidden" in chip
    assert 'case "camera":' in JS


def test_the_thumbnail_is_kept_small():
    assert ".action .snapshot-img" in CSS
    assert "width: 160px" in CSS
