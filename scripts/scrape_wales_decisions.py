#!/usr/bin/env python3
"""
Scrape Wales Residential Property Tribunal decisions from
residentialpropertytribunal.gov.wales.

Three-phase pipeline:
  1. List page scraping — iterate tribunal types × fiscal years to find decision URLs
  2. Detail page scraping — extract metadata (Act, Case type, Property, PDF link)
  3. PDF download + text extraction — download PDFs, extract text with pdfplumber,
     and read scanned PDFs with Tesseract OCR when the binary is installed

Resumable: loads existing output on start, skips decisions already enriched with
full_text. Saves progress every 25 decisions via atomic write.

Dependencies: requests, pdfplumber; optionally the tesseract binary, for scans

Usage:
    python3 scrape_wales_decisions.py [--output FILE] [--skip-pdfs] [--sample N] [--delay FLOAT]
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone

import requests

try:
    import pdfplumber
except ImportError:
    pdfplumber = None

# Import extraction functions from the shared module
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
from extract_structured_fields import (
    RECOMPUTED_FIELDS,
    extract_applicant,
    extract_respondent,
    extract_tribunal_members,
    _filter_tribunal_members,
    extract_presiding_judge,
    extract_decision_outcome,
    _truncate_outcome,
    extract_financial_amounts,
    extract_hearing_date,
    extract_legal_acts,
)

# --- Constants ---

BASE_URL = "https://residentialpropertytribunal.gov.wales"

# Tribunal type ID -> (category slug, category label, case ref prefix)
TRIBUNAL_TYPES = {
    1: ("wales-rent-assessment", "Wales - Rent Assessment", "RAC"),
    2: ("wales-leasehold-valuation", "Wales - Leasehold Valuation", "LVT"),
    4: ("wales-residential-property", "Wales - Residential Property", "RPT"),
}

# Fiscal years: April 2012 to present
FIRST_YEAR = 2012
MAX_RETRIES = 3
RETRY_DELAY = 2  # seconds base
SAVE_EVERY = 25

# Set when phase 3 could not run; main() exits non-zero so CI notices.
pdf_phase_skipped = False
OCR_THRESHOLD = 100
OCR_DPI = 300
LIST_PAGE_DELAY = 1.0  # seconds between list page requests

# What the site serves at the address of a decision no list page links to.
WITHDRAWN = "withdrawn"
LIVE = "live"
UNKNOWN = "unknown"
# The site answers 403 "Access denied" for a decision it has unpublished.
WITHDRAWN_STATUS_CODES = {403, 404, 410}
# More withdrawals than this in one run is likelier to be a fault at the source
# or in this code than a real clear-out.
MAX_WITHDRAWN = 50

# A decision with text was never looked at again, so a PDF the tribunal had
# replaced, with a correction or a redaction, never arrived here. Each run now
# reads again the detail pages checked longest ago. 100 a run takes under a
# minute and gets round every decision in about nine weeks.
RECHECK_PER_RUN = 100
# Carried by a record only during a run, while its PDF is being replaced.
REPLACES_PDF = "_replaces_pdf"        # the PDF its text was read from
TEXT_SUPERSEDED = "_text_superseded"  # the new PDF was fetched: the old text is over
DETAIL_DELAY = 0.5  # seconds between detail/PDF requests

# --- Regex patterns ---

# List page: extract decision links with case reference and property address
# Matches both patterns: with case ref (RAC/0013/09/24: Address) and without
DECISION_LINK_RE = re.compile(
    r'<a\s+href="(/[^"]+)"[^>]*>\s*'
    r'((?:RAC|LVT|RPT)/\d{4}/\d{2}/\d{2}(?:\s*&amp;\s*(?:RAC|LVT|RPT)/\d{4}/\d{2}/\d{2})*)'
    r':\s*(.+?)\s*</a>',
    re.IGNORECASE | re.DOTALL,
)

# Detail page: metadata in <strong>Label:</strong> Value patterns within body field
DETAIL_FIELD_RE = re.compile(
    r'<strong>\s*(.+?)\s*:?\s*</strong>\s*(?:&nbsp;|\s)*(.+?)(?=<strong>|</p>|</span>|<br)',
    re.IGNORECASE | re.DOTALL,
)

# Body field container.
#
# Greedy rather than lazy: the lazy form stopped at the first nested </div>,
# which on any page with markup inside the body captured a fragment and lost
# the Act / Case type / Property fields that followed it. Over-capturing is
# safe here because DETAIL_FIELD_RE only matches the <strong>Label:</strong>
# pairs it is looking for.
BODY_FIELD_RE = re.compile(
    r'field--name-body[^>]*>(.*)</div>',
    re.IGNORECASE | re.DOTALL,
)

# Detail page: PDF link
PDF_LINK_RE = re.compile(
    r'<a\s+href="(/sites/residentialproperty/files/[^"]+\.pdf)"',
    re.IGNORECASE,
)


# --- HTTP helpers ---

def create_session():
    """Create a requests session with appropriate headers."""
    session = requests.Session()
    session.headers.update({
        "User-Agent": "WalesTribunalResearch/1.0 (legal research)",
        "Accept": "text/html,application/xhtml+xml",
    })
    return session


def fetch_page(url, session, delay=0):
    """Fetch an HTML page with retry logic."""
    if delay > 0:
        time.sleep(delay)

    for attempt in range(MAX_RETRIES):
        try:
            resp = session.get(url, timeout=30)
            if resp.status_code == 404:
                return None
            if resp.status_code == 429:
                wait = RETRY_DELAY * (attempt + 2) * 3
                print(f"    Rate limited, waiting {wait}s...")
                time.sleep(wait)
                continue
            resp.raise_for_status()
            if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
                # requests defaults text/html to ISO-8859-1 when the server
                # omits a charset, which corrupts Welsh diacritics.
                resp.encoding = resp.apparent_encoding or "utf-8"
            return resp.text
        except requests.RequestException as e:
            if attempt < MAX_RETRIES - 1:
                wait = RETRY_DELAY * (attempt + 1)
                print(f"    Retry {attempt + 1}/{MAX_RETRIES} for {url}: {e}")
                time.sleep(wait)
            else:
                print(f"    Failed after {MAX_RETRIES} attempts: {url}: {e}")
                return None
    return None


def page_status(url, session, delay=0):
    """What the site now serves at a decision's address: WITHDRAWN, LIVE or UNKNOWN.

    fetch_page() cannot tell a page that has gone from one that failed to
    load, and that difference is the whole question here. An error or a
    redirect says nothing about the decision, so it is UNKNOWN.
    """
    for attempt in range(MAX_RETRIES):
        if delay > 0:
            time.sleep(delay)
        try:
            resp = session.get(url, timeout=30, allow_redirects=False)
            if resp.status_code in WITHDRAWN_STATUS_CODES:
                return WITHDRAWN
            if resp.status_code == 200:
                return LIVE
            if 300 <= resp.status_code < 400:
                return UNKNOWN
        except requests.RequestException:
            pass
        if attempt < MAX_RETRIES - 1:
            time.sleep(RETRY_DELAY * (attempt + 1))
    return UNKNOWN


# --- Phase 1: List page scraping ---

def generate_list_urls():
    """Generate all list page URLs: 3 tribunal types × fiscal years."""
    current_year = datetime.now().year
    # Fiscal year ends in March, so include up to next year
    last_start = current_year if datetime.now().month >= 4 else current_year - 1

    urls = []
    for type_id in TRIBUNAL_TYPES:
        for start_year in range(FIRST_YEAR, last_start + 1):
            end_year = start_year + 1
            url = f"{BASE_URL}/decisions/{type_id}/{start_year}-04--{end_year}-04"
            urls.append((type_id, start_year, url))
    return urls


def parse_list_page(html, type_id):
    """Parse decision links from a list page HTML."""
    decisions = []
    seen_slugs = set()

    # Find all decision links with case references
    for m in DECISION_LINK_RE.finditer(html):
        slug = m.group(1).strip()
        case_ref = m.group(2).strip()
        # Decode HTML entities in case reference
        case_ref = case_ref.replace("&amp;", "&")
        property_address = m.group(3).strip()
        # Clean HTML tags from property address
        property_address = re.sub(r'<[^>]+>', '', property_address).strip()

        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)

        # Use first case reference if multiple (e.g., "RPT/0008/07/23 & RPT/0009/07/23")
        primary_ref = case_ref.split("&")[0].strip()

        decisions.append({
            "slug": slug,
            "case_reference": primary_ref,
            "property_address": property_address,
            "type_id": type_id,
        })

    return decisions


def scrape_list_pages(session, delay, unread=None):
    """Phase 1: Scrape all list pages to collect decision URLs.

    The address of each list page that could not be read is added to `unread`.
    A crawl with any such page cannot say which decisions have gone.
    """
    urls = generate_list_urls()
    all_decisions = []
    seen_refs = set()

    print(f"Phase 1: Scraping {len(urls)} list pages...")

    for i, (type_id, start_year, url) in enumerate(urls):
        prefix = TRIBUNAL_TYPES[type_id][2]
        html = fetch_page(url, session, delay=delay if i > 0 else 0)
        if html is None:
            print(f"  [{i+1}/{len(urls)}] {prefix} {start_year}-{start_year+1}: FAILED")
            if unread is not None:
                unread.append(url)
            continue

        page_decisions = parse_list_page(html, type_id)
        new_count = 0
        for d in page_decisions:
            # Dedup on slug, not case_reference: combined references are split
            # on "&" above, so two distinct decisions can share the leading
            # reference and one would be silently dropped.
            key = d["slug"]
            if key not in seen_refs:
                seen_refs.add(key)
                all_decisions.append(d)
                new_count += 1

        print(f"  [{i+1}/{len(urls)}] {prefix} {start_year}-{start_year+1}: "
              f"{len(page_decisions)} found, {new_count} new")

    print(f"  Total unique decisions: {len(all_decisions)}")
    return all_decisions


# --- Phase 2: Detail page scraping ---

def parse_detail_page(html):
    """Parse metadata and PDF link from a decision detail page."""
    metadata = {}

    # Extract body field content first, then parse metadata within it
    body_match = BODY_FIELD_RE.search(html)
    body_html = body_match.group(1) if body_match else html

    for m in DETAIL_FIELD_RE.finditer(body_html):
        key = re.sub(r'<[^>]+>', '', m.group(1)).strip()
        value = re.sub(r'<[^>]+>', '', m.group(2)).strip()
        # Clean up HTML entities and whitespace
        for old, new in [('&nbsp;', ' '), ('&amp;', '&'), ('\xa0', ' ')]:
            key = key.replace(old, new)
            value = value.replace(old, new)
        key = key.strip().rstrip(':').strip().lower()
        value = value.strip()
        if key and value:
            metadata[key] = value

    # Extract PDF link (search full page)
    pdf_match = PDF_LINK_RE.search(html)
    pdf_path = pdf_match.group(1) if pdf_match else None

    return metadata, pdf_path


def slugify_case_type(case_type):
    """Convert a case type string to a slug for sub_category."""
    if not case_type:
        return ""
    slug = case_type.lower().strip()
    slug = re.sub(r'[^a-z0-9]+', '-', slug)
    slug = slug.strip('-')
    return slug


def decision_date_from_ref(case_ref):
    """Derive an approximate decision date from the case reference MM/YY portion.

    Case references like RAC/0013/09/24 -> month=09, year=24 -> 2024-09-01.

    The Wales site does not publish a decision date, so only the month and year
    are real — the day is always 01 and is not a fact about the decision.
    Records built this way carry decision_date_approximate: True so consumers
    and the frontend can distinguish these from England's exact dates.
    """
    m = re.match(r'(?:RAC|LVT|RPT)/\d{4}/(\d{2})/(\d{2})', case_ref)
    if not m:
        return ""
    month = int(m.group(1))
    year_short = int(m.group(2))
    # Convert 2-digit year: 00-99 -> 2000-2099
    year = 2000 + year_short
    if month < 1 or month > 12:
        return ""
    return f"{year:04d}-{month:02d}-01"


def build_decision_record(list_entry, detail_metadata, pdf_path):
    """Build a full decision record from list + detail page data."""
    type_id = list_entry["type_id"]
    category, category_label, prefix = TRIBUNAL_TYPES[type_id]
    case_ref = list_entry["case_reference"]

    # Property address: prefer detail page (more complete), fall back to list
    property_address = detail_metadata.get("property", "") or list_entry["property_address"]

    # Case type -> sub_category
    case_type = detail_metadata.get("case type", "")
    sub_slug = slugify_case_type(case_type)
    sub_category = f"{category}---{sub_slug}" if sub_slug else ""
    sub_category_label = case_type

    # Legal act from the detail page. Run it through the same validator as the
    # decision text rather than storing it verbatim: the field is sometimes a
    # comma-joined list of several Acts, and sometimes names an Act that does
    # not exist ("Leasehold Reform Act 2002").
    act = detail_metadata.get("act", "")
    legal_acts_cited = extract_legal_acts(act) if act else []

    # Decision date from case reference
    decision_date = decision_date_from_ref(case_ref)

    record = {
        "case_reference": case_ref,
        "property_address": property_address,
        "region_code": "WAL",
        "description": "",
        "category": category,
        "category_label": category_label,
        "sub_category": sub_category,
        "sub_category_label": sub_category_label,
        "decision_date": decision_date,
        # Month and year are from the case reference; the day is a placeholder.
        "decision_date_approximate": bool(decision_date),
        "published_at": "",
        "url": BASE_URL + list_entry["slug"],
        "data_source": "wales",
        "legal_acts_cited": legal_acts_cited,
    }

    if pdf_path:
        record["pdf_url"] = BASE_URL + pdf_path

    return record


def pick_for_recheck(existing_records, listed_urls, limit):
    """The listed decisions with text whose detail page was read longest ago.

    One never read again since its text was fetched goes before any that has.
    """
    held = [r for r in existing_records if r.get("full_text") and r.get("url") in listed_urls]
    held.sort(key=lambda r: r.get("source_checked", ""))
    return {r["url"] for r in held[:max(limit, 0)]}


def scrape_detail_pages(list_entries, session, existing_index, delay, recheck=()):
    """Phase 2: Fetch detail pages for each decision.

    A decision that already has text is reused as it is, unless its address is
    in `recheck`. Then its page is read again: if it links the same PDF the
    text is kept, and if it links another the record is marked REPLACES_PDF
    for the PDF phase to read the new one.
    """
    print(f"\nPhase 2: Scraping {len(list_entries)} detail pages...")
    records = []
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    for i, entry in enumerate(list_entries):
        case_ref = entry["case_reference"]
        entry_url = BASE_URL + entry["slug"]
        previous = existing_index.get(entry_url)
        again = bool(previous) and entry_url in recheck

        # Skip if already enriched
        if previous and previous.get("full_text") and not again:
            records.append(previous)
            if (i + 1) % 50 == 0:
                print(f"  [{i+1}/{len(list_entries)}] Skipped (already enriched)")
            continue

        url = BASE_URL + entry["slug"]
        html = fetch_page(url, session, delay=delay if i > 0 else 0)

        if html is None:
            if again:
                # Nothing was learned. Keep what is held, without recording a
                # check, so the next run looks again.
                records.append(previous)
                continue
            # Build record without detail page data
            record = build_decision_record(entry, {}, None)
            records.append(record)
            print(f"  [{i+1}/{len(list_entries)}] {case_ref}: detail page FAILED")
            continue

        detail_metadata, pdf_path = parse_detail_page(html)
        record = build_decision_record(entry, detail_metadata, pdf_path)
        record["source_checked"] = today
        if again:
            if record.get("pdf_url") == previous.get("pdf_url"):
                record["full_text"] = previous["full_text"]
                if previous.get("text_source"):
                    record["text_source"] = previous["text_source"]
            else:
                record[REPLACES_PDF] = previous.get("pdf_url", "")
        records.append(record)

        if (i + 1) % 25 == 0:
            pdf_status = "PDF" if pdf_path else "no PDF"
            print(f"  [{i+1}/{len(list_entries)}] {case_ref}: {pdf_status}")

    print(f"  Scraped {len(records)} decision records")
    return records


# --- Phase 3: PDF download + text extraction ---

def download_pdf(url, dest_path, session):
    """Download a PDF file."""
    for attempt in range(MAX_RETRIES):
        try:
            resp = session.get(url, timeout=60, stream=True)
            if resp.status_code == 404:
                return False
            if resp.status_code == 429:
                wait = RETRY_DELAY * (attempt + 2) * 3
                print(f"    Rate limited on PDF, waiting {wait}s...")
                time.sleep(wait)
                continue
            resp.raise_for_status()

            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with open(dest_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=8192):
                    f.write(chunk)
            return True
        except requests.RequestException:
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_DELAY * (attempt + 1))
            else:
                return False
    return False


def extract_text_from_pdf(pdf_path):
    """Extract text from a PDF using pdfplumber."""
    try:
        text_parts = []
        page_count = 0
        with pdfplumber.open(pdf_path) as pdf:
            page_count = len(pdf.pages)
            for page in pdf.pages:
                page_text = page.extract_text()
                if page_text:
                    text_parts.append(page_text)
        return "\n\n".join(text_parts), page_count
    except Exception as e:
        print(f"    PDF extraction error: {e}")
        return "", 0


def find_tesseract():
    """Path to the tesseract binary, or None when it is not installed."""
    return shutil.which("tesseract")


def ocr_pdf(pdf_path, tesseract):
    """Read a scanned PDF with Tesseract.

    Returns the text, "" when Tesseract ran and found none, or None when it
    could not run. Only "" is a verdict on the scan worth recording; None may
    be a passing failure and should be retried.
    """
    parts = []
    try:
        with pdfplumber.open(pdf_path) as pdf, tempfile.TemporaryDirectory() as tmp:
            for number, page in enumerate(pdf.pages, 1):
                image_path = os.path.join(tmp, f"page-{number}.png")
                page.to_image(resolution=OCR_DPI).save(image_path)
                result = subprocess.run([tesseract, image_path, "stdout"],
                                        capture_output=True, text=True, timeout=300)
                if result.returncode != 0:
                    raise RuntimeError(result.stderr.strip() or f"exit {result.returncode}")
                if result.stdout.strip():
                    parts.append(result.stdout.strip())
    except Exception as e:
        print(f"    OCR error on {os.path.basename(pdf_path)}: {e}")
        return None
    return "\n\n".join(parts)


def pdf_filename_from_url(url):
    """Generate a safe local filename from a PDF URL."""
    # URLs: /sites/residentialproperty/files/YYYY-MM/filename.pdf
    parts = url.rstrip("/").split("/")
    filename = parts[-1] if parts else "unknown.pdf"
    # Prepend year-month folder for uniqueness
    if len(parts) >= 2:
        folder = parts[-2]
        return f"{folder}_{filename}"
    return filename


def extract_structured_fields(text):
    """Extract structured fields from PDF text using shared extraction functions."""
    if not text:
        return {}

    fields = {}

    applicant = extract_applicant(text)
    if applicant:
        fields["applicant"] = applicant

    respondent = extract_respondent(text)
    if respondent:
        fields["respondent"] = respondent

    members = extract_tribunal_members(text)
    members = _filter_tribunal_members(members)
    if members:
        fields["tribunal_members"] = members
        judge = extract_presiding_judge(members)
        if judge:
            fields["presiding_judge"] = judge

    outcome = extract_decision_outcome(text)
    outcome = _truncate_outcome(outcome)
    if outcome:
        fields["decision_outcome"] = outcome

    amounts = extract_financial_amounts(text)
    if amounts:
        fields["financial_amounts"] = amounts

    hearing_date = extract_hearing_date(text)
    if hearing_date:
        fields["hearing_date"] = hearing_date

    acts = extract_legal_acts(text)
    if acts:
        fields["legal_acts_cited"] = acts

    return fields


def process_pdfs(records, session, pdf_dir, manifest_path, output_path, delay,
                 existing_records=()):
    """Phase 3: Download PDFs and extract text."""
    if pdfplumber is None:
        # Wales publishes decisions only as PDFs, so skipping this phase leaves
        # every new decision without full_text and absent from the search index.
        # It used to skip quietly and still exit 0.
        print("\nPhase 3: SKIPPED — pdfplumber is not installed.")
        print("  Install it with: pip install -r requirements.txt")
        print("  WARNING: new decisions will have no full_text and will not be")
        print("  searchable. Re-run this script once pdfplumber is available.")
        global pdf_phase_skipped
        pdf_phase_skipped = True
        return

    manifest = {"pdfs": [], "metadata": {}}
    if os.path.exists(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    manifest_index = index_manifest(manifest.get("pdfs", []))

    tesseract = find_tesseract()
    targets = [r for r in records if r.get("pdf_url") and not r.get("full_text")]
    print(f"\nPhase 3: Downloading PDFs for {len(targets)} decisions...")
    if tesseract is None:
        print("  Tesseract is not installed: scanned PDFs will be recorded but not read.")

    stats = {"downloaded": 0, "extracted": 0, "errors": 0, "skipped": 0,
             "ocr_required": 0, "ocr_read": 0, "scans_unread": 0}
    processed = 0

    for i, record in enumerate(targets):
        pdf_url = record["pdf_url"]
        case_ref = record.get("case_reference", "unknown")
        filename = pdf_filename_from_url(pdf_url)
        dest = os.path.join(pdf_dir, filename)

        entry = manifest_index.get(pdf_url)
        if entry and entry.get("text"):
            apply_pdf_text(record, entry["text"], entry.get("text_source", "pdf"))
            stats["skipped"] += 1
            processed += 1
            continue

        # A scan already downloaded once. Its text layer is still empty, so
        # downloading it again only helps if OCR can run and has not already
        # come back empty-handed.
        if entry and entry.get("ocr_required") and (
                tesseract is None or entry.get("ocr_attempted")):
            stats["scans_unread"] += 1
            processed += 1
            continue

        if delay > 0:
            time.sleep(delay)

        success = download_pdf(pdf_url, dest, session)
        if not success:
            stats["errors"] += 1
            processed += 1
            continue

        stats["downloaded"] += 1

        text, page_count = extract_text_from_pdf(dest)
        ocr_needed = len(text.strip()) < OCR_THRESHOLD
        text_source = "pdf"

        entry = {
            "url": pdf_url,
            "filename": filename,
            "case_reference": case_ref,
            "page_count": page_count,
            "char_count": len(text),
            "ocr_required": ocr_needed,
            "downloaded_at": datetime.now(timezone.utc).isoformat(),
        }

        if ocr_needed:
            stats["ocr_required"] += 1
            ocr_text = ocr_pdf(dest, tesseract) if tesseract else None
            if ocr_text is not None:
                entry["ocr_attempted"] = True
                if len(ocr_text.strip()) > len(text.strip()):
                    text, text_source = ocr_text, "ocr"
                    entry["char_count"] = len(text)
                    stats["ocr_read"] += 1

        if text.strip():
            entry["text"] = text
            entry["text_source"] = text_source
            apply_pdf_text(record, text, text_source)
            stats["extracted"] += 1

        # Replaces any earlier entry for this PDF rather than adding another.
        manifest_index[pdf_url] = entry
        processed += 1

        if processed % 10 == 0:
            print(f"  [{processed}/{len(targets)}] Downloaded: {stats['downloaded']} | "
                  f"Extracted: {stats['extracted']} | Errors: {stats['errors']}")

        # Save periodically
        if processed % SAVE_EVERY == 0:
            manifest["pdfs"] = list(manifest_index.values())
            save_manifest(manifest, manifest_path)
            # Checkpoint the merged set — writing `records` alone would
            # truncate the file mid-run on a partial crawl.
            save_decisions(merge_records(existing_records, records), output_path)
            print(f"  [Saved progress at {processed}]")

    manifest["pdfs"] = list(manifest_index.values())
    manifest["metadata"] = {
        "last_run": datetime.now(timezone.utc).isoformat(),
        "total_pdfs": len(manifest["pdfs"]),
    }
    save_manifest(manifest, manifest_path)

    print(f"\n  PDF Results:")
    print(f"    Downloaded: {stats['downloaded']}")
    print(f"    Text extracted: {stats['extracted']}")
    print(f"    Skipped (cached): {stats['skipped']}")
    print(f"    Errors: {stats['errors']}")
    print(f"    OCR required: {stats['ocr_required']} (read with OCR: {stats['ocr_read']})")
    if stats["scans_unread"]:
        reason = ("install Tesseract and re-run to read them" if tesseract is None
                  else "OCR found no text in them")
        print(f"    Scans without text, not downloaded again: {stats['scans_unread']} "
              f"({reason})")


def index_manifest(entries):
    """One manifest entry per PDF URL, in first-seen order.

    Earlier versions appended an entry on every download, so a scan fetched
    each week accumulated one copy per refresh. Where copies disagree, one
    with text beats one without; otherwise the latest wins.

    Drops `local_path`, which recorded where the PDF was saved on whichever
    machine ran the scraper. Nothing read it, and the manifest is public.
    """
    index = {}
    for entry in entries:
        url = entry.get("url")
        if not url:
            continue
        entry = {k: v for k, v in entry.items() if k != "local_path"}
        previous = index.get(url)
        if previous and previous.get("text") and not entry.get("text"):
            continue
        index[url] = entry
    return index


def apply_pdf_text(record, text, text_source):
    """Give a record its decision text and the fields extracted from it."""
    record["full_text"] = text
    record["text_source"] = text_source
    apply_text_fields(record)


def apply_text_fields(record):
    """Set the fields extracted from a record's text, replacing earlier ones.

    The Acts cited are merged with the one named on the detail page. Every
    other field comes only from the text, so a value that an older version of
    the extraction found and this one does not is removed.
    """
    for field in RECOMPUTED_FIELDS:
        if field != "legal_acts_cited":
            record.pop(field, None)
    for k, v in extract_structured_fields(record["full_text"]).items():
        if k == "legal_acts_cited":
            record["legal_acts_cited"] = sorted(set(record.get("legal_acts_cited", [])) | set(v))
        else:
            record[k] = v


# --- Save helpers ---

def save_manifest(manifest, path):
    """Atomic save of manifest file."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def merge_records(existing_records, new_records):
    """Merge a crawl's records over the existing set, keyed on url.

    Records this run did not reach are preserved. Records it did reach replace
    their older version, except that a previously-extracted full_text is never
    overwritten with an empty one — a detail page that failed this time should
    not lose text that was successfully extracted before.
    """
    merged = {}
    for r in existing_records:
        if r.get("url"):
            merged[r["url"]] = r

    for r in new_records:
        url = r.get("url")
        if not url:
            continue
        previous = merged.get(url)
        if REPLACES_PDF in r and previous:
            # A checkpoint mid-run: whether its new PDF can be read is not yet
            # known, so what is on disk stays as it is.
            continue
        superseded = r.get(TEXT_SUPERSEDED)
        if superseded:
            r = {k: v for k, v in r.items() if k != TEXT_SUPERSEDED}
        if previous and previous.get("full_text") and not r.get("full_text") and not superseded:
            r = {**r, "full_text": previous["full_text"]}
            if previous.get("text_source"):
                r["text_source"] = previous["text_source"]
        merged[url] = r

    return list(merged.values())


