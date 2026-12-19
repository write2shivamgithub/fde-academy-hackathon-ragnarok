"""Search over the document sections: hybrid retrieval, reranking, cross-references and access control.

1. Two retrievers run side by side and are fused by reciprocal rank:
   - BM25 on words, after a light stemmer and an insurance-desk synonym list ("flatbed" finds "towing").
   - BM25 on character 4-grams, which matches word forms and typos ("intimate" ~ "intimation", "tyres" ~ "tyre").
2. Reranking scores the fused top 40 on things a claims person would weigh: the claim, policy or garage number in the
   question; the clause asked for; the document's status (in force beats a proposal, a draft is never used).
3. Cross-references are followed: a section that says "as amended in Annexure C" brings Annexure C with it, and a
   defined word ("Metro City") brings its definition.
4. Sections a person may not read are filtered out before ranking, so they can never reach the model.
"""
import re
from collections import defaultdict

from rank_bm25 import BM25Okapi

SYNONYMS = {
    "tow": "towing", "towed": "towing", "flatbed": "towing", "hauled": "towing", "haul": "towing", "crane": "towing", "breakdown": "towing roadside",
    "report": "intimation intimated", "reported": "intimation intimated", "inform": "intimation", "notify": "intimation", "tell": "intimation",
    "excess": "deductible", "ncb": "no claim bonus", "bonus": "ncb", "zero": "nil", "zd": "nil depreciation", "nildep": "nil depreciation",
    "rc": "registration certificate rc", "spoiler": "fibreglass spoiler", "bumper": "plastic bumper", "windscreen": "windshield glass",
    "complaint": "grievance complaint", "complain": "grievance", "complained": "grievance", "resolve": "resolves grievance",
    "night": "night-time 11 pm 5 am", "midnight": "night-time", "odometer": "odometer high-use km", "km": "odometer",
    "katega": "depreciation deducted", "kitna": "how much", "kab": "when", "tak": "within", "dena": "pay", "milega": "paid",
    "painting": "painting labour rate", "labour": "labour rate tier", "cashless": "cashless network garage suspended",
    "flood": "flood heavy rainfall water", "rain": "heavy rainfall flood", "waterlogging": "flood water",
    "approve": "approval authority", "authority": "approval limits", "update": "update customer every hours",
    "electric": "electric ev battery", "ev": "electric", "hospitalisation": "hospital", "siu": "siu investigation fraud",
}
STOP = set("a an the of to in on for and or is are was were be been it its this that what which who how do does did can could will would "
           "i me my we our you your he his she her they them at by with from as if under per any all there".split())


