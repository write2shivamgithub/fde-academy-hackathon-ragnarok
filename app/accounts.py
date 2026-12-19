"""Sign-in, registration and sessions for the chat page.

LaneSure's data has no passwords, so people prove who they are with details already on file, as a helpline does:
  - an existing customer: customer ID + the mobile number or email on their policy
  - staff: staff ID + work email
  - a new customer registers (name, mobile, email) and gets a new customer ID; they sign in later like any customer.
New customers are kept in a separate SQLite file (USERS_DB). LaneSure's own claims database is never written to.
"""
import os
import re
import secrets
import sqlite3
import threading
import time

from records import RANK, STAFF_ROLE, digits

SESSION_SECONDS = 8 * 3600   # a session never lasts longer than a working day
DUPLICATE = "We can't register these details. If you already have a LaneSure account, please sign in instead."
IDLE_SECONDS = int(__import__('os').environ.get('IDLE_SECONDS', 30 * 60))  # and ends after 30 minutes without use
MAX_FAILS_PER_CLIENT = 20     # one device guessing many ids
MAX_FAILS, FAIL_WINDOW = 5, 15 * 60
NEW_ID_START = 90001
NAME_RE = re.compile(r"^[A-Za-z][A-Za-z .'\-]{1,59}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[A-Za-z]{2,}$")
CITY_RE = re.compile(r"^[A-Za-z][A-Za-z .\-]{0,39}$")
NO_MATCH = "Those details don't match our records. Check your ID and the mobile number or email on your policy."


