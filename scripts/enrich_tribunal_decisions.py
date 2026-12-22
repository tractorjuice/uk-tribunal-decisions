#!/usr/bin/env python3
"""
Enrich tribunal decisions database with full decision text and PDF attachment URLs.

Reads the existing tribunal_decisions.json, fetches the GOV.UK content API for
each decision to extract:
  - Full decision text (hidden_indexable_content)
  - PDF attachment URLs and metadata
  - Content UUID
  - The type of application, parsed from the text

Applicant and respondent are read from the text by extract_structured_fields.py,
which must run after this.

Saves progress incrementally to avoid data loss on interruption.

Usage:
    python3 enrich_tribunal_decisions.py [--input FILE] [--output FILE] [--concurrency N]
"""

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from threading import Lock

import requests

CONTENT_API = "https://www.gov.uk/api/content"
MAX_RETRIES = 3
RETRY_DELAY = 2
MAX_RATE_LIMIT_WAITS = 8  # 429s do not consume MAX_RETRIES; bound them separately
SAVE_EVERY = 100  # Save progress every N decisions
REQUEST_DELAY = 0.15  # Seconds between requests per thread

# What GOV.UK serves at the address of a decision that has left the index.
WITHDRAWN = "withdrawn"  # nothing, or the notice left where a page used to be
LIVE = "live"            # the decision itself
UNKNOWN = "unknown"      # no answer about this address

DECISION_DOCUMENT_TYPE = "residential_property_tribunal_decision"
# What the Content API returns for an address whose page was taken away. A
# redirect counts: wherever it leads, the decision is no longer at this address,
# and a decision it leads to has an index entry of its own.
TOMBSTONE_DOCUMENT_TYPES = {"gone", "redirect"}

# GOV.UK withdraws a decision or two in a busy month. More than this in one run
# is likelier to be a fault there or here than a real clear-out.
MAX_WITHDRAWN = 50


progress_lock = Lock()
save_lock = Lock()
stats = {"fetched": 0, "errors": 0, "skipped": 0}
ENRICHMENT_FIELDS = {
    "content_id",
    "full_text",
    "attachments",
    "pdf_urls",
    "applicant",
    "respondent",
    "application_type",
    "tribunal_members",
    "presiding_judge",
    "decision_outcome",
    "financial_amounts",
    "hearing_date",
    "legal_acts_cited",
    "text_source",
    "_enrichment_error",
}

# Set on a record whose source has changed since its text was fetched, and
# cleared when a fetch succeeds. It is saved with the record, so a fetch that
# fails, or is held back by --max-refresh, is tried again at the next run.
REFRESH_FLAG = "_refresh_from_source"

# Fields the raw index also carries, but which extract_structured_fields.py
# repairs afterwards: it fixes typo'd years (3034 -> 2034), backfills region
# codes from the case reference, and recovers missing references from the text.
#
# Without this, re-running enrichment restored the raw index values and silently
# undid every one of those repairs — several thousand of them — leaving the fix
# to survive only if stage 3 happened to be re-run afterwards.
#
# A repaired value wins only when it is non-empty, so a newly-populated upstream
# value is still picked up. It gives way when GOV.UK has changed the decision,
# and a reference gives way when it is not one at all: see merge_latest_index().
REPAIRED_FIELDS = {
    "decision_date",
    "region_code",
    "case_reference",
}

# What a case reference held from an earlier run has to look like to beat the
# one the index gives: a regional office's ("LON/00AB/LSC/2026/0001") or the
# Lands Chamber's ("LC-2023-000710"). An older title parser took whatever
# followed the last colon of a title, so about 200 decisions held an address, a
# note or a mistyped reference. Those must not outlive the parser.
A_REFERENCE = re.compile(r"(?:[A-Z]{2,4}/\S|LC-\d{4}-\d)")


# For some decisions published as a PDF, GOV.UK holds a line or two where the
# text should be: the title, a file name, the heading of the first page. Taken
# as the decision's text it kept the PDF from ever being read, and when a
# refresh brought one for a decision whose PDF had been read, it replaced that
# text. 17 decisions lost their text that way in one run. The stubs met were
# 12 to 435 characters long.
#
# Length says no more than that. A decision of one page is 800 to 1,000
# characters, and so is the first page of a longer one, which is all GOV.UK
# holds for some: of 18 texts that long beside a PDF, 8 were the whole
# decision and 8 its first page. Telling those apart means reading the PDF,
# which nothing here does for a decision that has text.
STUB_LENGTH = 500