def find_withdrawn(records, listed_urls, session, delay):
    """The records the tribunal has taken down, and a count of each answer.

    Only records that no list page links to are asked about, and one goes
    only if the site also refuses or cannot find its page. The site answers
    an unpublished decision with 403, which is also what a firewall that has
    started refusing this scraper would answer for everything. So a listed
    decision is asked for first, and if that does not load no answer counts.

    PRIVACY.md promises that a decision removed at source is removed here.
    merge_records() keeps whatever a crawl did not reach, so until this ran a
    withdrawn decision stayed for good.
    """
    unlisted = [r for r in records if r.get("url") and r["url"] not in listed_urls]
    counts = Counter()
    if not unlisted:
        return [], counts
    if page_status(min(listed_urls), session, delay) != LIVE:
        counts[UNKNOWN] = len(unlisted)
        return [], counts

    withdrawn = []
    for record in unlisted:
        status = page_status(record["url"], session, delay)
        counts[status] += 1
        if status == WITHDRAWN:
            withdrawn.append(record)
    return withdrawn, counts


def settle_replaced_pdfs(records, existing_index, manifest_path):
    """Decide each record whose detail page now links a different PDF.

    Returns the addresses of the PDFs that have been replaced, to be forgotten.

    - The new PDF was read: the record has its text, and the old PDF goes.
    - The new PDF was fetched but is a scan nobody could read: the old text
      goes all the same. The tribunal replaced the file, so what was read from
      the old one is no longer the decision.
    - The new PDF could not be fetched, or the page links none: the record
      held is put back untouched, and the next run looks again. A page that
      has lost its link may only have changed its layout.
    """
    pending = [i for i, r in enumerate(records) if REPLACES_PDF in r]
    if not pending:
        return []
    fetched = set()
    if os.path.exists(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as f:
            fetched = {e.get("url") for e in json.load(f).get("pdfs", [])}

    replaced = []
    for i in pending:
        record = records[i]
        if record.get("full_text") or record.get("pdf_url") in fetched:
            replaced.append(record.pop(REPLACES_PDF))
            if not record.get("full_text"):
                record[TEXT_SUPERSEDED] = True
        else:
            records[i] = existing_index[record["url"]]
    return replaced


def forget_pdfs(pdf_urls, manifest_path, pdf_dir):
    """Take withdrawn or replaced PDFs out of the manifest and off the disk.

    The manifest is committed and keeps each PDF's text, so a decision removed
    from the dataset alone, or a PDF the tribunal has replaced, would still be
    published there.
    """
    pdf_urls = set(filter(None, pdf_urls))
    if pdf_urls and os.path.exists(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        entries = manifest.get("pdfs", [])
        kept = [e for e in entries if e.get("url") not in pdf_urls]
        if len(kept) != len(entries):
            manifest["pdfs"] = kept
            if "total_pdfs" in manifest.get("metadata", {}):
                manifest["metadata"]["total_pdfs"] = len(kept)
            save_manifest(manifest, manifest_path)
    for url in pdf_urls:
        saved = os.path.join(pdf_dir, pdf_filename_from_url(url))
        if os.path.exists(saved):
            os.remove(saved)


def save_decisions(records, output_path):
    """Atomic save of decisions file."""
    db = {
        "metadata": {
            "source": "Wales Residential Property Tribunal",
            "source_url": BASE_URL,
            "total_decisions": len(records),
            "extracted_at": datetime.now(timezone.utc).isoformat(),
            "description": (
                "Decisions from the Residential Property Tribunal Wales, "
                "covering rent assessment, leasehold valuation, and residential "
                "property matters. Sourced from residentialpropertytribunal.gov.wales."
            ),
        },
        "decisions": records,
    }
    tmp = output_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(db, f, indent=2, ensure_ascii=False)
    os.replace(tmp, output_path)


# --- Main ---

def main():
    parser = argparse.ArgumentParser(
        description="Scrape Wales Residential Property Tribunal decisions"
    )
    parser.add_argument(
        "--output", "-o",
        default=None,
        help="Output JSON file (default: data/wales_tribunal_decisions.json)",
    )
    parser.add_argument(
        "--skip-pdfs",
        action="store_true",
        help="Skip PDF download and text extraction (phases 1-2 only)",
    )
    parser.add_argument(
        "--sample",
        type=int,
        default=0,
        help="Only process N decisions (for testing)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=None,
        help="Override delay between requests (default: 1.0s list, 0.5s detail/PDF)",
    )
    parser.add_argument(
        "--allow-shrink",
        action="store_true",
        help="Permit writing fewer decisions than are already on disk "
             "(refused by default, to stop a partial crawl deleting data)",
    )
    parser.add_argument(
        "--max-withdrawn",
        type=int,
        default=MAX_WITHDRAWN,
        help="Stop without writing if the source reports more decisions than "
             f"this withdrawn in one run (default: {MAX_WITHDRAWN})",
    )
    parser.add_argument(
        "--recheck",
        type=int,
        default=RECHECK_PER_RUN,
        help="Read again the detail pages of this many decisions that already "
             "have text, those checked longest ago first, to catch a replaced "
             f"PDF (default: {RECHECK_PER_RUN})",
    )
    args = parser.parse_args()

    data_dir = os.path.join(SCRIPT_DIR, "..", "data")
    if args.output is None:
        args.output = os.path.join(data_dir, "wales_tribunal_decisions.json")

    pdf_dir = os.path.join(data_dir, "wales_pdfs")
    manifest_path = os.path.join(data_dir, "wales_pdf_manifest.json")

    list_delay = args.delay if args.delay is not None else LIST_PAGE_DELAY
    detail_delay = args.delay if args.delay is not None else DETAIL_DELAY

    print(f"Wales Residential Property Tribunal Scraper")
    print(f"Output: {args.output}")
    print(f"PDF dir: {pdf_dir}")
    print()

    # Load existing output for resumability.
    #
    # Keyed on url, not case_reference: combined references like
    # "RPT/0008/07/23 & RPT/0009/07/23" are split on "&" when the list page is
    # parsed, so two distinct decisions can share a reference and collide. The
    # url is BASE_URL + slug and is unique per decision.
    existing_index = {}
    existing_records = []
    if os.path.exists(args.output):
        print(f"Loading existing data from {args.output}...")
        with open(args.output, "r", encoding="utf-8") as f:
            existing_db = json.load(f)
        existing_records = existing_db.get("decisions", [])
        for r in existing_records:
            if r.get("url"):
                existing_index[r["url"]] = r
        print(f"  {len(existing_records)} existing decisions loaded")
        print()

    session = create_session()
    start_time = time.time()

    # Phase 1: List pages
    unread_pages = []
    list_entries = scrape_list_pages(session, list_delay, unread_pages)
    # Only a crawl that read every list page can say a decision has gone. One
    # that found nothing at all has more likely met a changed page layout.
    crawl_complete = bool(list_entries) and not unread_pages and not args.sample
    listed_urls = {BASE_URL + entry["slug"] for entry in list_entries}

    if args.sample > 0:
        list_entries = list_entries[:args.sample]
        print(f"\n  Sampling {args.sample} decisions for testing")

    # Phase 2: Detail pages. A --sample run is a smoke test and re-checks nothing.
    recheck = set() if args.sample else pick_for_recheck(existing_records, listed_urls,
                                                         args.recheck)
    records = scrape_detail_pages(list_entries, session, existing_index, detail_delay, recheck)

    # Phase 3: PDF download + text extraction
    if not args.skip_pdfs:
        process_pdfs(records, session, pdf_dir, manifest_path, args.output, detail_delay,
                     existing_records=existing_records)

    replaced_pdfs = settle_replaced_pdfs(records, existing_index, manifest_path)
    if replaced_pdfs:
        print(f"\n  {len(replaced_pdfs)} decision(s) had their PDF replaced at source "
              "and were read again")

    # Merge this run's records into whatever was already on disk.
    #
    # This crawl is not guaranteed to see every decision: --sample truncates the
    # list deliberately, and any list page that 404s or exhausts its retries
    # drops a whole fiscal year. Writing `records` directly would delete every
    # decision this run happened not to reach.
    merged = merge_records(existing_records, records)

    # A decision whose text was read in an earlier run keeps the fields that
    # were extracted then, however the extraction has changed since. Extract
    # them again from the stored text, as stage 3 does for England.
    for r in merged:
        if r.get("full_text"):
            apply_text_fields(r)

    # Decisions the tribunal has taken down leave with it. Counts only in the
    # log: it is public, and these are decisions somebody had removed.
    withdrawn = []
    if crawl_complete:
        withdrawn, answers = find_withdrawn(merged, listed_urls, session, detail_delay)
        if len(withdrawn) > args.max_withdrawn:
            print(f"\nERROR: the source reports {len(withdrawn)} decisions withdrawn in "
                  f"one run, more than the limit of {args.max_withdrawn}.")
            print("Nothing was written. If the withdrawals are real, run again "
                  "with a higher --max-withdrawn.")
            return 1
        if answers:
            print(f"\n  {sum(answers.values())} decision(s) are no longer on the list pages: "
                  f"{answers[WITHDRAWN]} withdrawn at source and removed, "
                  f"{answers[LIVE]} still published there and kept, "
                  f"{answers[UNKNOWN]} could not be checked and kept")
        gone = {id(r) for r in withdrawn}
        merged = [r for r in merged if id(r) not in gone]

    if len(merged) + len(withdrawn) < len(existing_records) and not args.allow_shrink:
        print(f"\nERROR: refusing to write {len(merged)} decisions over the "
              f"{len(existing_records)} already on disk.")
        print("Nothing was written. Re-run when the source site is reachable, "
              "or pass --allow-shrink if the removal is intended.")
        return 1

    save_decisions(merged, args.output)
    still_used = {r.get("pdf_url") for r in merged}
    forget_pdfs(({r.get("pdf_url") for r in withdrawn} | set(replaced_pdfs)) - still_used,
                manifest_path, pdf_dir)

    elapsed = time.time() - start_time
    missing_text = sum(1 for r in merged if r.get("pdf_url") and not r.get("full_text"))

    # Summary
    with_text = sum(1 for r in merged if r.get("full_text"))
    with_pdf = sum(1 for r in merged if r.get("pdf_url"))
    with_applicant = sum(1 for r in merged if r.get("applicant"))
    with_respondent = sum(1 for r in merged if r.get("respondent"))
    with_members = sum(1 for r in merged if r.get("tribunal_members"))
    with_outcome = sum(1 for r in merged if r.get("decision_outcome"))
    with_acts = sum(1 for r in merged if r.get("legal_acts_cited"))

    # Category breakdown
    categories = {}
    for r in merged:
        cat = r.get("category_label", "Unknown")
        categories[cat] = categories.get(cat, 0) + 1

    print(f"\n{'=' * 60}")
    print(f"WALES SCRAPE COMPLETE")
    print(f"{'=' * 60}")
    print(f"Total decisions: {len(merged)}")
    print(f"With PDF URL: {with_pdf}")
    print(f"With full_text: {with_text}")
    print(f"Time: {elapsed / 60:.1f} minutes")
    print(f"\nBy category:")
    for cat, count in sorted(categories.items(), key=lambda x: -x[1]):
        print(f"  {cat}: {count}")
    print(f"\nField coverage:")
    print(f"  applicant: {with_applicant}")
    print(f"  respondent: {with_respondent}")
    print(f"  tribunal_members: {with_members}")
    print(f"  decision_outcome: {with_outcome}")
    print(f"  legal_acts_cited: {with_acts}")
    print(f"\nOutput: {args.output}")

    if pdf_phase_skipped:
        print(f"\nERROR: PDF extraction did not run. {missing_text} decision(s) have a "
              f"PDF but no text, and will not appear in full-text search.")
        return 1


if __name__ == "__main__":
    sys.exit(main() or 0)