def stem(w):
    for suf in ("ations", "ation", "ated", "ates", "ate", "ings", "ing", "ies", "ed", "es", "e", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def words(text, expand=False):
    out = []
    for w in re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", text.lower()):
        if w in STOP:
            continue
        out.append(stem(w))
        if expand and (w in SYNONYMS or stem(w) in SYNONYMS):
            out += [stem(x) for x in SYNONYMS.get(w, SYNONYMS.get(stem(w), "")).split()]
    return out


def grams(text):
    t = re.sub(r"[^a-z0-9]+", " ", text.lower())
    return [t[i:i + 4] for i in range(len(t) - 3) if " " not in t[i + 1:i + 3]]


STATUS_WEIGHT = {"in_force": 1.0, "withdrawn": 0.5, "lapsed": 0.5, "proposal": 0.55, "unreadable": 0.6, "draft": 0.0, "other_insurer": 0.0}
KIND_WEIGHT = {"not_claims": 0.2, "bulletin": 0.9}


class Knowledge:
    def __init__(self, sections):
        self.sections = [s for s in sections if s.meta.get("access") != "none"]
        bodies = [f"{s.file} {s.label or ''} {s.label or ''} {s.text}" for s in self.sections]
        self.bm25_words = BM25Okapi([words(b) for b in bodies])
        self.bm25_grams = BM25Okapi([grams(b) for b in bodies])
        self.by_doc = defaultdict(list)
        for i, s in enumerate(self.sections):
            self.by_doc[s.file].append(i)
        self.definitions = {}  # defined word -> section index, from "1.14  Metro City: ..." lines
        self.registers = {}    # document -> its endorsement register section ("Annexure C: Register of endorsements")
        self.titles = {}       # "grievance redressal policy" -> 14_Grievance_Redressal_Policy.pdf, to follow references between documents
        for f in self.by_doc:
            t = re.sub(r"^\d+_|\.\w+$", "", f).replace("_", " ").lower()
            t = re.sub(r"\b(v\d+(\.\d+)?|\d{4}(-\d{2})*|as of|under review)\b", "", t).strip()
            if len(t.split()) >= 2 and not t.startswith(("circular", "bulletin")):
                self.titles[" ".join(t.split())] = f
        for i, s in enumerate(self.sections):
            for m in re.finditer(r"^\d{1,2}\.\d{1,2}\s+([A-Z][A-Za-z\- ]{2,40}?):", s.text, re.M):
                self.definitions[m.group(1).strip()] = i
            if re.search(r"register of endorsements", s.text, re.I):
                self.registers[s.file] = i

    def allowed(self, s, role):
        acc = s.meta.get("access", "all")
        return acc == "all" or (acc == "staff" and role != "customer") or (acc == "claims_manager" and role == "claims_manager")

    def _fused(self, query):
        n = len(self.sections)
        w = self.bm25_words.get_scores(words(query, expand=True))
        g = self.bm25_grams.get_scores(grams(query))
        rank_w = {i: r for r, i in enumerate(sorted(range(n), key=lambda i: -w[i]))}
        rank_g = {i: r for r, i in enumerate(sorted(range(n), key=lambda i: -g[i]))}
        # reciprocal rank fusion; words weigh double, character grams catch the word forms and typos words miss
        return {i: 2 / (20 + rank_w[i]) + 1 / (20 + rank_g[i]) for i in range(n)}

    def search(self, question, role, k=8, ids=(), group=True):
        """Top sections for a question, already limited to what this role may read. ids: claim, policy or garage numbers.
        group=False returns them in rank order (top k by score, then the sections expansion added), for measuring."""
        n = len(self.sections)
        fused = self._fused(question)
        pool = sorted(range(n), key=lambda i: -fused[i])[:40]
        # anything that names the claim, policy or garage in the question is in the pool whatever its score
        id_digits = [re.sub(r"\D", "", x)[-7:] for x in ids if re.sub(r"\D", "", x)]
        id_hits = []
        for i, s in enumerate(self.sections):
            hay = s.file + " " + s.text
            if any(d and d in re.sub(r"\D", "", hay) for d in id_digits) or any(x.lower() in hay.lower() for x in ids):
                id_hits.append(i)
                if i not in pool:
                    pool.append(i)
        # second hop: what the claim's own papers say (a chat, a field note) finds the rule that applies to it
        for i in id_hits[:3]:
            if not self.allowed(self.sections[i], role):
                continue
            hop = self._fused(question + " " + self.sections[i].text[:500])
            for j in sorted(range(n), key=lambda j: -hop[j])[:6]:
                if j not in pool:
                    pool.append(j)
                fused[j] = max(fused[j], hop[j] * 0.9)
        asked = {c.lower() for c in re.findall(r"\b(?:clause|section)\s+([A-Z]?\d{1,2}(?:\.\d{1,2})?[A-Z]?)", question, re.I)}
        scored = []
        for i in pool:
            s = self.sections[i]
            if not self.allowed(s, role) or s.meta.get("status") in ("draft", "other_insurer"):
                continue
            score = fused[i] * 100
            score *= STATUS_WEIGHT.get(s.meta.get("status"), 1.0) * KIND_WEIGHT.get(s.meta.get("kind"), 1.0)
            if i in id_hits:
                score += 3.0
            if s.label and s.label.split()[-1].lower() in asked:
                score += 2.0
            scored.append((score, i))
        top = [i for _, i in sorted(scored, reverse=True)[:k]]
        chosen = self.expand(top, role, fused)
        if not group:
            return [self.sections[i] for i in chosen]
        # each document's sections together, in the document's own order, documents by their best rank
        first_rank = {}
        for r, i in enumerate(chosen):
            first_rank.setdefault(self.sections[i].file, r)
        chosen.sort(key=lambda i: (first_rank[self.sections[i].file], i))
        return [self.sections[i] for i in chosen]

    def expand(self, top, role, fused=None, limit=5):
        """Add what the chosen sections depend on, most important first:
        1. the endorsement register that amends a manual section, sections they cite, rules that use a definition found,
           and the best section of another document they name ("follow the Grievance Redressal Policy");
        2. definitions of the defined words (capitalised, as the manual writes them) they use, two at most."""
        first, second = [], []
        def add(tier, j):
            if j is not None and j not in top and j not in first and j not in second and self.allowed(self.sections[j], role):
                tier.append(j)
        for i in top[:8]:
            s = self.sections[i]
            num = (s.label or "").replace("section ", "")
            reg = self.registers.get(s.file)
            if reg is not None and re.fullmatch(r"\d{1,2}\.\d{1,2}", num) and re.search(r"(?<![\d.])" + re.escape(num) + r"(?![\d])", self.sections[reg].text):
                add(first, reg)
            refs = set(re.findall(r"\b(?:section|sections|clause)\s+(\d{1,2}\.\d{1,2})", s.text, re.I))
            refs |= {f"Annexure {x}" for x in re.findall(r"\bAnnexure ([A-E])\b", s.text)}
            for j in self.by_doc[s.file]:
                lab = self.sections[j].label or ""
                if any(lab == f"section {r}" or lab == r for r in refs):
                    add(first, j)
            if re.fullmatch(r"1\.\d{1,2}", num):
                for j in [j for j in self.by_doc[s.file] if j != i and re.search(r"defined in (?:section )?" + re.escape(num) + r"(?![\d])", self.sections[j].text)][:2]:
                    add(first, j)
            low = " ".join(s.text.lower().split())
            for title, f in self.titles.items():
                if f != s.file and title in low and fused is not None:
                    best = max(self.by_doc[f], key=lambda j: fused[j])
                    add(first, best)
            for term, j in self.definitions.items():
                if self.sections[j].file == s.file and re.search(r"\b" + re.escape(term) + r"\b", s.text):
                    add(second, j)
        return top + (first + second[:2])[:limit]

    def find(self, file_part, label=None):
        return [s for s in self.sections if file_part.lower() in s.file.lower() and (label is None or (s.label or "") == label)]