def is_stub(text: str, pdf_urls: list) -> bool:
    """Whether what GOV.UK holds as a decision's text only stands in for its PDF.

    With no PDF to read there is nothing better, and the text is kept
    whatever its length.
    """
    return bool(pdf_urls) and len((text or "").strip()) < STUB_LENGTH


def lacks_text(decision: dict) -> bool:
    """Whether a record has still to be given its text.

    True of one that holds a stub an earlier run took as text. Text read from
    the PDF is the PDF's own, however short.
    """
    text = decision.get("full_text")
    if not text:
        return True
    return not decision.get("text_source") and is_stub(text, decision.get("pdf_urls"))


def worth_keeping(field: str, held: str) -> bool:
    """Whether a value held may stand against one the index gives."""
    return field != "case_reference" or bool(A_REFERENCE.match(held))


def decision_key(decision: dict) -> str:
    """Stable key for matching index records to previously enriched records."""
    return decision.get("gov_uk_path") or decision.get("url") or decision.get("case_reference", "")


def merge_latest_index(input_db: dict, existing_db: dict) -> tuple[dict, int, int]:
    """Use the latest index as the record set while preserving enrichment fields."""
    existing_by_key = {
        decision_key(decision): decision
        for decision in existing_db.get("decisions", [])
        if decision_key(decision)
    }

    merged_decisions = []
    reused = 0
    added = 0
    seen_keys = set()

    for decision in input_db["decisions"]:
        key = decision_key(decision)
        seen_keys.add(key)
        existing = existing_by_key.get(key)
        if existing:
            merged = decision.copy()
            for field in ENRICHMENT_FIELDS:
                if field in existing:
                    merged[field] = existing[field]
            # `updated_at` is when GOV.UK last changed the decision. A record
            # with text used never to be fetched again, so a correction or a
            # redaction made after the first fetch never arrived. A record
            # fetched before the index carried the time counts as changed:
            # nothing says its text is current.
            changed = bool(decision.get("updated_at")) and (
                existing.get("updated_at") != decision["updated_at"])
            if changed or existing.get(REFRESH_FLAG):
                merged[REFRESH_FLAG] = True
            # A repaired value used to win for good, so a date or reference
            # corrected by GOV.UK never replaced the one first seen. When the
            # source has changed, a value the index gives stands, and stage 3
            # repairs it afresh. Where the index gives none, the value held is
            # kept: it may be one stage 3 recovered and cannot recover again.
            for field in REPAIRED_FIELDS:
                held = existing.get(field)
                if not held:
                    continue
                if decision.get(field) and (changed or not worth_keeping(field, held)):
                    continue
                merged[field] = held
            merged_decisions.append(merged)
            reused += 1
        else:
            merged_decisions.append(decision)
            added += 1

    # Records that were enriched before but are no longer in the index. Upstream
    # may have withdrawn them, or the crawl may have fallen short. Dropping them
    # here would discard their full_text for good on the strength of a crawl
    # alone, so they are marked, and drop_withdrawn() asks GOV.UK about each.
    retired = [
        existing_by_key[key]
        for key in existing_by_key
        if key not in seen_keys
    ]
    for decision in retired:
        decision["_retired_from_index"] = True
        merged_decisions.append(decision)

    input_db["decisions"] = merged_decisions
    input_db.setdefault("metadata", {})
    input_db["metadata"]["previous_enriched_records_reused"] = reused
    input_db["metadata"]["new_records_for_enrichment"] = added
    input_db["metadata"]["retired_from_index"] = len(retired)
    return input_db, reused, added


