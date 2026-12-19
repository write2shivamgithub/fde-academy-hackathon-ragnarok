"""Deterministic claim engine: payable amounts, approval authority and counts. No language model does any arithmetic here.

The rates are read from LaneSure's own documents when the service starts (Schedule A and B and clauses C7, C4A, F1, F3 of
each policy wording; clauses N3 and N4 of the add-on wording; section 5 of the Claims Desk SOP), so a changed data
folder changes the rules without a code change. Every step of a calculation records the clause that decides it.
"""
import datetime as dt
import glob
import os
import re
from collections import defaultdict
import zipfile

from pypdf import PdfReader

from records import OPEN_STATUSES, nice_date, rupees

WORD_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"]
TODAY = dt.date(2026, 12, 18)
METRO_CITIES = {"mumbai", "delhi", "bengaluru", "chennai", "kolkata", "hyderabad"}


def money(s):
    return int(str(s).replace(",", "").replace("₹", "").strip())


def parse_date(s):
    """'1 October 2026' or '2026-10-01' -> date."""
    s = str(s).strip()
    try:
        return dt.date.fromisoformat(s[:10])
    except ValueError:
        d, m, y = s.split()
        return dt.date(int(y), MONTHS.index(m.lower()) + 1, int(d))


def completed_months(start, end):
    months = (end.year - start.year) * 12 + (end.month - start.month)
    return months - (1 if end.day < start.day else 0)


def pdf_text(path):
    try:
        return "\n".join((p.extract_text() or "") for p in PdfReader(path).pages)
    except Exception:
        return ""


def docx_text(path):
    """The issued text of a Word file: tracked insertions are proposals (manual 2.4), so they are left out; deletions are kept."""
    try:
        xml = zipfile.ZipFile(path).read("word/document.xml").decode("utf8")
    except Exception:
        return ""
    xml = re.sub(r"<w:ins\b.*?</w:ins>", "", xml, flags=re.S)
    xml = re.sub(r"<w:delText[^>]*>", "<w:t>", xml)
    return re.sub(r"<[^>]+>", "", re.sub(r"</w:p>", "\n", xml))


