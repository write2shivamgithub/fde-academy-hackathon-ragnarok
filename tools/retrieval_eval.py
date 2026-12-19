"""Retrieval measurement, separate from the final answers.

For each question it checks where the deciding section (file + clause) lands in the retrieved list, and reports
recall@1 and recall@5, overall and by kind of source, for four retrieval designs, each adding one step:

  1. bm25_words  : BM25 over stemmed words only (close to the starter's keyword search)
  2. +ngrams_rrf : fused with BM25 over character 4-grams (reciprocal rank fusion)
  3. +rerank_hop : status/kind weights, claim-id hits and the second hop through the claim's own papers
  4. full        : + expansion (endorsement register, cross-references, definitions); measured in rank order,
                   before the sections are grouped by document for the model

Two question sets: eval/retrieval_set.jsonl (our own, every kind of source) and the scenario cites in scenarios/key.jsonl.

    python tools/retrieval_eval.py            # prints the tables, and the misses of the full design
"""
import collections
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
os.environ.setdefault("VISION_OFF", "1")
import ingest       # noqa: E402
import knowledge    # noqa: E402

IDS = re.compile(r"\b(?:CL-\d{2}-\d{7}|LS-PC-\d{2}-\d{6}|G-\d{3})\b")


def kind_of(section):
    ext = os.path.splitext(section.file)[1].lower()
    read = str(section.meta.get("read", ""))
    if ext == ".pdf":
        return "scan (OCR)" if read in ("tesseract", "vision") or "_scan" in section.file or section.meta.get("status") == "unreadable" else "text PDF"
    return {".xlsx": "spreadsheet", ".docx": "Word", ".csv": "CSV", ".md": "Markdown", ".wav": "audio",
            ".jpg": "image (OCR)", ".jpeg": "image (OCR)", ".png": "image (OCR)"}.get(ext, ext)


def matches(section, expect):
    """expect: [[file part, label part], ...]; an empty label part means any section of that file."""
    f, lab = section.file.lower().replace(" ", "_"), (section.label or "").lower()
    return any(fp.lower().replace(" ", "_") in f and (not lp or lp.lower() in lab) for fp, lp in expect)


def own_set():
    for line in open(os.path.join(ROOT, "eval", "retrieval_set.jsonl"), encoding="utf-8"):
        r = json.loads(line)
        yield r["id"], r["question"], r["role"], r["expect"]


def scenario_set():
    qs = {json.loads(l)["id"]: json.loads(l) for l in open(os.path.join(ROOT, "scenarios", "questions.jsonl"), encoding="utf-8")}
    for line in open(os.path.join(ROOT, "scenarios", "key.jsonl"), encoding="utf-8"):
        k = json.loads(line)
        e = k["expect"]
        if e.get("refused"):
            continue
        groups = e.get("cite") or [[s] for s in e.get("sources", []) if s != "database"]
        if not groups:
            continue
        expect = []
        for g in groups:   # a cite group is [file, clause] or [file]
            expect.append([g[0], g[1] if len(g) > 1 else ""])
        q = qs[k["id"]]
        yield k["id"], q["question"], q["user"]["role"], expect


def main():
    sections, _ = ingest.load(os.path.join(ROOT, "data"), skip=("_archive",))
    kb = knowledge.Knowledge(sections)
    n = len(kb.sections)

    def plain(scores, role):
        order = sorted(range(n), key=lambda i: -scores[i])
        return [kb.sections[i] for i in order if kb.allowed(kb.sections[i], role) and kb.sections[i].meta.get("status") not in ("draft", "other_insurer")][:8]

    real_expand = kb.expand
    designs = {
        "1 bm25_words": lambda q, role, ids: plain(kb.bm25_words.get_scores(knowledge.words(q, expand=True)), role),
        "2 +ngrams_rrf": lambda q, role, ids: plain(kb._fused(q), role),
        "3 +rerank_hop": lambda q, role, ids: (setattr(kb, "expand", lambda top, role, fused=None, limit=5: top), kb.search(q, role, k=8, ids=ids, group=False))[1],
        "4 full": lambda q, role, ids: (setattr(kb, "expand", real_expand), kb.search(q, role, k=8, ids=ids, group=False))[1],
    }
    by_file = {s.file: s for s in kb.sections}
    for set_name, rows in (("own set (eval/retrieval_set.jsonl)", list(own_set())), ("scenario cites (scenarios/key.jsonl)", list(scenario_set()))):
        print(f"\n=== {set_name}: {len(rows)} questions ===")
        table, misses = {}, []
        for dname, fn in designs.items():
            at1, at5, atc = collections.Counter(), collections.Counter(), collections.Counter()
            total = collections.Counter()
            for qid, question, role, expect in rows:
                got = fn(question, role, IDS.findall(question))
                target = next((s for s in kb.sections if matches(s, expect)), None)
                kind = kind_of(target) if target else "?"
                rank = next((r for r, s in enumerate(got) if matches(s, expect)), None)
                for key in ("all", kind):
                    total[key] += 1
                    at1[key] += rank == 0
                    at5[key] += rank is not None and rank < 5
                    atc[key] += rank is not None
                if dname == "4 full" and rank is None:
                    misses.append((qid, expect[0], [f"{s.file}|{s.label}"[:50] for s in got[:5]]))
            table[dname] = (at1, at5, total, atc)
        kinds = ["all"] + sorted(k for k in table["4 full"][2] if k != "all")
        print(f"{'design':16}{'all: @1':>9}{'@5':>6}{'@ctx':>6}   " + "".join(f"{k[:12]:>14}" for k in kinds[1:]))
        for dname, (at1, at5, total, atc) in table.items():
            head = f"{at1['all']/total['all']:>9.0%}{at5['all']/total['all']:>6.0%}{atc['all']/total['all']:>6.0%}   "
            cells = "".join(f"{at5[k]/total[k]:>6.0%} /{at1[k]/total[k]:>5.0%} " for k in kinds[1:])
            print(f"{dname:16}{head}{cells}")
        print("by kind: recall@5 / recall@1.  @ctx = deciding section anywhere in what the model is given (8, or 8 + up to 5 added by expansion)")
        print("counts: " + ", ".join(f"{k} {table['4 full'][2][k]}" for k in kinds))
        for m in misses:
            print("  not retrieved (full):", m[0], m[1], "| top 3:", m[2][:3])


if __name__ == "__main__":
    main()
