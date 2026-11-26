# -*- coding: utf-8 -*-
"""Regression tests for stable GitHub Release selection."""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from updater import github_api
from updater.releases import ReleaseFormatError, select_release_assets


class StableReleaseTests(unittest.TestCase):
    def _release(self, tag, *, draft=False, prerelease=False):
        return {
            "tag_name": tag,
            "draft": draft,
            "prerelease": prerelease,
            "published_at": "2026-01-01T00:00:00Z",
        }

    def test_only_numeric_stable_release_is_selected(self):
        releases = [
            self._release("test-v8.9.9.68"),
            self._release("bootstrap-v8.9.9.67"),
            self._release("v8.9.9.66", draft=True),
            self._release("v8.9.9.65", prerelease=True),
            self._release("v8.9.9.64"),
        ]
        with mock.patch.object(github_api, "_make_github_request",
                               return_value=releases):
            result = github_api.get_latest_stable_release("owner", "repo")
        self.assertEqual(result["tag_name"], "v8.9.9.64")

    def test_rejects_test_bootstrap_and_prerelease_suffixes(self):
        for tag in ("test-v8.9.9.68", "bootstrap-v8.9.9.67",
                    "v8.9.9.66-beta", "v8.9.9.66-alpha", "v8.9.9.66-rc1"):
            self.assertFalse(github_api.is_stable_version_tag(tag))

    def test_no_stable_release_returns_none(self):
        releases = [
            self._release("v8.9.9.66", draft=True),
            self._release("v8.9.9.67", prerelease=True),
            self._release("test-v8.9.9.68"),
        ]
        with mock.patch.object(github_api, "_make_github_request",
                               return_value=releases):
            self.assertIsNone(
                github_api.get_latest_stable_release("owner", "repo"))

    def test_release_without_checksum_is_not_installable(self):
        assets = [{
            "name": "relay-manager-8.9.9.66.tar.gz",
            "browser_download_url": "https://github.com/o/r/releases/download/v8.9.9.66/a.tar.gz",
            "state": "uploaded",
        }]
        with self.assertRaises(ReleaseFormatError):
            select_release_assets(assets, "v8.9.9.66", False)


if __name__ == "__main__":
    unittest.main()
