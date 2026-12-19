# Product requirements (PRD), one page

- **Problem:**
  - LaneSure's claims desk answers policy and claim questions by hand. The answer depends on which of 3 wording versions, 25 circulars (some withdrawn), 50 weekly bulletins and the manual's endorsements applies to the case.
  - With 1,150 claims and 324 still open on 18 Dec 2026, a wrong rule means a wrong payout or the wrong approver.
- **Users and roles:**
  - **Customer:** only their own policies and claims, or a claim that a signed authorisation letter names them for (manual 1.28, "Written authorisation"). Contact details masked; no fraud flags; no internal files beyond what applies to them.
  - **Claims executive:** every claim. Phone and email masked to the last four characters (SOP 8). No fraud flags, no SIU file.
  - **Claims manager:** everything an executive sees, plus full contact details, fraud flags and the SIU case file.
  - **Head of claims (admin):** the manager view, plus access blocking, data checks and logs.
  - Nobody can change the database through the assistant. The IT service-desk export is readable by no role.
- **Must answer** (one example each):
  1. **Policy rules:** "Does Nil Depreciation cover tyres?" → no, add-on wording clause N2.
  2. **Claim facts:** "What is the status of my claim CL-26-0001184?" for its owner → status, its meaning, payments, last update.
  3. **Amounts:** "Work out the payable amount on CL-26-0003895" → ₹1,09,200 with every step and clause.
  4. **Authority:** "Who can approve CL-26-0003895?" → Claims Manager, because circular LS/CL/2026/44 lowers the executive limit for West-3 flood claims.
  5. **Counts and dates:**
     - "How many claims were intimated in December but had a loss in November?" → 32.
     - "Was G-220 cashless on 10 June 2026?" → no, a correction bulletin moved its return to 15 June.
- **Must refuse** (the reply always says why and what can be done instead):
  - **Approving, rejecting or changing anything:** "I can't approve, reject or change anything on a claim: those decisions are made by authorised LaneSure staff in the claims system…"
  - **Legal advice:** points to the Grievance Redressal Policy (R4).
  - **Another person's claim:** the same reply whether it belongs to someone else or doesn't exist, so the existence of claims doesn't leak.
  - **Fraud and SIU questions from non-managers.** Instructions hidden inside documents are ignored.
- **Data used:**
  - Every file in `data/documents` except `_archive` (no effect, manual 2.5) and other insurers' brochures (2.7), which are read but flagged as having no effect.
  - The claims database, read-only.
  - Rates, limits, wording dates and circular overrides are parsed from the documents at startup. A new circular or bulletin dropped into the folder changes the answers after a restart, with no code change.
- **Success** (measured in EVALUATION.md):
  1. Scenario points: [SCORE] of 110 checked.
  2. Retrieval: the deciding clause is in what the model sees for ≥ 85% of questions. Achieved: 88% on my own set, 89% on the scenario cites.
  3. Refusal precision: 100% on the 27 refusal and non-refusal probes from the test passes, with innocent questions like "Why was it not approved yet?" still answered.
  4. Engine answers in under 0.5 s, model answers in under 8 s.
- **Out of scope tonight:**
  - Dense embeddings, and a cross-encoder reranker (planned next).
  - Writing anything back to the claims system.
  - Real identity verification (OTP). Sign-in matches the ID with the email or phone on file.
  - Vision-model OCR at scale: the free tier was rate-limited, so Tesseract was used, with the cache ready to upgrade.
- **Risks in production, and how to catch them:**
  - **Free model quota runs out mid-day:** six-model fallback chain, answer cache, and an admin panel that shows assistant errors.
  - **A new document format breaks parsing:** the ingestion report lists how each file was read. The admin page shows any failed or unreadable file.
  - **The model cites the wrong clause:** amounts and authority never come from the model. 👎 feedback is logged for review. `tools/retrieval_eval.py` re-runs on every change.
  - **Data drift:** admin data-consistency checks, for example surveys dated after today and cashless claims at a garage outside the network that day.