def source_status(gov_uk_path: str, session: requests.Session) -> str:
    """What GOV.UK now serves at the address of a decision missing from the index.

    WITHDRAWN needs an answer about this address: a 404, a 410, or the "gone"
    or "redirect" document left where a page used to be. A server error, an
    HTTP redirect or a page that is not JSON says nothing about the decision,
    so it is UNKNOWN and the record is kept for the next run to ask again.
    """
    url = CONTENT_API + gov_uk_path
    for attempt in range(MAX_RETRIES):
        time.sleep(REQUEST_DELAY)
        try:
            resp = session.get(url, timeout=30, allow_redirects=False)
            if resp.status_code in (404, 410):
                return WITHDRAWN
            if 300 <= resp.status_code < 400:
                return UNKNOWN
            if resp.status_code == 200:
                document = resp.json()
                document_type = document.get("document_type") if isinstance(document, dict) else None
                if document_type in TOMBSTONE_DOCUMENT_TYPES:
                    return WITHDRAWN
                return LIVE if document_type == DECISION_DOCUMENT_TYPE else UNKNOWN
        except (requests.RequestException, ValueError):
            pass
        if attempt < MAX_RETRIES - 1:
            time.sleep(RETRY_DELAY * (attempt + 1))
    return UNKNOWN


def drop_withdrawn(db: dict, status_of, limit: int = MAX_WITHDRAWN) -> Counter:
    """Remove the records GOV.UK has withdrawn, and keep the others it no longer lists.

    `status_of` takes a gov_uk_path and returns WITHDRAWN, LIVE or UNKNOWN.
    Only records marked `_retired_from_index` are asked about. A record goes
    only when the index has dropped it and GOV.UK confirms it is withdrawn, so
    a short crawl or an outage removes nothing.

    PRIVACY.md promises that a decision removed at source is removed here.
    Until this ran, such records were marked and published all the same.

    Prints counts only. The run log of a public repository is public, and
    these are the decisions somebody had taken down.
    """
    decisions = db["decisions"]
    statuses = {}
    for position, decision in enumerate(decisions):
        if decision.get("_retired_from_index"):
            path = decision.get("gov_uk_path", "")
            statuses[position] = status_of(path) if path else UNKNOWN

    counts = Counter(statuses.values())
    if counts[WITHDRAWN] > limit:
        raise SystemExit(
            f"GOV.UK reports {counts[WITHDRAWN]} decisions withdrawn in one run, more "
            f"than the limit of {limit}. Nothing was removed or saved. If the "
            "withdrawals are real, run again with a higher --max-withdrawn."
        )

    db["decisions"] = [d for position, d in enumerate(decisions)
                       if statuses.get(position) != WITHDRAWN]
    db.setdefault("metadata", {})
    # Read by full_dataset_store.py: a dataset this much smaller is expected,
    # and the copies that still hold these records have to go.
    db["metadata"]["withdrawn_at_source"] = counts[WITHDRAWN]
    db["metadata"]["retired_from_index"] = counts[LIVE] + counts[UNKNOWN]

    if statuses:
        print(f"  {len(statuses)} previously enriched record(s) are no longer in the index: "
              f"{counts[WITHDRAWN]} withdrawn at source and removed, "
              f"{counts[LIVE]} still published there and kept, "
              f"{counts[UNKNOWN]} could not be checked and kept")
    return counts


def fetch_decision_detail(gov_uk_path: str, session: requests.Session) -> dict | None:
    """Fetch full decision details from the GOV.UK content API."""
    url = CONTENT_API + gov_uk_path

    attempt = 0
    rate_limit_waits = 0
    while attempt < MAX_RETRIES:
        try:
            resp = session.get(url, timeout=30)
            if resp.status_code == 404:
                return None
            if resp.status_code == 429:
                # Being rate limited is not a failure of this request, so it
                # does not spend an attempt. Honour Retry-After when given.
                if rate_limit_waits >= MAX_RATE_LIMIT_WAITS:
                    print(f"    Giving up after {rate_limit_waits} rate-limit waits: {url}")
                    return None
                retry_after = resp.headers.get("Retry-After")
                try:
                    wait = int(retry_after) if retry_after else RETRY_DELAY * (rate_limit_waits + 2) * 3
                except ValueError:
                    wait = RETRY_DELAY * (rate_limit_waits + 2) * 3
                rate_limit_waits += 1
                time.sleep(min(wait, 300))
                continue
            if 400 <= resp.status_code < 500:
                # Permanent client errors (403, 410) will not improve on retry.
                print(f"    HTTP {resp.status_code}: {url}")
                return None
            resp.raise_for_status()
            return resp.json()
        except (requests.RequestException, json.JSONDecodeError) as e:
            attempt += 1
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_DELAY * attempt)
            else:
                print(f"    Failed after {MAX_RETRIES} attempts: {url}: {e}")
                return None
    return None


