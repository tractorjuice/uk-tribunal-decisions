#!/usr/bin/env python3
"""Unit tests for storing the enriched dataset on its release.

Run with `python3 scripts/test_full_dataset_store.py`. No network and no
GitHub CLI: the release is a stand-in.

The store refuses to replace a dataset with a smaller one and keeps the
previous copy for rollback. Both are right for a failed crawl and wrong for a
decision withdrawn at source: the refresh would stop in any week with more
withdrawals than new decisions, and the withdrawn text would stay downloadable
in the previous copy.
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
import full_dataset_store as store  # noqa: E402

OLDEST = "tribunal_decisions_full-20261201T041500Z-n5.json.gz"
PREVIOUS = "tribunal_decisions_full-20261208T041500Z-n5.json.gz"


class Release:
    """Stands in for the GitHub release and the `gh` calls made on it."""

    def __init__(self, *names, uploads_land=True):
        self.assets = [{"name": name, "size": 1} for name in names]
        self.uploads_land = uploads_land

    def gh(self, *args):
        if args[:2] == ("release", "upload"):
            archive = Path(args[3])
            if self.uploads_land:
                self.assets.append({"name": archive.name, "size": archive.stat().st_size})
        elif args[:2] == ("release", "delete-asset"):
            self.assets = [a for a in self.assets if a["name"] != args[3]]
        return ""

    def stored_assets(self):
        return sorted(self.assets, key=lambda a: a["name"])

    def names(self):
        return [a["name"] for a in self.stored_assets()]


class TestPush(unittest.TestCase):

    def push(self, release, records, withdrawn=None, allow_shrink=False):
        metadata = {} if withdrawn is None else {"withdrawn_at_source": withdrawn}
        dataset = {"metadata": metadata, "decisions": [{"url": str(n)} for n in range(records)]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "full.json"
            path.write_text(json.dumps(dataset), encoding="utf-8")
            with mock.patch.object(store, "gh", release.gh), \
                 mock.patch.object(store, "stored_assets", release.stored_assets), \
                 contextlib.redirect_stdout(io.StringIO()):
                store.push(path, allow_shrink)

    def test_a_dataset_smaller_by_its_withdrawn_records_is_stored(self):
        release = Release(PREVIOUS)
        self.push(release, records=4, withdrawn=1)
        self.assertTrue(release.names()[-1].endswith("-n4.json.gz"))

    def test_a_dataset_smaller_than_its_withdrawals_explain_is_refused(self):
        release = Release(PREVIOUS)
        with self.assertRaises(SystemExit):
            self.push(release, records=3, withdrawn=1)
        self.assertEqual(release.names(), [PREVIOUS])

    def test_every_older_copy_goes_once_withdrawn_records_are_out(self):
        # The previous copy still holds what was withdrawn.
        release = Release(OLDEST, PREVIOUS)
        self.push(release, records=4, withdrawn=1)
        self.assertEqual(len(release.names()), 1)
        self.assertTrue(release.names()[0].endswith("-n4.json.gz"))

    def test_the_previous_copy_is_kept_when_nothing_was_withdrawn(self):
        release = Release(OLDEST, PREVIOUS)
        self.push(release, records=6, withdrawn=0)
        self.assertEqual(release.names()[0], PREVIOUS)
        self.assertEqual(len(release.names()), 2)

    def test_a_dataset_from_before_the_count_was_recorded_is_stored_as_before(self):
        release = Release(OLDEST, PREVIOUS)
        self.push(release, records=6)
        self.assertEqual(len(release.names()), 2)

    def test_older_copies_stay_when_the_upload_does_not_land(self):
        release = Release(OLDEST, PREVIOUS, uploads_land=False)
        with self.assertRaises(SystemExit):
            self.push(release, records=4, withdrawn=1)
        self.assertEqual(release.names(), [OLDEST, PREVIOUS])


if __name__ == "__main__":
    unittest.main()
