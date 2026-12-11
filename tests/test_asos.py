"""Network-free tests for the ASOS product-page client."""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asos  # noqa: E402  (path setup must happen before the import)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
FIXTURE_HTML = (FIXTURES / "asos_pdp_es.html").read_text(encoding="utf-8")

ES_URL = (
    "https://www.asos.com/es/vestido-midi-estampado/prd/208158185/"
    "?cta=1#reviews"
)
US_URL = (
    "https://us.asos.com/asos-design/vestido-midi-estampado/prd/208158185"
    "?utm_source=test#size-guide"
)
CATEGORY_URL = "https://www.asos.com/es/mujer/vestidos/cat/?cid=8799"


class FakeResponse:
    """Minimal ``requests.Response`` stand-in used by the HTTP tests."""

    def __init__(self, status_code: int, text: str, headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}
        self.content = text.encode("utf-8")


class FakeSession:
    """Queue of fake responses; records every URL and request kwargs."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if not self.responses:
            raise AssertionError(f"unexpected HTTP request to {url}")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeBrowserError(Exception):
    """Browser exception carrying the attributes the ASOS client maps."""

    def __init__(self, message: str, kind: str):
        super().__init__(message)
        self.message = message
        self.kind = kind


class FakeBrowser:
    """Queue of browser payloads; records every rendered URL."""

    def __init__(self, *pages):
        self.pages = list(pages)
        self.calls = []

    def fetch_html(self, url):
        self.calls.append(url)
        if not self.pages:
            raise AssertionError(f"unexpected browser fetch of {url}")
        item = self.pages.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def fetch_fixture(html: str | None = None):
    ref = asos.parse_product_url(ES_URL)
    browser = FakeBrowser(FIXTURE_HTML if html is None else html)
    product = asos.fetch_product(
        ref,
        FakeSession(),
        browser=browser,
        min_interval=0,
    )
    return product, browser


def size_map(product):
    return {
        size.label: size
        for _color, size in product.all_sizes
    }


class URLParsingTests(unittest.TestCase):
    def test_es_product_url_with_query_and_hash(self):
        ref = asos.parse_product_url(ES_URL)
        self.assertEqual(ref.host, "www.asos.com")
        self.assertEqual(ref.store, "es")
        self.assertEqual(ref.product_id, "208158185")
        self.assertEqual(ref.slug, "vestido-midi-estampado")
        self.assertEqual(
            ref.original_url,
            "https://www.asos.com/es/vestido-midi-estampado/prd/208158185",
        )

    def test_us_subdomain_url_without_store_prefix(self):
        ref = asos.parse_product_url(US_URL)
        self.assertEqual(ref.host, "us.asos.com")
        self.assertEqual(ref.store, "")
        self.assertEqual(ref.product_id, "208158185")
        self.assertEqual(ref.slug, "vestido-midi-estampado")
        self.assertEqual(
            ref.original_url,
            "https://us.asos.com/asos-design/vestido-midi-estampado/"
            "prd/208158185",
        )

    def test_store_prefix_and_trailing_slash(self):
        ref = asos.parse_product_url(
            "https://www.asos.com/us/vestido-midi/prd/208158185/"
        )
        self.assertEqual(ref.store, "us")
        self.assertEqual(ref.slug, "vestido-midi")
        self.assertEqual(
            ref.original_url,
            "https://www.asos.com/us/vestido-midi/prd/208158185",
        )

    def test_category_url_rejected(self):
        with self.assertRaises(asos.AsosError) as caught:
            asos.parse_product_url(CATEGORY_URL)
        self.assertEqual(caught.exception.kind, "not_a_product")

    def test_non_asos_host_rejected(self):
        with self.assertRaises(asos.AsosError) as caught:
            asos.parse_product_url(
                "https://www.example.com/es/vestido/prd/208158185"
            )
        self.assertEqual(caught.exception.kind, "unsupported_retailer")

    def test_similar_host_is_not_asos(self):
        self.assertFalse(asos.is_asos_host("notasos.com"))
        self.assertFalse(asos.is_asos_host("asos.com.evil.example"))
        self.assertTrue(asos.is_asos_host("asos.com"))
        self.assertTrue(asos.is_asos_host("WWW.ASOS.COM"))


class FixtureParsingTests(unittest.TestCase):
    def test_product_metadata_and_strategy(self):
        product, browser = fetch_fixture()
        self.assertEqual(product.name, "Vestido midi estampado")
        self.assertEqual(product.strategy, "browser")
        self.assertEqual(browser.calls, [product.ref.original_url])
        self.assertEqual(product.ref.product_id, "208158185")
        self.assertEqual(len(product.colors), 1)

        color = product.colors[0]
        self.assertEqual(color.color_id, "208158195")
        self.assertEqual(color.name, "Estampado naranja")
        self.assertEqual(len(color.sizes), 4)
        self.assertEqual(len(product.all_sizes), 4)

    def test_fetched_at_is_utc(self):
        product, _browser = fetch_fixture()
        self.assertIsNotNone(product.fetched_at.tzinfo)
        self.assertEqual(product.fetched_at.utcoffset(), timezone.utc.utcoffset(None))
        self.assertLess(
            abs(
                (datetime.now(timezone.utc) - product.fetched_at)
                .total_seconds()
            ),
            60,
        )

    def test_join_by_variant_id_and_stock_flags(self):
        product, _browser = fetch_fixture()
        sizes = size_map(product)

        self.assertIn("EU 32", sizes)
        self.assertIn("EU 34", sizes)
        self.assertIn("EU 36", sizes)
        self.assertIn("EU 38", sizes)

        # EU 32 is isAvailable=false in the product block, but the stock block
        # says isInStock=true: the stock block must win.
        self.assertEqual(sizes["EU 32"].status, asos.IN_STOCK)
        self.assertEqual(sizes["EU 32"].sku, "142913003")
        self.assertTrue(sizes["EU 32"].low_stock)
        self.assertEqual(sizes["EU 32"].price_amount, 59.99)
        self.assertEqual(sizes["EU 32"].price_currency, "EUR")

        # EU 34 is isAvailable=true in the product block, but the stock block
        # says isInStock=false: out of stock, not in stock.
        self.assertEqual(sizes["EU 34"].status, asos.OUT_OF_STOCK)
        self.assertEqual(sizes["EU 34"].sku, "142913004")
        self.assertFalse(sizes["EU 34"].low_stock)

        self.assertEqual(sizes["EU 36"].status, asos.COMING_SOON)
        self.assertEqual(sizes["EU 36"].sku, "142913005")
        self.assertEqual(sizes["EU 36"].price_amount, 55.0)

        # EU 38 has no stock variant entry at all.
        self.assertEqual(sizes["EU 38"].status, asos.UNKNOWN)
        self.assertEqual(sizes["EU 38"].sku, "142913006")

    def test_price_variant_and_product_fallback(self):
        product, _browser = fetch_fixture()
        sizes = size_map(product)

        self.assertEqual(sizes["EU 32"].price_amount, 59.99)
        self.assertEqual(sizes["EU 32"].price_currency, "EUR")
        # EU 34 has no variant price, so productPrice.current is used.
        self.assertEqual(sizes["EU 34"].price_amount, 63.74)
        self.assertEqual(sizes["EU 34"].price_currency, "EUR")
        self.assertEqual(sizes["EU 36"].price_amount, 55.0)
        # EU 38 has neither variant stock nor variant price.
        self.assertEqual(sizes["EU 38"].price_amount, 63.74)
        self.assertEqual(sizes["EU 38"].price_currency, "EUR")

    def test_price_currency_can_be_at_the_top_level(self):
        # Real ASOS payloads often keep the currency outside "current":
        # {"currency": "EUR", "current": {"value": 59.99}}.
        html = FIXTURE_HTML.replace(
            '"productPrice":{"current":{"value":63.74,"currency":"EUR"}}',
            '"productPrice":{"currency":"EUR","current":{"value":63.74}}',
        ).replace(
            '"price":{"current":{"value":59.99,"currency":"EUR"}}',
            '"price":{"currency":"EUR","current":{"value":59.99}}',
        )
        self.assertIn(
            '"price":{"currency":"EUR","current":{"value":59.99}}',
            html,
        )
        self.assertIn(
            '"productPrice":{"currency":"EUR","current":{"value":63.74}}',
            html,
        )

        product, _browser = fetch_fixture(html)

        in_stock = asos.select_size(product, "EU 32")
        self.assertEqual(in_stock.price_amount, 59.99)
        self.assertEqual(in_stock.price_currency, "EUR")

        # No variant price for EU 34: productPrice must keep its top-level EUR.
        fallback = asos.select_size(product, "EU 34")
        self.assertEqual(fallback.price_amount, 63.74)
        self.assertEqual(fallback.price_currency, "EUR")


class SelectSizeTests(unittest.TestCase):
    def setUp(self):
        self.product, _browser = fetch_fixture()

    def test_select_size_for_every_status(self):
        cases = (
            ("EU 32", asos.IN_STOCK, 59.99, True),
            ("EU 34", asos.OUT_OF_STOCK, 63.74, False),
            ("EU 36", asos.COMING_SOON, 55.0, False),
            ("EU 38", asos.UNKNOWN, 63.74, False),
        )
        for label, status, price, low_stock in cases:
            with self.subTest(label=label):
                result = asos.select_size(self.product, label)
                self.assertEqual(result.status, status)
                self.assertEqual(result.size_label, label)
                self.assertEqual(result.price_amount, price)
                self.assertEqual(result.price_currency, "EUR")
                self.assertEqual(result.low_stock, low_stock)

    def test_select_size_normalizes_case_and_spaces(self):
        result = asos.select_size(self.product, "  eu   32  ")
        self.assertEqual(result.size_label, "EU 32")
        self.assertEqual(result.sku, "142913003")
        self.assertEqual(result.status, asos.IN_STOCK)

    def test_size_result_fields(self):
        result = asos.select_size(self.product, "EU 32")
        self.assertEqual(result.product_name, "Vestido midi estampado")
        self.assertEqual(
            result.product_url,
            "https://www.asos.com/es/vestido-midi-estampado/prd/208158185",
        )
        self.assertEqual(result.color_id, "208158195")
        self.assertEqual(result.color_name, "Estampado naranja")
        self.assertEqual(result.sku, "142913003")
        self.assertEqual(result.ref, self.product.ref)
        self.assertTrue(result.low_stock)

    def test_unknown_size_raises_with_available_sizes(self):
        with self.assertRaises(asos.AsosSizeNotFound) as caught:
            asos.select_size(self.product, "EU 99")
        self.assertEqual(caught.exception.kind, "size_not_found")
        self.assertIn("EU 99", caught.exception.message)
        self.assertIn("EU 32", caught.exception.message)

    def test_color_hint_by_id_and_name(self):
        by_id = asos.select_size(
            self.product, "EU 32", color_hint="208158195"
        )
        by_name = asos.select_size(
            self.product, "EU 32", color_hint="estampado naranja"
        )
        self.assertEqual(by_id.color_id, "208158195")
        self.assertEqual(by_name.color_id, "208158195")

    def test_unknown_color_hint_raises(self):
        with self.assertRaises(asos.AsosColorNotFound) as caught:
            asos.select_size(self.product, "EU 32", color_hint="azul")
        self.assertEqual(caught.exception.kind, "color_not_found")

    def test_multiple_colors_require_a_hint(self):
        ref = self.product.ref
        products = asos.ProductInfo(
            ref=ref,
            name="Vestido con dos colores",
            colors=[
                asos.ColorInfo(
                    color_id="1",
                    name="Rojo",
                    sizes=[
                        asos.SizeInfo(
                            label="EU 32",
                            sku="red-32",
                            status=asos.IN_STOCK,
                            price_amount=10.0,
                            price_currency="EUR",
                        )
                    ],
                ),
                asos.ColorInfo(
                    color_id="2",
                    name="Azul",
                    sizes=[
                        asos.SizeInfo(
                            label="EU 32",
                            sku="blue-32",
                            status=asos.OUT_OF_STOCK,
                            price_amount=10.0,
                            price_currency="EUR",
                        )
                    ],
                ),
            ],
            strategy="fixture",
            fetched_at=datetime.now(timezone.utc),
        )

        with self.assertRaises(asos.AsosAmbiguousColor) as caught:
            asos.select_size(products, "EU 32")
        self.assertEqual(caught.exception.kind, "ambiguous_color")

        selected = asos.select_size(products, "EU 32", color_hint="Azul")
        self.assertEqual(selected.color_id, "2")
        self.assertEqual(selected.sku, "blue-32")
        self.assertEqual(selected.status, asos.OUT_OF_STOCK)


class MalformedHTMLTests(unittest.TestCase):
    def _fetch(self, html):
        ref = asos.parse_product_url(ES_URL)
        return asos.fetch_product(
            ref,
            FakeSession(),
            browser=FakeBrowser(html),
            min_interval=0,
        )

    def test_missing_product_block(self):
        malformed = FIXTURE_HTML.replace(
            "window.asos.pdp.config.product",
            "window.asos.pdp.config.somethingElse",
        )
        with self.assertRaises(asos.AsosSchemaChanged) as caught:
            self._fetch(malformed)
        self.assertEqual(caught.exception.kind, "schema_changed")

    def test_missing_stock_block(self):
        malformed = FIXTURE_HTML.replace(
            "window.asos.pdp.config.stockPriceResponse",
            "window.asos.pdp.config.somethingElse",
        )
        with self.assertRaises(asos.AsosSchemaChanged) as caught:
            self._fetch(malformed)
        self.assertEqual(caught.exception.kind, "schema_changed")

    def test_product_without_complete_stock_product(self):
        malformed = FIXTURE_HTML.replace(
            '"productId":208158185',
            '"productId":999999999',
        )
        with self.assertRaises(asos.AsosSchemaChanged) as caught:
            self._fetch(malformed)
        self.assertEqual(caught.exception.kind, "schema_changed")


class BrowserErrorTests(unittest.TestCase):
    def setUp(self):
        self.ref = asos.parse_product_url(ES_URL)

    def _fetch(self, error):
        return asos.fetch_product(
            self.ref,
            FakeSession(),
            browser=FakeBrowser(error),
            min_interval=0,
        )

    def test_blocked_browser_error(self):
        with self.assertRaises(asos.AsosBlocked) as caught:
            self._fetch(
                FakeBrowserError("challenge detected", kind="blocked")
            )
        self.assertEqual(caught.exception.kind, "blocked")
        self.assertIn("challenge detected", caught.exception.message)

    def test_unavailable_browser_error(self):
        with self.assertRaises(asos.AsosBrowserUnavailable) as caught:
            self._fetch(
                FakeBrowserError(
                    "chromium is missing", kind="browser_unavailable"
                )
            )
        self.assertEqual(caught.exception.kind, "browser_unavailable")
        self.assertIn("chromium is missing", caught.exception.message)

    def test_generic_browser_error(self):
        with self.assertRaises(asos.AsosBrowserError) as caught:
            self._fetch(
                FakeBrowserError("navigation failed", kind="browser_error")
            )
        self.assertEqual(caught.exception.kind, "browser_error")
        self.assertIn("navigation failed", caught.exception.message)


class HTTPFetchTests(unittest.TestCase):
    def setUp(self):
        self.ref = asos.parse_product_url(ES_URL)

    def test_html_strategy_with_fake_session(self):
        session = FakeSession(FakeResponse(200, FIXTURE_HTML))
        product = asos.fetch_product(self.ref, session, min_interval=0)
        self.assertEqual(product.strategy, "html")
        self.assertEqual(product.name, "Vestido midi estampado")
        self.assertEqual(len(product.colors[0].sizes), 4)

        url, kwargs = session.calls[0]
        self.assertEqual(url, self.ref.original_url)
        self.assertEqual(kwargs["timeout"], 20.0)
        self.assertIn("User-Agent", kwargs["headers"])

    def test_403_raises_blocked(self):
        session = FakeSession(FakeResponse(403, "Forbidden"))
        with self.assertRaises(asos.AsosBlocked) as caught:
            asos.fetch_product(self.ref, session, min_interval=0)
        self.assertEqual(caught.exception.kind, "blocked")
        self.assertEqual(len(session.calls), 1)

    def test_404_raises_not_found(self):
        session = FakeSession(FakeResponse(404, "Not found"))
        with self.assertRaises(asos.AsosNotFound) as caught:
            asos.fetch_product(self.ref, session, min_interval=0)
        self.assertEqual(caught.exception.kind, "not_found")

    def test_429_keeps_retry_after(self):
        session = FakeSession(
            FakeResponse(429, "Too many requests", {"Retry-After": "7"})
        )
        with self.assertRaises(asos.AsosRateLimited) as caught:
            asos.fetch_product(self.ref, session, min_interval=0)
        self.assertEqual(caught.exception.kind, "rate_limited")
        self.assertEqual(caught.exception.retry_after, 7.0)

    def test_server_error(self):
        session = FakeSession(FakeResponse(503, "Unavailable"))
        with self.assertRaises(asos.AsosError) as caught:
            asos.fetch_product(self.ref, session, min_interval=0)
        self.assertEqual(caught.exception.kind, "server_error")

    def test_network_error(self):
        session = FakeSession(requests.Timeout("timed out"))
        with self.assertRaises(asos.AsosError) as caught:
            asos.fetch_product(self.ref, session, min_interval=0)
        self.assertEqual(caught.exception.kind, "network_error")


class CheckTargetTests(unittest.TestCase):
    def test_check_target_dispatches_to_browser_and_select_size(self):
        browser = FakeBrowser(FIXTURE_HTML)
        result = asos.check_target(
            ES_URL,
            "eu 34",
            FakeSession(),
            browser=browser,
            min_interval=0,
        )
        self.assertEqual(result.size_label, "EU 34")
        self.assertEqual(result.status, asos.OUT_OF_STOCK)
        self.assertEqual(
            browser.calls,
            ["https://www.asos.com/es/vestido-midi-estampado/prd/208158185"],
        )


if __name__ == "__main__":
    unittest.main()
