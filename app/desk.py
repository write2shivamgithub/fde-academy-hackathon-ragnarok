"""Desk facts that are looked up, not written by a model: garage cashless status on a date, labour rates, written authorisations."""
import datetime as dt
import glob
import os
import re

from ingest import parse_date, xlsx_rows
from records import digits, rupees

TODAY = dt.date(2026, 12, 18)


class Garages:
    """Cashless status from the network register, changed over time by the weekly bulletins (circular LS/CL/2026/14:
    the bulletin is the desk's record of suspension dates)."""

    def __init__(self, data_dir, records, sections):
        self.records = records
        self.register, self.register_file, self.as_of = {}, None, None
        for path in glob.glob(os.path.join(data_dir, "documents", "*Network_Garages*.xlsx")):
            self.register_file = os.path.basename(path)
            m = re.search(r"(\d{4}-\d{2}-\d{2})", self.register_file)
            self.as_of = dt.date.fromisoformat(m.group(1)) if m else None
            for _sheet, _state, rows in xlsx_rows(open(path, "rb").read()):
                header = next((r for r in rows if r and str(r[0]).lower() == "garage_id"), None)
                if not header:
                    continue
                cols = [str(h).lower() for h in header]
                for r in rows[rows.index(header) + 1:]:
                    row = dict(zip(cols, r))
                    if row.get("garage_id"):
                        self.register[str(row["garage_id"]).upper()] = row
        self.events = {}  # garage -> [(date, cashless?, bulletin file, sentence)]
        for s in sections:
            if s.meta.get("kind") != "bulletin":
                continue
            for sent in re.split(r"\n-\s*|\n", s.text):
                # "Correction ...: garage G-220 ... returned to the cashless network from 15 June 2026, not 8 June 2026."
                fix = re.search(r"Correction\b.*?garage (G-\d{3})\b(.*?)\bfrom (\d{1,2} \w+ \d{4}),? not (\d{1,2} \w+ \d{4})", sent, re.I)
                if fix:
                    right, wrong = parse_date(fix.group(3)), parse_date(fix.group(4))
                    evs = self.events.setdefault(fix.group(1), [])
                    hit = [i for i, e in enumerate(evs) if e[0] == wrong]
                    if hit:
                        old = evs[hit[0]]
                        evs[hit[0]] = (right, old[1], s.file, sent.strip() + f" (corrects {old[2]})")
                    else:
                        state = not re.search(r"suspend|removed", fix.group(2).lower())
                        evs.append((right, state, s.file, sent.strip()))
                    self.corrected = getattr(self, "corrected", set()) | {(fix.group(1), wrong)}
                    continue
                m = re.search(r"From (\d{1,2} \w+ \d{4}), garage (G-\d{3})\b(.*)", sent)
                if not m:
                    continue
                rest = m.group(3).lower()
                state = False if "suspended" in rest or "removed" in rest else True if re.search(r"back in|restored|rejoin|joined|joins|added|reinstated|readmitted", rest) else None
                if state is None:
                    continue
                self.events.setdefault(m.group(2), []).append((parse_date(m.group(1)), state, s.file, sent.strip()))
        for g in self.events:
            # a corrected date read after its correction is dropped (bulletins are not always read in date order)
            self.events[g] = sorted(e for e in self.events[g] if (g, e[0]) not in getattr(self, "corrected", set()) or "Correction" in e[3])

    def status(self, garage, on):
        """(cashless?, explanation, sources) for a garage on a date."""
        g = garage.upper()
        reg = self.register.get(g)
        db = self.records.one("SELECT * FROM garages WHERE garage_id = ?", (g,))
        if not reg and not db:
            return None
        name = (reg or {}).get("garage_name") or (db or {}).get("name") or g
        base = str((reg or {}).get("cashless", "")).lower() in ("yes", "y", "true", "1")
        since = (reg or {}).get("network_since")
        sources = [self.register_file] if reg else ["database: garages"]
        past = [e for e in self.events.get(g, []) if e[0] <= on]
        if past:
            d, state, f, sent = past[-1]
            sources.insert(0, f)
            why = f"the bulletin {f.replace('.md', '')} records: \"{sent.lstrip('- ')}\""
            return state, f"{g} {name} was {'in' if state else 'NOT in'} the cashless network on {on.day} {on:%B %Y}: {why}", sources
        if since and re.match(r"\d{4}-\d{2}", str(since)) and on < dt.date(int(str(since)[:4]), int(str(since)[5:7]), 1):
            return False, f"{g} {name} joined the network in {since}, after {on.day} {on:%B %Y}", sources
        return base, f"{g} {name} is listed as {'a cashless' if base else 'a non-cashless'} network garage in {self.register_file}, and no bulletin changes that before {on.day} {on:%B %Y}", sources


