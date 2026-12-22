# UK Residential Property Tribunal Decisions

A searchable database of residential property tribunal decisions from England
(First-tier Tribunal, Property Chamber, via GOV.UK) and Wales (Residential
Property Tribunal Wales).

**[Search the database](https://tractorjuice.github.io/uk-tribunal-decisions/)**
· **[Browse by category, region or year](https://tractorjuice.github.io/uk-tribunal-decisions/browse/)**

The data is refreshed from the two official sources every Monday. New
decisions are added, decisions changed at source are fetched again, and
decisions withdrawn at source are removed.

Every count on the site and in this README is generated from the data by
`scripts/build_site_data.py`. Don't edit them by hand — they get overwritten,
and hand-maintained counts are why five different places used to disagree about
how many decisions there were.

## Contents

```
data/
  tribunal_decisions.json          England index, raw from the search API
  tribunal_decisions_full.json     England, enriched with full text (not in Git, see Data notes)
  wales_tribunal_decisions.json    Wales, with text extracted from PDFs
  pdf_manifest.json                Which England PDFs were downloaded
  wales_pdf_manifest.json          Each Wales PDF and the text read from it
docs/                              The published site (GitHub Pages serves /docs)
  index.html  404.html  css/  js/
  data/decisions.json              Record index the page loads at startup
  data/search/                     Sharded full-text index, fetched per query
  browse/                          Generated hub pages
  llms.txt  sitemap.xml  robots.txt
.github/workflows/
  refresh-data.yml                 The weekly refresh
  checks.yml                       Tests and data checks on every pull request and push to main
scripts/
  scrape_tribunal_decisions.py     1. England metadata from the GOV.UK Search API
  enrich_tribunal_decisions.py     2. England full text from the GOV.UK Content API
  extract_structured_fields.py     3. Structured fields from the decision text
  fetch_pdfs.py                    4. PDFs for decisions with no inline text
  scrape_wales_decisions.py        5. Wales decisions and PDFs
  build_site_data.py               6. Everything the site serves
  full_dataset_store.py            Fetches and stores the enriched England dataset
  verify_data.py                   Validates the published data
  test_extraction.py               Unit tests for the extraction regexes
  test_build_site_data.py          Unit tests for the site builder
  test_scrape_wales_decisions.py   Unit tests for the Wales scraper
  test_enrich_tribunal_decisions.py  Unit tests for the England enricher
  test_full_dataset_store.py       Unit tests for storing the full dataset
  test_fetch_pdfs.py               Unit tests for the England PDF fetcher
  test_scrape_tribunal_decisions.py  Unit tests for the England index scraper
```

## Running the pipeline

```bash
pip install -r requirements.txt                  # Python 3.10+
python3 scripts/full_dataset_store.py pull       # the enriched dataset; needs the GitHub CLI
```

The enriched England dataset is not in Git. Fetch it first, or the enricher
starts from nothing and reads every decision from GOV.UK again, which takes
about half an hour.

England, in order:

```bash
python3 scripts/scrape_tribunal_decisions.py     # ~1 min
python3 scripts/enrich_tribunal_decisions.py     # about a minute most weeks, resumable
python3 scripts/fetch_pdfs.py                    # a few PDFs; skips known scans
python3 scripts/extract_structured_fields.py     # ~45 sec, no network
```

The scraper writes the index only when its crawl returned every decision
GOV.UK reports. It crawls again if not, and after three tries it stops and
leaves the index on disk as it was. GOV.UK keeps each answer of its Search API
for five minutes, so the scraper waits that long before it crawls again: a
crawl repeated sooner is given the same answers. A run that needs all three
tries takes about a quarter of an hour.

The enricher fetches the decisions that are new, and fetches again those
GOV.UK has changed since their text was last read. A decision that has left
the index is removed only when GOV.UK confirms it has been withdrawn.

For some decisions published as a PDF, GOV.UK holds only a line or two where
the text should be: the title, a file name, the heading of the first page.
Where a decision has a PDF, the enricher does not take text of under 500
characters as the decision, and `fetch_pdfs.py` reads the PDF.

Field extraction must follow enrichment. Enrichment carries previously
repaired fields forward, but only extraction recomputes them from the text.

`fetch_pdfs.py` reads the decisions whose text is only in an attached PDF,
about twenty a year. It downloads to a gitignored directory and fetches only
decisions that still have no text. A scanned PDF has no text to read and is
recorded in `pdf_manifest.json`, so it is not downloaded again. `--all`
downloads every PDF, which is several GB.

Wales:

```bash
python3 scripts/scrape_wales_decisions.py                 # ~2 min; 30-45 min from nothing
python3 scripts/scrape_wales_decisions.py --sample 5      # safe smoke test
```

Some older Wales decisions are scanned PDFs with no text layer. Install
[Tesseract](https://tesseract-ocr.github.io/) (`brew install tesseract`, or
`apt-get install tesseract-ocr`) and the scraper reads them with OCR. The text
is kept in `wales_pdf_manifest.json`, so each scan is read once and later runs
reuse it, including the weekly refresh, which has no Tesseract.

`--sample` is safe: the scraper merges into the existing dataset rather than
replacing it, and refuses to write fewer decisions than are already on disk
unless you pass `--allow-shrink`.

Then build the site:

```bash
python3 scripts/build_site_data.py
python3 scripts/verify_data.py       # blocks obviously broken output
```

Every pipeline script lists its options with `--help`.

### The weekly refresh

`.github/workflows/refresh-data.yml` runs all of the above every Monday at
04:15 UTC. It stores the enriched dataset on its release, commits the rest to
`main`, and GitHub Pages publishes the result. The data checks run before
anything is stored or committed, so a run that fails leaves the site as it
was. To run it at another time:

```bash
gh workflow run refresh-data.yml
```

### Checks

```bash
python3 scripts/test_extraction.py
python3 scripts/test_build_site_data.py
python3 scripts/test_scrape_wales_decisions.py    # the OCR tests need Tesseract
python3 scripts/test_enrich_tribunal_decisions.py
python3 scripts/test_full_dataset_store.py
python3 scripts/test_fetch_pdfs.py
python3 scripts/test_scrape_tribunal_decisions.py
python3 scripts/verify_data.py                    # --strict also fails on warnings
```

`.github/workflows/checks.yml` runs them on every pull request and on every
push to `main`.

## How the search works

The page loads `docs/data/decisions.json` (record metadata only) and searches
that directly. Full-text search uses a separate inverted index under
`docs/data/search/`, sharded on the first two letters of each term, so a query
downloads roughly 30 KB rather than the whole index.

Postings are base-36 delta-encoded document ids indexing into the `decisions`
array; `shards.json` lists the available prefixes. The most frequent adjacent
word pairs are indexed as single terms joined by `_`, so a two-word query like
`service charge` is answered as a phrase rather than as an AND over two words
that separately appear in most decisions.

A decision keeps its id from one refresh to the next. The builder reads the
previous `decisions.json`, keeps each decision at its old position and appends
new ones, so a weekly refresh rewrites only the shards holding words from new
decisions. The array is therefore in no date order; the page sorts results
itself.

Every word in a query must appear. There is no phrase search beyond the indexed
pairs, and words of four letters or more also match longer words starting with
them.

## Data notes

- `data/tribunal_decisions_full.json` is not in Git. It is stored on the
  [`full-dataset` release](https://github.com/tractorjuice/uk-tribunal-decisions/releases/tag/full-dataset);
  `python3 scripts/full_dataset_store.py pull` fetches it (needs the GitHub CLI).
- `case_reference` is **not** unique and is missing on a small number of
  records. Use `url` as the key.
- `case_reference` and `property_address` are both read from the decision's
  title on GOV.UK, which has no fixed layout. The reference is taken out
  wherever it sits and the rest is the address. A reference typed with small
  letters, spaces or the wrong marks between its parts is written out in the
  usual form; one with a part missing or wrong is kept as typed. Where a title
  has no reference, the first one in the decision's text is used. For about
  one decision in twenty-five the title and the text give different
  references, and nothing here says which is right.
- Wales decisions carry `decision_date_approximate: true`. The Wales tribunal
  publishes only a month and year, so the day in those dates is a placeholder.
- `data/tribunal_decisions.json` is the raw scrape, before repair. It still
  contains typo'd years and missing region codes. The corrected data is in
  `tribunal_decisions_full.json` and everything built from it. It lists what
  GOV.UK lists at the time of the crawl and nothing else, and is only written
  when the crawl returned every decision the API reported.
- `applicant` and `respondent` are read from the header at the top of each
  decision. Where the PDF's text puts the labels and the names in separate
  columns there is no telling which name is which, so they are left blank
  rather than guessed.
- `decision_outcome` is the first statement of what the tribunal decided:
  usually the first paragraph under a "Decision" heading, cut to about 300
  characters. It points to the finding and is not a summary of the whole
  decision. A decision with no such statement has none.
- A decision changed at its source is fetched again. For England the index
  records when GOV.UK last changed each decision (`updated_at`), and a decision
  is fetched again when that moves. The Wales site gives no such time, so each
  refresh reads again the detail pages of the 100 decisions checked longest
  ago, about nine weeks for all of them, and reads a PDF again when the page
  links a different one. A PDF the Wales tribunal replaces under the same
  address is not noticed.
- A few England decisions have no text: the PDF is a scan, or the decision
  was published as a Word document or with no attachment. They are listed and
  can be found by address or reference, but a search of the text does not find
  them, and they show no parties, judge or outcome. A decision that loses its
  text, because its PDF was replaced by a scan, loses those fields with it.
- The text of an England decision is what GOV.UK holds for it, and for some
  that is only part of the decision, often its first page, with the whole in
  the PDF. Only text of under 500 characters beside a PDF is treated as
  missing and read from the PDF. A longer part is not noticed, so a search of
  the text can miss words that are in the PDF. In a sample of 60 decisions
  with 1,000 to 5,000 characters of text, 20 had a PDF more than twice as
  long.
- A decision withdrawn at its source is removed here at the next refresh. A
  decision the source no longer lists is removed only once the source confirms
  it has gone, so a failed crawl removes nothing. See [PRIVACY.md](PRIVACY.md).
- `legal_acts_cited` only includes Acts whose year matches a real Act. OCR of
  scanned decisions corrupts years often enough that unrecognised ones are
  dropped rather than published — see `LEGAL_ACTS` in
  `scripts/extract_structured_fields.py`.

## Statistics

<!-- BEGIN:generated-stats -->
| Metric | Count |
|--------|-------|
| Decisions | 20,471 |
| Date range | 2001-05-28 to 2026-12-25 |
| Categories | 15 |
| Tribunal regions | 15 |
| With applicant | 19,080 (93.2%) |
| With respondent | 18,940 (92.5%) |
| With tribunal members | 17,093 (83.5%) |
| With presiding judge | 17,093 (83.5%) |
| With decision outcome | 14,705 (71.8%) |
| With financial amounts | 18,189 (88.9%) |
| With hearing date | 3,317 (16.2%) |
| With legal acts cited | 19,698 (96.2%) |

_Generated by `scripts/build_site_data.py` on 2026-12-22._
<!-- END:generated-stats -->

## API sources

- GOV.UK Search API — `https://www.gov.uk/api/search.json?filter_document_type=residential_property_tribunal_decision`
- GOV.UK Content API — `https://www.gov.uk/api/content/{path}`
- Wales Tribunal — `https://residentialpropertytribunal.gov.wales/decisions/{type_id}/{year_range}`

All three are public and need no authentication.

## Licence and privacy

The code is MIT licensed — see [LICENSE](LICENSE).

The decision data is public sector information licensed under the
[Open Government Licence v3.0](https://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/).
The OGL is a copyright licence and does not extend to personal data. These
records name individuals and their addresses, so please read
[PRIVACY.md](PRIVACY.md), which also explains how to ask for a record to be
corrected or removed.

This project is not affiliated with or endorsed by GOV.UK, HMCTS, the Welsh
Government, or any tribunal.
