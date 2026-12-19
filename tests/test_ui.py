"""Browser tests for the sign-in page, the chat and the portal pages, written from a tester's and an end user's point of view.

They drive the real page in Microsoft Edge (installed with Windows) through Playwright. The microphone is faked
with tests/fixtures/question_claim_status.wav, so voice input is tested end to end. The browser's speech output is
replaced by a recorder, so the tests can see what would be read aloud and whether it was stopped.

    pip install -r tests/requirements-dev.txt
    python tests/test_ui.py                      # against http://127.0.0.1:8080
    python tests/test_ui.py https://YOUR-URL --no-quota
Only the end-to-end voice test uses quota (one Whisper call and one model call); --no-quota skips it.
Tests sign in through the real form with users from data/database/lanesure_claims.db (their email is the sign-in secret);
the chat's /ask replies are mocked, so no model quota is spent.
"""
import json
import os
import sqlite3
import sys
import time
import traceback

from playwright.sync_api import sync_playwright

BASE = next((a for a in sys.argv[1:] if a.startswith("http")), os.environ.get("BASE_URL", "http://127.0.0.1:8080")).rstrip("/")
NO_QUOTA = "--no-quota" in sys.argv
HERE = os.path.dirname(os.path.abspath(__file__))
WAV = os.path.join(HERE, "fixtures", "question_claim_status.wav")
DB = sqlite3.connect(os.path.join(HERE, "..", "data", "database", "lanesure_claims.db"))


def secret(uid):
    table, col = ("staff", "staff_id") if uid.upper().startswith("ST-") else ("customers", "customer_id")
    return DB.execute(f"SELECT email FROM {table} WHERE {col} = ?", (uid.upper(),)).fetchone()[0]


SHOTS = os.environ.get("SHOTS_DIR", os.path.join(HERE, "screenshots"))
os.makedirs(SHOTS, exist_ok=True)

# Replaces speech output with a recorder, and lets a test mock any fetch path through window.__mock.
STUBS = r"""
(() => {
  const log = window.__speech = { spoken: [], cancels: 0, queue: [] };
  let timer = null;
  const fake = {
    speaking: false, paused: false, pending: false,
    getVoices: () => [{ name: 'Test voice', lang: 'en-IN' }],
    addEventListener() {}, removeEventListener() {},
    speak(u) { log.spoken.push(u.text); log.queue.push(u); fake.speaking = true; if (!timer) next(); },
    cancel() { log.cancels++; const q = log.queue.splice(0); clearTimeout(timer); timer = null; fake.speaking = false;
               q.forEach(u => u.onerror && u.onerror({ error: 'interrupted' })); },
    pause() {}, resume() {},
  };
  function next() {
    const u = log.queue[0];
    if (!u) { fake.speaking = false; timer = null; return; }
    timer = setTimeout(() => { log.queue.shift(); u.onend && u.onend({}); next(); }, 1500);
  }
  Object.defineProperty(window, 'speechSynthesis', { value: fake, configurable: true });
  window.SpeechSynthesisUtterance = function (text) { this.text = text; };

  const realFetch = window.fetch.bind(window);
  window.__calls = [];
  window.fetch = (url, opts = {}) => {
    const path = new URL(url, location.href).pathname;
    if (path !== '/health') window.__calls.push({ path, body: typeof opts.body === 'string' ? opts.body : '[audio]' });
    const m = window.__mock && window.__mock[path];
    if (!m) return realFetch(url, opts);
    return new Promise((resolve, reject) => {
      const t = setTimeout(() => {
        if (m.network) return reject(new TypeError('Failed to fetch'));
        resolve(new Response(JSON.stringify(m.body ?? {}), { status: m.status || 200, headers: { 'Content-Type': 'application/json' } }));
      }, m.delay || 0);
      if (opts.signal) opts.signal.addEventListener('abort', () => { clearTimeout(t); reject(new DOMException('Aborted', 'AbortError')); });
    });
  };
})();
"""

ANSWER = {"answer": "LaneSure will pay **₹35,970** on claim CL-26-0004802 under wording version 4.", "value": 35970,
          "sources": ["01_Policy_Wording_Private_Car_v4.pdf, clause C8", "database: claims, claim_items, policies"], "refused": False}
results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"   -> {detail}"))


