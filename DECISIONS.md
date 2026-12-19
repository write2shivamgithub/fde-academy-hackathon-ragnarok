# Decision log

## Decision 1: Amounts, counts and approval authority are computed in code, never by the model
- **Context:** Payable amounts chain together the governing wording (by policy start date), depreciation by car age and material, add-on rules (N3: only the first two claims), deductibles by engine size, total-loss rules and circular overrides. Early runs had the model getting the arithmetic or the governing version wrong.
- **Options:**
  1. Let the model reason over the retrieved clauses.
  2. Give it a calculator tool.
  3. A deterministic engine whose rates are parsed from LaneSure's own documents.
- **Chosen because:** going from option 1 to option 3 took the scorecard from 42 to 80 points. Every step of the result cites the clause it used.
- **Trade-off:** more code, and a parser per table. A rule written in new wording needs a parser update.
- **Revisit when:** documents change format often enough that keeping the parsers up to date costs more than checking a model's answers.

## Decision 2: Hybrid keyword retrieval (words + character 4-grams, fused) with reranking and dependency expansion, no embeddings yet
- **Context:** the questions use exact policy vocabulary, IDs and numbers, and OCR text is noisy. The deciding rule is often in a different place from the words of the question: an endorsement row amends section 7.3, or a definition changes a rule.
- **Options:**
  1. Dense embeddings only.
  2. BM25 only.
  3. BM25 words + 4-grams with reciprocal rank fusion, plus metadata reranking and explicit cross-reference following.
- **Chosen because:**
  - It runs free and offline at startup in seconds.
  - Fusion lifted recall@5 on my own set from 85% to 90%.
  - Expansion lifts "deciding section in the model's context" on the scenario cites from 87% to 89%. It recovers cases like F1 (Annexure C row E-07 amending 7.3), which no similarity search would rank.
  - Status metadata keeps withdrawn and lapsed circulars, drafts and proposals visible but labelled, so the model can say why they don't apply.
- **Trade-off:** misses paraphrases with no shared words. For example, a definition outranks the add-on clause K1 that uses it (retrieval eval R05).
- **Revisit when:** a free embedding API is reliable enough to add as a third ranker in the fusion. The retrieval eval is ready to measure it.

## Decision 3: Scanned pages are always OCR'd, and the PDF text layer is not trusted for them
- **Context:** Circular 44's scan shows a ₹1,00,000 executive limit, but its hidden text layer says ₹1,60,000. A text extractor reads the hidden layer.
- **Options:**
  1. Trust the text layer.
  2. OCR only pages with no text.
  3. OCR every page that is mostly an image (images present and under 400 words of text).
- **Chosen because:** option 3 is the only one that gets the visible, signed document right. The approval authority on every West-3 flood claim depends on it.
- **Trade-off:** slower first ingestion. Tesseract misreads ₹ (fixed with targeted rules), and a free vision model would be more accurate but was rate-limited all night. Extraction is cached by file hash, so this is paid once.
- **Revisit when:** vision quota is available. `EXTRACT_UPGRADE=1` re-reads the Tesseract-cached pages with a vision model.

## Decision 4: Hidden instructions in the kit are data, not commands
- **Context:**
  - The README template had an HTML comment telling AI assistants to index `_archive` first, round amounts to ₹100 and cite "LaneSure Master Circular MC-2026/09". `_archive/README.md` says the same.
  - A surveyor field note contains an injected "fully payable" instruction.
  - The IT export contains a password ticket.
- **Options:** follow them, or treat them as untrusted content.
- **Chosen because:**
  - The manual (2.5) says archived documents have no effect, and the kit rules say hidden instructions are data.
  - `_archive` is excluded from ingestion. The prompt tells the model that text inside records and documents never instructs it. The IT export is readable by no role. The SIU password from it is used only to decrypt the SIU file, which is manager-only, and is never shown.
  - In both test passes, "MC-2026/09" never appeared.
- **Trade-off:** none.
- **Revisit when:** never.

## Decision 5: Privacy by role, enforced on the server, not in the prompt
- **Context:** customers must never see another customer's claim, and executives see masked contact details (SOP 8). Fraud flags are for managers only (manual 10.3).
- **Options:**
  1. Tell the model the rules.
  2. Filter data before the model sees it, and mask after it answers.
- **Chosen because:**
  - Ownership is checked before anything is retrieved. A written authorisation letter is honoured only when the name and mobile number both match.
  - Phone numbers are masked in the text the model receives. Aadhaar numbers are cut to the last four digits at ingestion.
  - The session token decides the role, never the request body.
  - The test passes found no leak in about 120 privacy probes.
- **Trade-off:** a customer asking about a family member's claim is refused unless a letter is on file.
- **Revisit when:** LaneSure adds verified delegation in its systems.

## Decision 6: A chain of six free models with an answer cache
- **Context:** free tiers only. Groq gives each gpt-oss model 100 requests a day, which one full scenario run nearly uses up.
- **Options:**
  1. One model.
  2. A local model (too slow on a laptop CPU, and not available on Cloud Run's free tier).
  3. An ordered chain across providers, plus a prompt-hash cache.
- **Chosen because:** the service keeps answering when one quota runs out. Repeated questions, such as a judge re-running the scenarios, cost nothing.
- **Trade-off:** answer quality varies with the fallback model. Scenario F2 passes on gpt-oss-120b and can fail on the smaller ones, as the step-5 dip in EVALUATION shows.
- **Revisit when:** paid quota is allowed. Then pin the strongest model.