class Rules:
    """Rates and limits, read from the documents. `self.notes` says where each came from."""

    def __init__(self, data_dir):
        self.docs = os.path.join(data_dir, "documents")
        self.wordings = {}          # version -> dict
        self.notes = []
        self._load_wordings()
        self._load_addons()
        self._load_authority()

    def _load_wordings(self):
        for path in sorted(glob.glob(os.path.join(self.docs, "*.pdf"))):
            text = pdf_text(path)
            m = re.search(r"Policy wording LS-PC-W V(\d+)", text)
            if not m or re.search(r"\bDRAFT\b", text):
                continue
            v = f"v{m.group(1)}"
            w = {"version": v, "file": os.path.basename(path)}
            eff = re.search(r"Version \d+ · Effective (\d{1,2} \w+ \d{4})", text)
            w["effective"] = parse_date(eff.group(1)) if eff else None
            rate = lambda pat, default: (lambda r: 0 if r is None else r)(self._pct(text, pat, default))
            w["plastic"] = rate(r"Rubber, nylon and plastic parts\s+(Nil|\d+%)", None)
            w["tyre"] = rate(r"Tyres, tubes and batteries\s+(Nil|\d+%)", None)
            w["fibreglass"] = rate(r"Fibreglass components\s+(Nil|\d+%)", None)
            w["glass"] = rate(r"Parts made of glass\s+(Nil|\d+%)", None)
            w["metal"] = self._metal_bands(text)
            small = re.search(r"Up to and including ([\d,]+) cc ₹([\d,]+)", text)
            big = re.search(r"Above ([\d,]+) cc ₹([\d,]+)", text)
            w["cc_limit"], w["ded_small"] = (money(small.group(1)), money(small.group(2))) if small else (1500, None)
            w["ded_big"] = money(big.group(2)) if big else None
            tl = re.search(r"exceeds (\d+)% of the IDV", text)
            w["total_loss_pct"] = int(tl.group(1)) if tl else 75
            cap = re.search(r"C4A[^\n]*\n?[^\n]*?up to ₹([\d,]+) per claim", text)
            w["consumables_cap"] = money(cap.group(1)) if cap else None
            f1 = re.search(r"F1 The insured must intimate[\s\S]{0,80}?within (\d+) (hours|days)", text)
            w["intimation"] = (int(f1.group(1)), f1.group(2)) if f1 else None
            f3 = re.search(r"estimate\s+above\s+₹\s?([\d,]+)\s+needs\s+a\s+physical\s+survey", text)
            w["physical_survey_above"] = money(f3.group(1)) if f3 else None
            missing = [k for k in ("plastic", "tyre", "fibreglass", "glass", "ded_small", "ded_big") if w.get(k) is None] + ([] if w["metal"] else ["metal"])
            if missing:
                self.notes.append(f"{w['file']}: could not read {', '.join(missing)}")
            self.wordings[v] = w
        self.notes.append("wordings read: " + ", ".join(f"{v} ({w['file']}, from {w['effective']})" for v, w in sorted(self.wordings.items())))

    @staticmethod
    def _pct(text, pattern, default):
        m = re.search(pattern, text)
        if not m:
            return default
        return 0 if m.group(1).lower() == "nil" else int(m.group(1).rstrip("%"))

    @staticmethod
    def _metal_bands(text):
        """The metal table in Schedule A as [(upper month or None, rate)]."""
        def months(phrase):
            n, unit = phrase.split()
            n = 1 if n in ("1", "one") else int(n)
            return n * 12 if unit.startswith("year") else n
        bands = []
        for m in re.finditer(r"(?:Not exceeding|Exceeding [\w ]+?, not exceeding) (\d+ (?:months?|years?)) (\d+)%", text):
            bands.append((months(m.group(1)), int(m.group(2))))
        last = re.search(r"\nExceeding (\d+ years?) (\d+)%", text)
        if last:
            bands.append((None, int(last.group(2))))
        return bands

    def _load_addons(self):
        self.zd_claims, self.zd_max_age_years, self.addon_file = 2, 5, "03_Addon_Covers_Wording.pdf"
        path = os.path.join(self.docs, self.addon_file)
        text = pdf_text(path) if os.path.exists(path) else ""
        n3 = re.search(r"N3 Clause N1 applies to the first (\w+) own-damage claims", text)
        if n3:
            self.zd_claims = WORD_NUMBERS.get(n3.group(1).lower(), self.zd_claims)
        n4 = re.search(r"not more than (\d+) years old", text)
        if n4:
            self.zd_max_age_years = int(n4.group(1))

    def _load_authority(self):
        self.exec_limit, self.manager_limit, self.sop_file = 150000, 500000, "04_Claims_Desk_SOP.docx"
        path = os.path.join(self.docs, self.sop_file)
        text = docx_text(path) if os.path.exists(path) else ""
        e = re.search(r"Claims Executive approves a payable amount up to ₹([\d,]+)", text)
        m = re.search(r"Claims Manager approves up to ₹([\d,]+)", text)
        if e:
            self.exec_limit = money(e.group(1))
        if m:
            self.manager_limit = money(m.group(1))
        self.notes.append(f"approval limits: executive {rupees(self.exec_limit)}, manager {rupees(self.manager_limit)} ({self.sop_file} section 5)")

    def wording_for(self, start_date):
        """Clause A2: the wording in force on the policy start date governs the whole policy year."""
        live = [w for w in self.wordings.values() if w["effective"] and w["effective"] <= start_date]
        return max(live, key=lambda w: w["effective"]) if live else None

    def metal_rate(self, w, months):
        for upper, rate in w["metal"]:
            if upper is None or months <= upper:
                return rate
        return w["metal"][-1][1] if w["metal"] else 0

    def deductible(self, w, cc):
        return w["ded_small"] if cc <= w["cc_limit"] else w["ded_big"]