class AuthError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class Accounts:
    def __init__(self, records, path):
        self.records = records
        self.path = path
        self.lock = threading.Lock()
        self.sessions = {}      # token -> identity
        self.fails = {}         # identifier -> [timestamps]
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with self.db() as con:
            con.execute("""CREATE TABLE IF NOT EXISTS registered_customers (
                customer_id TEXT PRIMARY KEY, full_name TEXT NOT NULL, phone TEXT NOT NULL UNIQUE,
                email TEXT NOT NULL UNIQUE, city TEXT, created_at TEXT NOT NULL)""")
            con.execute("""CREATE TABLE IF NOT EXISTS login_audit (
                at TEXT NOT NULL, identifier TEXT, kind TEXT, ok INTEGER, reason TEXT)""")
            con.execute("""CREATE TABLE IF NOT EXISTS access_blocks (
                user_id TEXT PRIMARY KEY, reason TEXT, blocked_by TEXT, at TEXT NOT NULL)""")

    def db(self):
        con = sqlite3.connect(self.path, timeout=10)
        con.row_factory = sqlite3.Row
        return con

    # ---------- lookups ----------
    def registered(self, customer_id):
        with self.db() as con:
            r = con.execute("SELECT * FROM registered_customers WHERE upper(customer_id) = upper(?)", (customer_id,)).fetchone()
        return dict(r) if r else None

    # ---------- access management (the Head of Claims can block and unblock sign-in) ----------
    def is_blocked(self, user_id):
        with self.db() as con:
            return con.execute("SELECT 1 FROM access_blocks WHERE upper(user_id) = upper(?)", (str(user_id or ""),)).fetchone() is not None

    def block(self, user_id, reason, by):
        uid = str(user_id or "").strip().upper()
        if not (self.records.customer(uid) or self.records.staff(uid) or self.registered(uid)):
            raise AuthError("No customer or staff member has that ID.", 404)
        if uid == str(by).upper():
            raise AuthError("You can't block your own access.", 400)
        with self.lock, self.db() as con:
            con.execute("INSERT OR REPLACE INTO access_blocks VALUES (?, ?, ?, datetime('now'))", (uid, str(reason or "")[:200], by))
        with self.lock:   # end every open session of that person at once
            for t in [t for t, s in self.sessions.items() if s["id"].upper() == uid]:
                del self.sessions[t]

    def unblock(self, user_id):
        with self.lock, self.db() as con:
            con.execute("DELETE FROM access_blocks WHERE upper(user_id) = upper(?)", (str(user_id or ""),))

    def blocks(self):
        with self.db() as con:
            return [dict(r) for r in con.execute("SELECT * FROM access_blocks ORDER BY at DESC")]

    def registered_count(self):
        with self.db() as con:
            return con.execute("SELECT count(*) FROM registered_customers").fetchone()[0]

    def resolve(self, user_id, role):
        """The identity behind an id and role sent to /ask without a sign-in (the hackathon's 'already signed in' rule).
        Staff get the lower of the role they claim and the role in the staff table, so nobody can promote themselves."""
        uid = str(user_id or "").strip().upper()
        if self.is_blocked(uid):
            return None
        if role == "customer":
            c = self.records.customer(uid)
            if c:
                return {"id": c["customer_id"], "role": "customer", "name": c["full_name"], "kind": "lanesure"}
            r = self.registered(uid)
            if r:
                return {"id": r["customer_id"], "role": "customer", "name": r["full_name"], "kind": "new"}
            return None
        s = self.records.staff(uid)
        if not s or s["role"] not in STAFF_ROLE:
            return None
        table_role = STAFF_ROLE[s["role"]]
        effective = role if RANK[role] <= RANK[table_role] else table_role
        return {"id": s["staff_id"], "role": effective, "name": s["full_name"], "kind": "staff", "title": s["role"].replace("_", " ").title(),
                "admin": s["role"] == "head_of_claims"}

    # ---------- brute-force guard ----------
    def _check_rate(self, key, limit=None):
        now = time.time()
        with self.lock:
            recent = [t for t in self.fails.get(key, []) if now - t < FAIL_WINDOW]
            self.fails[key] = recent
        if len(recent) >= (limit or MAX_FAILS):
            raise AuthError("Too many attempts. For your security, wait 15 minutes and try again.", 429)

    def _fail(self, key, kind, reason, client=""):
        with self.lock:
            for k in (f"{key}|{client}", f"*|{client}"):
                self.fails.setdefault(k, []).append(time.time())
        self._audit(key, kind, False, reason)
        raise AuthError(NO_MATCH, 401)

    def _audit(self, identifier, kind, ok, reason=""):
        try:
            with self.db() as con:
                con.execute("INSERT INTO login_audit VALUES (datetime('now'), ?, ?, ?, ?)", (identifier, kind, int(ok), reason))
        except sqlite3.Error:
            pass

    # ---------- sign in ----------
    def login(self, kind, identifier, secret, client=""):
        identifier, secret = str(identifier or "").strip().upper(), str(secret or "").strip()
        rate_key = f"{identifier}|{client}"   # per id AND device: a stranger's wrong guesses can't lock the real person out
        if kind not in ("customer", "staff"):
            raise AuthError("Choose whether you are a customer or staff.")
        if not identifier or not secret:
            raise AuthError("Enter your ID and the mobile number or email on file." if kind == "customer" else "Enter your staff ID and work email.")
        self._check_rate(rate_key)
        self._check_rate(f"*|{client}", MAX_FAILS_PER_CLIENT)
        if kind == "customer":
            person = self.records.customer(identifier)
            who = {"kind": "lanesure"} if person else None
            if not person:
                person = self.registered(identifier)
                who = {"kind": "new"} if person else None
            if not person:
                self._fail(identifier, kind, "unknown id", client)
            ok = (secret.lower() == str(person["email"]).lower()) if "@" in secret else (len(digits(secret)) == 10 and digits(secret) == digits(person["phone"]))
            if not ok:
                self._fail(identifier, kind, "contact mismatch", client)
            identity = {"id": person["customer_id"], "role": "customer", "name": person["full_name"], **who}
        else:
            s = self.records.staff(identifier)
            if not s or secret.lower() != str(s["email"]).lower():
                self._fail(identifier, kind, "unknown staff or email mismatch", client)
            if s["role"] not in STAFF_ROLE:
                self._audit(identifier, kind, False, f"role {s['role']} has no desk access")
                raise AuthError("This assistant is for the claims desk. Your role doesn't have access to it.", 403)
            identity = {"id": s["staff_id"], "role": STAFF_ROLE[s["role"]], "name": s["full_name"], "kind": "staff",
                        "title": s["role"].replace("_", " ").title(), "admin": s["role"] == "head_of_claims"}
        if self.is_blocked(identity["id"]):
            self._audit(identifier, kind, False, "access blocked")
            raise AuthError("Access for this ID has been suspended. Please contact the claims desk.", 403)
        with self.lock:
            self.fails.pop(rate_key, None)
        self._audit(identifier, kind, True)
        return self._new_session(identity)

    # ---------- register ----------
    def register(self, name, phone, email, city="", consent=False):
        name = re.sub(r"\s+", " ", str(name or "")).strip()
        email = str(email or "").strip().lower()
        city = re.sub(r"\s+", " ", str(city or "")).strip()
        d = re.sub(r"\D", "", str(phone or ""))
        if len(d) == 12 and d.startswith("91"):
            d = d[2:]
        errors = {}
        if not NAME_RE.match(name):
            errors["name"] = "Enter your full name (letters only, 2 to 60 characters)."
        if not re.fullmatch(r"[6-9]\d{9}", d):
            errors["phone"] = "Enter a 10-digit Indian mobile number."
        if len(email) > 254 or not EMAIL_RE.match(email):
            errors["email"] = "Enter a valid email address."
        if city and not CITY_RE.match(city):
            errors["city"] = "Enter a city name (letters only)."
        if not consent:
            errors["consent"] = "Please agree to LaneSure storing these details."
        if errors:
            raise AuthError(next(iter(errors.values())), 422) from None
        # Already a customer? Say so without revealing whose account it is.
        if self.records.customer_by_contact(email) or self.records.customer_by_contact(d):
            raise AuthError(DUPLICATE, 409)
        with self.lock, self.db() as con:
            if con.execute("SELECT 1 FROM registered_customers WHERE phone = ? OR email = ?", (d, email)).fetchone():
                raise AuthError(DUPLICATE, 409)
            last = con.execute("SELECT max(CAST(substr(customer_id, 4) AS INTEGER)) FROM registered_customers").fetchone()[0]
            n = max(NEW_ID_START, (last or 0) + 1)
            while self.records.customer(f"CU-{n}"):
                n += 1
            cid = f"CU-{n}"
            con.execute("INSERT INTO registered_customers VALUES (?, ?, ?, ?, ?, datetime('now'))", (cid, name, d, email, city or None))
        self._audit(cid, "register", True)
        return self._new_session({"id": cid, "role": "customer", "name": name, "kind": "new"})

    # ---------- sessions ----------
    def _new_session(self, identity):
        token = secrets.token_urlsafe(32)
        with self.lock:
            now = time.time()
            for t in [t for t, s in self.sessions.items() if s["expires"] < now]:
                del self.sessions[t]
            self.sessions[token] = {**identity, "expires": now + SESSION_SECONDS, "seen": now}
        return token, identity

    def session(self, token):
        with self.lock:
            s = self.sessions.get(token or "")
            if not s:
                return None
            now = time.time()
            if s["expires"] < now or now - s["seen"] > IDLE_SECONDS:
                del self.sessions[token]
                return None
            s["seen"] = now
            return {k: v for k, v in s.items() if k not in ("expires", "seen")}

    def logout(self, token):
        with self.lock:
            self.sessions.pop(token or "", None)
