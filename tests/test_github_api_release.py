# -*- coding: utf-8 -*-
"""Regression tests for stable GitHub Release selection."""

from email.message import Message
from io import BytesIO
import json
import os
import sys
import unittest
from unittest import mock
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from updater import github_api
from updater.releases import ReleaseFormatError, select_release_assets
from updater.version import is_newer, parse_version


class StableReleaseTests(unittest.TestCase):
    def _release(self, tag, *, draft=False, prerelease=False):
        return {
            "tag_name": tag,
            "draft": draft,
            "prerelease": prerelease,
            "published_at": "2026-01-01T00:00:00Z",
        }

    def _page(self, releases, link=""):
        context = mock.MagicMock()
        response = context.__enter__.return_value
        response.headers = Message()
        if link:
            response.headers["Link"] = link
        response.read.return_value = json.dumps(releases).encode("utf-8")
        return context

    def _requested_pages(self, requester):
        pages = []
        for call in requester.call_args_list:
            requested = urlsplit(call.args[0].full_url)
            self.assertEqual((requested.scheme, requested.netloc, requested.path),
                             ("https", "api.github.com", "/repos/owner/repo/releases"))
            params = parse_qs(requested.query)
            self.assertEqual(params["per_page"], ["100"])
            pages.append(int(params["page"][0]))
        return pages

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

    def test_unsorted_v100_release_is_selected_over_v99(self):
        tags = ("v8.9.9.99", "v8.9.9.98", "v8.9.9.97", "v8.9.9.100", "v8.9.9.96")
        with mock.patch.object(github_api, "urlopen", return_value=self._page(
                [self._release(tag) for tag in tags])) as requester:
            selected = github_api.get_latest_stable_release("owner", "repo")
        self.assertEqual(selected["tag_name"], "v8.9.9.100")
        self.assertEqual(self._requested_pages(requester), [1])

    def test_numeric_selection_accepts_long_final_components(self):
        tags = [f"v8.9.9.{suffix}" for suffix in (99, 100, 101, 999, 1000, 10000)]
        for index, tag in enumerate(tags):
            with self.subTest(tag=tag):
                self.assertTrue(github_api.is_stable_version_tag(tag))
                self.assertEqual(parse_version(tag), (8, 9, 9, int(tag.split(".")[-1])))
                if index:
                    previous = tags[index - 1]
                    self.assertTrue(is_newer(tag, previous))
                    self.assertFalse(is_newer(previous, tag))
                releases = [self._release(value) for value in tags[:index + 1]]
                with mock.patch.object(github_api, "_make_github_request", return_value=releases):
                    selected = github_api.get_latest_stable_release("owner", "repo")
                self.assertEqual(selected["tag_name"], tag)

    def test_highest_stable_release_can_be_on_a_later_page(self):
        first = self._page([self._release("v8.9.9.99")],
                           '<https://untrusted.invalid/releases?page=2>; rel="next"')
        second = self._page([self._release("v8.9.9.10000", draft=True),
                             self._release("v8.9.9.9999", prerelease=True),
                             self._release("v8.9.9.9998-rc1"),
                             self._release("v8.9.9.1000")],
                            '<https://api.github.com/repositories/1/releases?page=1>; rel="prev"')
        with mock.patch.object(github_api, "urlopen", side_effect=[first, second]) as requester:
            selected = github_api.get_latest_stable_release("owner", "repo")
        self.assertEqual(selected["tag_name"], "v8.9.9.1000")
        self.assertEqual(self._requested_pages(requester), [1, 2])

    def test_network_error_retries_same_page_before_selecting(self):
        first = self._page([self._release("v8.9.9.99")],
                           '<https://api.github.com/repositories/1/releases?page=2>; rel="next"')
        second = self._page([self._release("v8.9.9.101")])
        with mock.patch.object(github_api, "urlopen",
                               side_effect=[first, URLError("timed out"), second]) as requester:
            with mock.patch.object(github_api.time, "sleep") as delay:
                selected = github_api.get_latest_stable_release("owner", "repo")
        self.assertEqual(selected["tag_name"], "v8.9.9.101")
        self.assertEqual(self._requested_pages(requester), [1, 2, 2])
        delay.assert_called_once_with(github_api.GITHUB_API_RETRY_DELAY)

    def test_later_page_rate_limit_does_not_return_partial_maximum(self):
        first = self._page([self._release("v8.9.9.99")],
                           '<https://api.github.com/repositories/1/releases?page=2>; rel="next"')
        rate_limit = HTTPError("", 403, "Forbidden", {},
                               BytesIO(b'{"message":"API rate limit exceeded"}'))
        with mock.patch.object(github_api, "urlopen", side_effect=[first, rate_limit]) as requester:
            with self.assertRaises(github_api.GitHubRateLimitError):
                github_api.get_latest_stable_release("owner", "repo")
        self.assertEqual(self._requested_pages(requester), [1, 2])

    def test_remaining_pages_beyond_limit_fail_explicitly(self):
        pages = [self._page([self._release("v8.9.9.99")],
                            f'<https://api.github.com/repositories/1/releases?page={i}>; rel="next"')
                 for i in (2, 3)]
        with mock.patch.object(github_api, "GITHUB_RELEASES_MAX_PAGES", 2):
            with mock.patch.object(github_api, "urlopen", side_effect=pages) as requester:
                with self.assertRaisesRegex(github_api.GitHubAPIError, "2-page"):
                    github_api.get_latest_stable_release("owner", "repo")
        self.assertEqual(self._requested_pages(requester), [1, 2])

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
