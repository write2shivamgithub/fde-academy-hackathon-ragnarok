"""The screens around the chat: dashboards, claims list and detail, document library, search, history, feedback,
analytics, admin (access, data checks, logs) and document upload. Every route needs a signed-in session and applies
the same role rules as /ask. LaneSure's database stays read-only; app data lives in USERS_DB."""
import builtins
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import time
from collections import Counter, defaultdict

from fastapi import APIRouter, Header, Request
from fastapi.responses import FileResponse, JSONResponse

from records import OPEN_STATUSES, STATUS_MEANING, mask, nice_date, rupees

TODAY = dt.date(2026, 12, 18)
CUSTOMER_DOCS = re.compile(r"Policy_Wording|Addon_Covers|Customer_FAQ|Product_Brochure|Grievance_Redressal", re.I)
UPLOAD_TYPES = {".pdf", ".png", ".jpg", ".jpeg", ".txt", ".md", ".docx"}
MAX_UPLOAD = 10 * 1024 * 1024


def make_router(ctx):
    """ctx: RECORDS, ACCOUNTS, ENGINE, KB, SECTIONS, INGEST_REPORT, GARAGES, RULES, DATA_DIR, USERS_DB, bearer, scrub, ask_fn."""
    R, A, E, KB = ctx["RECORDS"], ctx["ACCOUNTS"], ctx["ENGINE"], ctx["KB"]
    router = APIRouter(prefix="/api")
    doc_root = os.path.realpath(os.path.join(ctx["DATA_DIR"], "documents"))
    upload_dir = os.path.join(os.path.dirname(os.path.abspath(ctx["USERS_DB"])), "uploads")
    if os.path.isdir(upload_dir):   # originals left by older versions held unmasked personal data: only the masked text is kept now
        for leftover in os.listdir(upload_dir):
            try:
                os.remove(os.path.join(upload_dir, leftover))
            except OSError:
                pass

    def db():
        con = sqlite3.connect(ctx["USERS_DB"], timeout=10)
        con.row_factory = sqlite3.Row
        return con

    with db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS qa_log (id INTEGER PRIMARY KEY, at TEXT, user_id TEXT, role TEXT, conversation_id TEXT,
                       question TEXT, answer TEXT, value TEXT, sources TEXT, refused INTEGER, kind TEXT, model TEXT, ms INTEGER, error TEXT)""")
        con.execute("""CREATE TABLE IF NOT EXISTS feedback (id INTEGER PRIMARY KEY, at TEXT, user_id TEXT, role TEXT, question TEXT,
                       answer TEXT, rating TEXT, comment TEXT)""")
        con.execute("""CREATE TABLE IF NOT EXISTS uploads (id TEXT PRIMARY KEY, at TEXT, user_id TEXT, filename TEXT, size INTEGER,
                       method TEXT, text TEXT, claim_no TEXT)""")

    # ---------------------------------------------------------------- helpers
    def who_of(authorization):
        token = ctx["bearer"](authorization)
        return A.session(token) if token else None

    def need(authorization, staff=False, manager=False, admin=False):
        who = who_of(authorization)
        if not who:
            return None, JSONResponse({"error": "Please sign in."}, status_code=401)
        if (staff and who["role"] == "customer") or (manager and who["role"] != "claims_manager") or (admin and not who.get("admin")):
            return None, JSONResponse({"error": "Your role doesn't have access to this."}, status_code=403)
        return who, None

    def can_see_claim(who, claim_no):
        if who["role"] != "customer":
            return R.claim_exists(claim_no)
        return R.claim_owner(claim_no) == who["id"]

    def doc_allowed(who, entry):
        acc = entry.get("access", "all")
        if acc == "none" or entry.get("read") == "skipped":
            return False
        if acc == "claims_manager" and who["role"] != "claims_manager":
            return False
        if who["role"] == "customer":
            return bool(CUSTOMER_DOCS.search(entry["file"]))
        return True

    def report_entry(path):
        rel = str(path or "").replace("\\", "/").lstrip("/")
        return next((r for r in ctx["INGEST_REPORT"] if r["file"] == rel), None)

    # ---------------------------------------------------------------- Q&A log (history + monitoring)
    def log_answer(who, req, result, ms):
        d = result.get("details") or {} if isinstance(result, dict) else {}
        err = None
        ans = result.get("answer", "") if isinstance(result, dict) else ""
        if "couldn't reach the answering model" in ans:
            err = "llm unavailable"
        try:
            with db() as con:
                con.execute("INSERT INTO qa_log (at, user_id, role, conversation_id, question, answer, value, sources, refused, kind, model, ms, error) "
                            "VALUES (datetime('now'),?,?,?,?,?,?,?,?,?,?,?,?)",
                            (who["id"], who["role"], req.conversation_id, req.question[:2000], ans[:4000], json.dumps(result.get("value"), ensure_ascii=False),
                             json.dumps(result.get("sources"), ensure_ascii=False), int(bool(result.get("refused"))), d.get("type"), d.get("model"), ms, err))
        except sqlite3.Error:
            pass
    ctx["log_answer"] = log_answer

    @router.get("/history")
    def history(authorization: str | None = Header(default=None), limit: int = 50):
        who, err = need(authorization)
        if err:
            return err
        with db() as con:
            rows = [dict(r) for r in con.execute("SELECT id, at, conversation_id, question, answer, value, sources, refused FROM qa_log "
                                                  "WHERE user_id = ? ORDER BY id DESC LIMIT ?", (who["id"], max(1, min(limit, 200))))]
        for r in rows:
            r["sources"] = json.loads(r["sources"] or "[]")
        return {"items": rows}

    @router.delete("/history")
    def clear_history(authorization: str | None = Header(default=None)):
        who, err = need(authorization)
        if err:
            return err
        with db() as con:
            con.execute("DELETE FROM qa_log WHERE user_id = ?", (who["id"],))
        return {"ok": True}

    # ---------------------------------------------------------------- feedback
    @router.post("/feedback")
    async def feedback(request: Request, authorization: str | None = Header(default=None)):
        who, err = need(authorization)
        if err:
            return err
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "Send JSON."}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "Send a JSON object."}, status_code=400)
        rating = str(body.get("rating", ""))
        if rating not in ("up", "down"):
            return JSONResponse({"error": "rating must be up or down"}, status_code=400)
        with db() as con:
            con.execute("INSERT INTO feedback (at, user_id, role, question, answer, rating, comment) VALUES (datetime('now'),?,?,?,?,?,?)",
                        (who["id"], who["role"], str(body.get("question", ""))[:2000], str(body.get("answer", ""))[:4000], rating, str(body.get("comment", ""))[:500]))
        return {"ok": True}

    # ---------------------------------------------------------------- claims list and detail
    @router.get("/claims")
    def claims(authorization: str | None = Header(default=None), q: str = "", status: str = "", date_from: str = "", date_to: str = "",
               date_field: str = "loss_date", city: str = "", cause: str = "", open: str = "", page: int = 1, size: int = 25, sort: str = "last_updated"):
        who, err = need(authorization)
        if err:
            return err
        where, args = [], []
        if who["role"] == "customer":
            where.append("p.customer_id = ?"); args.append(who["id"])
        if q.strip():
            term = q.strip().upper()
            like = "%" + re.sub(r"([%_\\])", r"\\\1", term) + "%"   # % and _ typed by the person are literal, not wildcards
            where.append("(upper(c.claim_no) LIKE ? ESCAPE '\\' OR upper(c.policy_no) LIKE ? ESCAPE '\\' OR upper(p.registration_no) LIKE ? ESCAPE '\\' "
                         "OR upper(cu.full_name) LIKE ? ESCAPE '\\' OR upper(p.customer_id) = ?)")
            args += [like] * 4 + [term]
        if status:
            sts = [x for x in status.split(",") if x in STATUS_MEANING]
            if status == "open":
                sts = list(OPEN_STATUSES)
        elif open.lower() in ("1", "true", "yes"):
            sts = list(OPEN_STATUSES)
        else:
            sts = []
        if status or sts:
            if sts:
                where.append(f"c.status IN ({','.join('?' * len(sts))})"); args += sts
        col = {"loss_date": "c.loss_date", "intimation_date": "c.intimation_date", "last_updated": "c.last_updated"}.get(date_field, "c.loss_date")
        for val, op in ((date_from, ">="), (date_to, "<=")):
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", val or ""):
                where.append(f"{col} {op} ?"); args.append(val)
        if city:
            where.append("c.loss_city = ?"); args.append(city)
        if cause:
            where.append("c.cause = ?"); args.append(cause)
        order = {"last_updated": "c.last_updated DESC", "loss_date": "c.loss_date DESC", "estimate": "c.estimate_amount DESC", "claim_no": "c.claim_no"}.get(sort, "c.last_updated DESC")
        base = ("FROM claims c JOIN policies p ON p.policy_no = c.policy_no JOIN customers cu ON cu.customer_id = p.customer_id"
                + (" WHERE " + " AND ".join(where) if where else ""))
        total = R.one(f"SELECT count(*) AS n {base}", tuple(args))["n"]
        size = max(5, min(size, 100)); page = max(1, page)
        rows = R.rows(f"SELECT c.claim_no, c.policy_no, p.customer_id, cu.full_name, c.loss_date, c.intimation_date, c.cause, c.loss_city, c.mode, "
                      f"c.status, c.estimate_amount, c.payable_amount, c.last_updated, c.fraud_flag, p.make, p.model {base} ORDER BY {order} LIMIT ? OFFSET ?",
                      tuple(args) + (size, (page - 1) * size))
        for r in rows:
            if who["role"] != "claims_manager":
                r.pop("fraud_flag", None)
            if who["role"] == "customer":
                r.pop("customer_id", None)
        facets = {"cities": [r["loss_city"] for r in R.rows("SELECT DISTINCT loss_city FROM claims ORDER BY 1")],
                  "causes": [r["cause"] for r in R.rows("SELECT DISTINCT cause FROM claims ORDER BY 1")],
                  "statuses": list(STATUS_MEANING)}
        return {"total": total, "page": page, "size": size, "items": rows, "facets": facets}

    def timeline(view):
        c = view["claim"]
        ev = [(c["loss_date"], "Loss", f"{str(c['cause']).replace('_', ' ')} in {c['loss_city']}"),
              (c["intimation_date"], "Claim intimated", f"reported to LaneSure ({c['mode']})")]
        for s in view["surveys"]:
            ev.append((s["survey_date"], f"{str(s['survey_type']).title()} survey", s.get("surveyor_id") or ""))
        for p in view["payments"]:
            ev.append((p["paid_on"], "Payment", f"{rupees(p['amount'])} to the {p['paid_to']}"))
        ev.append((c["last_updated"], f"Status: {c['status']}", STATUS_MEANING.get(c["status"], "")))
        ev = [e for e in ev if e[0]]
        ev.sort(key=lambda e: e[0])
        return [{"date": d, "date_text": nice_date(d), "title": t, "detail": x, "future": d > TODAY.isoformat()} for d, t, x in ev]

    def checks_for(view, calc, role):
        """Rule-based next steps, missing documents and fraud signals for one claim (Manual 3, 4, 8; SOP 6-7)."""
        c, p = view["claim"], view["policy"]
        steps, signals, notes = [], [], []
        loss, intim = dt.date.fromisoformat(c["loss_date"]), dt.date.fromisoformat(c["intimation_date"])
        start = dt.date.fromisoformat(p["start_date"]) if p.get("start_date") else None
        w = ctx["RULES"].wording_for(start) if start else None
        days_late = (intim - loss).days
        if w and w.get("intimation"):
            n, unit = w["intimation"]
            limit_h = n * (24 if str(unit).lower().startswith("day") else 1)
            if days_late * 24 > limit_h:
                notes.append(f"Intimated {days_late} days after the loss; wording {w['version']} clause F1 allows {n} {unit}. Check for a relief circular before referring it to a Claims Manager.")
        est = c.get("estimate_amount") or 0
        survey_limit = (w or {}).get("physical_survey_above") or 50000
        if c["status"] == "intimated":
            steps.append("Assign a surveyor (Manual 4.9)" + (f": physical survey, the estimate is above {rupees(survey_limit)}" if est > survey_limit else ""))
            if str(c["cause"]).startswith("flood"):
                steps.append("Flood claim: survey physically and check engine damage against exception E4 / Engine Protect")
        elif c["status"] == "surveyed":
            steps.append("Assess the claim under clause C8 of the governing wording")
        elif c["status"] == "assessed" and calc and not calc.get("error"):
            steps.append(f"Send for approval to a {calc['authority']['role']} ({calc['authority']['reason']})")
        elif c["status"] == "referred":
            steps.append("A Claims Manager decides the referral")
        elif c["status"] == "approved":
            steps.append("Release payment and collect the discharge voucher (circular LS/CL/2026/05 allows an e-signature)")
        if c["status"] in OPEN_STATUSES:
            stale = (TODAY - dt.date.fromisoformat(c["last_updated"])).days
            if stale > 2:
                steps.append(f"Update the customer: the last update was {stale} days ago and the SOP asks for an update every 48 hours")
        docs = ["Claim form", "Driving licence", "Registration certificate (DigiLocker or certified copy if lost, Manual 3.4)", "Repair estimate"]
        if c["cause"] == "collision":
            docs.append("FIR or police report if a third party or injury is involved")
        if str(c["cause"]).startswith("flood"):
            docs.append("Photos of the waterline and engine")
        if c["status"] in ("approved", "settled"):
            docs.append("Discharge voucher")
        if role != "customer":
            if start and 0 <= (loss - start).days <= 30:
                signals.append(f"Loss {(loss - start).days} days after the policy started (SOP section 7)")
            n = R.one("SELECT count(*) AS n FROM claims WHERE policy_no = ? AND loss_date >= ?", (c["policy_no"], (loss - dt.timedelta(days=365)).isoformat()))["n"]
            if n >= 3:
                signals.append(f"{n} claims on this policy in 12 months (SOP section 7)")
            if p.get("addons") and "ZD" in str(p["addons"]) and p.get("registration_date"):
                age = (loss - dt.date.fromisoformat(p["registration_date"])).days / 365.25
                if age > 5:
                    signals.append(f"Nil Depreciation sold on a car {age:.1f} years old (add-on wording N4)")
            if role == "claims_manager" and c.get("fraud_flag"):
                signals.append("Fraud flag set on the claim record")
        return {"next_steps": steps, "documents": docs, "fraud_signals": signals if role != "customer" else [], "notes": notes}

    @router.get("/claims/{claim_no}")
    def claim_detail(claim_no: str, authorization: str | None = Header(default=None)):
        who, err = need(authorization)
        if err:
            return err
        claim_no = claim_no.upper()
        if not can_see_claim(who, claim_no):
            return JSONResponse({"error": "I can only show your own claims." if who["role"] == "customer" else "No such claim."},
                                status_code=403 if who["role"] == "customer" else 404)
        view = R.claim_view(claim_no, who["role"])
        calc = E.calculate(claim_no)
        out = {"view": view, "timeline": timeline(view), "status_meaning": STATUS_MEANING.get(view["claim"]["status"], "")}
        if calc and not calc.get("error"):
            out["calculation"] = {"payable": calc["payable"], "wording": calc["wording"], "steps": calc["steps"], "lines": calc["lines"],
                                  "total_loss": calc["total_loss"], "clauses": calc["clauses"],
                                  "warnings": calc["warnings"] if who["role"] != "customer" else []}
            if who["role"] != "customer":
                out["authority"] = calc["authority"]
        elif calc:
            out["calculation_error"] = calc["error"]
        out["checks"] = checks_for(view, calc if calc and not calc.get("error") else None, who["role"])
        digits = re.sub(r"\D", "", claim_no)[-7:]
        docs = []
        for s in KB.sections:
            if digits in re.sub(r"\D", "", s.file + " " + s.text) and KB.allowed(s, who["role"]):
                entry = report_entry(s.path)
                if entry and doc_allowed(who, entry) and s.path not in [d["path"] for d in docs]:
                    docs.append({"path": s.path, "file": s.file, "label": s.label, "status": s.meta.get("status")})
        out["documents"] = docs
        return out

    # ---------------------------------------------------------------- documents, preview, search
    @router.get("/documents")
    def documents(authorization: str | None = Header(default=None)):
        who, err = need(authorization)
        if err:
            return err
        items = []
        for r in ctx["INGEST_REPORT"]:
            if not doc_allowed(who, r):
                continue
            folder = r["file"].split("/")[0] if "/" in r["file"] else ""
            items.append({"path": r["file"], "name": r["file"].split("/")[-1], "folder": folder, "read": r.get("read"), "status": r.get("status"),
                          "access": r.get("access"), "sections": r.get("sections"), "why": r.get("why"), "tracked_changes": r.get("tracked_changes")})
        return {"items": items}

    @router.get("/documents/text")
    def document_text(path: str, authorization: str | None = Header(default=None)):
        who, err = need(authorization)
        if err:
            return err
        entry = report_entry(path)
        if not entry or not doc_allowed(who, entry):
            return JSONResponse({"error": "Not found or not allowed."}, status_code=404)
        secs = [s for s in KB.sections if s.path == entry["file"] and KB.allowed(s, who["role"])]
        return {"path": entry["file"], "read": entry.get("read"), "status": entry.get("status"), "why": entry.get("why"),
                "sections": [{"label": s.label, "cite": s.cite, "text": ctx["scrub"](s.text, who["role"])} for s in secs]}

    @router.get("/documents/file")
    def document_file(path: str, authorization: str | None = Header(default=None)):
        who = who_of(authorization)   # the page fetches the file with its header and shows it as a blob, so tokens never go in URLs
        if not who:
            return JSONResponse({"error": "Please sign in."}, status_code=401)
        entry = report_entry(path)
        if not entry or not doc_allowed(who, entry):
            return JSONResponse({"error": "Not found or not allowed."}, status_code=404)
        full = os.path.realpath(os.path.join(doc_root, entry["file"]))
        if not full.startswith(doc_root + os.sep) or not os.path.isfile(full):
            return JSONResponse({"error": "Not found."}, status_code=404)
        if "18_Customer_Letters" in full and who["role"] != "claims_manager":
            return JSONResponse({"error": "Scanned letters carry ID numbers; open the masked text instead (Manual 9.4)."}, status_code=403)
        return FileResponse(full, headers={"Content-Disposition": f"inline; filename=\"{os.path.basename(full)}\"", "Cache-Control": "private, no-store"})

    @router.get("/search")
    def search(q: str, authorization: str | None = Header(default=None)):
        who, err = need(authorization)
        if err:
            return err
        q = (q or "").strip()[:300]
        if not q:
            return {"items": []}
        hits = KB.search(q, who["role"], k=40)   # filtered below by what this person may open, then capped
        out = []
        for s in hits:
            entry = report_entry(s.path)
            if entry and doc_allowed(who, entry):
                text = ctx["scrub"](" ".join(s.text.split()), who["role"])
                out.append({"cite": s.cite, "path": s.path, "label": s.label, "status": s.meta.get("status"), "snippet": text[:320]})
                if len(out) == 10:
                    break
        return {"items": out}

    # ---------------------------------------------------------------- analytics
    @router.get("/analytics")
    def analytics(authorization: str | None = Header(default=None)):
        who, err = need(authorization, staff=True)
        if err:
            return err
        by_status = {r["status"]: r["n"] for r in R.rows("SELECT status, count(*) AS n FROM claims GROUP BY status")}
        months = R.rows("SELECT substr(intimation_date,1,7) AS m, count(*) AS n, sum(status='settled') AS settled, sum(status='rejected') AS rejected "
                        "FROM claims GROUP BY m ORDER BY m")
        paid = R.rows("SELECT substr(paid_on,1,7) AS m, sum(amount) AS amount, count(*) AS n FROM payments GROUP BY m ORDER BY m")
        causes = R.rows("SELECT cause, count(*) AS n, round(avg(estimate_amount)) AS avg_estimate FROM claims GROUP BY cause ORDER BY n DESC")
        cities = R.rows("SELECT loss_city AS city, count(*) AS n FROM claims GROUP BY loss_city ORDER BY n DESC LIMIT 10")
        tat = R.one("SELECT round(avg(julianday(p.paid_on) - julianday(c.intimation_date)), 1) AS days FROM claims c "
                    "JOIN payments p ON p.claim_no = c.claim_no WHERE c.status = 'settled'")
        total_paid = R.one("SELECT coalesce(sum(amount),0) AS s FROM payments")["s"]
        total = sum(by_status.values())
        out = {"total": total, "by_status": by_status, "months": months, "paid_by_month": paid, "causes": causes, "cities": cities,
               "avg_days_to_payment": tat["days"], "total_paid": total_paid,
               "settlement_rate": round(100 * by_status.get("settled", 0) / total, 1) if total else 0,
               "rejection_rate": round(100 * by_status.get("rejected", 0) / total, 1) if total else 0}
        if who["role"] == "claims_manager":
            out["fraud_flagged"] = R.one("SELECT count(*) AS n FROM claims WHERE fraud_flag = 1")["n"]
        with db() as con:
            fb = {r["rating"]: r["n"] for r in con.execute("SELECT rating, count(*) AS n FROM feedback GROUP BY rating")}
            qa = con.execute("SELECT count(*) AS n, sum(refused) AS refused, round(avg(ms)) AS ms FROM qa_log").fetchone()
        out["assistant"] = {"questions": qa["n"], "refused": qa["refused"] or 0, "avg_ms": qa["ms"], "thumbs_up": fb.get("up", 0), "thumbs_down": fb.get("down", 0)}
        return out

    # ---------------------------------------------------------------- admin: access, consistency checks, logs
    def consistency_checks():
        out = []
        def add(name, rows, why):
            out.append({"check": name, "why": why, "count": len(rows), "examples": rows[:8]})
        rules = ctx["RULES"]
        wrong = []
        for p in R.rows("SELECT policy_no, start_date, wording_version FROM policies"):
            w = rules.wording_for(dt.date.fromisoformat(p["start_date"]))
            if w and str(p["wording_version"]).lstrip("v") != str(w["version"]).lstrip("v"):
                wrong.append({"policy_no": p["policy_no"], "start_date": p["start_date"], "recorded": p["wording_version"], "by_start_date": w["version"]})
        add("Wording version on the policy record", wrong, "Clause A2: the wording is decided by the policy start date.")
        add("Intimation before the loss", R.rows("SELECT claim_no, loss_date, intimation_date FROM claims WHERE intimation_date < loss_date"),
            "A claim can't be reported before the loss happened.")
        add("Survey dated after today or before the loss", R.rows("SELECT s.claim_no, s.survey_date, c.loss_date FROM surveys s JOIN claims c ON c.claim_no = s.claim_no "
                                                                   "WHERE s.survey_date > ? OR s.survey_date < c.loss_date", (TODAY.isoformat(),)),
            "Survey dates must fall between the loss and today.")
        add("Settled without a payment", R.rows("SELECT c.claim_no, c.payable_amount FROM claims c LEFT JOIN payments p ON p.claim_no = c.claim_no "
                                                 "WHERE c.status = 'settled' AND p.claim_no IS NULL"), "A settled claim should have a payment record.")
        add("Payments differ from the approved amount", R.rows("SELECT c.claim_no, c.payable_amount, sum(p.amount) AS paid FROM claims c JOIN payments p ON p.claim_no = c.claim_no "
                                                               "GROUP BY c.claim_no HAVING abs(sum(p.amount) - coalesce(c.payable_amount, 0)) > 1"),
            "The amount paid should equal the approved payable amount.")
        old_zd = []
        for r in R.rows("SELECT c.claim_no, p.registration_date, c.loss_date, p.addons FROM claims c JOIN policies p ON p.policy_no = c.policy_no WHERE p.addons LIKE '%ZD%'"):
            age = (dt.date.fromisoformat(r["loss_date"]) - dt.date.fromisoformat(r["registration_date"])).days / 365.25
            if age > getattr(rules, "zd_max_age_years", 5):
                old_zd.append({"claim_no": r["claim_no"], "car_age_years": round(age, 1)})
        add("Nil Depreciation on a car above the age limit", old_zd, "Add-on wording N4: Nil Depreciation is sold only on younger cars.")
        susp = []
        for r in R.rows("SELECT claim_no, garage_id, intimation_date FROM claims WHERE mode = 'cashless' AND garage_id IS NOT NULL"):
            st = ctx["GARAGES"].status(r["garage_id"], dt.date.fromisoformat(r["intimation_date"]))
            if st and st[0] is False:
                susp.append({"claim_no": r["claim_no"], "garage_id": r["garage_id"], "intimated": r["intimation_date"]})
        add("Cashless at a garage outside the network that day", susp, "Circular LS/CL/2026/14 and the weekly bulletins.")
        mism = []
        for r in R.rows("SELECT claim_no FROM claims WHERE status IN ('approved','settled') AND payable_amount IS NOT NULL"):
            calc = E.calculate(r["claim_no"])
            rec = R.one("SELECT payable_amount FROM claims WHERE claim_no = ?", (r["claim_no"],))["payable_amount"]
            if calc and not calc.get("error") and abs(calc["payable"] - rec) > 1:
                mism.append({"claim_no": r["claim_no"], "recorded": rec, "computed": calc["payable"]})
        add("Approved amount differs from the wording's calculation", mism, "Clause C8 of the governing wording.")
        return out

    CHECKS_CACHE = {}

    @router.get("/admin/overview")
    def admin_overview(authorization: str | None = Header(default=None)):
        who, err = need(authorization, admin=True)
        if err:
            return err
        if "checks" not in CHECKS_CACHE or time.time() - CHECKS_CACHE["at"] > 600:
            CHECKS_CACHE.update(checks=consistency_checks(), at=time.time())
        with A.db() as con:
            audit = [dict(r) for r in con.execute("SELECT * FROM login_audit ORDER BY rowid DESC LIMIT 60")]
            fails = con.execute("SELECT count(*) FROM login_audit WHERE ok = 0 AND at >= datetime('now', '-1 day')").fetchone()[0]
            regs = [dict(r) for r in con.execute("SELECT customer_id, full_name, city, created_at, phone, email FROM registered_customers ORDER BY created_at DESC LIMIT 100")]
        for r in regs:
            r["phone"], r["email"] = mask(r["phone"]), mask(r["email"])
        with db() as con:
            errors = [dict(r) for r in con.execute("SELECT at, user_id, question, error FROM qa_log WHERE error IS NOT NULL ORDER BY id DESC LIMIT 30")]
            usage = [dict(r) for r in con.execute("SELECT kind, count(*) AS n, round(avg(ms)) AS ms, sum(refused) AS refused FROM qa_log GROUP BY kind")]
            down = [dict(r) for r in con.execute("SELECT at, user_id, question, answer, comment FROM feedback WHERE rating = 'down' ORDER BY id DESC LIMIT 20")]
        return {"checks": CHECKS_CACHE["checks"], "ingestion": ctx["INGEST_REPORT"], "rule_notes": ctx.get("NOTES", []),
                "login_audit": audit, "failed_logins_24h": fails, "registered": regs, "blocks": A.blocks(),
                "assistant_errors": errors, "usage": usage, "negative_feedback": down, "sessions_open": len(A.sessions)}

    @router.post("/admin/access")
    async def admin_access(request: Request, authorization: str | None = Header(default=None)):
        who, err = need(authorization, admin=True)
        if err:
            return err
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "Send JSON."}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "Send a JSON object."}, status_code=400)
        uid, action = str(body.get("user_id", "")).strip().upper(), body.get("action")
        if not re.fullmatch(r"(CU|ST)-\d{3,5}", uid):
            return JSONResponse({"error": "Enter a customer (CU-…) or staff (ST-…) ID."}, status_code=400)
        try:
            if action == "block":
                A.block(uid, body.get("reason", ""), who["id"])
            elif action == "unblock":
                A.unblock(uid)
            else:
                return JSONResponse({"error": "action must be block or unblock"}, status_code=400)
        except Exception as e:
            return JSONResponse({"error": str(e)}, status_code=getattr(e, "status", 400))
        return {"ok": True, "blocks": A.blocks()}

    # ---------------------------------------------------------------- upload (staff): OCR preview, kept apart from LaneSure's documents
    @router.post("/uploads")
    async def upload(request: Request, authorization: str | None = Header(default=None)):
        who, err = need(authorization, staff=True)
        if err:
            return err
        name = os.path.basename(request.headers.get("x-filename", "upload"))[:120]
        ext = os.path.splitext(name)[1].lower()
        if ext not in UPLOAD_TYPES:
            return JSONResponse({"error": f"Upload a PDF, image, Word or text file ({', '.join(sorted(UPLOAD_TYPES))})."}, status_code=415)
        raw = await request.body()
        if len(raw) > MAX_UPLOAD:
            return JSONResponse({"error": "That file is over 10 MB."}, status_code=413)
        if len(raw) < 20:
            return JSONResponse({"error": "That file is empty."}, status_code=400)
        import ingest
        os.makedirs(upload_dir, exist_ok=True)
        uid = hashlib.sha256(raw).hexdigest()[:16]
        path = os.path.join(upload_dir, uid + ext)
        with builtins.open(path, "wb") as f:   # a working copy for the readers; removed below, so no unmasked original stays on disk
            f.write(raw)
        method, text = "text", ""
        try:
            if ext == ".pdf":
                import io
                pages, note = ingest.pdf_pages(path, raw, [])
                if note == "locked":
                    method, text = "locked", "[Password-protected PDF: not opened.]"
                else:
                    text = "\n\n".join(t for _, t, _ in pages); method = "+".join(sorted({m for _, _, m in pages}))
            elif ext in (".png", ".jpg", ".jpeg"):
                text, method = ingest.vision(ingest.to_png(path)); text = ingest.fix_ocr(text) if method == "tesseract" else text
            elif ext == ".docx":
                paras, _props = ingest.docx_text(raw); text = "\n".join(paras)
            else:
                text = raw.decode("utf-8", "replace")
        except Exception as e:
            method, text = "failed", f"[Could not read the file: {type(e).__name__}]"
        finally:
            for leftover in (path, os.path.splitext(path)[0] + ".png"):
                try:
                    os.remove(leftover)
                except OSError:
                    pass
        text = re.sub(r"(?<!\d)\d{4}[ -]?\d{4}[ -]?(\d{4})(?!\d)", r"XXXX XXXX \1", text)   # Aadhaar to last four (Manual 9.4)
        claim = re.search(r"CL-\s?\d{2}-\s?\d{7}", text)
        with db() as con:
            con.execute("INSERT OR REPLACE INTO uploads VALUES (?, datetime('now'), ?, ?, ?, ?, ?, ?)",
                        (uid, who["id"], name, len(raw), method, text[:200000], re.sub(r"\s", "", claim.group(0)) if claim else None))
        return {"id": uid, "filename": name, "method": method, "chars": len(text), "claim_no": re.sub(r"\s", "", claim.group(0)) if claim else None,
                "text": ctx["scrub"](text[:20000], who["role"]),
                "note": "Uploaded files are kept apart from LaneSure's official documents and are never used to answer questions until the claims team adds them to the document set."}

    @router.get("/uploads")
    def uploads(authorization: str | None = Header(default=None)):
        who, err = need(authorization, staff=True)
        if err:
            return err
        with db() as con:
            rows = [dict(r) for r in con.execute("SELECT id, at, user_id, filename, size, method, claim_no FROM uploads ORDER BY at DESC LIMIT 50")]
        return {"items": rows}

    return router