def extract_attachments(details: dict) -> list:
    """Extract PDF attachment info from the details object."""
    attachments = details.get("details", {}).get("attachments", [])
    result = []
    for att in attachments:
        result.append({
            "title": att.get("title", ""),
            "url": att.get("url", ""),
            "content_type": att.get("content_type", ""),
            "content_id": att.get("content_id", ""),
        })
    return result


def extract_application_type(text: str):
    """The type of application named in the decision text, or None.

    This used to read applicant and respondent too, with patterns looser than
    stage 3's that took any text after the word "Applicant". Stage 3 now
    recomputes both on every run, so they are left to it.
    """
    type_match = re.search(
        r'Type of (?:Application|application)\s*:?\s*(.+?)(?:\n|Tribunal|Date)',
        text, re.IGNORECASE
    )
    if type_match:
        app_type = type_match.group(1).strip()
        app_type = re.sub(r'\s+', ' ', app_type)
        if len(app_type) < 200:
            return app_type
    return None


def is_pdf_attachment(att: dict) -> bool:
    """Whether an attachment is actually a PDF.

    GOV.UK decisions also carry .doc, .xlsx and .csv attachments. Feeding those
    to the PDF fetcher makes pdfplumber fail on every one and report them as
    scanned documents needing OCR.
    """
    if att.get("content_type") == "application/pdf":
        return True
    return att.get("url", "").lower().split("?")[0].endswith(".pdf")


def process_decision(path: str, session: requests.Session) -> dict:
    """Fetch a single decision and return the fields to apply to it.

    Returns only new field values — it does not touch the shared decision dict.
    Workers used to mutate those dicts in place while the main thread was
    serialising the same structure to disk, which can abort a save (and the run)
    with "dictionary changed size during iteration".
    """
    time.sleep(REQUEST_DELAY)

    detail = fetch_decision_detail(path, session)
    if detail is None:
        return {"_status": "error", "_enrichment_error": True}

    details_obj = detail.get("details", {})
    metadata = details_obj.get("metadata", {})

    attachments = extract_attachments(detail)
    pdf_urls = [a["url"] for a in attachments if a["url"] and is_pdf_attachment(a)]
    full_text = metadata.get("hidden_indexable_content", "") or ""
    if is_stub(full_text, pdf_urls):
        full_text = ""  # left for fetch_pdfs.py to read from the PDF

    fields = {
        "_status": "fetched",
        "content_id": detail.get("content_id", ""),
        "full_text": full_text,
        "attachments": attachments,
        "pdf_urls": pdf_urls,
    }

    application_type = extract_application_type(full_text) if full_text else None
    if application_type:
        fields["application_type"] = application_type

    return fields


def apply_refresh(decision: dict, fetched: dict | None) -> str:
    """Bring a record that already has text up to date with a fresh answer.

    `fetched` is what process_decision() returned, or None if the fetch failed.
    Returns what happened, for the run's summary.

    - A failed fetch changes nothing and leaves the mark, so it is tried again.
    - Text in the answer replaces the text held.
    - No text in the answer is normal for a decision published only as a PDF,
      and process_decision() gives none where GOV.UK holds only a stub.
      Its text was read from the PDF and is kept while the PDF is the same.
      If the attachments have changed, the text held came from a file that
      has been replaced: it is dropped, and fetch_pdfs.py reads the new one.
    """
    if fetched is None:
        return "failed"

    new_text = fetched.get("full_text") or ""
    new_pdfs = fetched.get("pdf_urls") or []
    replaced = sorted(decision.get("pdf_urls") or []) != sorted(new_pdfs)

    decision["attachments"] = fetched.get("attachments") or []
    decision["pdf_urls"] = new_pdfs
    if fetched.get("content_id"):
        decision["content_id"] = fetched["content_id"]
    decision.pop(REFRESH_FLAG, None)
    decision.pop("_enrichment_error", None)

    if new_text:
        outcome = "unchanged" if new_text == decision.get("full_text") else "text changed"
        decision["full_text"] = new_text
        decision.pop("text_source", None)
        if fetched.get("application_type"):
            decision["application_type"] = fetched["application_type"]
        else:
            decision.pop("application_type", None)
        return outcome
    if replaced:
        decision["full_text"] = ""
        decision.pop("text_source", None)
        return "attachment replaced"
    return "unchanged"


