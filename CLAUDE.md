# CLAUDE.md

Guidance for Claude Code (claude.ai/code) working in this repository.

## Project overview

A data pipeline and static site for UK Residential Property Tribunal decisions
scraped from GOV.UK (England) and residentialpropertytribunal.gov.wales (Wales).
The frontend is served by GitHub Pages from `/docs` on `main`:
https://tractorjuice.github.io/uk-tribunal-decisions/

Current record counts live in the generated block in `README.md` and in
`docs/data/decisions.json` under `stats`. This file deliberately quotes none —
hand-maintained counts here went stale within weeks, every time.

## Commands

```bash
pip install -r requirements.txt     # pinned; Python 3.10+ required

# The enriched dataset lives in a GitHub Release, not in Git; fetch it first
python3 scripts/full_dataset_store.py pull [--output FILE] [--force]
python3 scripts/full_dataset_store.py push [--input FILE] [--allow-shrink]

# England, in order
python3 scripts/scrape_tribunal_decisions.py [--output FILE] [--batch-size N] [--allow-shrink]
python3 scripts/enrich_tribunal_decisions.py [--input FILE] [--output FILE] [--concurrency N] [--max-refresh N]
python3 scripts/fetch_pdfs.py [--sample N] [--all]   # decisions whose text is only in a PDF
python3 scripts/extract_structured_fields.py [--input FILE] [--output FILE]

# Wales
python3 scripts/scrape_wales_decisions.py [--sample N] [--skip-pdfs] [--delay S] [--allow-shrink] [--recheck N]

# Build the site
python3 scripts/build_site_data.py [--input FILE] [--skip-pages] [--skip-search-index]

# Checks (all run in CI)
python3 scripts/test_extraction.py
python3 scripts/test_build_site_data.py
python3 scripts/test_scrape_wales_decisions.py   # OCR tests need tesseract
python3 scripts/test_enrich_tribunal_decisions.py
python3 scripts/test_full_dataset_store.py
python3 scripts/test_fetch_pdfs.py
python3 scripts/test_scrape_tribunal_decisions.py
python3 scripts/verify_data.py [--strict]
```

`.github/workflows/refresh-data.yml` runs the whole thing weekly.

## Architecture

**Stages 1–4 England, 5 Wales, 6 combined.** The numbers are names, not the
running order: the PDF fetcher (4) runs between the enricher (2) and the field
extractor (3).

1. **Scraper** (`scrape_tribunal_decisions.py`) — GOV.UK Search API in batches,
   with an explicit `order` so the pagination windows are stable. Parses titles
   into address, case reference and region code, finding the reference
   wherever it sits in the title. Writes
   `data/tribunal_decisions.json`. This is the *raw* index: it still contains
   typo'd years and missing region codes, which stage 3 repairs. It is written
   only when the crawl is whole: as many distinct decisions as the API
   reports, with every batch reporting that same number. Otherwise the crawl
   is repeated once GOV.UK's cache has let go of the answers
   (`CRAWL_RETRY_WAIT`), and after three tries the run stops.

2. **Enricher** (`enrich_tribunal_decisions.py`) — GOV.UK Content API over a
   thread pool, adding `full_text`, attachments and PDF URLs. Workers are pure:
   they return field dicts and only the main thread mutates records, because
   mutating them while the main thread serialised the same structure could abort
   a save. Resumable, checkpointing every 100 records; Ctrl-C cancels queued
   work and saves. A record that has left the index is kept unless the Content
   API confirms GOV.UK has withdrawn it, and then it is removed. A record
   whose `updated_at` in the index has moved since its text was fetched is
   marked `_refresh_from_source` and fetched again; the mark stays until a
   fetch succeeds. Where a decision has a PDF, text of under 500 characters
   at GOV.UK is a stub and is not taken as the decision's text (`is_stub`):
   the record is left without text for the PDF fetcher.

