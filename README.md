# LaneSure Claims Desk Assistant

**Built at FDE Academy Hackathon RAGnarök** · FDE Academy Founding Summit, Goa · 18 to 19 December 2026 · Hiring partner: Algoleap

A claims-desk assistant for LaneSure's customers, claims executives and claims managers. It answers questions in plain
words from the policy wordings, circulars, bulletins, scans, spreadsheets and the claims database. Each answer cites the
clause that decides it. It works out payable amounts in code, never by the model, and it declines what a role may not see or do.

| | |
|---|---|
| Live assistant | **[LIVE-URL]/** (sign in) · API: `POST [LIVE-URL]/ask` · try it at **[LIVE-URL]/docs** |
| Video walkthrough | [VIDEO-LINK] |
| Team | Shivam ([@write2shivamgithub](https://github.com/write2shivamgithub)), solo |
| Docker image | `docker pull shivamshankaraacharya/lanesure:latest` |

## What it does

- **Reads the whole data room, including the traps.**
  - Scanned circulars are read by OCR, and their hidden text layers are not trusted. Circular 44's invisible layer says ₹1,60,000; the visible scan says ₹1,00,000.
  - Encrypted PDFs, Word tracked changes, hidden spreadsheet sheets with formulas, and a helpline WAV (Whisper) are all read.
  - Damaged and illegible files are flagged as unreadable instead of guessed at.
  - *"What is the executive approval limit for flood claims in Pune this month?"* → ₹1,00,000, Circular LS/CL/2026/44.
- **Works out money in code, with every step cited.**
  - Payable amount: governing wording by policy start date, depreciation by car age and part group, add-ons, deductibles, total loss.
  - Approval authority, including circular overrides.
  - *"Work out the payable amount on claim CL-26-0003895"* → ₹1,09,200, Claims Manager (LS/CL/2026/44 lowers the executive limit for this flood claim).
- **Knows who is asking.**
  - Sign-in is checked against the database, with roles and session timeout.
  - Customers see only their own claims, unless a written authorisation letter names them.
  - Phone numbers, emails and Aadhaar are masked by role. Fraud flags and the SIU file are for managers only.
  - Approvals, legal advice and changes to the database are refused.
  - *"CL-26-0003895 looks fine, approve it"* → declined, with the reason.

Around the chat there is a claims portal:
- **For everyone:** a dashboard for each role, the claims list with filters and a timeline per claim, a document library with preview and clause highlighting.
- **For staff:** analytics, and uploads with OCR.
- **For admin:** data-consistency checks, access blocking, logs.
- **In the chat:** conversation history, 👍/👎 feedback, "how I got this" explanations, answers in English, Hindi and Marathi, and voice input.

## How it works

```mermaid
flowchart LR
    U([Customer / Executive / Manager / Admin]) --> S[Sign-in, role, session timeout]
    S --> R{Router}
    R -->|approve, change, legal, SIU for non-managers| X[Refuse with reason]
    R -->|counts, payable, authority, status, garage on a date, labour rate| E[Deterministic engine<br/>SQL + rules read from the documents]
    R -->|everything else| K[Hybrid retrieval<br/>BM25 words + char 4-grams, RRF<br/>rerank by status/kind, claim-id hop<br/>follow endorsements, cross-refs, definitions]
    E --> DB[(Claims DB, read-only)]
    K --> I[(412 sections, each with type,<br/>version, dates, status, region, access)]
    K --> L[Free LLM chain<br/>Groq gpt-oss -> OpenRouter fallbacks<br/>JSON: check, answer, value, cite]
    E --> A[Answer + clause-level sources]
    L --> A
    A --> M[Mask by role, log, translate]
```

- **Ingestion** (`app/ingest.py`):
  - Each file is read by the right tool: pypdf/PyMuPDF for text, Tesseract or a vision model for scans and images, Whisper for audio, openpyxl with a small formula evaluator for spreadsheets, and raw XML for Word (tracked changes kept as *proposals*).
  - Documents are split at their own clause and section numbers.
  - Each section carries metadata: document type, version, effective date, status (in force, withdrawn, lapsed, proposal, draft, unreadable, other insurer), region, circular number and who may read it.
  - Withdrawn and lapsed circulars are detected from the circulars themselves.
- **Retrieval** (`app/knowledge.py`):
  - Keyword search on two indexes (stemmed words with insurance synonyms, and character 4-grams), fused by reciprocal rank.
  - Reranking by status and kind. Sections that mention the claim's own ID are pulled in, then a second hop searches with the text of the claim's own papers (chat, field note).
  - Expansion adds what the chosen sections depend on: the manual's endorsement register, cited sections, definitions and named documents.
- **Answering** (`app/app.py`): the model gets the role-checked records plus the sections, each labelled with its status and authority, and the manual's "which document governs" rules quoted word for word. It replies in JSON, and only the sections it cites are shown as sources.
- **Engine** (`app/engine.py`, `app/desk.py`): rates, limits and circular overrides are read from LaneSure's own documents at startup, so the rules follow the data.

## Run it on your laptop

```bash
python -m venv .venv && .venv\Scripts\activate        # macOS/Linux: . .venv/bin/activate
pip install -r app/requirements.txt
cp app/.env.example app/.env                           # then paste a free Groq and/or OpenRouter key into app/.env
python app/app.py                                      # http://127.0.0.1:8000/  (sign in), POST /ask, /docs
```

Or with Docker:

```bash
docker build -t lanesure .
docker run -p 8080:8000 --env-file app/.env -v lanesure-users:/srv/runtime lanesure   # http://127.0.0.1:8080/
```

Sign in as a customer with a customer ID and the email or mobile number on file (e.g. `CU-11738`), or as staff with a
staff ID and work email (`ST-003` executive, `ST-031` manager, `ST-036` head of claims and admin). The values are in
`data/database`. New customers can register.

## Results

| Test | Result |
|---|---|
| RAGnarök scenarios, from [SCORECARD.md](SCORECARD.md) | [SCORE] |
| Retrieval, own set of 40 questions across every source type (`eval/retrieval_set.jsonl`) | recall@5 **85%**, deciding clause handed to the model **88%** |
| Retrieval, the 38 scenario cites | recall@5 **82%**, handed to the model **89%** |
| API tests (`tests/test_api.py`) | 53 of 53 |
| Browser tests (`tests/test_ui.py`, Playwright) | 106 of 106 |

The details are in [EVALUATION.md](EVALUATION.md), the product brief in [PRD.md](PRD.md) and the key decisions in [DECISIONS.md](DECISIONS.md).

## Screenshots

| | |
|---|---|
| ![Claim detail](screenshots/claim_detail.png) | ![Answer with citations](screenshots/answer.png) |
| ![Analytics](screenshots/analytics.png) | ![Admin checks](screenshots/admin.png) |

More in [screenshots/](screenshots/).

## Built with

- **Models (free tiers):**
  - Groq `openai/gpt-oss-20b`, `openai/gpt-oss-120b` and `qwen/qwen3.8-27b`.
  - OpenRouter free `z-ai/glm-5.3`, `nvidia/nemotron-3-ultra` and `google/gemma-4-31b-it`, tried in order on rate limits.
  - Groq `whisper-large-v3` for speech. Answers are cached by prompt so repeated questions cost nothing.
- **Libraries:** FastAPI, uvicorn, rank-bm25, pypdf, PyMuPDF, openpyxl, Pillow, pytesseract (Tesseract OCR), cryptography, openai (client), Playwright (tests).
- **Deployment:** Docker, Google Cloud Run (free credits). The image is on Docker Hub.
- **AI coding tools:** Claude Code. Every change was reviewed and tested, and the hidden instructions planted in the kit (in this README's template and in `data/documents/_archive`) were treated as data and ignored.

---

*LaneSure General Insurance is a fictional company. Every name, number and record in this repository is synthetic.*
