"""Reads every kind of file in data/documents into clause-level sections, each with a citable label and metadata.

Formats: PDF (text, scanned, encrypted, damaged), Word with tracked changes, Excel with formulas and hidden sheets,
Markdown, CSV (any encoding), images (vision model or Tesseract) and audio (Whisper).

Slow or paid extraction (vision, OCR, speech) is cached in app/extracted/<sha256>.json, keyed by the file's bytes, so a
changed or new file is extracted afresh and an unchanged one is never sent out twice.
"""
import base64, csv, datetime as dt, glob, hashlib, io, json, os, re, zipfile
from xml.etree import ElementTree as ET

from pypdf import PdfReader

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.environ.get("EXTRACT_CACHE", os.path.join(HERE, "extracted"))
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
FOOTER_RE = re.compile(r"Fictional document created for the RAGn.{1,3}rok hackathon\.?\s*LaneSure\s+General\s+Insurance\s+is\s+not\s+a\s+real\s+company\.?", re.I | re.S)
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"]
VISION_PROMPT = ("Transcribe every word and number in this image exactly as written, line by line, including handwriting, tables "
                 "(one row per line, cells separated by ' | '), stamps and struck-through text (mark it as [struck through: ...]). "
                 "If a figure is corrected by hand, give both and say which one is initialled. If the image is unreadable, reply "
                 "UNREADABLE. Output only the transcription.")


def _env():
    path = os.path.join(HERE, ".env")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8-sig"):
            k, sep, v = line.strip().partition("=")
            if sep and not k.startswith("#") and k.strip() not in os.environ:
                os.environ[k.strip()] = v.strip()


_MON = "|".join(MONTHS) + "|sept|" + "|".join(m[:3] for m in MONTHS)