def save_progress(db: dict, output_path: str):
    """Save current state to disk."""
    with save_lock:
        tmp_path = output_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(db, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, output_path)


def main():
    parser = argparse.ArgumentParser(
        description="Enrich tribunal decisions with full text and PDFs"
    )
    parser.add_argument(
        "--input", "-i",
        default=None,
        help="Input JSON file (default: tribunal_decisions.json in script dir)",
    )
    parser.add_argument(
        "--output", "-o",
        default=None,
        help="Output JSON file (default: tribunal_decisions_full.json in script dir)",
    )
    parser.add_argument(
        "--concurrency", "-c",
        type=int,
        default=4,
        help="Number of concurrent requests (default: 4)",
    )
    parser.add_argument(
        "--max-withdrawn",
        type=int,
        default=MAX_WITHDRAWN,
        help="Stop without saving if GOV.UK reports more decisions than this "
             f"withdrawn in one run (default: {MAX_WITHDRAWN})",
    )
    parser.add_argument(
        "--max-refresh",
        type=int,
        default=None,
        help="Fetch again at most this many decisions that GOV.UK has changed "
             "since their text was fetched; the rest wait for the next run "
             "(default: no limit)",
    )
    args = parser.parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    data_dir = os.path.join(script_dir, "..", "data")
    if args.input is None:
        args.input = os.path.join(data_dir, "tribunal_decisions.json")
    if args.output is None:
        args.output = os.path.join(data_dir, "tribunal_decisions_full.json")

    session = requests.Session()
    session.headers.update({
        "User-Agent": "GrantleyGardens-TribunalResearch/1.0 (legal research)",
        "Accept": "application/json",
    })
    withdrawn = 0

    # Load existing data - prefer output file if it exists (for resume), but merge
    # it with the latest input index so newly published decisions are not skipped.
    if os.path.exists(args.output):
        print(f"Resuming from {args.output}...")
        with open(args.output, "r", encoding="utf-8") as f:
            existing_db = json.load(f)
        print(f"Loading latest index from {args.input}...")
        with open(args.input, "r", encoding="utf-8") as f:
            input_db = json.load(f)
        db, reused, added = merge_latest_index(input_db, existing_db)
        print(f"Reused enriched records: {reused:,}")
        print(f"New records to enrich: {added:,}")
        withdrawn = drop_withdrawn(
            db, lambda path: source_status(path, session), args.max_withdrawn
        )[WITHDRAWN]
    else:
        print(f"Loading from {args.input}...")
        with open(args.input, "r", encoding="utf-8") as f:
            db = json.load(f)

    decisions = db["decisions"]
    total = len(decisions)

    # What to fetch: every decision with no text or only a stub of it, and
    # those GOV.UK has changed since their text was fetched, up to
    # --max-refresh of them.
    queue = []
    to_refresh = held_back = 0
    for idx, decision in enumerate(decisions):
        if not decision.get("gov_uk_path", ""):
            continue
        if lacks_text(decision):
            queue.append(idx)
        elif decision.get(REFRESH_FLAG):
            if args.max_refresh is None or to_refresh < args.max_refresh:
                queue.append(idx)
                to_refresh += 1
            else:
                held_back += 1

    already_done = sum(1 for d in decisions if not lacks_text(d))
    remaining = len(queue)
    print(f"Total decisions: {total:,}")
    print(f"Already enriched: {already_done:,}")
    print(f"Changed at source, to fetch again: {to_refresh:,}"
          + (f" ({held_back:,} more left for a later run)" if held_back else ""))
    print(f"Remaining: {remaining:,}")
    print(f"Concurrency: {args.concurrency} threads")
    print(f"Output: {args.output}")
    print()

    db.setdefault("metadata", {})

    if remaining == 0:
        print("All decisions already enriched!")
        if withdrawn:
            # Nothing to fetch is no reason to leave withdrawn records on disk.
            save_progress(db, args.output)
        return

    start_time = time.time()
    batch_count = 0
    refreshed = Counter()

    interrupted = False
    executor = ThreadPoolExecutor(max_workers=args.concurrency)
    try:
        futures = {}
        for idx in queue:
            future = executor.submit(process_decision, decisions[idx]["gov_uk_path"], session)
            futures[future] = idx

        for future in as_completed(futures):
            idx = futures[future]
            # Only the main thread writes to `decisions`, so a save can never
            # race a worker.
            try:
                fields = future.result()
                status = fields.pop("_status", "fetched")
                if decisions[idx].get(REFRESH_FLAG) and not lacks_text(decisions[idx]):
                    # It has text already. An answer replaces it; a failure
                    # must not, and must not mark it as an error either.
                    outcome = apply_refresh(decisions[idx], fields if status == "fetched" else None)
                    refreshed[outcome] += 1
                else:
                    decisions[idx].update(fields)
                    if status == "fetched":
                        decisions[idx].pop(REFRESH_FLAG, None)
                stats["fetched" if status == "fetched" else "errors"] += 1
            except Exception as e:
                print(f"  Exception processing decision {idx}: {e}")
                stats["errors"] += 1

            batch_count += 1

            if batch_count % 25 == 0:
                elapsed = time.time() - start_time
                rate = batch_count / elapsed if elapsed > 0 else 0
                eta_secs = (remaining - batch_count) / rate if rate > 0 else 0
                eta_mins = eta_secs / 60
                print(
                    f"  Progress: {batch_count:,}/{remaining:,} "
                    f"({batch_count/remaining*100:.1f}%) | "
                    f"Rate: {rate:.1f}/sec | "
                    f"ETA: {eta_mins:.0f}min | "
                    f"Errors: {stats['errors']}"
                )

            # Save progress periodically
            if batch_count % SAVE_EVERY == 0:
                db["metadata"]["last_enrichment_save"] = datetime.now(timezone.utc).isoformat()
                db["metadata"]["enrichment_progress"] = f"{batch_count}/{remaining}"
                save_progress(db, args.output)
                print(f"  [Saved progress at {batch_count:,}]")

    except KeyboardInterrupt:
        # Without cancel_futures every queued request still runs before the
        # interrupt propagates — hours of it — so users reach for kill -9 and
        # lose everything since the last checkpoint.
        interrupted = True
        print("\nInterrupted — cancelling queued requests and saving progress...")
    finally:
        executor.shutdown(wait=True, cancel_futures=True)

    # Final save
    db["metadata"]["last_enrichment_save"] = datetime.now(timezone.utc).isoformat()
    if interrupted:
        db["metadata"]["enrichment_progress"] = f"{batch_count}/{remaining}"
        db["metadata"]["enrichment_complete"] = False
    else:
        db["metadata"]["enriched_at"] = datetime.now(timezone.utc).isoformat()
        db["metadata"]["enrichment_complete"] = True
        db["metadata"].pop("enrichment_progress", None)
        db["metadata"].pop("last_enrichment_save", None)
    save_progress(db, args.output)

    if interrupted:
        print(f"Saved {batch_count:,} of {remaining:,}. Re-run to resume.")
        return 1

    elapsed = time.time() - start_time
    file_size = os.path.getsize(args.output) / (1024 * 1024)

    print(f"\n{'=' * 60}")
    print(f"ENRICHMENT COMPLETE")
    print(f"{'=' * 60}")
    print(f"Fetched: {stats['fetched']:,}")
    print(f"Errors: {stats['errors']:,}")
    print(f"Skipped (already done): {stats['skipped']:,}")
    if refreshed:
        print(f"Fetched again because GOV.UK had changed them: {sum(refreshed.values()):,} "
              f"({refreshed['text changed']:,} with different text, "
              f"{refreshed['attachment replaced']:,} with a replaced attachment, "
              f"{refreshed['unchanged']:,} the same, "
              f"{refreshed['failed']:,} failed and left for the next run)")
    print(f"Time: {elapsed/60:.1f} minutes")
    print(f"File size: {file_size:.1f} MB")
    print(f"Output: {args.output}")

    # Summary stats
    with_text = sum(1 for d in decisions if d.get("full_text"))
    with_pdfs = sum(1 for d in decisions if d.get("pdf_urls"))
    total_pdfs = sum(len(d.get("pdf_urls", [])) for d in decisions)

    print(f"\nDecisions with full text: {with_text:,}/{total:,}")
    print(f"Decisions with PDFs: {with_pdfs:,}/{total:,}")
    print(f"Total PDF attachments: {total_pdfs:,}")


if __name__ == "__main__":
    sys.exit(main() or 0)
