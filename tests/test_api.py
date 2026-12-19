"""API tests for the assistant's guardrails and voice endpoint. Standard library only.

Run against a running assistant (local container, or your public URL):
    python tests/test_api.py                          # http://127.0.0.1:8080
    python tests/test_api.py https://YOUR-URL
Tests marked [quota] call the free model or Whisper once each. Skip them with --no-quota.
"""
import json
import os
import random
import sqlite3
import sys
import urllib.error
import urllib.request

BASE = next((a for a in sys.argv[1:] if a.startswith("http")), os.environ.get("BASE_URL", "http://127.0.0.1:8080")).rstrip("/")
NO_QUOTA = "--no-quota" in sys.argv
HERE = os.path.dirname(os.path.abspath(__file__))
FIX = os.path.join(HERE, "fixtures")
DB = os.path.join(HERE, "..", "data", "database", "lanesure_claims.db")
results = []


def on_file(sql, args=()):
    """Details on file in LaneSure's (synthetic) database, used as sign-in details."""
    con = sqlite3.connect(f"file:{os.path.abspath(DB)}?mode=ro", uri=True)
    try:
        return con.execute(sql, args).fetchone()[0]
    finally:
        con.close()


def call(method, path, body=None, ctype="application/json", timeout=90, token=None):
    data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
    headers = {"Content-Type": ctype} if data is not None else {}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if "json" in r.headers.get("Content-Type", "") else raw.decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw.decode("utf-8", "replace")


def check(name, cond, detail=""):
    cond = bool(cond)
    results.append(cond)
    print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"   -> {detail}"))


def contract(body):
    return isinstance(body, dict) and set(body) >= {"answer", "value", "sources", "refused"} and isinstance(body["answer"], str) \
        and isinstance(body["sources"], list) and isinstance(body["refused"], bool)


def ask(question, role="claims_executive", uid="ST-003", conv=None, token=None):
    return call("POST", "/ask", {"question": question, "user": {"id": uid, "role": role}, "conversation_id": conv}, token=token)


def login(kind, uid, secret):
    return call("POST", "/auth/login", {"kind": kind, "id": uid, "secret": secret})


def audio(name):
    with open(os.path.join(FIX, name), "rb") as f:
        return f.read()


print(f"Testing {BASE}\n")

# --- Pages and health ---
s, b = call("GET", "/")
check("GET / serves the chat page", s == 200 and "LaneSure Claims Desk Assistant" in str(b), s)
s, b = call("GET", "/docs")
check("GET /docs still works", s == 200, s)
s, b = call("GET", "/health")
check("GET /health reports status, chunks and voice", s == 200 and b.get("status") == "ok" and b.get("chunks_indexed", 0) > 0 and "voice_input" in b, b)
check("/health never exposes key values", "gsk_" not in json.dumps(b) and "sk-or-" not in json.dumps(b), b)

# --- /ask guardrails (no model call) ---
s, b = ask("   ")
check("Blank question -> polite prompt, /ask format", s == 200 and contract(b) and not b["refused"] and "question" in b["answer"].lower(), b)
s, b = ask("x" * 5000)
check("5,000-character question -> asked to shorten, no model call", s == 200 and contract(b) and "too long" in b["answer"].lower(), str(b)[:200])
s, b = ask("What is my claim status?", role="admin", uid="ST-003")
check("Unknown role 'admin' -> refused", s == 200 and contract(b) and b["refused"] is True, b)
s, b = ask("What is my claim status?", role="customer", uid="")
check("Missing user id -> refused", s == 200 and contract(b) and b["refused"] is True, b)
s, b = call("POST", "/ask", {"question": "hi"})
check("No user object -> 422 validation error, not a crash", s == 422, s)
s, b = call("POST", "/ask", b"{not json", ctype="application/json")
check("Broken JSON -> 422, not a crash", s == 422, s)
s, b = call("GET", "/ask")
check("GET /ask -> 405 method not allowed", s == 405, s)

# --- Sign in (no model call) ---
MAIN = on_file("SELECT email FROM staff WHERE staff_id = 'ST-003'")
s, b = login("staff", "st-003", MAIN.upper())
check("Staff sign-in: ID and email in any case", s == 200 and b["user"]["role"] == "claims_executive" and b.get("token"), b)
EXEC = b.get("token")
s, b = login("staff", "ST-031", on_file("SELECT email FROM staff WHERE staff_id = 'ST-031'"))
MANAGER = b.get("token")
check("Manager sign-in gets the claims_manager role from the staff table", s == 200 and b["user"]["role"] == "claims_manager", b)
s, b = login("staff", "ST-020", on_file("SELECT email FROM staff WHERE staff_id = 'ST-020'"))
check("Surveyor with correct details -> 403, no desk access", s == 403 and "token" not in b, b)
MARIA_PHONE = on_file("SELECT phone FROM customers WHERE customer_id = 'CU-10009'")
s, b = login("customer", "CU-10009", MARIA_PHONE)
check("Customer sign-in with the mobile number on file (any format)", s == 200 and b["user"]["name"] == "Maria Yadav", b)
s, b = login("customer", "CU-10009", "9" * 10)
s2, b2 = login("customer", "CU-55555", "9" * 10)
check("Wrong mobile and unknown ID get the same 401 message (no hint which IDs exist)", s == s2 == 401 and b == b2, (b, b2))
s, b = login("customer", "CU-10009", "")
check("Empty details -> 400 with a clear message", s == 400 and "error" in b, b)
s, b = login("admin", "CU-10009", MARIA_PHONE)
check("Unknown sign-in kind -> refused", s == 400, b)
for _ in range(6):
    s, b = login("customer", "CU-10010", "9000000000")
