"""Network-free tests for the optional Playwright browser adapter.

No test in this module launches Chromium or touches the network. Browser
behaviour itself is exercised by the strategy-D tests with FakeBrowser.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import playwright_browser  # noqa: E402
import zara  # noqa: E402

URL = (
    "https://www.zara.com/es/es/cazadora-relaxed-fit-efecto-piel-"
    "p08281401.html?v1=547126797&v2=2436823"
)


class PlaywrightBrowserTests(unittest.TestCase):
    def test_missing_playwright_raises_browser_unavailable(self):
        browser = playwright_browser.PlaywrightBrowser()
        try:
            with mock.patch.dict(
                sys.modules, {"playwright.sync_api": None}
            ):
                with self.assertRaises(
                    zara.ZaraBrowserUnavailable
                ) as caught:
                    browser.fetch_html(URL)
        finally:
            browser.close()

        self.assertEqual(caught.exception.kind, "browser_unavailable")
        self.assertIn("Playwright", caught.exception.message)

    def test_close_is_idempotent_without_starting(self):
        browser = playwright_browser.PlaywrightBrowser()
        browser.close()
        browser.close()

    def test_fetch_after_close_raises_browser_error(self):
        browser = playwright_browser.PlaywrightBrowser()
        browser.close()

        with self.assertRaises(zara.ZaraBrowserError) as caught:
            browser.fetch_html(URL)

        self.assertEqual(caught.exception.kind, "browser_error")
        self.assertIn("closed", caught.exception.message)

    def test_context_manager_closes(self):
        with playwright_browser.PlaywrightBrowser() as browser:
            self.assertIsInstance(
                browser, playwright_browser.PlaywrightBrowser
            )

        with self.assertRaises(zara.ZaraBrowserError):
            browser.fetch_html(URL)

    def test_invalid_timeout_is_rejected(self):
        with self.assertRaises(ValueError):
            playwright_browser.PlaywrightBrowser(timeout_seconds=0)

    def test_empty_url_is_rejected(self):
        with playwright_browser.PlaywrightBrowser() as browser:
            with self.assertRaises(zara.ZaraBrowserError):
                browser.fetch_html("   ")


if __name__ == "__main__":
    unittest.main()