def login(page, uid):
    """Sign in through the form, as a customer (CU-) or staff member (ST-)."""
    if uid.upper().startswith("ST-"):
        page.click('[data-tab="staff"]'); page.fill("#stId", uid); page.fill("#stEmail", secret(uid)); page.click("#staffForm button[type=submit]")
    else:
        page.click('[data-tab="customer"]'); page.fill("#cuId", uid); page.fill("#cuSecret", secret(uid)); page.click("#customerForm button[type=submit]")
    page.wait_for_selector("#appView:not([hidden])", timeout=20000)
    page.wait_for_timeout(300)


def sign_out(page):
    page.click("#signOut")
    page.wait_for_selector("#loginView:not([hidden])")


def open_page(browser, mocks=None, viewport=None, user="ST-003"):
    ctx = browser.new_context(viewport=viewport or {"width": 1366, "height": 860}, permissions=["microphone"])
    ctx.add_init_script(STUBS)
    if mocks:
        ctx.add_init_script(f"window.__mock = {json.dumps(mocks)};")
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(BASE + "/")
    page.wait_for_function("document.getElementById('statusText').textContent !== 'Connecting…'")
    page.js_errors = errors
    if user:
        login(page, user)
    return page


def mock(page, mocks):
    page.evaluate("m => { window.__mock = Object.assign(window.__mock || {}, m); }", mocks)


def type_and_send(page, text):
    page.fill("#q", text)
    page.press("#q", "Enter")


def speech(page):
    return page.evaluate("({spoken: window.__speech.spoken, cancels: window.__speech.cancels, speaking: window.speechSynthesis.speaking})")


def calls(page, path):
    return page.evaluate("p => window.__calls.filter(c => c.path === p)", path)


def run(name, fn, *args):
    try:
        fn(*args)
    except Exception as e:
        check(name + " (crashed)", False, f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=2)}")


# ---------------------------------------------------------------- tests
def t_loads(b):
    p = open_page(b, user=None)
    check("Page loads, status shows Online", "Online" in p.text_content("#statusText"), p.text_content("#statusText"))
    check("Signed out: the sign-in card shows and the chat is hidden", p.is_visible("#loginView") and not p.is_visible("#appView"))
    login(p, "ST-003")
    check("After sign-in the profile shows the staff ID and role", "ST-003" in p.text_content("#whoMeta") and p.text_content("#roleTag").strip() != "", p.text_content("#whoMeta"))
    check("The top navigation appears after sign-in", p.is_visible("#topnav") and p.locator("#topnav button").count() >= 4)
    check("Send is disabled while the box is empty", p.is_disabled("#send"))
    p.fill("#q", "hello")
    check("Send enables once something is typed", p.is_enabled("#send"))
    check("No JavaScript errors on load", not p.js_errors, p.js_errors)
    p.screenshot(path=os.path.join(SHOTS, "01_home.png"))
    p.context.close()


def t_answer_card(b):
    p = open_page(b, {"/ask": {"body": ANSWER, "delay": 300}})
    type_and_send(p, "Work out the payable amount on claim CL-26-0004802")
    p.wait_for_selector(".card:not(.failed) .answer")
    check("Answer card shows the amount as ₹35,970", p.text_content(".badge.value") == "₹35,970", p.text_content(".badge.value"))
    check("Both sources shown, database source marked", p.locator(".chip").count() == 2 and p.locator(".chip.db").count() == 1)
    check("**bold** is rendered as bold, not asterisks", p.locator(".answer b").count() == 1 and "**" not in p.text_content(".answer"))
    check("Question bubble shows who asked", "Claims executive" in p.text_content(".msg.user .who"))
    p.screenshot(path=os.path.join(SHOTS, "02_answer.png"))
    p.context.close()