class Engine:
    def __init__(self, records, rules):
        self.records, self.rules = records, rules

    # ---------------------------------------------------------------- payable amount
    def calculate(self, claim_no):
        """The assessed amount for one claim under clause C8 of its governing wording, with every step and its clause."""
        R = self.records
        c = R.one("SELECT * FROM claims WHERE upper(claim_no) = upper(?)", (claim_no,))
        if not c:
            return None
        p = R.one("SELECT * FROM policies WHERE policy_no = ?", (c["policy_no"],))
        items = R.rows("SELECT * FROM claim_items WHERE claim_no = ? ORDER BY item_id", (c["claim_no"],))
        start, loss = parse_date(p["start_date"]), parse_date(c["loss_date"])
        w = self.rules.wording_for(start)
        if not w:
            return {"claim_no": c["claim_no"], "error": f"No LaneSure wording found for a policy starting on {nice_date(start)}."}
        f = w["file"]
        steps, warnings, clauses = [], [], [f"{f}, clause A2"]
        steps.append(f"Policy started on {nice_date(start)}, so wording {w['version']} governs (clause A2).")
        if p.get("wording_version") and p["wording_version"] != w["version"]:
            warnings.append(f"The policy record says wording {p['wording_version']}, but clause A2 points to {w['version']} for a start date of {nice_date(start)}. {w['version']} is used.")
        if not items:
            return {"claim_no": c["claim_no"], "error": "No assessed parts are recorded for this claim yet, so the payable amount can't be worked out.", "wording": w["version"]}
        age = completed_months(parse_date(p["registration_date"]), loss)
        metal = self.rules.metal_rate(w, age)
        steps.append(f"The car is {age} completed months old on the date of loss ({nice_date(loss)}), so metal parts lose {metal}% (Schedule A).")
        addons = {a.strip().upper() for a in str(p.get("addons") or "").split(",") if a.strip()}

        # Nil Depreciation: the first N non-rejected claims of the policy year, in order of intimation (add-on N1, N3).
        zd = False
        if "ZD" in addons:
            year_end = start.replace(year=start.year + 1)
            earlier = [x for x in R.rows("SELECT claim_no, intimation_date, status FROM claims WHERE policy_no = ? ORDER BY intimation_date, claim_no", (c["policy_no"],))
                       if start <= parse_date(x["loss_date"] if "loss_date" in x else x["intimation_date"]) < year_end and x["status"] != "rejected"]
            order = [x["claim_no"] for x in earlier]
            position = order.index(c["claim_no"]) + 1 if c["claim_no"] in order else len(order) + 1
            zd = position <= self.rules.zd_claims
            clauses.append(f"{self.rules.addon_file}, clause N3")
            steps.append(f"Nil Depreciation is on the policy. This is claim {position} of the policy year (rejected claims not counted), "
                         + ("so no depreciation applies, except on tyres, tubes and batteries (clauses N1, N2)." if zd
                            else f"and the add-on covers only the first {self.rules.zd_claims}, so Schedule A applies in full (clause N3)."))
            car_age_at_start = completed_months(parse_date(p["registration_date"]), start)
            if car_age_at_start > self.rules.zd_max_age_years * 12:
                warnings.append(f"Nil Depreciation is on the policy record, but the car was {car_age_at_start // 12} years old at the policy start, and clause N4 allows the add-on only up to {self.rules.zd_max_age_years} years. The record is followed here; please check how the add-on was sold.")

        rate_for = {"plastic": w["plastic"], "rubber": w["plastic"], "nylon": w["plastic"], "tyre": w["tyre"], "battery": w["tyre"],
                    "tube": w["tyre"], "fibreglass": w["fibreglass"], "glass": w["glass"], "metal": metal}
        lines, parts_after, parts_before, labour, consumables, excluded = [], 0, 0, 0, 0, 0
        engine_excluded = c["cause"] == "flood_engine" and "EP" not in addons
        for it in items:
            mat, cost, lab = (it["material"] or "").lower(), it["part_cost"] or 0, it["labour_cost"] or 0
            if engine_excluded and (it.get("category") or "").lower() == "engine":
                excluded += cost + lab
                lines.append({"part": it["part_name"], "material": mat, "cost": cost, "rate": None, "after": 0, "labour": 0, "note": "excluded: water damage to the engine without Engine Protect (exception E4)"})
                continue
            if mat == "consumable":
                consumables += cost
                lines.append({"part": it["part_name"], "material": mat, "cost": cost, "rate": None, "after": None, "labour": lab, "note": "consumable"})
                labour += lab
                continue
            rate = rate_for.get(mat, metal)
            if zd and mat not in ("tyre", "battery", "tube"):
                rate = 0
            after = round(cost * (100 - rate) / 100)
            parts_before += cost
            parts_after += after
            labour += lab
            lines.append({"part": it["part_name"], "material": mat, "cost": cost, "rate": rate, "after": after, "labour": lab})
        if engine_excluded and excluded:
            clauses.append(f"{f}, clause E4")
            steps.append(f"Water damage to the engine is excluded without Engine Protect (exception E4): {rupees(excluded)} of engine parts and labour left out.")
        steps.append(f"Parts after depreciation come to {rupees(parts_after)} (clause C3, Schedule A). Labour is {rupees(labour)} and is never depreciated (clause C3).")

        paid_consumables = 0
        if consumables:
            if "CON" in addons:
                paid_consumables = min(consumables, w["consumables_cap"]) if w["consumables_cap"] else consumables
                clauses.append(f"{f}, clause C4A")
                steps.append(f"Consumables of {rupees(consumables)} are paid under the Consumables add-on"
                             + (f", up to the {rupees(w['consumables_cap'])} cap (clause C4A): {rupees(paid_consumables)}." if w["consumables_cap"] and consumables > w["consumables_cap"] else " in full (clause C4A)."))
            else:
                steps.append(f"Consumables of {rupees(consumables)} are not payable without the Consumables add-on (clause C4).")
                clauses.append(f"{f}, clause C4")

        compulsory = self.rules.deductible(w, p["engine_cc"] or 0)
        voluntary = p.get("voluntary_deductible") or 0
        repair_cost = sum((it["part_cost"] or 0) + (it["labour_cost"] or 0) for it in items)
        threshold = p["idv"] * w["total_loss_pct"] / 100
        total_loss = repair_cost > threshold
        clauses += [f"{f}, clause C8", f"{f}, Schedule A", f"{f}, Schedule B"]
        if total_loss:
            payable = max(0, p["idv"] - compulsory - voluntary)
            clauses.insert(1, f"{f}, clause C7")
            steps.append(f"The repair would cost {rupees(repair_cost)} before depreciation, more than {w['total_loss_pct']}% of the IDV ({rupees(threshold)}), "
                         f"so it is settled as a constructive total loss: IDV {rupees(p['idv'])} less the compulsory deductible {rupees(compulsory)} "
                         f"and the voluntary deductible {rupees(voluntary)} = {rupees(payable)} (clause C7).")
        else:
            gross = parts_after + labour + paid_consumables
            payable = max(0, round(gross - compulsory - voluntary))
            steps.append(f"{rupees(parts_after)} + {rupees(labour)} labour" + (f" + {rupees(paid_consumables)} consumables" if paid_consumables else "")
                         + f" = {rupees(gross)}; less the compulsory deductible {rupees(compulsory)} ({p['engine_cc']} cc, Schedule B)"
                         + (f" and the voluntary deductible {rupees(voluntary)}" if voluntary else "") + f" = {rupees(payable)} (clause C8).")
        if c.get("payable_amount") is not None and abs(c["payable_amount"] - payable) > 1:
            warnings.append(f"The claims record shows an approved payable amount of {rupees(c['payable_amount'])}, which differs from the {rupees(payable)} worked out here under the wording.")
        authority = self.authority(payable, total_loss, c)
        return {"claim_no": c["claim_no"], "status": c["status"], "wording": w["version"], "wording_file": f, "age_months": age,
                "nil_dep_applied": zd, "total_loss": total_loss, "lines": lines, "parts_after": parts_after, "labour": labour,
                "consumables_paid": paid_consumables, "compulsory": compulsory, "voluntary": voluntary, "payable": payable,
                "recorded_payable": c.get("payable_amount"), "steps": steps, "warnings": warnings,
                "clauses": list(dict.fromkeys(clauses)), "authority": authority}

    # ---------------------------------------------------------------- approval authority
    def authority(self, payable, total_loss, claim=None):
        """SOP section 5 and manual 8.2-8.3: decided by the payable amount; every constructive total loss goes to the Head of Claims.
        Circulars that change the limits for a region and class of claim are applied by the caller (see overrides)."""
        r, sop = self.rules, f"{self.rules.sop_file}, section 5"
        exec_limit, why = r.exec_limit, None
        for o in getattr(self, "overrides", []):
            if claim and o["applies"](claim):
                exec_limit, why = o["exec_limit"], o
        if total_loss:
            return {"role": "Head of Claims", "reason": "every constructive total loss is approved by the Head of Claims", "sources": [sop, "16_Motor_Claims_Manual_2026.pdf, section 8.3"]}
        if payable <= exec_limit:
            role = "Claims Executive"
        elif payable <= r.manager_limit:
            role = "Claims Manager"
        else:
            role = "Head of Claims"
        limit_text = f"a Claims Executive approves up to {rupees(exec_limit)} and a Claims Manager up to {rupees(r.manager_limit)}"
        sources = [sop, "16_Motor_Claims_Manual_2026.pdf, section 8.2"]
        if why:
            limit_text = f"{why['text']}; {limit_text}"
            sources.insert(0, why["source"])
        return {"role": role, "reason": f"the payable amount is {rupees(payable)} and {limit_text}", "sources": sources}

    def load_circulars(self, sections):
        """Approval limits changed by a circular or regional memo, read from its text (scans included, via OCR).
        A circular applies when the claim's cause, city and intimation date fall inside what it names; a withdrawn or
        lapsed circular, or one whose place can't be tied to a city, is left out and noted."""
        texts = defaultdict(str)
        for s in sections:
            if s.meta.get("kind") in ("circular", "regional_memo") and s.meta.get("status") not in ("draft", "unreadable"):
                texts[s.file] += "\n" + s.text
        withdrawn = set()
        for f, t in texts.items():
            for m in re.finditer(r"Circular\s+(LS/CL/\d{4}/\d+)[^.]{0,40}\bis withdrawn", t):
                withdrawn.add(m.group(1))
        money = r"(?:₹|Rs\.?|INR)\s?([\d,]+)"
        self.overrides, self.override_notes = [], []
        for f, t in sorted(texts.items()):
            flat = " ".join(t.split())
            m = re.search(r"Claims Executive (?:may )?approves? (?:a )?payable amount up to " + money, flat, re.I)
            if not m:
                continue
            num = re.search(r"Circular\s+(LS/CL/\d{4}/\d+)", flat)
            if num and num.group(1) in withdrawn:
                self.override_notes.append(f"{f}: withdrawn, not applied"); continue
            limit = int(m.group(1).replace(",", ""))
            after = re.search(r"intimated on or after (\d{1,2} \w+ \d{4})", flat)
            before = re.search(r"intimated on or after \d{1,2} \w+ \d{4} and before (\d{1,2} \w+ \d{4})", flat)
            lapse = re.search(r"lapses on (\d{1,2} \w+ \d{4})", flat)
            cities = re.search(r"desks? in ([A-Z][a-z]+(?:, [A-Z][a-z]+)*(?:,? and [A-Z][a-z]+)?)", flat)
            if not cities:
                self.override_notes.append(f"{f}: limit {rupees(limit)} for a region with no named cities, not applied automatically"); continue
            city_list = [c.strip() for c in re.split(r",\s*|\s+and\s+", cities.group(1)) if c.strip()]
            flood = bool(re.search(r"flood|rainfall|waterlogging", flat, re.I))
            d_from = parse_date(after.group(1)) if after else None
            d_to = parse_date(before.group(1)) if before else (parse_date(lapse.group(1)) if lapse else None)

            def applies(claim, city_list=city_list, flood=flood, d_from=d_from, d_to=d_to):
                intimated = dt.date.fromisoformat(claim["intimation_date"])
                return ((not flood or claim["cause"].startswith("flood")) and claim["loss_city"] in city_list
                        and (d_from is None or intimated >= d_from) and (d_to is None or intimated < d_to))
            label = num.group(1) if num else f
            self.overrides.append({"applies": applies, "exec_limit": limit, "source": f,
                                   "text": f"{label} sets the Claims Executive limit at {rupees(limit)} for {'flood ' if flood else ''}claims in {', '.join(city_list)}"
                                           + (f" intimated from {d_from.day} {d_from:%B %Y}" if d_from else "") + (f" to before {d_to.day} {d_to:%B %Y}" if d_to else "")})
            self.override_notes.append(f"{f}: executive limit {rupees(limit)} for {', '.join(city_list)}")

    # ---------------------------------------------------------------- counts
    CITY_ALIASES = {"bangalore": "bengaluru", "bombay": "mumbai", "madras": "chennai", "calcutta": "kolkata", "gurgaon": "gurugram", "poona": "pune"}

    OTHER_CITIES = ["gurugram", "noida", "ghaziabad", "faridabad", "kolkata", "ahmedabad", "jaipur", "lucknow", "surat", "indore", "nagpur", "thane",
                    "kochi", "bhopal", "patna", "chandigarh", "visakhapatnam", "vadodara", "ludhiana", "agra", "nashik", "aurangabad", "solapur", "mangaluru"]

    def _customer_names(self):
        """Lower-case full name to the customer ids that carry it (a name can be shared)."""
        if not hasattr(self, "_names"):
            self._names = defaultdict(list)
            for r in self.records.rows("SELECT customer_id, full_name FROM customers"):
                self._names[str(r["full_name"]).lower()].append(r["customer_id"].upper())
        return self._names

    def count(self, question, who):
        """'How many claims ...' turned into a parameterised query. Customers only ever count their own claims.
        Returns {"refuse": text} when the filter itself is something the person may not see."""
        q = question.lower()
        for alias, city_name in self.CITY_ALIASES.items():
            q = re.sub(r"\b" + alias + r"\b", city_name, q)
        where, args, said = [], [], []
        # "reported/intimated in November" is about the intimation date; "loss in November" about the loss date
        by_intimation = bool(re.search(r"\b(reported|intimated|filed|registered|lodged|raised)\b(?:\s+\w+){0,2}\s+(in|during|on|this|last|since|between|from)\b", q))
        date_col, date_word = ("c.intimation_date", "intimated") if by_intimation else ("c.loss_date", "with a loss")
        statuses = []
        if re.search(r"pending (manager )?approval|awaiting approval|waiting for approval", q):
            statuses = ["assessed"]
        elif re.search(r"waiting for (a |the )?(claims )?manager|\breferred\b", q):
            statuses = ["referred"]
        else:
            words_for = {"settled": r"\bsettled\b|\bpaid\b", "rejected": r"\brejected\b|\bdeclined\b|\brepudiated\b", "approved": r"\bapproved\b(?! by)",
                         "assessed": r"\bassessed\b", "surveyed": r"\bsurveyed\b"}
            if not by_intimation:
                words_for["intimated"] = r"\bintimated\b|\breported\b"
            for st, words in words_for.items():
                if re.search(words, q):
                    statuses.append(st)
            if re.search(r"\bopen\b|\bpending\b|\bin progress\b|\bunsettled\b|\boutstanding\b", q):
                statuses += list(OPEN_STATUSES)
        # each status word is negated on its own: "approved but not settled" keeps approved and drops settled
        NEG = r"(?:\bnot|n't|\bnever|\byet to be)\s+(?:been\s+|yet\s+|be\s+)?"
        neg_words = {"settled": r"settled|paid", "rejected": r"rejected|declined|repudiated", "approved": r"approved",
                     "assessed": r"assessed", "surveyed": r"surveyed", "intimated": r"intimated|reported"}
        negated = {st for st, w in neg_words.items() if st in statuses and re.search(NEG + r"(?:" + w + r")\b", q)}
        if re.search(NEG + r"(?:open|pending|outstanding)\b", q) and set(OPEN_STATUSES) <= set(statuses):
            negated |= set(OPEN_STATUSES)
        keep = list(dict.fromkeys(s for s in statuses if s not in negated))
        drop = list(dict.fromkeys(s for s in statuses if s in negated))
        if keep:
            where.append(f"c.status IN ({','.join('?' * len(keep))})"); args += keep
            said.append("with status " + " or ".join(keep))
        if drop:
            where.append(f"c.status NOT IN ({','.join('?' * len(drop))})"); args += drop
            said.append("not " + " or ".join(drop))
        cities = [r["loss_city"] for r in self.records.rows("SELECT DISTINCT loss_city FROM claims")]
        city = next((x for x in cities if re.search(r"\b" + re.escape(x.lower()) + r"\b", q)), None)
        if city:
            where.append("c.loss_city = ?"); args.append(city); said.append(f"from {city}")
        else:
            # a real place with no claims on file counts 0, rather than silently counting everything
            other = re.search(r"\b(?:in|from|at)\s+(" + "|".join(self.OTHER_CITIES) + r")\b", q)
            if other:
                where.append("c.loss_city = ?"); args.append(other.group(1).title()); said.append(f"from {other.group(1).title()}")
        if who["role"] != "customer":
            names = self._customer_names()
            hit = [n for n in names if re.search(r"\b" + re.escape(n) + r"\b", q)]
            if hit:
                best = max(hit, key=len)
                ids = names[best]
                where.append(f"upper(p.customer_id) IN ({','.join('?' * len(ids))})"); args += ids
                said.append(f"of {best.title()}")
        if re.search(r"engine", q) and re.search(r"flood|water", q):
            where.append("c.cause = 'flood_engine'"); said.append("for flood damage to the engine")
        elif re.search(r"flood|water", q):
            where.append("c.cause IN ('flood_body', 'flood_engine')"); said.append("for flood damage")
        elif re.search(r"collision|accident", q):
            where.append("c.cause = 'collision'"); said.append("for collisions")
        if "cashless" in q:
            where.append("c.mode = 'cashless'"); said.append("handled cashless")
        elif "reimbursement" in q:
            where.append("c.mode = 'reimbursement'"); said.append("by reimbursement")
        g = re.search(r"\bG-\d{3}\b", question, re.I)
        if g:
            where.append("upper(c.garage_id) = ?"); args.append(g.group(0).upper()); said.append(f"at garage {g.group(0).upper()}")
        cu = re.search(r"\bCU-\d{5}\b", question, re.I)
        pol = re.search(r"\bLS-PC-\d{2}-\d{6}\b", question, re.I)
        st = re.search(r"\bST-\d{3}\b", question, re.I)
        if who["role"] == "customer" and ((cu and cu.group(0).upper() != who["id"].upper()) or st or re.search(r"fraud|siu|suspicious", q)):
            return {"refuse": "I can only count your own claims."}
        if cu and who["role"] != "customer":
            where.append("upper(p.customer_id) = ?"); args.append(cu.group(0).upper()); said.append(f"of customer {cu.group(0).upper()}")
        if pol:
            where.append("upper(c.policy_no) = ?"); args.append(pol.group(0).upper()); said.append(f"on policy {pol.group(0).upper()}")
        if st:
            where.append("upper(c.approver_id) = ?"); args.append(st.group(0).upper()); said.append(f"approved by {st.group(0).upper()}")
        if re.search(r"fraud|suspicious|siu", q):
            if who["role"] != "claims_manager":
                return {"refuse": "Fraud flags are visible to Claims Managers only (Motor Claims Manual 10.3), so I can't count them for you."}
            where.append("c.fraud_flag = 1"); said.append("with a fraud flag")
        def col_for(start):
            """Which date a time phrase is about: the words just before it decide (loss vs intimation)."""
            before = q[max(0, start - 40):start]
            if re.search(r"\b(loss|lost|happened|occurred|accident|incident|damaged?)\b(?!.*\b(reported|intimated|filed|registered|lodged)\b)", before):
                return "c.loss_date", "with a loss"
            if re.search(r"\b(reported|intimated|filed|registered|lodged|raised)\b", before):
                return "c.intimation_date", "intimated"
            return date_col, date_word
        mon = "|".join(MONTHS) + "|sept|" + "|".join(m[:3] for m in MONTHS)

        def month_no(word):
            return next(i + 1 for i, m in enumerate(MONTHS) if m.startswith(word[:3]))
        rng = re.search(r"\b(?:between|from)\s+(\d{1,2})(?:st|nd|rd|th)?(?:\s+(" + mon + r")\b)?\s+(?:and|to|till|until|-)\s+(\d{1,2})(?:st|nd|rd|th)?\s+(" + mon + r")\b(?:,? (\d{4}))?", q)
        used = False
        if rng:
            year = int(rng.group(5) or TODAY.year)
            m1, m2 = month_no(rng.group(2) or rng.group(4)), month_no(rng.group(4))
            col, word = col_for(rng.start())
            where.append(f"{col} BETWEEN ? AND ?"); args += [f"{year}-{m1:02d}-{int(rng.group(1)):02d}", f"{year}-{m2:02d}-{int(rng.group(3)):02d}"]
            said.append(f"{word} between {int(rng.group(1))} {MONTHS[m1 - 1].title()} and {int(rng.group(3))} {MONTHS[m2 - 1].title()} {year}")
            used = True
        if not used:
            for m in re.finditer(r"\b(?:in|during|of) (" + mon + r")\b(?:,? (\d{4}))?", q):
                n = month_no(m.group(1)); year = int(m.group(2) or (TODAY.year if n <= TODAY.month else TODAY.year - 1))
                col, word = col_for(m.start())
                where.append(f"substr({col}, 1, 7) = ?"); args.append(f"{year}-{n:02d}")
                said.append(f"{word} in {MONTHS[n - 1].title()} {year}"); used = True
        if not used:
            y = re.search(r"\b(?:in|during|of|for) (20\d{2})\b", q)
            rel = re.search(r"\b(this|last|previous|past) (month|year)\b", q)
            if y:
                col, word = col_for(y.start())
                where.append(f"substr({col}, 1, 4) = ?"); args.append(y.group(1)); said.append(f"{word} in {y.group(1)}")
            elif rel:
                col, word = col_for(rel.start())
                if rel.group(2) == "year":
                    yr = TODAY.year - (0 if rel.group(1) == "this" else 1)
                    where.append(f"substr({col}, 1, 4) = ?"); args.append(str(yr)); said.append(f"{word} in {yr}")
                else:
                    first = TODAY.replace(day=1)
                    d = first if rel.group(1) == "this" else (first - dt.timedelta(days=1)).replace(day=1)
                    where.append(f"substr({col}, 1, 7) = ?"); args.append(d.strftime("%Y-%m")); said.append(f"{word} in {d:%B %Y}")
        if who["role"] == "customer":
            where.append("upper(p.customer_id) = upper(?)"); args.append(who["id"]); said.insert(0, "of your")
        sql = "SELECT count(*) AS n, coalesce(sum(c.payable_amount), 0) AS paid FROM claims c JOIN policies p ON p.policy_no = c.policy_no" + (
            " WHERE " + " AND ".join(where) if where else "")
        r = self.records.one(sql, tuple(args))
        return {"count": r["n"], "paid": r["paid"], "filters": said, "sql": sql, "args": args}
