#!/usr/bin/env python3
"""
Scrape all UK Residential Property Tribunal decisions from GOV.UK search API.

Outputs a JSON database file containing all decision metadata, suitable for
reuse across projects. The GOV.UK search API provides structured data including
case references, categories, decision dates, and links to full decisions.

The index is written only if the crawl is complete: as many distinct decisions
as the API reports, with every batch reporting that same number. A decision
missing from the index is what the enricher asks GOV.UK about as possibly
withdrawn, so a short index must not pass for a whole one.

Usage:
    python3 scrape_tribunal_decisions.py [--output FILE] [--batch-size N] [--allow-shrink]
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

import requests

API_URL = "https://www.gov.uk/api/search.json"
BASE_URL = "https://www.gov.uk"
FIELDS = [
    "title",
    "description",
    "link",
    "public_timestamp",
    # When GOV.UK last changed the decision. The enricher fetches a decision
    # again when this moves; without it a correction never reached this mirror.
    "updated_at",
    "tribunal_decision_category",
    "tribunal_decision_sub_category",
    "tribunal_decision_decision_date",
]
DOCUMENT_TYPE = "residential_property_tribunal_decision"
# A case reference is a region code, a slash, then the rest. Addresses can
# contain colons too, so the shape is checked before splitting on one.
CASE_REF_SHAPE = re.compile(r"^[A-Z]{2,4}/\S+")

# About one title in nine is not "Address: REFERENCE". The reference comes
# first, or a dash, a comma or only a space joins the two, or the reference is
# mistyped. Those titles got no reference and the whole title as the address.
# The patterns below find a reference wherever it sits.

# Characters that take no room and mean nothing. They arrive with pasted text,
# and one in front of a reference hid it from the shape check above.
INVISIBLE = re.compile("[\u200b\u200c\u200d\u2060\ufeff]")

# The six regional offices. One of their codes opens nearly every reference,
# sometimes after two or three letters of its own ("NS/LON/...").
OFFICES = "LON|CHI|MAN|BIR|CAM|HAV"
_GAP = r"\s*[/_.\-–]\s*"  # what gets typed between the parts of a reference

# A reference in full: office, area, case type, year, number. Small letters,
# spaces inside it, other marks between the parts and a slash left out after
# the office or before the year are all met in titles. Because every part is
# there, it can be written out again as it should read. Further case numbers
# may follow ("0312, 0313 and 0314"); a number followed by a word is the start
# of an address, not one of these.
FULL_REF = re.compile(
    r"(?<![A-Za-z0-9])(?:(?P<prefix>[A-Za-z]{2,3})\s*/\s*)?"
    r"(?P<office>" + OFFICES + r")(?:" + _GAP + r"|\s*)"
    r"(?P<area>[0-9Oo]{2}\s?[A-Za-z]{2})" + _GAP +
    r"(?P<kind>[A-Za-z0-9]{2,4}?)(?:" + _GAP + r")?"
    r"(?P<year>(?:19|20)\d{2})" + _GAP +
    r"(?P<number>\d{3,5}[A-Za-z]?)(?![A-Za-z0-9])"
    r"(?P<more>(?:\s*(?:,|&|and)\s*\d{4}(?=\s*(?:[,&:;.]|and\b|$)))*)",
    re.IGNORECASE,
)
# The Upper Tribunal (Lands Chamber) numbers its cases differently.
LANDS_REF = re.compile(
    r"(?<![A-Za-z0-9])LC\s*[-–]\s*(?P<year>(?:19|20)\d{2})\s*[-–]\s*(?P<number>\d{3,6})(?![0-9])",
    re.IGNORECASE,
)
# Anything else that begins as a reference does and runs on through at least
# two more slashes: a reference with a part missing, doubled or mistyped. It
# is kept as typed, because nothing says which part is wrong.
LOOSE_REF = re.compile(
    r"(?<![A-Za-z0-9])(?:[A-Za-z]{2,3}/)?(?:" + OFFICES + r")/[A-Za-z0-9]+(?:/[A-Za-z0-9]+){2,}",
    re.IGNORECASE,
)

# What is left at either end of an address once a reference is taken out.
_EDGES = " \t:;,.|/&+_[]-–—"
# What is left between two references, or after the last: not an address.
_JOINING = re.compile(r"(?:and|others?|ors|\(?\d+\)?|[\s.,&])*", re.IGNORECASE)

DEFAULT_BATCH_SIZE = 500
MAX_RETRIES = 3
RETRY_DELAY = 5  # seconds

# The index is crawled in windows while GOV.UK goes on publishing. A decision
# added or removed mid-crawl moves every later window by one, so one decision
# is read twice or not at all. That shows up in the counts, and the answer is
# to crawl again.
CRAWL_ATTEMPTS = 3
# GOV.UK's cache keeps each answer of the Search API for five minutes
# ("cache-control: max-age=300") and gives it again to anyone who asks the same
# question. A crawl repeated sooner is given the first crawl's answers: three
# crawls inside three minutes all came back the same three decisions short,
# and the run stopped. The wait between crawls has to outlast the cache.
CACHE_SECONDS = 300
CRAWL_RETRY_WAIT = CACHE_SECONDS + 15
# GOV.UK withdraws a decision or two in a busy month, and publishes far more.
# An index this much smaller than the one on disk is a fault, not a clear-out.
MAX_INDEX_SHRINK = 50


class IncompleteCrawl(Exception):
    """A crawl did not return the index whole."""


def _full_reference(match) -> str:
    parts = [match["office"], re.sub(r"\s", "", match["area"]), match["kind"],
             match["year"], match["number"]]
    if match["prefix"]:
        parts.insert(0, match["prefix"])
    return "/".join(parts).upper() + re.sub(r"\s+", " ", match["more"])


def references_in(title: str) -> list:
    """Every reference in a title, in order: (start, end, as it should read)."""
    found = []
    patterns = (
        (FULL_REF, _full_reference),
        (LANDS_REF, lambda m: f"LC-{m['year']}-{m['number']}"),
        (LOOSE_REF, lambda m: m.group(0).upper()),
    )
    for pattern, as_it_should_read in patterns:
        for match in pattern.finditer(title):
            start, end = match.span()
            # A stricter pattern has first claim on any part of the title.
            if not any(start < e and s < end for s, e, _ in found):
                found.append((start, end, as_it_should_read(match)))
    return sorted(found)


def parse_title(title: str) -> dict:
    """Extract property address and case reference from the title field."""
    title = INVISIBLE.sub("", title).replace("\u00a0", " ")

    # Most titles follow the pattern: "Address: CASE/REF/NUMBER". Where the
    # address part holds a reference too, the title names two cases and is
    # read with the others below.
    parts = title.rsplit(":", 1)
    if (len(parts) == 2 and CASE_REF_SHAPE.match(parts[1].strip())
            and not references_in(parts[0])):
        return {
            "property_address": parts[0].strip(),
            # A full stop or a dash typed after a reference is not part of it.
            "case_reference": parts[1].strip().rstrip(".,;:-/ "),
        }

    found = references_in(title)
    if not found:
        return {
            "property_address": title.strip().rstrip(_EDGES),
            "case_reference": "",
        }

    # The address is the first thing in the title, around the references, that
    # is more than a joining word. A note after it ("Revised") is neither.
    pieces, at = [], 0
    for start, end, _ in found:
        pieces.append(title[at:start])
        at = end
    pieces.append(title[at:])
    pieces = [piece.strip(_EDGES) for piece in pieces]
    address = next((piece for piece in pieces if not _JOINING.fullmatch(piece)), "")

    references = list(dict.fromkeys(reference for _, _, reference in found))
    return {
        # A title that is nothing but a reference keeps it as its address,
        # as it always has: the site has nothing else to show for the row.
        "property_address": address or title.strip(),
        "case_reference": " & ".join(references),
    }


def clean_category(cat: str) -> str:
    """Convert slug-style category to readable text."""
    if not cat:
        return ""
    label = cat.replace("-", " ").replace("   ", " - ").strip().title()
    # .title() upper-cases after every non-letter, so "landlord's" becomes
    # "Landlord'S" and acronyms are flattened to "Hmo". Repair both.
    label = re.sub(r"(\w)'(\w)", lambda m: m.group(1) + "'" + m.group(2).lower(), label)
    for acronym in ("Hmo", "Rro", "Hmcts", "Vat", "Uk"):
        label = re.sub(r"\b" + acronym + r"\b", acronym.upper(), label)
    return label


def fetch_batch(start: int, count: int, session: requests.Session) -> dict:
    """Fetch a batch of decisions from the GOV.UK search API."""
    params = {
        "filter_document_type": DOCUMENT_TYPE,
        "count": count,
        "start": start,
        "fields": ",".join(FIELDS),
        # Without an explicit order the API's default can shift between the ~34
        # start= windows of a crawl, which silently duplicates some records and
        # skips others. Any stable key works; publication time is monotonic.
        "order": "-public_timestamp",
    }

    for attempt in range(MAX_RETRIES):
        try:
            resp = session.get(API_URL, params=params, timeout=30)
            resp.raise_for_status()
            return resp.json()
        except (requests.RequestException, json.JSONDecodeError) as e:
            if attempt < MAX_RETRIES - 1:
                print(f"  Retry {attempt + 1}/{MAX_RETRIES} after error: {e}")
                time.sleep(RETRY_DELAY * (attempt + 1))
            else:
                raise


def process_result(result: dict) -> dict:
    """Transform a raw API result into a clean decision record."""
    title_parts = parse_title(result.get("title", ""))

    # Parse case reference to extract region code
    case_ref = title_parts["case_reference"]
    region_code = ""
    if case_ref:
        match = re.match(r"^([A-Z]+)/", case_ref)
        if match:
            region_code = match.group(1)

    return {
        "case_reference": case_ref,
        "property_address": title_parts["property_address"],
        "region_code": region_code,
        "description": result.get("description", ""),
        "category": result.get("tribunal_decision_category", ""),
        "category_label": clean_category(result.get("tribunal_decision_category", "")),
        "sub_category": result.get("tribunal_decision_sub_category", ""),
        "sub_category_label": clean_category(
            result.get("tribunal_decision_sub_category", "")
        ),
        "decision_date": result.get("tribunal_decision_decision_date", ""),
        "published_at": result.get("public_timestamp", ""),
        "updated_at": result.get("updated_at", ""),
        "url": BASE_URL + result.get("link", ""),
        "gov_uk_path": result.get("link", ""),
    }


def _places(starts: list) -> str:
    """Up to ten places in the index, as "start=0, start=500"."""
    shown = ", ".join(f"start={start}" for start in starts[:10])
    return shown + (f" and {len(starts) - 10} more" if len(starts) > 10 else "")


def crawl_index(batch_size: int, session: requests.Session) -> list:
    """One pass over the index. Raises IncompleteCrawl unless it is whole.

    Whole means as many distinct decisions as the API reports, with every
    batch reporting that same number. The crawl used to stop quietly at an
    empty batch and hand back whatever it had.
    """
    print("Fetching total count...")
    total = fetch_batch(0, 1, session).get("total", 0)
    print(f"Total decisions available: {total:,}")
    if not total:
        raise IncompleteCrawl("the API reports no decisions at all")

    by_url = {}
    start = 0
    # Kept for the report of a crawl that is not whole. Numbers and places in
    # the index only: the run log is public.
    returned = 0
    repeated_at = []  # batches holding a decision an earlier result had given
    short_at = []     # batches with fewer results than were asked for

    while start < total:
        batch_num = (start // batch_size) + 1
        total_batches = (total + batch_size - 1) // batch_size
        print(
            f"Fetching batch {batch_num}/{total_batches} "
            f"(decisions {start + 1}-{min(start + batch_size, total)} of {total:,})..."
        )

        data = fetch_batch(start, batch_size, session)
        results = data.get("results", [])

        # Each batch says how many decisions the index held when it was
        # answered. The total used to be asked for again after the last batch
        # instead. That is the question the crawl opens with, GOV.UK's cache
        # gave the same answer back, and the two could not differ.
        total_now = data.get("total", 0)
        if total_now != total:
            raise IncompleteCrawl(
                f"the index went from {total:,} to {total_now:,} decisions during "
                f"the crawl, seen at start={start:,}"
            )

        if not results:
            raise IncompleteCrawl(f"no results at start={start:,} of {total:,}")

        returned += len(results)
        if len(results) < min(batch_size, total - start):
            short_at.append(start)
        for result in results:
            decision = process_result(result)
            if decision["url"] in by_url and start not in repeated_at:
                repeated_at.append(start)
            by_url.setdefault(decision["url"], decision)

        start += batch_size

        # Be polite to the API
        if start < total:
            time.sleep(1)

    if len(by_url) != total:
        said = (f"{len(by_url):,} distinct decisions returned, {total:,} reported: "
                f"{returned:,} results in all, {returned - len(by_url):,} a repeat "
                "of one already returned")
        if repeated_at:
            said += f" (in the batches at {_places(repeated_at)})"
        if short_at:
            said += f"; batches short of results: {_places(short_at)}"
        raise IncompleteCrawl(said)
    return list(by_url.values())


def scrape_all_decisions(batch_size: int = DEFAULT_BATCH_SIZE) -> dict:
    """Scrape all tribunal decisions from the GOV.UK API.

    Stops the run if no complete crawl is had in CRAWL_ATTEMPTS tries.
    """
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": "GrantleyGardens-TribunalResearch/1.0 (legal research)",
            "Accept": "application/json",
        }
    )

    for attempt in range(1, CRAWL_ATTEMPTS + 1):
        try:
            all_decisions = crawl_index(batch_size, session)
            break
        except IncompleteCrawl as problem:
            print(f"  Crawl {attempt} of {CRAWL_ATTEMPTS} was incomplete: {problem}")
            if attempt == CRAWL_ATTEMPTS:
                raise SystemExit(
                    f"No complete crawl of the index in {CRAWL_ATTEMPTS} attempts "
                    f"({problem}). Nothing was written."
                )
            print(f"  Waiting {CRAWL_RETRY_WAIT} seconds, until GOV.UK's cache "
                  "has let go of those answers...")
            time.sleep(CRAWL_RETRY_WAIT)

    return {
        "metadata": {
            "source": "GOV.UK Residential Property Tribunal Decisions",
            "source_url": "https://www.gov.uk/residential-property-tribunal-decisions",
            "api_url": API_URL,
            "total_decisions": len(all_decisions),
            "extracted_at": datetime.now(timezone.utc).isoformat(),
            "description": (
                "All decisions from the First-tier Tribunal (Property Chamber) "
                "as published on GOV.UK. Covers leasehold disputes, service charges, "
                "enfranchisement, rents, housing act matters, and more."
            ),
        },
        "decisions": all_decisions,
    }


def print_summary(db: dict):
    """Print a summary of the extracted database."""
    decisions = db["decisions"]
    total = len(decisions)

    print(f"\n{'=' * 60}")
    print(f"EXTRACTION COMPLETE")
    print(f"{'=' * 60}")
    print(f"Total decisions extracted: {total:,}")

    # Category breakdown
    categories = {}
    for d in decisions:
        cat = d["category_label"] or "Uncategorised"
        categories[cat] = categories.get(cat, 0) + 1

    print(f"\nDecisions by category:")
    for cat, count in sorted(categories.items(), key=lambda x: -x[1]):
        pct = (count / total * 100) if total else 0
        print(f"  {cat}: {count:,} ({pct:.1f}%)")

    # Date range
    dates = [d["decision_date"] for d in decisions if d["decision_date"]]
    if dates:
        print(f"\nDate range: {min(dates)} to {max(dates)}")

    # Region breakdown
    regions = {}
    for d in decisions:
        r = d["region_code"] or "Unknown"
        regions[r] = regions.get(r, 0) + 1

    print(f"\nDecisions by region code:")
    for region, count in sorted(regions.items(), key=lambda x: -x[1]):
        print(f"  {region}: {count:,}")


def main():
    parser = argparse.ArgumentParser(
        description="Scrape UK Residential Property Tribunal decisions from GOV.UK"
    )
    parser.add_argument(
        "--output",
        "-o",
        default=None,
        help="Output JSON file path (default: tribunal_decisions.json in script dir)",
    )
    parser.add_argument(
        "--batch-size",
        "-b",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"Number of decisions per API request (default: {DEFAULT_BATCH_SIZE})",
    )
    parser.add_argument(
        "--allow-shrink",
        action="store_true",
        help=f"Write an index more than {MAX_INDEX_SHRINK} decisions smaller than "
             "the one on disk (refused by default)",
    )
    args = parser.parse_args()

    if args.output is None:
        script_dir = os.path.dirname(os.path.abspath(__file__))
        args.output = os.path.join(script_dir, "..", "data", "tribunal_decisions.json")

    print(f"Scraping all residential property tribunal decisions from GOV.UK...")
    print(f"Output: {args.output}")
    print()

    db = scrape_all_decisions(batch_size=args.batch_size)

    # A crawl can agree with the API and still be wrong, if the API is: a
    # search index being rebuilt reports a small total and serves it faithfully.
    if os.path.exists(args.output) and not args.allow_shrink:
        with open(args.output, "r", encoding="utf-8") as f:
            on_disk = len(json.load(f).get("decisions", []))
        crawled = len(db["decisions"])
        if crawled < on_disk - MAX_INDEX_SHRINK:
            raise SystemExit(
                f"The crawl returned {crawled:,} decisions and the index on disk has "
                f"{on_disk:,}. Nothing was written. Pass --allow-shrink if the loss is real."
            )

    print(f"\nWriting to {args.output}...")
    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    tmp_path = args.output + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(db, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, args.output)

    file_size = os.path.getsize(args.output)
    print(f"File size: {file_size / (1024 * 1024):.1f} MB")

    print_summary(db)


if __name__ == "__main__":
    main()