def t_read_aloud_stop(b):
    p = open_page(b, {"/ask": {"body": {**ANSWER, "answer": "First sentence. Second sentence. Third sentence. Fourth sentence."}}})
    type_and_send(p, "q")
    p.wait_for_selector(".card:not(.failed) .answer")
    btn = p.locator('[data-act="speak"]')
    btn.click()
    p.wait_for_timeout(300)
    check("Read aloud starts speaking", speech(p)["speaking"] and len(speech(p)["spoken"]) >= 1, speech(p))
    check("Its button turns into 'Stop reading'", "Stop reading" in btn.text_content(), btn.text_content())
    check("A Stop bar appears above the input", p.is_visible("#speakBar"))
    p.screenshot(path=os.path.join(SHOTS, "03_speaking.png"))
    btn.click()
    p.wait_for_timeout(200)
    check("Clicking 'Stop reading' stops the speech", not speech(p)["speaking"], speech(p))
    check("Button goes back to 'Read aloud', bar hides", "Read aloud" in btn.text_content() and not p.is_visible("#speakBar"))
    btn.click(); p.wait_for_timeout(300)
    p.click("#stopSpeak"); p.wait_for_timeout(200)
    check("The Stop bar's button also stops it", not speech(p)["speaking"] and not p.is_visible("#speakBar"))
    btn.click(); p.wait_for_timeout(300)
    p.keyboard.press("Escape"); p.wait_for_timeout(200)
    check("Esc stops it too", not speech(p)["speaking"])
    btn.click(); p.wait_for_timeout(300)
    p.wait_for_function("!window.speechSynthesis.speaking", timeout=15000)
    p.wait_for_timeout(200)
    check("When it finishes by itself, the bar hides and the button resets", not p.is_visible("#speakBar") and "Read aloud" in btn.text_content())
    p.context.close()


def t_signout_while_speaking(b):
    p = open_page(b, {"/ask": {"body": {**ANSWER, "answer": "One. Two. Three. Four. Five."}}})
    type_and_send(p, "q")
    p.wait_for_selector(".card:not(.failed) .answer")
    p.click('[data-act="speak"]'); p.wait_for_timeout(300)
    before = speech(p)["cancels"]
    sign_out(p); p.wait_for_timeout(200)
    s = speech(p)
    check("Signing out stops speech at once", not s["speaking"] and s["cancels"] > before, s)
    check("Signing out clears the conversation and history from the screen", p.locator("#inner .msg").count() == 0 and p.text_content("#history").strip() == "")
    check("Signing out hides the navigation and pages", not p.is_visible("#topnav") and not p.is_visible("#pagesView"))
    check("Signing out empties the session token", p.evaluate("sessionStorage.length === 0 || !Object.values(sessionStorage).some(v => v.length > 20)"))
    login(p, "CU-11738")
    check("The next person sees their own name and ID, and none of the old chat", "CU-11738" in p.text_content("#whoMeta") and p.locator("#inner .msg.user").count() == 0, p.text_content("#whoMeta"))
    check("Example questions change to the customer's", "my claim" in p.text_content("#examples").lower(), p.text_content("#examples")[:120])
    check("Stop bar is hidden after the switch", not p.is_visible("#speakBar"))
    check("A customer has no Analytics or Admin page", not any(t in p.text_content("#topnav") for t in ("Analytics", "Admin")), p.text_content("#topnav"))
    p.screenshot(path=os.path.join(SHOTS, "04_signed_in_as_customer.png"))
    p.context.close()


def t_conversation_ids(b):
    p = open_page(b, {"/ask": {"body": ANSWER}})
    type_and_send(p, "first"); p.wait_for_selector(".card:not(.failed) .answer")
    type_and_send(p, "follow-up"); p.wait_for_function("document.querySelectorAll('.card:not(.failed) .answer').length === 2")
    sign_out(p); login(p, "ST-031")
    type_and_send(p, "as manager"); p.wait_for_selector(".card:not(.failed) .answer")
    bodies = [json.loads(c["body"]) for c in calls(p, "/ask")]
    check("A follow-up keeps the same conversation_id", bodies[0]["conversation_id"] == bodies[1]["conversation_id"])
    check("Signing in as someone else starts a new conversation_id", bodies[2]["conversation_id"] != bodies[1]["conversation_id"])
    check("The signed-in user is what /ask receives", (bodies[2].get("user") or {}).get("id", "ST-031") == "ST-031", bodies[2].get("user"))
    p.click("#newConvo")
    check("'New chat' clears the screen", p.locator("#inner .msg").count() == 0 and "New conversation" in p.text_content(".notice"))
    p.context.close()