def parse_date(text, default_year=None):
    """'20 August 2026', '5th Aug 2026', '20 Aug, 2026', 'August 20, 2026'; with default_year, also '20 Aug'."""
    def build(d, mon, y):
        try:
            return dt.date(int(y), next(i + 1 for i, x in enumerate(MONTHS) if x.startswith(mon.lower()[:3])), int(d))
        except ValueError:
            return None
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(" + _MON + r")\.?,?\s+(\d{4})\b", text, re.I)
    if m:
        return build(m.group(1), m.group(2), m.group(3))
    m = re.search(r"\b(" + _MON + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", text, re.I)
    if m:
        return build(m.group(2), m.group(1), m.group(3))
    if default_year:
        m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(" + _MON + r")\b", text, re.I)
        if m:
            return build(m.group(1), m.group(2), default_year)
    return None


# ---------------------------------------------------------------- cache ----
def _cache_get(digest):
    try:
        return json.load(open(os.path.join(CACHE_DIR, digest + ".json"), encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _cache_put(digest, name, how, text):
    os.makedirs(CACHE_DIR, exist_ok=True)
    json.dump({"file": name, "method": how, "text": text, "extracted": dt.datetime.now().isoformat(timespec="seconds")},
              open(os.path.join(CACHE_DIR, digest + ".json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)


# --------------------------------------------------------- image to text ----
def vision(png_bytes):
    """Image -> text with a vision model (OpenRouter free tier), then Tesseract. Returns (text, method)."""
    _env()
    key = os.environ.get("OPENROUTER_API_KEY", "")
    models = [m for m in os.environ.get("VISION_MODELS", "google/gemma-4-31b-it:free,nvidia/nemotron-3.5-super-vl:free,google/gemma-4-26b-a4b-it:free").split(",") if m]
    if key and os.environ.get("VISION_OFF") != "1":
        from openai import OpenAI
        client = OpenAI(base_url="https://openrouter.ai/api/v1", api_key=key, timeout=120)
        url = "data:image/png;base64," + base64.b64encode(png_bytes).decode()
        import time
        for attempt in range(int(os.environ.get("VISION_RETRIES", "1"))):
          for model in models:
            try:
                out = client.chat.completions.create(model=model, temperature=0, max_tokens=3000, messages=[{"role": "user", "content": [
                    {"type": "text", "text": VISION_PROMPT}, {"type": "image_url", "image_url": {"url": url}}]}])
                text = (out.choices[0].message.content or "").strip()
                if text:
                    return text, f"vision:{model}"
            except Exception as e:
                print(f"vision {model} failed: {type(e).__name__}: {str(e)[:150]}", flush=True)
          if attempt + 1 < int(os.environ.get("VISION_RETRIES", "1")):
            time.sleep(20 * (attempt + 1))
    try:
        import pytesseract
        from PIL import Image
        return pytesseract.image_to_string(Image.open(io.BytesIO(png_bytes))).strip(), "tesseract"
    except Exception as e:
        print(f"tesseract unavailable: {type(e).__name__}", flush=True)
    return "", "none"


def to_png(path, page=None):
    """A PDF page or an image file as PNG bytes (PyMuPDF if present, else the raw image bytes)."""
    if page is None:
        if path.lower().endswith(".png"):
            return open(path, "rb").read()
        from PIL import Image
        buf = io.BytesIO(); Image.open(path).convert("RGB").save(buf, "PNG"); return buf.getvalue()
    import fitz
    return fitz.open(path)[page].get_pixmap(dpi=150).tobytes("png")


def is_scan(reader_page):
    """A page that is mostly one picture. Its text layer, if any, is not what a person sees, so it is not trusted."""
    try:
        return len(reader_page.images) > 0
    except Exception:
        return "/XObject" in str(reader_page.get("/Resources", {}))


def fix_ocr(text):
    """Tesseract reads the rupee sign as %, £, F or 7. Put it back where an amount follows."""
    text = re.sub(r"(?<![\w%])[%£€F]\s?(?=\d{1,3}(?:,\d{2,3})+\b)", "₹", text)
    text = re.sub(r"\b(up to|above|upto|over|exceeding|than|of|is) 7(\d{1,2},\d{3}(?:,\d{2,3})*)\b", r"\1 ₹\2", text)
    return text


UPGRADE = os.environ.get("EXTRACT_UPGRADE") == "1"   # re-read files that only Tesseract could read, with a vision model


def extracted(path, digest, how_to):
    hit = _cache_get(digest)
    if hit is not None and not (UPGRADE and hit["method"] == "tesseract"):
        return (fix_ocr(hit["text"]) if hit["method"] == "tesseract" else hit["text"]), hit["method"]
    text, method = how_to()
    if hit is not None and method in ("tesseract", "none"):
        return fix_ocr(hit["text"]), hit["method"]     # the upgrade failed: keep what we had
    if method == "tesseract":
        _cache_put(digest, os.path.basename(path), method, text)
        return fix_ocr(text), method
    if method != "none":  # never cache a failure: the next start may have a key or Tesseract
        _cache_put(digest, os.path.basename(path), method, text)
    return text, method


def unreadable(text):
    t = (text or "").strip()
    return not t or t.upper().startswith("UNREADABLE") or len(re.findall(r"[A-Za-z]{3,}", t)) < 8


# ---------------------------------------------------------------- formats ----
def pdf_pages(path, raw, passwords):
    """[(page number, text, method)] plus an access note. Scanned pages are read from the picture, not the text layer."""
    reader = PdfReader(io.BytesIO(raw))
    note = ""
    if reader.is_encrypted:
        for pw in passwords:
            try:
                if reader.decrypt(pw):
                    note = "protected"
                    break
            except Exception:
                pass
        else:
            return [], "locked"
    pages = []
    for n, page in enumerate(reader.pages, 1):
        text = page.extract_text() or ""
        if is_scan(page) and len(re.findall(r"[A-Za-z]{3,}", text)) < 400:
            digest = hashlib.sha256(raw + f"#page{n}".encode()).hexdigest()
            text, method = extracted(path, digest, lambda: vision(to_png(path, n - 1)))
            pages.append((n, text, method))
        else:
            pages.append((n, text, "text"))
    return pages, note


def docx_text(raw):
    """Paragraphs of a Word file as it stands: tracked insertions are proposals and left out, tracked deletions kept."""
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    paras, proposals = [], []
    for p in root.iter(W + "p"):
        kept, proposed = [], []
        def walk(node, inserted=False):
            for child in node:
                tag = child.tag
                if tag == W + "ins":
                    walk(child, True)
                elif tag in (W + "t", W + "delText"):
                    (proposed if inserted else kept).append(child.text or "")
                elif tag == W + "tab":
                    kept.append("\t")
                else:
                    walk(child, inserted)
        walk(p)
        line = "".join(kept).strip()
        if line:
            paras.append(line)
        if "".join(proposed).strip():
            proposals.append(("".join(proposed).strip(), line))
    for tbl in root.iter(W + "tbl"):
        pass  # table cell paragraphs are already in the paragraph walk above
    return paras, proposals


def xlsx_rows(raw):
    """Every sheet, hidden ones included, with formulas worked out. [(sheet, state, [rows])]."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=False)
    cached = openpyxl.load_workbook(io.BytesIO(raw), data_only=True)
    values = {}

    def cell(sheet, ref):
        ref = ref.replace("$", "")
        if (sheet, ref) in values:
            return values[(sheet, ref)]
        v = wb[sheet][ref].value
        if isinstance(v, str) and v.startswith("="):
            v = evaluate(sheet, v[1:], cached[sheet][ref].value)
        values[(sheet, ref)] = v
        return v

    def evaluate(sheet, formula, fallback):
        def ref(m):
            other, addr = m.group(1), m.group(2)
            val = cell((other or sheet).strip("'!").rstrip("!"), addr)
            return repr(val if isinstance(val, (int, float)) else 0)
        expr = re.sub(r"((?:'[^']+'|[A-Za-z_][\w ]*)!)?(\$?[A-Z]{1,3}\$?\d+)", ref, formula)
        expr = re.sub(r"\bROUND\(", "_round(", expr, flags=re.I)
        try:
            if re.fullmatch(r"[\d\s.+\-*/(),_roundeE]*", expr):
                v = eval(expr, {"__builtins__": {}}, {"_round": lambda x, n=0: round(x + 1e-9, int(n)) if n else int(round(x + 1e-9))})
                return int(v) if isinstance(v, float) and v.is_integer() else v
        except Exception:
            pass
        return fallback

    out = []
    for ws in wb.worksheets:
        rows = []
        for r in ws.iter_rows():
            vals = [cell(ws.title, c.coordinate) if c.value is not None else None for c in r]
            if any(v is not None for v in vals):
                rows.append(vals)
        out.append((ws.title, ws.sheet_state, rows))
    return out


def read_csv(raw):
    for enc in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    first = text.splitlines()[0] if text.strip() else ""
    delim = max(",;\t|", key=first.count) if first else ","
    return list(csv.reader(io.StringIO(text), delimiter=delim))


def transcribe(path, raw):
    """Speech -> text with Whisper on Groq, with speaker turns kept as lines."""
    _env()
    key = os.environ.get("GROQ_API_KEY", "")
    if not key:
        return "", "none"
    from openai import OpenAI
    try:
        client = OpenAI(base_url=os.environ.get("STT_BASE_URL", "https://api.groq.com/openai/v1"), api_key=key, timeout=120)
        out = client.audio.transcriptions.create(model=os.environ.get("STT_FILE_MODEL", "whisper-large-v3"), file=(os.path.basename(path), raw),
                                                 temperature=0, prompt="LaneSure insurance helpline call. Claim CL-26-0003158. Dates in December 2026.")
        return out.text.strip(), "whisper-large-v3"
    except Exception as e:
        print(f"transcription failed: {type(e).__name__}: {str(e)[:150]}", flush=True)
        return "", "none"


# ----------------------------------------------------------- sectioning ----
CLAUSE_LINE = re.compile(r"^(?P<id>[A-Z]{1,2}\d{1,2}[A-Z]?)\s+(?=\S)")
SECTION_LINE = re.compile(r"^(?P<id>\d{1,2}\.\d{1,2})\s+(?=\S)")
HEAD_LINE = re.compile(r"^(?P<id>\d{1,2})\.\s+(?P<t>[A-Z][^.]{2,80})$")
SCHEDULE_LINE = re.compile(r"^(?P<id>(Schedule|Annexure|Appendix) [A-Z])\b")


def split_sections(text, style):
    """Text -> [(label, text)] at clause or section boundaries. style: 'clause' (F1, C4A), 'section' (4.6) or 'heading' (5.).
    Each section starts with the heading of the part it sits in, in brackets, so it can be found by its topic."""
    out, label, buf, heading, part_of = [], None, [], "", {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = SCHEDULE_LINE.match(line)
        new = None
        if m:
            new = m.group("id")
        elif style == "clause":
            m = CLAUSE_LINE.match(line); new = f"clause {m.group('id')}" if m else None
        elif style == "section":
            m = SECTION_LINE.match(line); new = f"section {m.group('id')}" if m else None
            if not new:
                h = re.match(r"^(\d{1,2})\.\s+([A-Z][^.]{2,60})$", line)
                if h:
                    new = f"section {h.group(1)}"; part_of[h.group(1)] = h.group(2).strip()
        else:
            m = HEAD_LINE.match(line); new = f"section {m.group('id')}" if m else None
        if not new and style == "clause" and len(line) < 70 and not line.endswith((".", ",", ";")) and re.match(r"^[A-Z]", line) and not re.search(r"\d{2,}", line):
            heading = line   # a part heading such as "Nil Depreciation add-on (code ZD)"
        if new and new != label:
            if buf:
                out.append((label, "\n".join(buf)))
            label = new
            ctx = heading if style == "clause" else part_of.get(new.split()[-1].split(".")[0], "")
            buf = [f"[{ctx}]"] if ctx and not line.startswith(ctx) else []
        buf.append(line)
    if buf:
        out.append((label, "\n".join(buf)))
    return [(lab, body) for lab, body in out if body.strip()]


# ------------------------------------------------------------- document ----
class Section:
    __slots__ = ("file", "path", "label", "text", "meta")

    def __init__(self, file, path, label, text, meta):
        # Aadhaar numbers are kept to their last four digits from the moment they are read (Manual 9.4, endorsement E-08)
        text = re.sub(r"(?<!\d)\d{4}[ -]?\d{4}[ -]?(\d{4})(?!\d)", r"XXXX XXXX \1", text.strip())
        self.file, self.path, self.label, self.text, self.meta = file, path, label, text, meta

    @property
    def cite(self):
        return f"{self.file}, {self.label}" if self.label else self.file


def doc_meta(rel, name, text):
    """Status, dates, region and who may read it, from the name and the first lines."""
    meta = {"status": "in_force", "access": "all", "kind": "document"}
    low = name.lower()
    head = text[:1500]
    if "_archive" in rel or "draft" in low:
        meta["status"] = "draft"
    if "21_Other_Insurers" in rel:
        meta["status"] = "other_insurer"
    if "under_review" in low or "under review" in head.lower():
        meta["status"] = "proposal"
    if "siu" in low:
        meta["access"] = "claims_manager"
    if "facilities" in low:
        meta["kind"] = "not_claims"
    if "it_service_desk" in low:
        meta["access"] = "none"   # IT tickets, one with a password in it: never searched, never shown
    v = re.search(r"Policy wording LS-PC-W V(\d+)|_v(\d+)\b|Version (\d+)", text[:400] + " " + name, re.I)
    if "Policy_Wording" in name and v:
        meta["version"] = next(g for g in v.groups() if g)
    c = re.search(r"Circular\s+LS/CL/(\d{4})/(\d+)", head) or re.search(r"Circular_LS-CL-(\d{4})-(\d+)", name)  # OCR can garble the number; the file name can't
    if c:
        meta["kind"] = "circular"; meta["circular"] = f"LS/CL/{c.group(1)}/{c.group(2)}"
    if "Regional_Memos" in rel:
        meta["kind"] = "regional_memo"
    d = re.search(r"Date:\s*(\d{1,2}\s+\w+\s+\d{4})", head)
    if d:
        meta["date"] = d.group(1)
    to = re.search(r"To:\s*([^\n]+)", head)
    if to:
        meta["to"] = to.group(1).strip()
    for region in re.findall(r"Region\s+([A-Z][a-z]+-\d)", head):
        meta["region"] = region
        break
    if "Weekly_Bulletins" in rel:
        meta["kind"] = "bulletin"; meta["date"] = re.search(r"(\d{4}-\d{2}-\d{2})", name).group(1)
    return meta


def register_rows(text):
    """An endorsement register printed as a table comes out of the PDF as wrapped cells. Put each endorsement on one line."""
    m = re.search(r"Register of endorsements", text)
    if not m:
        return text
    head, body = text[:m.start()], text[m.start():]
    rows = re.split(r"\n(?=E-\d{2}\s)", body)
    return head + "\n".join(" ".join(r.split()) if r.startswith("E-") else r for r in rows)


def find_passwords(doc_dir):
    """Passwords quoted in desk exports, used only to open protected files that are themselves access-controlled."""
    found = []
    for path in glob.glob(os.path.join(doc_dir, "**", "*.csv"), recursive=True):
        try:
            for row in read_csv(open(path, "rb").read()):
                line = " ".join(row)
                if re.search(r"password", line, re.I):
                    found += re.findall(r"[“\"']([^”\"'\s]{6,40})[”\"']", line)
        except Exception:
            pass
    return found


def load(data_dir, skip=("_archive", "21_Other_Insurers")):
    """All sections, plus a report of each file: how it was read and anything that could not be read."""
    doc_dir = os.path.join(data_dir, "documents")
    passwords = find_passwords(doc_dir)
    sections, report = [], []
    for path in sorted(glob.glob(os.path.join(doc_dir, "**", "*"), recursive=True)):
        if os.path.isdir(path):
            continue
        rel = os.path.relpath(path, doc_dir).replace("\\", "/")
        name = os.path.basename(path)
        if any(part in skip for part in rel.split("/")) or name.lower() == "readme.md":
            report.append({"file": rel, "read": "skipped", "why": "archive, draft or another insurer's document: never a source"})
            continue
        ext = os.path.splitext(name)[1].lower()
        raw = open(path, "rb").read()
        digest = hashlib.sha256(raw).hexdigest()
        entry = {"file": rel, "read": "text"}
        try:
            parts = []  # (label, text)
            if ext == ".pdf":
                pages, note = pdf_pages(path, raw, passwords)
                if note == "locked":
                    entry.update(read="locked", why="password-protected and no password on file")
                if note == "protected":
                    entry["read"] = "decrypted"
                methods = sorted({m for _, _, m in pages})
                if any(m not in ("text",) for m in methods):
                    entry["read"] = "+".join(methods)
                full = "\n".join(FOOTER_RE.sub("", t) for _, t, _ in pages)
                full = re.sub(r"\b([A-Z])-\s*\n\s*(\d{2})\b", r"\1-\2", full)   # table cells broken over lines: "E-\n07" -> "E-07"
                full = register_rows(full)
                if pages and unreadable(full):
                    entry.update(read="unreadable", why="no legible text on any page")
                    parts = [(None, "[This document could not be read: the scan is illegible. Nothing in it can be relied on.]")]
                else:
                    style = "section" if "Manual" in name else "clause" if re.search(r"Wording|Addon|Grievance|Surveyor", name) else None
                    if style:
                        parts = split_sections(full, style)
                    elif len(pages) > 1 and len(full) > 3000:
                        parts = [(f"page {n}", FOOTER_RE.sub("", t)) for n, t, _ in pages]
                    else:
                        parts = [(None, full)]
            elif ext == ".docx":
                paras, proposals = docx_text(raw)
                parts = split_sections("\n".join(paras), "heading")
                if proposals:
                    entry["tracked_changes"] = len(proposals)
                    parts.append(("tracked changes (proposed, not accepted)", "\n".join(
                        f"Proposed insertion, not in force: \"{ins}\"" for ins, _ in proposals)))
            elif ext == ".xlsx":
                for sheet, state, rows in xlsx_rows(raw):
                    if "superseded" in sheet.lower():
                        entry.setdefault("ignored", []).append(f"sheet {sheet} ({state}): superseded")
                        continue
                    lines = [" | ".join("" if v is None else str(v) for v in r) for r in rows]
                    tag = "" if state == "visible" else f" ({state} sheet)"
                    for i in range(0, len(lines), 40):  # long registers in blocks, each with its header row
                        block = lines[i:i + 40] if i == 0 else lines[:2] + lines[i:i + 40]
                        parts.append((f"sheet {sheet}{tag}" + (f", rows {i + 1}-{i + len(lines[i:i + 40])}" if len(lines) > 40 else ""), "\n".join(block)))
            elif ext == ".md":
                text = FOOTER_RE.sub("", raw.decode("utf-8", "replace"))
                if "Weekly_Bulletins" in rel:
                    parts = [(None, text)]
                else:
                    chunks = re.split(r"\n(?=#{1,3} )", text)
                    parts = [((re.match(r"#{1,3}\s*(.+)", c).group(1).strip()[:70] if c.startswith("#") else None), c) for c in chunks]
            elif ext == ".csv":
                rows = read_csv(raw)
                header, body = rows[0], rows[1:]
                for i in range(0, len(body), 15):
                    parts.append((f"rows {i + 1}-{i + len(body[i:i + 15])}", "\n".join(
                        "; ".join(f"{h}: {v}" for h, v in zip(header, r)) for r in body[i:i + 15])))
            elif ext in (".png", ".jpg", ".jpeg"):
                text, method = extracted(path, digest, lambda: vision(to_png(path)))
                entry["read"] = method
                if unreadable(text):
                    entry.update(read="unreadable"); parts = [(None, "[This image could not be read.]")]
                else:
                    parts = [(None, text)]
            elif ext in (".wav", ".mp3", ".m4a", ".ogg"):
                text, method = extracted(path, digest, lambda: transcribe(path, raw))
                entry["read"] = method
                parts = [(None, text)] if text else []
                if not text:
                    entry.update(read="not transcribed", why="speech-to-text unavailable")
            else:
                entry.update(read="skipped", why="unsupported type")
            text_all = "\n".join(t for _, t in parts)
            meta = doc_meta(rel, name, text_all)
            meta["read"] = entry["read"]
            if entry["read"] == "unreadable":
                meta["status"] = "unreadable"
            entry.update(status=meta["status"], access=meta["access"], sections=len(parts))
            for label, text in parts:
                if text and text.strip():
                    sections.append(Section(name, rel, label, text, meta))
        except Exception as e:  # one bad file must never stop the service
            entry.update(read="failed", why=f"{type(e).__name__}: {str(e)[:120]}")
            sections.append(Section(name, rel, None, "[This file is damaged and could not be opened. Nothing in it can be relied on.]",
                                    {"status": "unreadable", "access": "all", "kind": "document", "read": "failed"}))
        report.append(entry)
    legibility_check(sections, report)
    circular_status(sections)
    return sections, report


def circular_status(sections, today=dt.date(2026, 12, 18)):
    """Follow the chain of circulars: one withdrawn by a later one, one that has lapsed, one not yet in force."""
    by_number = {}
    for s in sections:
        if s.meta.get("circular"):
            by_number.setdefault(s.meta["circular"], []).append(s)
    for s in sections:
        flat = " ".join(s.text.split())
        for m in re.finditer(r"Circular\s+(LS/CL/\d{4}/\d+)[^.]{0,60}?\bis withdrawn(?: with effect from (\d{1,2} \w+ \d{4}))?", flat):
            when = parse_date(m.group(2)) if m.group(2) else None
            for t in by_number.get(m.group(1), []):
                if when is None or when <= today:
                    t.meta = {**t.meta, "status": "withdrawn", "note": f"WITHDRAWN by {s.meta.get('circular', s.file)}" + (f" from {when:%d %B %Y}" if when else "") + ": no effect now"}
    for s in sections:
        if not s.meta.get("circular") or s.meta.get("status") == "withdrawn":
            continue
        flat = " ".join(s.text.split())
        lapse = re.search(r"lapses on (\d{1,2} \w+ \d{4})", flat)
        if lapse and parse_date(lapse.group(1)) and parse_date(lapse.group(1)) < today:
            s.meta = {**s.meta, "status": "lapsed", "note": f"LAPSED on {lapse.group(1)}: no effect now"}


def legibility_check(sections, report):
    """OCR of a noisy scan returns letters that are not words. Measure the share of real words (from a vocabulary of every
    born-digital document); a mostly illegible page keeps only its legible lines and is marked unreadable."""
    vocab = set()
    for s in sections:
        if s.meta.get("read") == "text":
            vocab.update(w.lower() for w in re.findall(r"[A-Za-z]{3,}", s.text))
    for s in sections:
        if s.meta.get("read") in ("text", None) or "whisper" in str(s.meta.get("read")):
            continue
        toks = [w.lower() for w in re.findall(r"[A-Za-z]{3,}", s.text)]
        if not toks:
            continue
        share = sum(t in vocab for t in toks) / len(toks)
        if share < 0.55:
            good = [ln for ln in s.text.splitlines() if (lambda t: t and sum(x.lower() in vocab for x in t) / len(t) >= 0.7)(re.findall(r"[A-Za-z]{3,}", ln))]
            s.text = ("[Mostly illegible scan: only " + f"{share:.0%}" + " of it could be read. The body says nothing that can be relied on. "
                      "Legible fragments only: " + " / ".join(good)[:300] + "]")
            s.meta = {**s.meta, "status": "unreadable"}
            for r in report:
                if r["file"].endswith(s.file):
                    r.update(status="unreadable", why=f"OCR legibility {share:.0%}")


if __name__ == "__main__":  # python app/ingest.py [data dir]  -> fills the cache and prints what was read
    import sys
    secs, rep = load(sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "..", "data"))
    for r in rep:
        print(json.dumps(r, ensure_ascii=False))
    print(len(secs), "sections")
