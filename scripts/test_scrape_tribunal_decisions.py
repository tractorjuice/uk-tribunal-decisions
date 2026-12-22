#!/usr/bin/env python3
"""Unit tests for the England index scraper.

Run with `python3 scripts/test_scrape_tribunal_decisions.py`. No network: the
GOV.UK Search API is a stand-in.

The crawl stopped quietly when a batch came back empty and wrote whatever it
had, over the index already on disk. A decision missing from the index is what
the enricher asks GOV.UK about as possibly withdrawn, so a short index has to
stop the run, not pass for a complete one.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import scrape_tribunal_decisions as scraper  # noqa: E402


def result(n):
    """A Search API result for an invented decision."""
    return {
        "title": f"{n} Example Road, London: LON/00AA/LSC/2020/{n:04d}",
        "link": f"/residential-property-tribunal-decisions/{n}-example-road-lon-00aa-lsc-2020-{n:04d}",
        "public_timestamp": "2020-01-01T00:00:00Z",
        "tribunal_decision_category": "leasehold-disputes-management",
        "tribunal_decision_decision_date": "2020-01-01",
    }


class SearchApi:
    """Stands in for fetch_batch. `crawls` holds what the index looks like on
    each crawl in turn: a list of results, or a function of (start, count).
    The last one is served for any further crawl."""

    def __init__(self, *crawls, totals=None):
        self.crawls = list(crawls)
        self.totals = totals  # the total reported on each request, in order
        self.crawl = -1
        self.requests = []

    def __call__(self, start, count, session):
        self.requests.append((start, count))
        if start == 0 and count == 1:  # the question every crawl opens with
            self.crawl = min(self.crawl + 1, len(self.crawls) - 1)
        index = self.crawls[max(self.crawl, 0)]
        if callable(index):
            return index(start, count)
        total = self.totals.pop(0) if self.totals else len(index)
        return {"total": total, "results": index[start:start + count]}


class Cache:
    """GOV.UK's cache in front of the Search API. An answer is kept for five
    minutes and given again to whoever asks the same question. Time passes
    only while the scraper sleeps."""

    def __init__(self, api, keep=300):
        self.api = api
        self.keep = keep
        self.now = 0
        self.held = {}

    def sleep(self, seconds):
        self.now += seconds

    def __call__(self, start, count, session):
        at, answer = self.held.get((start, count), (None, None))
        if at is None or self.now - at >= self.keep:
            at, answer = self.now, self.api(start, count, session)
            self.held[(start, count)] = (at, answer)
        return answer


def crawl(api, batch_size=2):
    with mock.patch.object(scraper, "fetch_batch", api), \
         mock.patch.object(scraper.time, "sleep", getattr(api, "sleep", mock.Mock())), \
         contextlib.redirect_stdout(io.StringIO()):
        return scraper.scrape_all_decisions(batch_size=batch_size)


def crawl_once(api, batch_size=2):
    """One pass over the index, as crawl_index() makes it."""
    with mock.patch.object(scraper, "fetch_batch", api), \
         mock.patch.object(scraper.time, "sleep", getattr(api, "sleep", mock.Mock())), \
         contextlib.redirect_stdout(io.StringIO()):
        return scraper.crawl_index(batch_size, session=None)


class TestCrawl(unittest.TestCase):

    def test_a_complete_crawl_returns_every_decision(self):
        db = crawl(SearchApi([result(n) for n in range(5)]))
        self.assertEqual(len(db["decisions"]), 5)
        self.assertEqual(db["metadata"]["total_decisions"], 5)

    def test_an_empty_batch_before_the_end_stops_the_run(self):
        def cut_short(start, count):
            every = [result(n) for n in range(6)]
            return {"total": 6, "results": every[start:start + count] if start < 2 else []}

        with self.assertRaises(SystemExit):
            crawl(SearchApi(cut_short))

    def test_a_crawl_short_of_the_reported_total_stops_the_run(self):
        def one_missing(start, count):
            every = [result(n) for n in range(5)]
            return {"total": 6, "results": every[start:start + count]}

        with self.assertRaises(SystemExit):
            crawl(SearchApi(one_missing))

    def test_an_index_reported_as_empty_stops_the_run(self):
        with self.assertRaises(SystemExit):
            crawl(SearchApi([]))

    def test_a_decision_returned_twice_means_the_crawl_is_run_again(self):
        # The windows moved under the crawl: one decision came back twice and
        # another was skipped.
        shifted = [result(0), result(1), result(1), result(3)]
        settled = [result(n) for n in range(4)]
        api = SearchApi(shifted, settled)
        db = crawl(api)
        self.assertEqual(sorted(d["url"] for d in db["decisions"]),
                         sorted(scraper.BASE_URL + result(n)["link"] for n in range(4)))

    def test_an_index_that_changed_during_the_crawl_is_crawled_again(self):
        # Four decisions when the crawl started, five by its second batch.
        grown = [result(n) for n in range(5)]
        api = SearchApi(grown[:4], grown, totals=[4, 4, 5])
        db = crawl(api)
        self.assertEqual(len(db["decisions"]), 5)

    def test_it_gives_up_after_a_few_crawls(self):
        api = SearchApi([result(0), result(0)])
        with self.assertRaises(SystemExit):
            crawl(api)
        crawls_started = sum(1 for r in api.requests if r == (0, 1))
        self.assertEqual(crawls_started, scraper.CRAWL_ATTEMPTS)


class TestBehindTheCache(unittest.TestCase):
    """GOV.UK keeps each answer of the Search API for five minutes and gives
    it again to anyone who asks the same question. On 17 December 2026 a crawl
    came back three decisions short. The two crawls that followed within
    seconds were given the same answers, and the run stopped."""

    def test_a_total_that_moves_between_batches_is_noticed(self):
        # The total used to be asked for again when the crawl ended. That is
        # the question the crawl began with, so the cache gave the first
        # answer back and the two could not differ.
        every = [result(n) for n in range(5)]
        asked = []

        def growing(start, count, session):
            asked.append(start)
            index = every if len(asked) > 2 else every[:4]  # a fifth is published
            return {"total": len(index), "results": index[start:start + count]}

        with self.assertRaises(scraper.IncompleteCrawl):
            crawl_once(Cache(growing))

    def test_a_crawl_is_repeated_only_once_the_cache_has_let_go(self):
        # One decision came back twice and another not at all. The index has
        # settled by the time anyone asks again, but an answer the cache still
        # holds is the first crawl's answer.
        shifted = [result(0), result(1), result(1), result(3)]
        settled = [result(n) for n in range(4)]
        try:
            db = crawl(Cache(SearchApi(shifted, settled)))
        except SystemExit as stopped:
            self.fail(f"the run stopped: {stopped}")
        self.assertEqual(len(db["decisions"]), 4)


class TestWhatAnIncompleteCrawlReports(unittest.TestCase):
    """All that was recorded of the crawl of 17 December was "19,506 distinct
    decisions returned, 19,509 reported", which does not say whether three
    came back twice or three never came. The run log is public, so the report
    gives numbers and places in the index, never a decision."""

    def reported(self, api):
        with self.assertRaises(scraper.IncompleteCrawl) as stopped:
            crawl_once(api)
        said = str(stopped.exception)
        self.assertNotIn("xample", said)
        return said

    def test_it_says_how_many_results_were_repeats_and_in_which_batch(self):
        shifted = [result(0), result(1), result(1), result(3), result(4)]
        said = self.reported(SearchApi(shifted))
        self.assertIn("4 distinct decisions returned, 5 reported", said)
        self.assertIn("5 results in all, 1 a repeat", said)
        self.assertIn("start=2", said)

    def test_it_says_which_batch_came_back_short(self):
        def one_missing(start, count):
            every = [result(n) for n in range(5)]
            return {"total": 6, "results": every[start:start + count]}

        said = self.reported(SearchApi(one_missing))
        self.assertIn("5 results in all, 0 a repeat", said)
        self.assertIn("short of results: start=4", said)


class TestIndexEntry(unittest.TestCase):

    def test_the_api_is_asked_when_each_decision_last_changed(self):
        self.assertIn("updated_at", scraper.FIELDS)

    def test_the_entry_keeps_when_gov_uk_last_changed_the_decision(self):
        # The enricher fetches a decision again when this moves.
        entry = scraper.process_result({**result(1), "updated_at": "2026-12-11T16:30:00.000+00:00"})
        self.assertEqual(entry["updated_at"], "2026-12-11T16:30:00.000+00:00")


class TestTitle(unittest.TestCase):
    """A title is not always "Address: REFERENCE".

    About 2,200 of 19,400 put the reference first, or join the two with a
    dash, a comma or only a space. The parser gave those no reference and the
    whole title as the address, so the site showed the reference inside the
    address. An older parser took whatever followed the last colon, and about
    150 addresses were published as references.
    """

    ADDRESS = "1 Example Road, London E1 1AA"
    REF = "LON/00AB/LSC/2026/0001"

    def parse(self, title):
        parsed = scraper.parse_title(title)
        return parsed["property_address"], parsed["case_reference"]

    def test_the_usual_title_is_an_address_a_colon_and_a_reference(self):
        self.assertEqual(self.parse(f"{self.ADDRESS}: {self.REF}"), (self.ADDRESS, self.REF))

    def test_the_reference_may_come_first(self):
        self.assertEqual(self.parse(f"{self.REF}: {self.ADDRESS}"), (self.ADDRESS, self.REF))
        self.assertEqual(self.parse(f"{self.REF} {self.ADDRESS}"), (self.ADDRESS, self.REF))

    def test_a_dash_a_semicolon_or_a_comma_may_join_them(self):
        for mark in (" - ", " – ", "; ", ", ", "/ "):
            with self.subTest(mark=mark):
                self.assertEqual(self.parse(f"{self.ADDRESS}{mark}{self.REF}"),
                                 (self.ADDRESS, self.REF))

    def test_brackets_or_an_underscore_round_the_reference_are_dropped(self):
        self.assertEqual(self.parse(f"{self.ADDRESS}: [{self.REF}]"), (self.ADDRESS, self.REF))
        self.assertEqual(self.parse(f"{self.ADDRESS}_ {self.REF}"), (self.ADDRESS, self.REF))

    def test_only_a_space_may_join_them(self):
        self.assertEqual(self.parse(f"{self.ADDRESS}  {self.REF}"), (self.ADDRESS, self.REF))

    def test_characters_that_cannot_be_seen_are_removed(self):
        # Zero-width spaces, pasted in with the text. One in front of a
        # reference hid it from the parser.
        title = f"{self.ADDRESS}\u200b: \u200b\u200b{self.REF}\u200b"
        self.assertEqual(self.parse(title), (self.ADDRESS, self.REF))

    def test_a_reference_in_small_letters_is_put_in_capitals(self):
        self.assertEqual(self.parse(f"{self.ADDRESS}: lon/00ab/lsc/2026/0001"),
                         (self.ADDRESS, self.REF))

    def test_a_space_inside_a_reference_is_closed_up(self):
        self.assertEqual(self.parse(f"{self.ADDRESS}: LON/ 00AB/LSC/2026/0001"),
                         (self.ADDRESS, self.REF))
        self.assertEqual(self.parse(f"LON/00 AB/LSC/2026/0001 : {self.ADDRESS}"),
                         (self.ADDRESS, self.REF))

    def test_other_marks_between_the_parts_of_a_reference_become_slashes(self):
        for typed in ("LON_00AB_LSC_2026_0001", "LON-00AB-LSC-2026-0001", "LON.00AB/LSC/2026/0001"):
            with self.subTest(typed=typed):
                self.assertEqual(self.parse(f"{self.ADDRESS}: {typed}"), (self.ADDRESS, self.REF))

    def test_a_slash_left_out_of_a_reference_is_put_back(self):
        self.assertEqual(self.parse(f"{self.ADDRESS}: LON00AB/LSC/2026/0001"),
                         (self.ADDRESS, self.REF))
        self.assertEqual(self.parse(f"{self.ADDRESS} - LON/00AB/LSC2026/0001"),
                         (self.ADDRESS, self.REF))

    def test_the_letters_some_references_begin_with_are_kept(self):
        self.assertEqual(self.parse(f"{self.ADDRESS} - NS/LON/00AB/HMF/2021/0120"),
                         (self.ADDRESS, "NS/LON/00AB/HMF/2021/0120"))

    def test_a_lands_chamber_reference_is_a_reference(self):
        self.assertEqual(self.parse("LC-2024-000475 Example Leisure Centre, Sutton SM3 8EP"),
                         ("Example Leisure Centre, Sutton SM3 8EP", "LC-2024-000475"))
        self.assertEqual(self.parse("Example Farm, Towcester NN12 7LL: LC – 2019 – 000826"),
                         ("Example Farm, Towcester NN12 7LL", "LC-2019-000826"))

    def test_two_references_are_both_kept(self):
        title = f"{self.ADDRESS} - {self.REF} and LON/00AB/LVM/2026/0011"
        self.assertEqual(self.parse(title),
                         (self.ADDRESS, f"{self.REF} & LON/00AB/LVM/2026/0011"))
        title = f"{self.REF} & LON/00AB/LVM/2026/0011: {self.ADDRESS}"
        self.assertEqual(self.parse(title),
                         (self.ADDRESS, f"{self.REF} & LON/00AB/LVM/2026/0011"))

    def test_a_reference_before_the_last_colon_is_not_left_in_the_address(self):
        # Two cases in one title, each with its colon. Splitting at the last
        # colon alone left the first reference in the address.
        title = f"{self.ADDRESS}: LON/00AB/LSC/2025/0108: {self.REF}"
        self.assertEqual(self.parse(title), (self.ADDRESS, f"LON/00AB/LSC/2025/0108 & {self.REF}"))
        title = f"{self.ADDRESS}: LON/00AB/HNA/2025/0001 & 2 Example Street, London E1 2BB: {self.REF}"
        self.assertEqual(self.parse(title), (self.ADDRESS, f"LON/00AB/HNA/2025/0001 & {self.REF}"))

    def test_further_case_numbers_stay_with_the_reference(self):
        self.assertEqual(self.parse("Example Park: MAN/ 16UB/PHI/2023/0312, 0313,  0314"),
                         ("Example Park", "MAN/16UB/PHI/2023/0312, 0313, 0314"))

    def test_a_note_after_the_reference_is_not_the_address(self):
        for note in (": Revised", ":Relisted", ": PAPERREMOTE", "."):
            with self.subTest(note=note):
                self.assertEqual(self.parse(f"{self.ADDRESS}: {self.REF}{note}"),
                                 (self.ADDRESS, self.REF))

    def test_a_reference_with_a_part_wrong_is_taken_as_typed(self):
        # Not for this script to guess which part is wrong.
        for typed in ("LON/00/00AB/LSC/2026/0001", "LON/00AB/2026/0001", "LON/OOAB/LS/C/2026/0001"):
            with self.subTest(typed=typed):
                self.assertEqual(self.parse(f"{self.ADDRESS} - {typed}"), (self.ADDRESS, typed))

    def test_a_letter_o_typed_for_a_zero_is_left_as_typed(self):
        self.assertEqual(self.parse(f"{self.ADDRESS} LON/OOAB/LSC/2026/0001"),
                         (self.ADDRESS, "LON/OOAB/LSC/2026/0001"))

    def test_a_title_with_no_reference_is_all_address(self):
        self.assertEqual(self.parse(self.ADDRESS), (self.ADDRESS, ""))

    def test_an_address_with_a_colon_and_no_reference_is_all_address(self):
        title = "Flat 2: The Annexe, 1 Example Road, Nottingham NG1 1AA"
        self.assertEqual(self.parse(title), (title, ""))

    def test_a_colon_left_at_the_end_is_dropped(self):
        self.assertEqual(self.parse(f"{self.ADDRESS}:"), (self.ADDRESS, ""))

    def test_a_place_name_is_not_a_reference(self):
        # Each begins with the letters of a regional office.
        for title in ("Manor House, Chichester Road, Birmingham B1 1AA",
                      "Havering Court, Cambridge Road, London E1 1AA",
                      "Flats 1/2/3, 2020/2024 London Road, Manchester M1 1AA"):
            with self.subTest(title=title):
                self.assertEqual(self.parse(title), (title, ""))

    def test_the_region_is_read_from_the_reference_wherever_it_is(self):
        entry = scraper.process_result({**result(1), "title": f"MAN/00AB/LSC/2026/0001 - {self.ADDRESS}"})
        self.assertEqual(entry["region_code"], "MAN")
        self.assertEqual(entry["case_reference"], "MAN/00AB/LSC/2026/0001")
        self.assertEqual(entry["property_address"], self.ADDRESS)


class TestRun(unittest.TestCase):
    """main(), with the index on disk in a temporary directory."""

    def run_main(self, api, existing, *args):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "tribunal_decisions.json"
            if existing is not None:
                output.write_text(json.dumps(existing), encoding="utf-8")
            argv = ["scrape", "--output", str(output), "--batch-size", "50", *args]
            stopped = None
            with mock.patch.object(sys, "argv", argv), \
                 mock.patch.object(scraper, "fetch_batch", api), \
                 mock.patch.object(scraper.time, "sleep"), \
                 contextlib.redirect_stdout(io.StringIO()):
                try:
                    scraper.main()
                except SystemExit as exc:
                    stopped = exc
            written = json.loads(output.read_text(encoding="utf-8")) if output.exists() else None
            return stopped, written

    def index_of(self, count):
        return {"metadata": {}, "decisions": [{"url": f"https://www.gov.uk/{n}"}
                                              for n in range(count)]}

    def test_an_incomplete_crawl_leaves_the_index_on_disk_alone(self):
        def cut_short(start, count):
            return {"total": 200, "results": [result(n) for n in range(50)] if start == 0 else []}

        before = self.index_of(200)
        stopped, written = self.run_main(SearchApi(cut_short), before)
        self.assertTrue(stopped and stopped.code)
        self.assertEqual(written, before)

    def test_an_index_that_has_lost_many_decisions_is_not_written(self):
        # A crawl that agrees with the API can still be wrong, if the API is.
        before = self.index_of(200)
        stopped, written = self.run_main(SearchApi([result(n) for n in range(100)]), before)
        self.assertTrue(stopped and stopped.code)
        self.assertEqual(written, before)

    def test_it_is_written_when_the_loss_is_allowed(self):
        stopped, written = self.run_main(SearchApi([result(n) for n in range(100)]),
                                         self.index_of(200), "--allow-shrink")
        self.assertIsNone(stopped)
        self.assertEqual(len(written["decisions"]), 100)

    def test_a_few_withdrawn_decisions_do_not_hold_the_index_back(self):
        stopped, written = self.run_main(SearchApi([result(n) for n in range(197)]),
                                         self.index_of(200))
        self.assertIsNone(stopped)
        self.assertEqual(len(written["decisions"]), 197)

    def test_a_first_crawl_needs_no_index_on_disk(self):
        stopped, written = self.run_main(SearchApi([result(n) for n in range(3)]), None)
        self.assertIsNone(stopped)
        self.assertEqual(len(written["decisions"]), 3)


if __name__ == "__main__":
    unittest.main()