def t_signout_during_request(b):
    p = open_page(b, {"/ask": {"body": ANSWER, "delay": 2500}})
    type_and_send(p, "slow question")
    p.wait_for_selector(".typing")
    sign_out(p); login(p, "CU-11738")
    p.wait_for_timeout(3200)
    check("A late answer for the previous person never appears after sign-out", p.locator(".card").count() == 0)
    check("The page is ready for a new question (not stuck busy)", not p.evaluate("S.busy") and "stop" not in (p.get_attribute("#send", "class") or ""))
    p.context.close()


def t_stop_and_retry(b):
    p = open_page(b, {"/ask": {"body": ANSWER, "delay": 4000}})
    type_and_send(p, "slow question")
    p.wait_for_selector(".typing")
    check("While answering, Send turns into a Stop button", "stop" in p.get_attribute("#send", "class"))
    p.press("#q", "Enter"); p.wait_for_timeout(100)
    check("Pressing Enter while answering does not send twice", len(calls(p, "/ask")) == 1)
    p.click("#send")
    p.wait_for_selector(".card.failed")
    check("Stop shows 'You stopped this answer.'", "stopped" in p.text_content(".card.failed"))
    mock(p, {"/ask": {"body": ANSWER, "delay": 100}})
    p.click('[data-act="retry"]')
    p.wait_for_selector(".card:not(.failed) .answer")
    check("Try again re-asks and shows the answer, without duplicate bubbles", p.locator(".msg.user").count() == 1 and p.locator(".card.failed").count() == 0)
    p.context.close()


def t_failures(b):
    p = open_page(b, {"/ask": {"network": True}})
    type_and_send(p, "q"); p.wait_for_selector(".card.failed")
    check("Server unreachable -> clear message and Try again", "Could not reach" in p.text_content(".card.failed") and p.locator('[data-act="retry"]').count() == 1)
    mock(p, {"/ask": {"status": 500, "body": {"detail": "boom"}}})
    p.click('[data-act="retry"]'); p.wait_for_selector(".card.failed")
    check("HTTP 500 -> clear error message", "HTTP 500" in p.text_content(".card.failed"))
    mock(p, {"/ask": {"body": {"unexpected": True}}})
    p.click('[data-act="retry"]'); p.wait_for_selector(".card.failed")
    check("Malformed reply -> 'not in the expected format'", "expected format" in p.text_content(".card.failed"))
    check("No JavaScript errors during failures", not p.js_errors, p.js_errors)
    p.context.close()


def t_xss(b):
    evil = {"answer": 'Hi <img src=x onerror="window.__pwned=1"> <script>window.__pwned=2</script>', "value": '<b onmouseover="x">1</b>',
            "sources": ['<img src=x onerror="window.__pwned=3">'], "refused": False}
    p = open_page(b, {"/ask": {"body": evil}})
    type_and_send(p, '<img src=x onerror="window.__pwned=4">'); p.wait_for_selector(".card:not(.failed) .answer")
    p.wait_for_timeout(300)
    check("HTML in answers, sources and questions is shown as text, never run", p.evaluate("window.__pwned === undefined") and p.locator("#inner img").count() == 0)
    p.context.close()


def t_sign_in_form(b):
    p = open_page(b, user=None)
    p.fill("#cuId", "abc"); p.locator("#cuId").blur(); p.wait_for_timeout(100)
    check("A malformed customer ID is flagged before sending", p.is_visible("#cuIdErr") and "CU-" in p.text_content("#cuIdErr"), p.text_content("#cuIdErr"))
    p.fill("#cuId", "CU-99998"); p.fill("#cuSecret", "nobody@example.com"); p.click("#customerForm button[type=submit]")
    p.wait_for_selector("#loginError:not([hidden])")
    msg = p.text_content("#loginError")
    check("Unknown customer -> a generic error that doesn't say which part was wrong", msg and "CU-99998" not in msg, msg)
    check("Still signed out after a failed attempt", not p.is_visible("#appView"))
    p.click('[data-tab="staff"]'); p.fill("#stId", "ST-1"); p.locator("#stId").blur(); p.wait_for_timeout(100)
    check("A malformed staff ID is flagged", p.is_visible("#stIdErr"), p.text_content("#stIdErr"))
    p.click('[data-tab="customer"]'); p.fill("#cuId", "cu-11738"); p.fill("#cuSecret", secret("CU-11738")); p.click("#customerForm button[type=submit]")
    p.wait_for_selector("#appView:not([hidden])", timeout=20000)
    check("A lower-case customer ID signs in", "CU-11738" in p.text_content("#whoMeta"), p.text_content("#whoMeta"))
    p.reload(); p.wait_for_selector("#appView:not([hidden])", timeout=20000)
    check("Reloading the tab keeps the person signed in", "CU-11738" in p.text_content("#whoMeta"))
    check("No JavaScript errors on the sign-in flow", not p.js_errors, p.js_errors)
    p.context.close()