3. **Field extractor** (`extract_structured_fields.py`) — regex extraction from
   `full_text`, no network, ~45s. Also repairs `decision_date`, `region_code`
   and `case_reference`. Fields in `RECOMPUTED_FIELDS`, the parties among
   them, are cleared before each run so output from an older version cannot
   survive. A decision with no text keeps none of them.

4. **PDF fetcher** (`fetch_pdfs.py`) — downloads and extracts text for decisions
   with no inline text. PDFs go to gitignored `data/pdfs/`; the manifest records
   *what was downloaded*, not the text. A file is saved under a hash of its
   whole address. It has no OCR: a scan is recorded as `ocr_required` and not
   downloaded again.

5. **Wales scraper** (`scrape_wales_decisions.py`) — list pages × fiscal years,
   then detail pages, then PDFs. Merges into the existing dataset on `url`.
   Some older Wales decisions are scanned PDFs with no text layer. Where the
   `tesseract` binary is installed the scraper reads them with OCR; the weekly
   refresh does not install it. The committed `wales_pdf_manifest.json` keeps
   each PDF's text, one entry per URL, so a scan is read once, on a machine
   that has Tesseract, and every later refresh reuses that text. A scan already
   in the manifest is not downloaded again unless OCR can run on it. Every
   run extracts the fields again from each decision's stored text, as stage 3
   does for England. A decision that no list page links to is removed once its
   own page confirms the tribunal has taken it down, along with its manifest
   entry. Each run also reads again the detail pages of the 100 decisions
   checked longest ago (`source_checked`), and reads the PDF again where the
   page now links a different one.

6. **Site builder** (`build_site_data.py`) — writes `docs/data/decisions.json`,
   the sharded search index, hub pages, the sitemap, and the generated blocks in
   `index.html`, `llms.txt` and `README.md`.

**Frontend** (`docs/`) — vanilla HTML/CSS/JS, no framework, no npm. Rows are
built with DOM APIs rather than HTML strings so escaping cannot be forgotten.
Filter state lives in the query string.

## Traps worth knowing

These all caused real, published defects.

- **Replacing a scraped dataset instead of merging destroys data.** A crawl is
  partial for ordinary reasons. `scrape_wales_decisions.py` merges on `url` and
  refuses to shrink the dataset without `--allow-shrink`. The England index is
  the exception, on purpose: it is replaced, never merged, because it is the
  record of what GOV.UK lists today and a decision's absence from it is what
  starts the withdrawal check. That makes a short crawl dangerous in a
  different way, so the scraper refuses to write one. It used to stop at an
  empty batch and write what it had. The merge that protects enriched text
  happens in the enricher.
- **Stage 3 must follow stage 2.** `ENRICHMENT_FIELDS` and `REPAIRED_FIELDS` in
  the enricher carry repaired values forward; only stage 3 recomputes them.
- **A title is not always "Address: REFERENCE".** One in nine puts the
  reference first, or joins the two with a dash, a comma or only a space, or
  mistypes the reference. The parser split at the last colon and gave those no
  reference and the whole title as the address, so about 2,150 addresses were
  published with the reference inside them. An earlier parser had taken
  whatever followed the last colon, and about 200 addresses, notes and
  mistyped references were published as references. They outlived that
  parser: a value held beats the index, so nothing replaced them, and the
  text was not searched because a value was already there. `parse_title` now
  finds the reference wherever it sits, a held reference that is not one gives
  way to the index (`worth_keeping`), and `fix_case_references` drops one
  that only repeats the address. A held reference that is one is kept, even
  where the title differs: about 750 titles give a reference that the
  decision's own text does not, and which is right is not known.
- **Text fetched once is not text kept current.** Both scrapers skipped any
  record that already had text, so a correction or redaction made by a
  tribunal after the first fetch never arrived, and a repaired date or
  reference was carried forward over the corrected one for good. A trial
  against the live data found 4 dates and 2 references GOV.UK had since
  corrected, and one decision in 600 with different text. The England index
  now records `updated_at`, and the enricher fetches again whatever has
  moved. The Wales site offers no such time, so its detail pages are read
  again in rotation. When the source has changed, a value the index gives
  wins over the one held; where the index gives none, the one held is kept.
  Taking the index's emptiness lost 24 references in the same trial.