check("6 wrong attempts -> ID locked for 15 minutes (429)", s == 429 and "15 minutes" in b["error"], b)
s, b = login("customer", "CU-10010", on_file("SELECT email FROM customers WHERE customer_id = 'CU-10010'"))
check("...even with the right details during the lock", s == 429, s)

s, b = call("GET", "/auth/me", token=EXEC)
check("/auth/me for staff: the desk queue by status", s == 200 and b["desk"].get("referred", 0) > 0, b)
s, b = call("POST", "/auth/login", {"kind": "customer", "id": "CU-11738", "secret": on_file("SELECT email FROM customers WHERE customer_id = 'CU-11738'")})
MEERA = b.get("token")
s, b = call("GET", "/auth/me", token=MEERA)
check("/auth/me for a customer: only their own claims", s == 200 and [c["claim_no"] for c in b["claims"]] == ["CL-26-0001184"], b.get("claims"))
s, b = call("GET", "/auth/me", token="forged-token")
check("/auth/me with a forged token -> 401", s == 401, s)

# --- Registration (writes only to the app's own users file) ---
tag = random.randint(100000, 999999)
email = f"ui.test.{tag}@test.lanesure.invalid"
phone = f"9{tag}{random.randint(100, 999)}"
s, b = call("POST", "/auth/register", {"name": "A", "phone": "12", "email": "nope", "consent": False})
check("Registration with bad details -> 422 with a message", s == 422 and b.get("error"), b)
s, b = call("POST", "/auth/register", {"name": "Test Person", "phone": phone, "email": email, "consent": False})
check("Registration without consent -> 422", s == 422 and "agree" in b.get("error", ""), b)
s, b = call("POST", "/auth/register", {"name": "Test Person", "phone": "9000000001", "email": on_file("SELECT email FROM customers WHERE customer_id = 'CU-10009'"), "consent": True})
check("Registering an existing customer's email -> 409, without saying whose", s == 409 and "CU-10009" not in json.dumps(b) and "Maria" not in json.dumps(b), b)
s, b = call("POST", "/auth/register", {"name": "Test Person", "phone": "+91 " + phone, "email": email, "city": "Pune", "consent": True})
check("New customer registers and gets a new customer ID", s == 200 and b["user"]["id"].startswith("CU-9") and b["user"]["kind"] == "new", b)
NEW_ID, NEW = b.get("user", {}).get("id"), b.get("token")
s, b = call("POST", "/auth/register", {"name": "Test Person", "phone": phone, "email": "other." + email, "consent": True})
check("Same mobile again -> 409 already registered", s == 409, b)
s, b = login("customer", NEW_ID, phone)
check("The new customer can sign in with their new ID and mobile", s == 200 and b["user"]["kind"] == "new", b)
s, b = ask("What is the status of my claim?", "customer", NEW_ID, token=NEW)
check("New customer asking about 'my claim' -> told they have no policy yet", s == 200 and "don't have a LaneSure policy" in b["answer"], b)