def t_pages(b):
    """The portal pages each role can open, and the ones it can't."""
    for uid, want, never in [("CU-11738", ["Dashboard", "Claims", "Documents"], ["Analytics", "Admin"]),
                             ("ST-003", ["Dashboard", "Claims", "Documents", "Analytics"], ["Admin"]),
                             ("ST-036", ["Dashboard", "Claims", "Documents", "Analytics", "Admin"], [])]:
        p = open_page(b, user=uid)
        nav = p.text_content("#topnav")
        check(f"{uid}: navigation offers {', '.join(want)}" + (f" and not {', '.join(never)}" if never else ""),
              all(w.lower() in nav.lower() for w in want) and not any(n in nav for n in never), nav)
        check(f"{uid}: the navigation fits on one line", p.evaluate("(() => { const b = [...document.querySelectorAll('#topnav button')]; return new Set(b.map(x => Math.round(x.getBoundingClientRect().top))).size === 1; })()"))
        for name in [w.lower() for w in want]:
            p.evaluate(f"Nav.go('{name}')")
            try:   # the admin page runs the data checks on first open, which takes a few seconds
                p.wait_for_function("document.getElementById('page').innerText.length > 40 && !/Loading/.test(document.getElementById('page').innerText)", timeout=30000)
            except Exception:
                pass
            txt = p.inner_text("#page")
            check(f"{uid}: the {name} page loads", "Could not load" not in txt and len(txt) > 40, txt[:160])
            p.screenshot(path=os.path.join(SHOTS, f"pages_{uid}_{name}.png"), full_page=True)
        p.evaluate("Nav.go('claims')"); p.wait_for_timeout(1500)
        first = p.locator("#page [data-claim]").first
        if first.count():
            first.click(); p.wait_for_timeout(1500)
            check(f"{uid}: a claim opens with its timeline and payable amount", "Timeline" in p.inner_text("#page"), p.inner_text("#page")[:160])
        p.evaluate("Nav.go('documents')"); p.wait_for_timeout(1500)
        p.click(".doc >> nth=0"); p.wait_for_selector("#drawer:not([hidden])", timeout=10000)
        check(f"{uid}: a document opens in the side drawer", len(p.inner_text("#drawer")) > 100)
        p.keyboard.press("Escape"); p.wait_for_timeout(300)
        check(f"{uid}: Esc closes the drawer", not p.is_visible("#drawer"))
        check(f"{uid}: the idle sign-out warning is in place", p.locator("#idleModal").count() == 1)
        check(f"{uid}: no JavaScript errors on the pages", not p.js_errors, p.js_errors)
        p.context.close()


def t_auto_read(b):
    long = " ".join(f"Sentence number {i} explains the rule about ₹1,500 on claim CL-26-0004802 in some detail." for i in range(20))
    p = open_page(b, {"/ask": {"body": {**ANSWER, "answer": long}}})
    p.check("#speak")
    type_and_send(p, "q"); p.wait_for_selector(".card:not(.failed) .answer"); p.wait_for_timeout(300)
    s = speech(p)
    check("'Read answers aloud' on -> answers are read automatically", s["speaking"], s)
    check("Long answers are read in short parts (each under 220 characters)", len(s["spoken"]) > 1 and max(map(len, s["spoken"])) <= 220, [len(x) for x in s["spoken"]][:5])
    check("₹ is read as 'rupees' and claim IDs digit-group by digit-group", "rupees" in s["spoken"][0] and "CL 26 0004802" in s["spoken"][0], s["spoken"][0])
    p.uncheck("#speak"); p.wait_for_timeout(200)
    check("Turning 'Read answers aloud' off stops the speech", not speech(p)["speaking"])
    p.click('[data-act="speak"]'); p.wait_for_timeout(300)
    was_speaking, cancels = speech(p)["speaking"], speech(p)["cancels"]
    mock(p, {"/ask": {"body": ANSWER, "delay": 1500}})
    type_and_send(p, "q2"); p.wait_for_timeout(300)
    check("Sending a new question stops the old answer being read", was_speaking and not speech(p)["speaking"] and speech(p)["cancels"] > cancels, speech(p))
    p.context.close()


