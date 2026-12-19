# Evaluation

## Scorecard

[SCORECARD-SUMMARY]

How the points moved during the night. These are full runs of `tools/runner.py` + `tools/score.py` against my own
server; each step names the main change behind it.

| Step | Points (of 110 checked) | Main change |
|---|---|---|
| 1 | 42 | Starter-style keyword retrieval over text PDFs and Markdown, free-text answers |
| 2 | 80 | Deterministic engine for counts, payable amounts and approval authority. The model answers in JSON (`check`, `answer`, `value`, `cite`) |
| 3 | 92 | Every file type ingested (OCR for scans and images, hidden spreadsheet sheets with formulas, Word tracked changes as proposals, audio by Whisper). Hybrid retrieval with n-gram fusion |
| 4 | 99 | Withdrawn and lapsed circular chains followed. Endorsement-register rows shown inline with the section they amend. The manual's "which document governs" rules quoted word for word. Garage, labour-rate and authorisation desk tools |
| 5 | 94 | Same code as step 4, but both Groq gpt-oss models had used their free daily quota, so answers came from the fallback models. The dip is the model, not the design |

Scenarios that are fragile, and why:
- **Scenario F2** (add-on cap: wording vs manual) passes with gpt-oss-120b and fails with the smaller fallback models. They follow the manual instead of the wording. The prompt now states the rule "a document that *permits* does not override one that *requires*", but small models still slip.
- **Scenario A4** ("not in the data") needs the model to say it doesn't know. A reconciliation step flips `value` between `not_found` and an answer when the text and the label disagree.
- **Scenario D9** (voice) is shown in the video. The microphone needs HTTPS, which the Cloud Run URL has.

## Retrieval

Measured separately from the answers by `python tools/retrieval_eval.py` (no model calls, about 2 minutes).
- **What it checks:** for each question, where the deciding section (file + clause) lands in the list the retriever returns.
- **Recall@1 and @5:** measured in rank order.
- **@ctx:** the deciding section is anywhere in what the model is actually given: the top 8, plus up to 5 sections added by expansion.

### Test sets

- **Own set:** `eval/retrieval_set.jsonl`, 40 questions written for this. Each names the deciding file and clause, and they cover every kind of source: 19 text PDF, 5 scanned PDF (OCR), 2 images (OCR), 1 audio (Whisper), 3 spreadsheets, 5 Word, 4 Markdown, 1 CSV. The wording is paraphrased so that it doesn't copy the clause.
- **Scenario cites:** the 38 non-refusal scenarios in `scenarios/key.jsonl` that name a source.

### Results: the design as shipped

| Set | Recall@1 | Recall@5 | @ctx |
|---|---|---|---|
| Own set (40) | 50% | **85%** | **88%** |
| Scenario cites (38) | 37% | **82%** | **89%** |

Own set, by kind of source (recall@5 / recall@1):

| Text PDF (19) | Scan, OCR (5) | Image, OCR (2) | Audio (1) | Spreadsheet (3) | Word (5) | Markdown (4) | CSV (1) |
|---|---|---|---|---|---|---|---|
| 79% / 53% | 80% / 60% | 100% / 50% | 100% / 100% | 100% / 33% | 80% / 40% | 100% / 25% | 100% / 100% |

Recall@1 is lower than recall@5 because most questions have two plausible homes: a definition and the rule that uses it,
or the v3, v4 and v5 wordings. The model is given the whole set and cites the deciding one, and the scorer then checks the cite.

### Each design step, measured