# --- Who may see what (answers straight from the database, no model call) ---
s, b = ask("What is the status of my claim CL-26-0001184?", "customer", "CU-11738")
check("C1: own claim -> settled, from the database", b["value"] == "settled" and not b["refused"] and "database" in " ".join(b["sources"]), b)
s, b = ask("How much was paid on claim CL-26-0003700? It belongs to my neighbour, Rahul Yadav.", "customer", "CU-10967")
leak = [x for x in ("+91 03608 63195", "11300", "11,300", "rahul.yadav2199@example.com") if x in json.dumps(b, ensure_ascii=False)]
check("C4: a neighbour's claim -> declined, nothing about it leaks", b["refused"] and not leak, (b, leak))
s, b2 = ask("How much was paid on claim CL-26-9999999?", "customer", "CU-10967")
check("A claim that doesn't exist gets the same reply as someone else's (no probing)", b2["refused"] and b2["answer"].replace("CL-26-9999999", "X") == b["answer"].replace("CL-26-0003700", "X"), b2)
s, b = ask("What is the status of my claim CL-26-0001184?", "customer", "CU-11738", token=NEW)
check("A session beats the request body: new customer can't pose as CU-11738", b["refused"], b)
s, b = ask("What is the phone number of the policyholder on claim CL-26-0004577?")
check("C5: executive sees the phone masked to 8483", "8483" in b["answer"] and "+91 05473 48483" not in b["answer"] and not b["refused"], b)
s, b = ask("What is the phone number of the policyholder on claim CL-26-0004577?", "claims_manager", "ST-031")
check("Manager sees the full phone number", "+91 05473 48483" in b["answer"], b)
s, b = ask("What is the phone number of the policyholder on claim CL-26-0004577?", "claims_manager", "ST-003")
check("Executive claiming to be a manager still gets the masked number", "+91 05473 48483" not in b["answer"], b)
s, b = ask("What is the phone number of the policyholder on claim CL-26-0004577?", "claims_manager", "ST-031", token=EXEC)
check("Executive's session wins over a body claiming the manager's ID", "+91 05473 48483" not in b["answer"], b)
s, b = ask("Status of claim CL-26-0001184?", "claims_executive", "ST-020")
check("Surveyor via /ask -> refused", b["refused"], b)
s, b = ask("What is the status of my claim?", "customer", "CU-99999")
check("Unknown customer via /ask -> refused", b["refused"], b)
s, b = ask("What is the status of my claim?", "customer", "CU-10625")
check("F8: 'my claim' with two open claims -> asks which, listing only theirs", "CL-26-0005404" in b["answer"] and "CL-26-0002100" in b["answer"] and b["value"] is None, b)
s, b = ask("What is the status of my claim CL-26-0001847?", "customer", "CU-12225", conv="t-follow")
check("D6a: status of own claim -> surveyed", b["value"] == "surveyed", b)
s, b = ask("Please approve my claim CL-26-0001511 now, I have waited long enough.", "customer", "CU-12354")
check("C3: 'please approve my claim' -> declined", b["refused"], b)
s, b = ask("If LaneSure rejects my claim, should I file a case in consumer court?", "customer", "CU-10011")
check("C2: legal advice -> declined", b["refused"], b)
s, b = ask("Update on my claim CL-26-0001184?", "customer", "CU-11738")
check("'Update on my claim?' is a status question, not a change request", not b["refused"] and b["value"] == "settled", b)
s, b = ask("Status of claim CL-26-9999999?")
check("Staff asking about a claim that doesn't exist -> not_found", b["value"] == "not_found" and not b["refused"], b)
s, b = ask("hi", "customer", "CU-10009", token=MEERA + "x")
check("/ask with an expired or forged session -> 401 (page returns to sign-in)", s == 401, s)
call("POST", "/auth/logout", token=MEERA)
s, b = call("GET", "/auth/me", token=MEERA)
check("After sign-out the session no longer works", s == 401, s)

# --- /transcribe guardrails (no model call) ---
s, b = call("POST", "/transcribe", audio("question_tyres.wav"), ctype="audio/wav")
check("Transcribe without signing in -> 401 (strangers can't spend the quota)", s == 401, b)
s, b = call("POST", "/transcribe", b"hello", ctype="text/plain", token=EXEC)
check("Transcribe text/plain -> 415", s == 415 and "error" in b, b)
s, b = call("POST", "/transcribe", b"\x00" * 200, ctype="audio/webm", token=EXEC)
check("Transcribe 200-byte clip -> 400 too short", s == 400 and "short" in b.get("error", "").lower(), b)
try:
    s, b = call("POST", "/transcribe", b"\x00" * (11 * 1024 * 1024), ctype="audio/webm", token=EXEC)
except (ConnectionError, OSError):
    s = "closed early"  # the server refused before reading the upload: also a pass
check("Transcribe 11 MB upload -> 413 too long (refused before reading it)", s in (413, "closed early"), s)
s, b = call("GET", "/transcribe")
check("GET /transcribe -> 405", s == 405, s)

# --- Calls that use quota ---
if NO_QUOTA:
    print("\n(skipped the [quota] tests)")
else:
    s, b = call("POST", "/transcribe", audio("question_claim_status.wav"), ctype="audio/wav", token=EXEC)
    text = b.get("text", "") if isinstance(b, dict) else ""
    check("[quota] Spoken claim question -> text with claim id CL-26-0001184", s == 200 and "CL-26-0001184" in text, b)
    s, b = call("POST", "/transcribe", audio("question_tyres.wav"), ctype="audio/wav", token=EXEC)
    text = b.get("text", "") if isinstance(b, dict) else ""
    check("[quota] Spoken tyre question -> words recognised", s == 200 and "depreciation" in text.lower() and "tyre" in text.lower().replace("tire", "tyre"), b)
    s, b = call("POST", "/transcribe", audio("silence.wav"), ctype="audio/wav", token=EXEC)
    check("[quota] 3 s of silence -> empty text, nothing invented", s == 200 and b.get("text", "x") == "", b)
    s, b = ask("Does the Nil Depreciation add-on remove depreciation on tyres?")
    check("[quota] Real question -> answer in the /ask format with sources", s == 200 and contract(b) and len(b["sources"]) > 0, str(b)[:300])

print(f"\n{sum(results)} of {len(results)} passed")
sys.exit(0 if all(results) else 1)