class LabourRates:
    """Labour rate card: base rate x the multiplier for the garage's city tier (Motor Claims Manual 12.2). Formulas and
    the hidden Multipliers sheet are worked out by ingest.xlsx_rows; superseded sheets are ignored."""

    def __init__(self, data_dir, records):
        self.records, self.rates, self.file = records, {}, None
        for path in glob.glob(os.path.join(data_dir, "documents", "*Labour_Rate*.xlsx")):
            self.file = os.path.basename(path)
            for sheet, _state, rows in xlsx_rows(open(path, "rb").read()):
                if "superseded" in sheet.lower() or not rows or "operation" not in str(rows[0][0]).lower():
                    continue
                head = [str(h) for h in rows[0]]
                for r in rows[1:]:
                    if r[0] and isinstance(r[2], (int, float)):
                        tiers = {int(re.search(r"\d", h).group()): v for h, v in zip(head, r) if h.lower().startswith("tier") and isinstance(v, (int, float))}
                        self.rates[str(r[0]).lower()] = {"op": r[0], "unit": r[1], "base": r[2], "tiers": tiers, "sheet": sheet}

    def lookup(self, question):
        g = re.search(r"\bG-\d{3}\b", question, re.I)
        op = next((v for k, v in self.rates.items() if k.split()[0] in question.lower()), None)
        if not g or not op:
            return None
        garage = self.records.one("SELECT * FROM garages WHERE garage_id = ?", (g.group(0).upper(),))
        if not garage:
            return {"error": f"I couldn't find garage {g.group(0).upper()} in the garage master."}
        tier = garage["city_tier"]
        rate = op["tiers"].get(tier)
        return {"rate": rate, "text": f"The labour rate for {op['op'].lower()} ({op['unit']}) at {garage['garage_id']} {garage['name']} is **{rupees(rate)}**: "
                                       f"{garage['city']} is a Tier {tier} city in the garage master, and the rate card's base rate of {rupees(op['base'])} "
                                       f"is multiplied by the Tier {tier} multiplier (Motor Claims Manual 12.2).",
                "sources": [f"{self.file}, sheet {op['sheet']}", "16_Motor_Claims_Manual_2026.pdf, section 12.2", "database: garages"]}


class Authorisations:
    """Written authorisations on file (Motor Claims Manual 9.5): a letter from the policyholder naming a person, by
    name and mobile, who may hear about one claim."""

    LETTER = re.compile(r"authori[sz]e\s+my\s+(\w+),?\s+(?:Mr|Ms|Mrs|Miss|Dr)?\.?\s*([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)\s*\(\s*mobile\s*([+\d][\d\s-]{8,16})\)", re.S)

    def __init__(self, sections):
        self.letters = []
        for s in sections:
            if "authoris" not in s.file.lower() and "authoriz" not in s.file.lower():
                continue
            text = " ".join(s.text.split())
            claim = re.search(r"CL-\s?\d{2}-\s?\d{7}", text)
            m = self.LETTER.search(text)
            if claim and m:
                self.letters.append({"claim": re.sub(r"\s", "", claim.group(0)), "relation": m.group(1), "name": m.group(2),
                                     "mobile": digits(m.group(3)), "file": s.file, "only_this_claim": "this claim only" in text.lower()})

    def allows(self, claim_no, person):
        """The letter that lets this customer hear about this claim, or None. Name and mobile must both match the record."""
        for l in self.letters:
            if l["claim"] == claim_no and l["name"].lower() == str(person.get("full_name", "")).lower() and l["mobile"] == digits(person.get("phone", "")):
                return l
        return None