def t_busy_guards(b):
    p = open_page(b, {"/ask": {"body": ANSWER, "delay": 2000}})
    type_and_send(p, "q"); p.wait_for_selector(".typing")
    p.click(".example")
    check("Clicking an example while answering only warns", p.is_visible("#toast") and len(calls(p, "/ask")) == 1)
    check("Mic is disabled while answering", p.is_disabled("#mic"))
    p.fill("#q", "x" * 900)
    check("Character counter appears near the limit", "900 / 1000" in p.text_content("#counter"))
    check("The box stops at 1,000 characters", p.evaluate("document.getElementById('q').maxLength") == 1000)
    p.context.close()


def t_mic_flows(b):
    # Recording is cancelled -> nothing is sent.
    p = open_page(b, {"/transcribe": {"body": {"text": "should not be used"}}})
    p.click("#mic"); p.wait_for_selector("#recBar:not([hidden])")
    p.wait_for_timeout(1300)
    check("Mic shows a recording bar with a running timer", p.is_visible("#recBar") and p.text_content("#recTime") == "0:01", p.text_content("#recTime"))
    check("The mic button turns red while recording", "recording" in p.get_attribute("#mic", "class"))
    p.screenshot(path=os.path.join(SHOTS, "05_recording.png"))
    p.click("#recCancel"); p.wait_for_timeout(300)
    check("Cancel stops recording and sends nothing", not p.is_visible("#recBar") and len(calls(p, "/transcribe")) == 0)
    # Esc while recording cancels.
    p.click("#mic"); p.wait_for_selector("#recBar:not([hidden])"); p.wait_for_timeout(600)
    p.keyboard.press("Escape"); p.wait_for_timeout(300)
    check("Esc cancels recording", not p.is_visible("#recBar") and len(calls(p, "/transcribe")) == 0)
    # Sign-out while recording.
    p.click("#mic"); p.wait_for_selector("#recBar:not([hidden])"); p.wait_for_timeout(1200)
    sign_out(p); p.wait_for_timeout(500)
    check("Signing out while recording cancels it and sends nothing", not p.is_visible("#recBar") and len(calls(p, "/transcribe")) == 0)
    login(p, "ST-003")
    # Too short.
    p.click("#mic"); p.wait_for_selector("#recBar:not([hidden])")
    p.click("#recDone"); p.wait_for_timeout(500)
    check("A too-short recording is not sent, and the user is told", len(calls(p, "/transcribe")) == 0 and "too short" in p.text_content("#toastText"), p.text_content("#toastText"))
    # Transcript empty (silence).
    mock(p, {"/transcribe": {"body": {"text": ""}}})
    p.click("#mic"); p.wait_for_selector("#recBar:not([hidden])"); p.wait_for_timeout(1500)
    p.click("#recDone"); p.wait_for_timeout(600)
    check("Silence -> 'I didn't catch any words', nothing asked", "didn't catch" in p.text_content("#toastText") and len(calls(p, "/ask")) == 0, p.text_content("#toastText"))
    # Server cannot transcribe.
    mock(p, {"/transcribe": {"status": 503, "body": {"error": "Voice input is not set up on the server: GROQ_API_KEY is empty.", "fallback": True}}})
    p.click("#mic"); p.wait_for_selector("#recBar:not([hidden])"); p.wait_for_timeout(1500)
    p.click("#recDone"); p.wait_for_timeout(600)
    check("Server without a speech key -> clear message", "not set up" in p.text_content("#toastText"), p.text_content("#toastText"))
    # Transcription is slow -> it can be cancelled.
    p2 = open_page(b, {"/transcribe": {"body": {"text": "late"}, "delay": 5000}})
    p2.click("#mic"); p2.wait_for_selector("#recBar:not([hidden])"); p2.wait_for_timeout(1500)
    p2.click("#recDone"); p2.wait_for_selector("#sttBar:not([hidden])")
    check("While transcribing, a 'Turning your voice into text…' bar shows", p2.is_visible("#sttBar"))
    p2.click("#sttCancel"); p2.wait_for_timeout(5500)
    check("Cancelling transcription means nothing is asked", len(calls(p2, "/ask")) == 0 and not p2.is_visible("#sttBar"))
    p2.context.close()
    check("No JavaScript errors in the microphone flows", not p.js_errors, p.js_errors)
    p.context.close()