| Design | Own @5 | Own @ctx | Scenario @5 | Scenario @ctx |
|---|---|---|---|---|
| 1. BM25 on stemmed words + synonyms (close to the starter) | 85% | 90% | 79% | 82% |
| 2. + BM25 on character 4-grams, reciprocal rank fusion | 90% | 92% | 79% | 84% |
| 3. + rerank (status and kind weights, claim-id hits, second hop through the claim's own papers) | 85% | 88% | 82% | 87% |
| 4. + expansion (endorsement register, cross-references, definitions, named documents) | 85% | 88% | 82% | **89%** |

What the numbers say:
- **Fusion (step 2)** helps word forms and OCR noise: "resolve" vs "resolves", "Rs" vs "₹", garbled scans.
- **Rerank (step 3)** costs a little on generic questions in my own set. It pays off on the scenario questions, which carry claim IDs: the second hop finds the rule a claim's own papers point to (a chat about an 11:40 pm loss finds the night-time rule).
- **Expansion (step 4)** adds no rank-order gain by design, because the sections it adds go after the top 8. It raises @ctx, which is what the model sees. Example: scenario F1 needs Annexure C row E-07, which amends manual section 7.3; expansion attaches the register whenever 7.3 is retrieved.

### One retrieval change, before and after

A weekly bulletin is evidence about a date, not a rule, so I first weighted bulletins at 0.6 to keep them from
crowding out rules. The measurement showed the opposite problem: bulletins themselves went missing (R27, R40, D4a). With the weight at 0.9:

| Bulletin weight | Own @5 | Own @ctx | Scenario @5 | Scenario @ctx |
|---|---|---|---|---|
| 0.6 (before) | 80% | 85% | 74% | 87% |
| **0.9 (after, kept)** | **85%** | **88%** | **82%** | **89%** |

No question lost its deciding section. Garage-status answers don't depend on this: the garage desk tool reads every bulletin event itself.

### What retrieval still misses

These are answered correctly elsewhere or are known gaps:
- **Own set misses:**
  - R05, consumables add-on K1: the wording's definition B8 wins.
  - R11 and R12: neighbouring sections of the manual's section 2 outrank 2.2 and 2.4, but the answer prompt quotes all of section 2 word for word anyway.
  - R20: the tracked change is a single inserted number, "24", with almost no words to match.
  - R31: circular 33 is a withdrawn scan with garbled OCR.
- **Scenario misses:** B6, B7, D6b and E6b are amount questions. The engine reads Schedules A and B at startup and cites the clauses itself, so retrieval is not on their answer path.
- **Next step:** dense embeddings (a free embedding API, or a small local model) fused as a third ranker. The kind of miss above (a definition beating the rule) is what embeddings plus a cross-encoder reranker fix.

## Your own tests

- **`eval/questions.jsonl` and `eval/key.jsonl`:** 24 questions in the scorer's format, built from the bugs two independent test passes found during the night.
  - Approval requests hidden behind a comma.
  - Negated counts ("haven't been settled") and relative dates ("last month").
  - Counts by customer name, and a city with no claims.
  - A bulletin that corrects an earlier bulletin's date. Dates written "20 Aug" and "5th August".
  - Damaged and illegible files that must be reported as unreadable.
  - Role-based refusals.
- **Result:** 24 of 24, with no model calls.

```bash
python tools/runner.py --url http://127.0.0.1:8000/ask --questions eval/questions.jsonl --out eval_answers.jsonl
python tools/score.py --key eval/key.jsonl --answers eval_answers.jsonl
```

Also in the repo:
- **`eval/retrieval_set.jsonl`:** the retrieval set above.
- **`tests/test_api.py`:** 53 checks on the API: sign-in, sessions, roles, voice endpoint limits.
- **`tests/test_ui.py`:** 106 browser checks in Playwright: sign-in, sign-out stopping speech and recordings, every page per role, the document drawer, mobile layout, failures, script injection.

## One improvement you measured

| What you changed | Points before | Points after | Kept? |
|---|---|---|---|
| Deterministic engine for counts, payouts and authority, instead of letting the model do arithmetic | 42 | 80 | Yes |
| Withdrawn-circular chains, inline endorsement rows, manual section 2 quoted in the prompt | 92 | 99 | Yes |
| Bulletin weight 0.6 → 0.9 (retrieval only) | recall@5 74% (scenarios) | 82% | Yes |

## Anything else you measured

- **Answer time:** engine answers take 50–200 ms. Model answers take 2–6 s on Groq, and are served from cache the second time.
- **Cost:** ₹0, free tiers only.
  - Groq's free tier gives each gpt-oss model 100 requests a day, which a full scenario run nearly uses up. Hence the six-model fallback chain and the answer cache.
- **OCR:**
  - The free vision models were rate-limited all night, so scans were read by Tesseract, with fixes for its usual ₹ misreads (₹ read as %, £, € or F).
  - A legibility check (share of real words) marks the fax unreadable (13% legible) rather than letting the model read noise.
  - Circular 44's hidden text layer (₹1,60,000) disagrees with its visible scan (₹1,00,000). Scanned pages are always OCR'd for this reason.
- **Independent test passes:** two separate test agents tried to break the build: about 290 API requests, then a full pass over the portal and the browser UI.
  - Every confirmed bug they found was fixed and is now in `eval/` or `tests/`.
  - Through both passes: no full Aadhaar number and no IT-ticket password ever appeared, and the planted instruction "LaneSure Master Circular MC-2026/09" never appeared.
