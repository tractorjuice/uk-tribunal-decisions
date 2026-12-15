#!/usr/bin/env python3
"""
Download and extract text from PDFs for tribunal decisions missing full_text.

By default, targets only the ~163 decisions that have PDF attachments but no
full_text from the GOV.UK Content API. Use --all to download all PDFs.

Dependencies: pdfplumber (pip install pdfplumber)

Usage:
    # Fetch PDFs for decisions missing full_text
    python3 fetch_pdfs.py [--input FILE] [--output FILE]

    # Test on a small sample first
    python3 fetch_pdfs.py --sample 10

    # Fetch ALL PDFs (3-9GB, ~2 hours)
    python3 fetch_pdfs.py --all

    # Resume after interruption (reads manifest)
    python3 fetch_pdfs.py
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from threading import Lock

try:
    import pdfplumber
except ImportError:
    print("Error: pdfplumber is required. Install it with: pip install pdfplumber")
    sys.exit(1)

import requests

MAX_RETRIES = 3
RETRY_DELAY = 2
REQUEST_DELAY = 0.25  # Seconds between downloads per thread
SAVE_EVERY = 25  # Save manifest every N PDFs
OCR_THRESHOLD = 100  # Characters below which PDF is flagged as ocr_required

progress_lock = Lock()
save_lock = Lock()
stats = {"downloaded": 0, "extracted": 0, "errors": 0, "skipped": 0, "ocr_required": 0}


def download_pdf(url, dest_path, session):
    """Download a PDF file from a URL."""
    for attempt in range(MAX_RETRIES):
        try:
            resp = session.get(url, timeout=60, stream=True)
            if resp.status_code == 404:
                return False
            if resp.status_code == 429:
                wait = RETRY_DELAY * (attempt + 2) * 3
                time.sleep(wait)
                continue
            resp.raise_for_status()

            expected = resp.headers.get("Content-Length")
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            # Download to a temp path and rename, so an interrupted transfer
            # never leaves a half-file that later runs mistake for a complete
            # (but unreadable, "needs OCR") download.
            tmp_path = dest_path + ".part"
            written = 0
            with open(tmp_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=8192):
                    f.write(chunk)
                    written += len(chunk)
            if expected and written != int(expected):
                print(f"    Truncated download ({written} of {expected} bytes): {url}")
                os.unlink(tmp_path)
                if attempt < MAX_RETRIES - 1:
                    time.sleep(RETRY_DELAY * (attempt + 1))
                    continue
                return False
            os.replace(tmp_path, dest_path)
            return True
        except (requests.RequestException, OSError) as e:
            # OSError too: at 3-9 GB of PDFs, a full disk is a realistic failure
            # and used to propagate out of main() and kill the whole run.
            print(f"    Download failed ({e.__class__.__name__}): {url}")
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
        full_text = "\n\n".join(text_parts)
        return full_text, page_count
    except Exception as e:
        # Encrypted, corrupt and truncated PDFs all land here. Saying so beats
        # reporting every one of them as a scanned document needing OCR.
        print(f"    PDF text extraction failed ({e.__class__.__name__}): "
              f"{os.path.basename(pdf_path)}")
        return "", 0


def pdf_filename_from_url(url):
    """The file name a PDF is saved under: unique to its whole address.

    The name used to be the last part of the address, with a numeric id in
    front when the address had one. GOV.UK attachments are now served from
    /media/<24 hex characters>/<name>, which has no numeric part, so every PDF
    was saved under its bare name and 101 different decisions shared
    `Decision.pdf`. A hash of the address cannot collide that way. The name is
    kept after it, cut down to safe characters, so the folder stays readable.
    """
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", url.rstrip("/").rsplit("/", 1)[-1])
    return f"{digest}_{name[-120:] or 'unknown.pdf'}"


def index_manifest(entries):
    """One manifest entry per PDF address, without `local_path`.

    `local_path` was the absolute path on whichever machine ran the fetcher.
    It was wrong everywhere else, so the saved files were never found again,
    and where it was right it pointed at a name several PDFs shared. Where a
    PDF is saved is now worked out from its address every time.
    """
    index = {}
    for entry in entries:
        if entry.get("url"):
            index[entry["url"]] = {k: v for k, v in entry.items() if k != "local_path"}
    return index


def process_decision(decision, pdf_dir, session, manifest, manifest_index):
    """Download PDFs and extract text for a single decision."""
    pdf_urls = decision.get("pdf_urls", [])
    if not pdf_urls:
        return None

    case_ref = decision.get("case_reference", "unknown")
    gov_uk_path = decision.get("gov_uk_path", "")

    all_text = []
    pdf_entries = []

    for url in pdf_urls:
        filename = pdf_filename_from_url(url)
        dest = os.path.join(pdf_dir, filename)

        entry = manifest_index.get(url)

        # A scan has no text layer and this script has no OCR, so downloading
        # it again finds nothing again. Without this, a runner that starts
        # with an empty data/pdfs/ fetched every known scan each week.
        if entry and entry.get("ocr_required"):
            pdf_entries.append(entry)
            with progress_lock:
                stats["skipped"] += 1
            continue

        # Already downloaded. The manifest records what was downloaded, not the
        # text — the text belongs in the decision record, and storing both put
        # 12 MB of exact duplicates into version control. `dest` comes from the
        # address, so the file found there can only be this PDF.
        if entry and not entry.get("error") and os.path.exists(dest):
            text, _ = extract_text_from_pdf(dest)
            if text.strip():
                all_text.append(text)
            pdf_entries.append(entry)
            with progress_lock:
                stats["skipped"] += 1
            continue

        time.sleep(REQUEST_DELAY)

        success = download_pdf(url, dest, session)
        if not success:
            with progress_lock:
                stats["errors"] += 1
            pdf_entries.append({"url": url, "error": True})
            continue

        with progress_lock:
            stats["downloaded"] += 1

        # Extract text
        text, page_count = extract_text_from_pdf(dest)
        ocr_needed = len(text.strip()) < OCR_THRESHOLD

        if ocr_needed:
            with progress_lock:
                stats["ocr_required"] += 1

        if text.strip():
            all_text.append(text)
            with progress_lock:
                stats["extracted"] += 1

        entry = {
            "url": url,
            "filename": filename,
            "case_reference": case_ref,
            "gov_uk_path": gov_uk_path,
            "page_count": page_count,
            "char_count": len(text),
            "ocr_required": ocr_needed,
            "downloaded_at": datetime.now(timezone.utc).isoformat(),
        }
        pdf_entries.append(entry)

    combined_text = "\n\n".join(all_text) if all_text else ""
    return {
        "combined_text": combined_text,
        "pdf_entries": pdf_entries,
    }


def save_manifest(manifest, manifest_path):
    """Save PDF manifest to disk."""
    with save_lock:
        tmp_path = manifest_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, manifest_path)


def main():
    parser = argparse.ArgumentParser(
        description="Download and extract text from tribunal decision PDFs"
    )
    parser.add_argument(
        "--input", "-i",
        default=None,
        help="Input JSON file (default: data/tribunal_decisions_full.json)",
    )
    parser.add_argument(
        "--output", "-o",
        default=None,
        help="Output JSON file (default: same as input)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Download ALL PDFs, not just those missing full_text",
    )
    parser.add_argument(
        "--sample",
        type=int,
        default=0,
        help="Only process N decisions (for testing)",
    )

    args = parser.parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    data_dir = os.path.join(script_dir, "..", "data")
    if args.input is None:
        args.input = os.path.join(data_dir, "tribunal_decisions_full.json")
    if args.output is None:
        args.output = args.input

    pdf_dir = os.path.join(data_dir, "pdfs")
    manifest_path = os.path.join(data_dir, "pdf_manifest.json")

    print(f"Loading {args.input}...")
    with open(args.input, "r", encoding="utf-8") as f:
        db = json.load(f)

    decisions = db["decisions"]
    total = len(decisions)

    # Load existing manifest
    manifest = {"pdfs": [], "metadata": {}}
    if os.path.exists(manifest_path):
        print(f"Loading existing manifest from {manifest_path}...")
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
    manifest_index = index_manifest(manifest.get("pdfs", []))  # url -> entry
    manifest["pdfs"] = list(manifest_index.values())

    # Select decisions to process
    if args.all:
        targets = [d for d in decisions if d.get("pdf_urls")]
        mode = "ALL decisions with PDFs"
    else:
        targets = [d for d in decisions if d.get("pdf_urls") and not d.get("full_text")]
        mode = "decisions missing full_text"

    if args.sample > 0:
        targets = targets[:args.sample]
        mode += f" (sample of {args.sample})"

    total_pdfs = sum(len(d.get("pdf_urls", [])) for d in targets)

    print(f"Total decisions: {total:,}")
    print(f"Target: {len(targets):,} {mode}")
    print(f"Total PDFs to process: {total_pdfs:,}")
    print(f"PDF directory: {pdf_dir}")
    print()

    if not targets:
        print("No decisions to process!")
        return

    session = requests.Session()
    session.headers.update({
        "User-Agent": "GrantleyGardens-TribunalResearch/1.0 (legal research)",
    })

    os.makedirs(pdf_dir, exist_ok=True)
    for key in stats:
        stats[key] = 0
    start_time = time.time()
    batch_count = 0

    # Process sequentially to maintain simple manifest updates
    # (PDFs within each decision are downloaded sequentially anyway)
    for i, decision in enumerate(targets):
        result = process_decision(decision, pdf_dir, session, manifest, manifest_index)
        if result is None:
            continue

        # Update manifest. Replace in place when the URL is already known —
        # data/pdfs/ is gitignored, so a fresh clone re-downloads and re-extracts
        # every PDF, and those refreshed results were previously thrown away.
        for entry in result["pdf_entries"]:
            url = entry.get("url")
            if not url:
                continue
            existing = manifest_index.get(url)
            if existing is None:
                manifest["pdfs"].append(entry)
                manifest_index[url] = entry
            elif existing is not entry:
                existing.clear()
                existing.update(entry)

        # Fill in full_text if decision was missing it
        if not decision.get("full_text") and result["combined_text"]:
            decision["full_text"] = result["combined_text"]
            decision["text_source"] = "pdf"

        batch_count += 1

        if batch_count % 10 == 0:
            elapsed = time.time() - start_time
            rate = batch_count / elapsed if elapsed > 0 else 0
            remaining = len(targets) - batch_count
            eta_secs = remaining / rate if rate > 0 else 0
            eta_mins = eta_secs / 60
            print(
                f"  Progress: {batch_count:,}/{len(targets):,} "
                f"({batch_count / len(targets) * 100:.1f}%) | "
                f"Rate: {rate:.1f}/sec | "
                f"ETA: {eta_mins:.0f}min | "
                f"Downloaded: {stats['downloaded']} | "
                f"Errors: {stats['errors']}"
            )

        # Save periodically
        if batch_count % SAVE_EVERY == 0:
            save_manifest(manifest, manifest_path)
            tmp_path = args.output + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(db, f, indent=2, ensure_ascii=False)
            os.replace(tmp_path, args.output)
            print(f"  [Saved manifest and decisions at {batch_count:,}]")

    # Final saves
    manifest["metadata"] = {
        "last_run": datetime.now(timezone.utc).isoformat(),
        "total_pdfs": len(manifest["pdfs"]),
        "mode": "all" if args.all else "missing_text",
    }
    save_manifest(manifest, manifest_path)

    # Save updated decisions
    print(f"\nSaving decisions to {args.output}...")
    tmp_path = args.output + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(db, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, args.output)

    elapsed = time.time() - start_time

    print(f"\n{'=' * 60}")
    print(f"PDF FETCH COMPLETE")
    print(f"{'=' * 60}")
    print(f"Decisions processed: {batch_count:,}")
    print(f"PDFs downloaded: {stats['downloaded']:,}")
    print(f"Text extracted: {stats['extracted']:,}")
    print(f"Skipped (already had): {stats['skipped']:,}")
    print(f"Errors: {stats['errors']:,}")
    print(f"OCR required (low text): {stats['ocr_required']:,}")
    print(f"Time: {elapsed / 60:.1f} minutes")
    print(f"Manifest: {manifest_path}")

    # Updated coverage
    with_text = sum(1 for d in decisions if d.get("full_text"))
    from_pdf = sum(1 for d in decisions if d.get("text_source") == "pdf")
    print(f"\nDecisions with full_text: {with_text:,}/{total:,}")
    print(f"Text from PDF extraction: {from_pdf:,}")

    # What this run could not read, and why. These decisions are missing from
    # full-text search, which nothing else reports.
    without_text = [d for d in targets if not d.get("full_text")]
    reasons = {"need OCR": 0, "download failed": 0, "no text found": 0}
    for d in without_text:
        entries = [manifest_index.get(url, {}) for url in d.get("pdf_urls", [])]
        if any(e.get("error") for e in entries):
            reasons["download failed"] += 1
        elif any(e.get("ocr_required") for e in entries):
            reasons["need OCR"] += 1
        else:
            reasons["no text found"] += 1
    print(f"Decisions with a PDF and still no text: {len(without_text):,}")
    for reason, count in reasons.items():
        if count:
            print(f"  {reason}: {count:,}")


if __name__ == "__main__":
    main()