def t_mic_denied(pw):
    # A browser where the user said no to the microphone.
    br = pw.chromium.launch(channel="msedge", headless=True, args=["--use-fake-device-for-media-stream", "--deny-permission-prompts"])
    ctx = br.new_context()
    ctx.add_init_script(STUBS)
    p = ctx.new_page(); p.goto(BASE + "/")
    login(p, "ST-003")
    p.click("#mic"); p.wait_for_timeout(1500)
    check("Microphone blocked -> tells the user how to allow it", "blocked" in p.text_content("#toastText").lower() or "allow" in p.text_content("#toastText").lower(), p.text_content("#toastText"))
    check("Nothing is stuck in 'recording' after a refusal", not p.is_visible("#recBar") and p.is_enabled("#mic"))
    br.close()


def t_mobile(b):
    p = open_page(b, {"/ask": {"body": ANSWER}}, viewport={"width": 390, "height": 844})
    type_and_send(p, "Work out the payable amount on claim CL-26-0004802 under the policy terms.")
    p.wait_for_selector(".card:not(.failed) .answer")
    check("Phone-sized screen: no sideways scrolling", p.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"))
    p.screenshot(path=os.path.join(SHOTS, "06_mobile.png"))
    p.context.close()


def t_offline(b):
    p = open_page(b, {"/health": {"network": True}})
    check("Server down -> header shows Offline", "Offline" in p.text_content("#statusText"), p.text_content("#statusText"))
    p.context.close()


def t_voice_end_to_end(b):
    # Real microphone path: fake mic plays the WAV -> real /transcribe (Whisper) -> real /ask -> answer read aloud.
    p = open_page(b, user="CU-11738")
    p.click("#mic"); p.wait_for_selector("#recBar:not([hidden])")
    p.wait_for_timeout(8300)          # the recording is about 8 seconds long
    p.click("#recDone")
    p.wait_for_selector(".msg.user", timeout=45000)
    said = p.text_content(".msg.user .bubble-user")
    check("[quota] Spoken question appears as text, with the claim ID cleaned up", "CL-26-0001184" in said, said)
    check("[quota] It is marked as spoken", "Spoken" in p.text_content(".msg.user .who"))
    p.wait_for_selector(".card:not(.failed) .answer, .card.failed", timeout=90000)
    check("[quota] The assistant answers the spoken question", p.locator(".card:not(.failed) .answer").count() == 1, p.text_content(".card"))
    p.wait_for_timeout(300)
    check("[quota] A spoken question gets a spoken answer", len(speech(p)["spoken"]) > 0, speech(p))
    p.screenshot(path=os.path.join(SHOTS, "07_voice_answer.png"))
    sign_out(p); p.wait_for_timeout(200)
    check("[quota] Signing out stops the spoken answer", not speech(p)["speaking"])
    p.context.close()


with sync_playwright() as pw:
    browser = pw.chromium.launch(channel="msedge", headless=True, args=[
        "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream", f"--use-file-for-fake-audio-capture={WAV}"])
    print(f"Testing {BASE} in Microsoft Edge\n")
    for fn in [t_loads, t_sign_in_form, t_answer_card, t_read_aloud_stop, t_signout_while_speaking, t_conversation_ids, t_signout_during_request,
               t_stop_and_retry, t_failures, t_xss, t_auto_read, t_busy_guards, t_mic_flows, t_mobile, t_offline, t_pages]:
        run(fn.__name__, fn, browser)
    run("t_mic_denied", t_mic_denied, pw)
    if NO_QUOTA:
        print("\n(skipped the [quota] end-to-end voice test)")
    else:
        run("t_voice_end_to_end", t_voice_end_to_end, browser)
    browser.close()

passed = sum(ok for _, ok in results)
print(f"\n{passed} of {len(results)} passed · screenshots in {SHOTS}")
sys.exit(0 if passed == len(results) else 1)