- **A line of text is not the text.** For some decisions published as a PDF,
  GOV.UK holds a line or two where the text should be: the title, a file
  name, the heading of the first page. The enricher took it as the decision's
  text, so the PDF fetcher, which reads only decisions with no text, never
  read the PDF. When the refresh above began fetching decisions again, 17
  whose PDF had been read were given their stub in place of that text, and
  the extractor then dropped the stub as too short: they had no text at all,
  and every later run fetched the stub again. A stub beside a PDF is now
  taken as no text (`is_stub`, `lacks_text`). The extractor also passed over
  a decision with no text before clearing its fields, so those 17 went on
  showing parties, and seven an outcome, from text no longer held. If a
  tribunal replaces a PDF with a scan to take a name out, that name must not
  stay. The rule catches stubs only. Text that is the first page of a longer
  decision is as long as a whole decision of one page, and is still taken as
  the text: in a sample of 60 decisions with 1,000 to 5,000 characters, 20
  had a PDF more than twice as long.
- **A retry inside a cache's lifetime is the same request.** GOV.UK keeps each
  answer of the Search API for five minutes. A crawl came back three
  decisions short, the two retries followed 5 and 10 seconds later and were
  given the same answers, and the run stopped with nothing written. The
  total asked for again at the end of each crawl was the question the crawl
  began with, so that check could not fail either. The wait between crawls
  now outlasts the cache, each batch's own total is compared with the first,
  and an incomplete crawl reports how many results were repeats and which
  batches held them or came back short. What made the first crawl short is
  still not known.
- **One Act name nests inside another.** "Leasehold Reform Act" inside
  "Commonhold and Leasehold Reform Act", "Housing Act" inside "Local Government
  and Housing Act". Both leaked, publishing thousands of citations of Acts that
  do not exist. `LEGAL_ACTS` uses negative lookbehinds and a per-Act list of
  real years; unrecognised years are dropped and reported.
- **A document-frequency ceiling on the search index removes the words people
  search for.** A 5% cut deleted the entire legal vocabulary; an 80% cut deleted
  "landlord", "tenant" and "tribunal". There is no ceiling now — only stopwords
  are excluded. `verify_data.py` asserts specific legal terms are findable.
- **PDF headers often come out as columns.** Every label, then every colon,
  then every value, so the word after "Applicant" is "Representative".
  Patterns that accepted any whitespace after a label published about 2,400
  such labels and sentence fragments as parties. A label must now start a line
  and be followed by a colon, a tab or the end of the line; values that are
  themselves labels are rejected, and an unreadable header gives no party
  rather than a guess. See `_NOT_A_NAME` and the tests in `test_extraction.py`.
- **What follows a heading is not always what the heading names.** `DECISION`
  is the title on most cover pages, and under it there comes the copyright
  line, then another heading, then often the notice that the hearing was
  remote. Taking the next block published about 3,600 of those as outcomes, a
  third of the field, along with section 44 of the Housing and Planning Act
  2016 ("Where the First-tier Tribunal decides to make a rent repayment
  order") quoted in the reasons. The lines under a decision heading are now
  read one at a time: furniture is passed over, any other heading ends the
  search, and a paragraph is kept only if it says something was decided. See
  `_outcome_candidates` and `TestDecisionOutcome`.
- **A mark that nothing reads removes nothing.** Decisions that had left the
  GOV.UK index were kept and marked `_retired_from_index`, so that a removal
  could be reviewed. Nothing read the mark, the site published them all the
  same, and 17 stayed up, 14 of them withdrawn by GOV.UK, while `PRIVACY.md`
  said such records are always removed. The Wales scraper keeps whatever a
  crawl did not reach, with the same result. Both now ask the source about
  each record it no longer lists and remove the ones it confirms have gone
  (`drop_withdrawn`, `find_withdrawn`). Absence from a crawl is never enough
  on its own, and a run that would remove more than 50 stops. Print counts,
  never addresses: the run log is public.
- **A file name is not an identity.** PDFs were saved under the last part of
  their address, with a numeric id in front where the address had one. GOV.UK
  now serves every attachment from `/media/<24 hex characters>/<name>`, so no
  id was found, 101 decisions shared `Decision.pdf`, and each download
  replaced the last. A later run that found the file took its text for
  whichever decision asked. The manifest also stored the path as it was on the
  machine that wrote it. A PDF's path now comes from a hash of its address
  every time and is never stored. See `pdf_filename_from_url`.
- **`FRONTEND_FIELDS` is an allowlist.** It replaced a denylist that shipped
  9.7 MB of never-read fields to every visitor.
- **`Path.exists()` is true for an unfetched Git LFS pointer.** `build_site_data.py`
  checks the file's first bytes and stops with a clear message.
- **Git LFS keeps every version whole.** Rewriting a 385 MB file weekly exhausted
  the LFS budget, and most refreshes then failed at the final push. The enriched
  dataset is now a Release asset. `gh release upload --clobber` deletes the old
  asset before uploading, so `full_dataset_store.py` uploads under a new name and
  removes old copies only afterwards.

## Data structures

All data files are `{ "metadata": {...}, "decisions": [...] }`.

The enriched file adds `full_text`, `attachments`, `pdf_urls`,
`application_type`, `content_id`; extraction adds `applicant`, `respondent`,
`tribunal_members`, `presiding_judge`, `decision_outcome`, `financial_amounts`
(floats), `hearing_date` (ISO 8601), `legal_acts_cited`, and `text_source`
(`"pdf"`, or `"ocr"` for Wales scans) where the text came from a PDF. Wales
records add `data_source: "wales"`, `pdf_url`, and
`decision_date_approximate: true` — the Wales tribunal publishes only a month
and year, so the day in those dates is a placeholder.

`updated_at` (England) is when GOV.UK last changed the decision, and
`source_checked` (Wales) is the date its detail page was last read. Both exist
to decide what to fetch again. Fields beginning with `_` are the pipeline's own
notes and are never published.

`docs/data/decisions.json` carries only `FRONTEND_FIELDS` plus a top-level
`stats` object. Full text is not in it; it is in the search shards.

Search shards (`docs/data/search/<xx>.json`) map term → base-36 delta-encoded
document ids indexing into the `decisions` array. `shards.json` lists the
prefixes. Frequent adjacent word pairs are indexed joined by `_` for phrase
queries.

A decision's id is its position in that array, and positions persist:
`build_site_data.py` reads the previous `decisions.json`, keeps each decision
where it was and appends new ones, so a refresh rewrites only the shards
holding words from new decisions. The array is therefore in no date order.
Sorting it, or deleting the file before a build, reassigns every id and
rewrites every shard; removing a decision shifts the ids after it.

**Use `url` as the record key.** `case_reference` is neither unique nor always
present.

## Other details

- `data/tribunal_decisions_full.json` is gitignored and stored on the
  `full-dataset` release, which keeps the latest two copies. A takedown has to
  reach those too: push the corrected file, then delete the previous asset. A
  push that follows withdrawals at source does both: `withdrawn_at_source` in
  the dataset's metadata tells it how many records to expect gone, and it
  keeps no older copy.
- `data/pdfs/` and `data/wales_pdfs/` are gitignored.
- GOV.UK APIs are public and need no authentication. The scrapers rate-limit,
  back off on 429 without spending their retry budget, and write atomically.
- Region codes: LON, CHI, MAN, BIR, CAM, HAV, NS, TR, NT, VG, NAT, GB, RC, WAL.
  `build_site_data.py` maps an empty code to `Unknown` for the stats block.
- These records name individuals at their home addresses. `PRIVACY.md` records
  the position and the takedown route; the site deliberately publishes no
  per-decision pages.
