"""Network-free tests for the Bershka product-page client."""

from __future__ import annotations

import copy
import json
import re
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bershka  # noqa: E402  (path setup must happen before the import)
import playwright_browser  # noqa: E402
import zara  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
FIXTURE_HTML = (FIXTURES / "bershka_pdp.html").read_text(encoding="utf-8")

PRODUCT_URL = (
    "https://www.bershka.com/es/jersey-punto-jacquard-print-"
    "c0p226922698.html"
)
LEGACY_URL = (
    "https://www.bershka.com/es/jersey-punto-jacquard-print-"
    "l03111260810?colorId=800"
)
CATEGORY_URL = (
    "https://www.bershka.com/es/hombre/camisetas-c1010553064.html"
)


def load_fixture_payload() -> dict:
    """Turn the fixture's JSON ``window.__NUXT__`` into an evaluate result."""

    match = re.search(
        r"window\.__NUXT__\s*=\s*(\{.*\})\s*;?\s*</script>",
        FIXTURE_HTML,
        re.DOTALL,
    )
    if match is None:
        raise AssertionError("bershka_pdp.html has no window.__NUXT__ JSON")
    data = json.loads(match.group(1))
    pinia = data["pinia"]
    return {
        "currentProduct": pinia["productDetail"]["currentProduct"],
        "selectedColorId": pinia["productDetail"]["selectedColorId"],
        "currencyCode": pinia["info"]["current"]["details"]["locale"][
            "currencyCode"
        ],
        "base": pinia["configuration"]["base"],
        "title": "Jersey punto jacquard print - Hombre | Bershka",
        "body": "Jersey punto jacquard print 29,99 EUR XS S M L XL",
    }


FIXTURE_PAYLOAD = load_fixture_payload()


class FakeResponse:
    """Minimal ``requests.Response`` stand-in used by the legacy tests."""

    def __init__(self, status_code: int, text: str = "", headers=None):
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
    """Browser exception carrying the attributes the Bershka client maps."""

    def __init__(self, message: str, kind: str):
        super().__init__(message)
        self.message = message
        self.kind = kind


class FakeBrowser:
    """Queue of evaluate payloads; records every render call."""

    def __init__(self, *pages):
        self.pages = list(pages)
        self.calls = []

    def evaluate(
        self,
        url,
        expression,
        *,
        wait_for=None,
        timeout_seconds=None,
    ):
        self.calls.append(
            {
                "url": url,
                "expression": expression,
                "wait_for": wait_for,
                "timeout_seconds": timeout_seconds,
            }
        )
        if not self.pages:
            raise AssertionError(f"unexpected browser fetch of {url}")
        item = self.pages.pop(0)
        if isinstance(item, Exception):
            raise item
        return copy.deepcopy(item)


def fetch_fixture(
    payload=None,
    *,
    url=PRODUCT_URL,
    session=None,
):
    ref = bershka.parse_product_url(url)
    browser = FakeBrowser(
        FIXTURE_PAYLOAD if payload is None else payload
    )
    product = bershka.fetch_product(
        ref,
        session if session is not None else FakeSession(),
        browser=browser,
        min_interval=0,
    )
    return product, browser


def find_color(product, color_id):
    for color in product.colors:
        if color.color_id == color_id:
            return color
    raise AssertionError(f"color {color_id} not found")


def find_size(color, label):
    for size in color.sizes:
        if size.label == label:
            return size
    raise AssertionError(f"size {label} not found in color {color.name}")


class URLParsingTests(unittest.TestCase):
    def test_modern_c0p_url(self):
        ref = bershka.parse_product_url(
            "https://www.bershka.com/es/jersey-punto-jacquard-print-"
            "c0p229089083.html"
        )
        self.assertEqual(ref.host, "www.bershka.com")
        self.assertEqual(ref.store, "es")
        self.assertEqual(ref.product_id, "229089083")
        self.assertEqual(ref.slug, "jersey-punto-jacquard-print")
        self.assertIsNone(ref.color_id)
        self.assertFalse(ref.legacy_l)
        self.assertEqual(
            ref.original_url,
            "https://www.bershka.com/es/jersey-punto-jacquard-print-"
            "c0p229089083.html",
        )

    def test_modern_c1p_and_long_variant_urls(self):
        cases = {
            "https://www.bershka.com/es/foo-c1p229089083.html": "229089083",
            "https://www.bershka.com/es/foo-c1010553064p202226942.html": (
                "202226942"
            ),
        }
        for url, product_id in cases.items():
            with self.subTest(url=url):
                ref = bershka.parse_product_url(url)
                self.assertEqual(ref.product_id, product_id)
                self.assertEqual(ref.slug, "foo")
                self.assertFalse(ref.legacy_l)

    def test_legacy_l_urls(self):
        for suffix in ("-l03111260810", "-l03111260810.html"):
            with self.subTest(suffix=suffix):
                ref = bershka.parse_product_url(
                    "https://www.bershka.com/es/jersey-punto-"
                    f"jacquard-print{suffix}"
                )
                self.assertEqual(ref.product_id, "03111260810")
                self.assertEqual(ref.slug, "jersey-punto-jacquard-print")
                self.assertTrue(ref.legacy_l)

    def test_color_id_only_and_canonical_url(self):
        ref = bershka.parse_product_url(
            "https://www.bershka.com/es/jersey-punto-jacquard-print-"
            "c0p229089083.html?utm_source=x&colorId=800#reviews"
        )
        self.assertEqual(ref.color_id, "800")
        self.assertEqual(
            ref.original_url,
            "https://www.bershka.com/es/jersey-punto-jacquard-print-"
            "c0p229089083.html?colorId=800",
        )

    def test_non_numeric_color_id_is_ignored(self):
        ref = bershka.parse_product_url(
            "https://www.bershka.com/es/foo-c0p123.html?colorId=azul"
        )
        self.assertIsNone(ref.color_id)
        self.assertEqual(
            ref.original_url,
            "https://www.bershka.com/es/foo-c0p123.html",
        )

    def test_trailing_slash_is_removed(self):
        ref = bershka.parse_product_url(
            "https://www.bershka.com/es/foo-c0p123.html/"
        )
        self.assertEqual(
            ref.original_url,
            "https://www.bershka.com/es/foo-c0p123.html",
        )

    def test_store_prefix(self):
        self.assertEqual(
            bershka.parse_product_url(
                "https://www.bershka.com/us/foo-c0p123.html"
            ).store,
            "us",
        )
        self.assertEqual(
            bershka.parse_product_url(
                "https://www.bershka.com/foo-c0p123.html"
            ).store,
            "",
        )

    def test_category_url_rejected(self):
        with self.assertRaises(bershka.BershkaError) as caught:
            bershka.parse_product_url(CATEGORY_URL)
        self.assertEqual(caught.exception.kind, "not_a_product")

    def test_non_bershka_host_rejected(self):
        with self.assertRaises(bershka.BershkaError) as caught:
            bershka.parse_product_url(
                "https://www.zara.com/es/foo-c0p123.html"
            )
        self.assertEqual(caught.exception.kind, "unsupported_retailer")

    def test_similar_host_is_not_bershka(self):
        self.assertFalse(bershka.is_bershka_host("notbershka.com"))
        self.assertFalse(
            bershka.is_bershka_host("bershka.com.evil.example")
        )
        self.assertTrue(bershka.is_bershka_host("bershka.com"))
        self.assertTrue(bershka.is_bershka_host("WWW.BERSHKA.COM"))

    def test_invalid_url(self):
        for url in ("", "   ", "ftp://www.bershka.com/es/foo-c0p123.html"):
            with self.subTest(url=url):
                with self.assertRaises(bershka.BershkaError) as caught:
                    bershka.parse_product_url(url)
                self.assertEqual(caught.exception.kind, "invalid_url")


class FixtureParsingTests(unittest.TestCase):
    def test_product_metadata_and_strategy(self):
        product, browser = fetch_fixture()
        self.assertEqual(product.name, "Jersey punto jacquard print")
        self.assertEqual(product.strategy, "browser")
        self.assertEqual(product.ref.product_id, "226922698")
        self.assertEqual(product.selected_color_id, "800")
        self.assertEqual(len(product.colors), 3)
        self.assertEqual(len(product.all_sizes), 15)

        color = find_color(product, "800")
        self.assertEqual(color.name, "Negro")
        self.assertEqual(len(color.sizes), 5)

        call = browser.calls[0]
        self.assertEqual(call["url"], PRODUCT_URL)
        self.assertIn("currentProduct", call["expression"])
        self.assertIn("productDetail.currentProduct.id", call["wait_for"])
        self.assertEqual(call["timeout_seconds"], 20.0)

    def test_fetched_at_is_utc(self):
        product, _browser = fetch_fixture()
        self.assertIsNotNone(product.fetched_at.tzinfo)
        self.assertEqual(
            product.fetched_at.utcoffset(),
            timezone.utc.utcoffset(None),
        )
        self.assertLess(
            abs(
                (datetime.now(timezone.utc) - product.fetched_at)
                .total_seconds()
            ),
            60,
        )

    def test_statuses_and_skus(self):
        product, _browser = fetch_fixture()
        negro = find_color(product, "800")
        azul = find_color(product, "447")
        piedra = find_color(product, "806")

        xs = find_size(negro, "XS")
        self.assertEqual(xs.status, bershka.COMING_SOON)
        self.assertEqual(xs.sku, "226922700")
        self.assertFalse(xs.low_stock)

        medium = find_size(negro, "M")
        self.assertEqual(medium.status, bershka.IN_STOCK)
        self.assertEqual(medium.sku, "226922702")
        self.assertFalse(medium.low_stock)

        xl = find_size(negro, "XL")
        self.assertEqual(xl.status, bershka.IN_STOCK)
        self.assertTrue(xl.low_stock)
        self.assertEqual(xl.sku, "226922703")

        # isBuyable=True must not turn an out-of-stock size into stock.
        sold_out = find_size(azul, "S")
        self.assertTrue(sold_out.low_stock is False)
        self.assertEqual(sold_out.status, bershka.OUT_OF_STOCK)
        self.assertEqual(sold_out.sku, "226922716")

        low = find_size(piedra, "XS")
        self.assertEqual(low.status, bershka.IN_STOCK)
        self.assertTrue(low.low_stock)

    def test_price_is_cents_to_eur(self):
        product, _browser = fetch_fixture()
        for color, size in product.all_sizes:
            with self.subTest(color=color.color_id, size=size.label):
                self.assertEqual(size.price_amount, 29.99)
                self.assertEqual(size.price_currency, "EUR")

    def test_visibility_fallback_when_stock_is_missing(self):
        payload = copy.deepcopy(FIXTURE_PAYLOAD)
        medium = payload["currentProduct"]["colors"][0]["sizes"][2]
        self.assertEqual(medium["name"], "M")
        medium.pop("stock")
        for entry in medium["types"]:
            entry.pop("stock", None)

        product, _browser = fetch_fixture(payload)
        size = find_size(find_color(product, "800"), "M")
        self.assertEqual(size.status, bershka.IN_STOCK)
        self.assertEqual(size.sku, "226922702")

    def test_size_price_falls_back_to_product_price(self):
        payload = copy.deepcopy(FIXTURE_PAYLOAD)
        medium = payload["currentProduct"]["colors"][0]["sizes"][2]
        medium["price"]["minPrice"] = None

        product, _browser = fetch_fixture(payload)
        size = find_size(find_color(product, "800"), "M")
        self.assertEqual(size.price_amount, 29.99)
        self.assertEqual(size.price_currency, "EUR")

    def test_unknown_stock_maps_to_unknown(self):
        payload = copy.deepcopy(FIXTURE_PAYLOAD)
        medium = payload["currentProduct"]["colors"][0]["sizes"][2]
        medium["stock"] = "mystery"
        for entry in medium["types"]:
            entry["stock"] = "mystery"
            for sku in entry["skus"]:
                sku["visibilityValue"] = "MYSTERY"

        product, _browser = fetch_fixture(payload)
        size = find_size(find_color(product, "800"), "M")
        self.assertEqual(size.status, bershka.UNKNOWN)
        self.assertFalse(size.low_stock)

    def test_duplicate_sizes_are_aggregated(self):
        payload = copy.deepcopy(FIXTURE_PAYLOAD)
        product_payload = payload["currentProduct"]
        color = product_payload["colors"][0]
        template = color["sizes"][2]  # M, in_stock
        sold_out = copy.deepcopy(template)
        sold_out["stock"] = "out_of_stock"
        sold_out["isLowStock"] = False
        for entry in sold_out["types"]:
            entry["stock"] = "out_of_stock"
            for sku in entry["skus"]:
                sku["visibilityValue"] = "SOLD_OUT"
        low = copy.deepcopy(template)
        low["stock"] = "low_on_stock"
        low["isLowStock"] = True
        for entry in low["types"]:
            entry["stock"] = "low_on_stock"
            for sku in entry["skus"]:
                sku["visibilityValue"] = "RUNNING_OUT"
        in_stock = copy.deepcopy(template)
        in_stock["stock"] = "in_stock"
        in_stock["isLowStock"] = False
        for entry in in_stock["types"]:
            entry["stock"] = "in_stock"
            for sku in entry["skus"]:
                sku["visibilityValue"] = "SHOW"

        product_payload["colors"] = [color]

        cases = (
            ([sold_out, low], bershka.IN_STOCK, True),
            ([sold_out, low, in_stock], bershka.IN_STOCK, False),
            ([in_stock, low], bershka.IN_STOCK, False),
        )
        for sizes, status, low_stock in cases:
            with self.subTest(count=len(sizes), low_stock=low_stock):
                color["sizes"] = copy.deepcopy(sizes)
                product, _browser = fetch_fixture(payload)
                selected = find_color(product, "800")
                self.assertEqual(len(selected.sizes), 1)
                self.assertEqual(selected.sizes[0].label, "M")
                self.assertEqual(selected.sizes[0].status, status)
                self.assertEqual(selected.sizes[0].low_stock, low_stock)


class SelectSizeTests(unittest.TestCase):
    def setUp(self):
        self.product, _browser = fetch_fixture()

    def test_default_color_is_the_state_selection(self):
        result = bershka.select_size(self.product, "M")
        self.assertEqual(result.color_id, "800")
        self.assertEqual(result.color_name, "Negro")
        self.assertEqual(result.status, bershka.IN_STOCK)
        self.assertFalse(result.low_stock)

    def test_color_hint_by_id_and_name(self):
        by_id = bershka.select_size(self.product, "S", color_hint="447")
        by_name = bershka.select_size(
            self.product, "S", color_hint="  azul  "
        )
        self.assertEqual(by_id.color_id, "447")
        self.assertEqual(by_name.color_id, "447")
        self.assertEqual(by_id.status, bershka.OUT_OF_STOCK)

    def test_url_color_id_beats_state_selection(self):
        product, _browser = fetch_fixture(
            url=(
                "https://www.bershka.com/es/jersey-punto-jacquard-print-"
                "c0p226922698.html?colorId=447"
            )
        )
        result = bershka.select_size(product, "M")
        self.assertEqual(result.color_id, "447")
        self.assertEqual(result.status, bershka.IN_STOCK)
        self.assertTrue(result.low_stock)

    def test_explicit_hint_beats_url_color_id(self):
        product, _browser = fetch_fixture(
            url=(
                "https://www.bershka.com/es/jersey-punto-jacquard-print-"
                "c0p226922698.html?colorId=447"
            )
        )
        result = bershka.select_size(product, "M", color_hint="Negro")
        self.assertEqual(result.color_id, "800")

    def test_invalid_url_color_id_falls_back_to_state(self):
        product, _browser = fetch_fixture(
            url=(
                "https://www.bershka.com/es/jersey-punto-jacquard-print-"
                "c0p226922698.html?colorId=999"
            )
        )
        result = bershka.select_size(product, "M")
        self.assertEqual(result.color_id, "800")

    def test_invalid_selection_without_state_uses_first_color(self):
        ref = bershka.parse_product_url(
            "https://www.bershka.com/es/foo-c0p123.html?colorId=999"
        )
        product = bershka.ProductInfo(
            ref=ref,
            name="Dos colores",
            colors=[
                bershka.ColorInfo(
                    color_id="1",
                    name="Rojo",
                    sizes=[
                        bershka.SizeInfo(
                            label="M",
                            sku="red-m",
                            status=bershka.IN_STOCK,
                            price_amount=10.0,
                            price_currency="EUR",
                        )
                    ],
                ),
                bershka.ColorInfo(
                    color_id="2",
                    name="Azul",
                    sizes=[
                        bershka.SizeInfo(
                            label="M",
                            sku="blue-m",
                            status=bershka.OUT_OF_STOCK,
                            price_amount=10.0,
                            price_currency="EUR",
                        )
                    ],
                ),
            ],
            strategy="fixture",
            fetched_at=datetime.now(timezone.utc),
            selected_color_id=None,
        )
        result = bershka.select_size(product, "M")
        self.assertEqual(result.color_id, "1")
        self.assertEqual(result.sku, "red-m")

    def test_unknown_color_hint_raises(self):
        with self.assertRaises(bershka.BershkaColorNotFound) as caught:
            bershka.select_size(self.product, "M", color_hint="verde")
        self.assertEqual(caught.exception.kind, "color_not_found")
        self.assertIn("Negro", caught.exception.message)

    def test_size_matching_normalizes_case_and_spaces(self):
        result = bershka.select_size(self.product, "  m  ")
        self.assertEqual(result.size_label, "M")
        self.assertEqual(result.sku, "226922702")

    def test_unknown_size_raises_with_available_sizes(self):
        with self.assertRaises(bershka.BershkaSizeNotFound) as caught:
            bershka.select_size(self.product, "XXL")
        self.assertEqual(caught.exception.kind, "size_not_found")
        self.assertIn("XXL", caught.exception.message)
        self.assertIn("XS", caught.exception.message)
        self.assertIn("XL", caught.exception.message)

    def test_size_result_fields(self):
        result = bershka.select_size(self.product, "M")
        self.assertEqual(result.product_name, "Jersey punto jacquard print")
        self.assertEqual(result.product_url, PRODUCT_URL)
        self.assertEqual(result.color_name, "Negro")
        self.assertEqual(result.price_amount, 29.99)
        self.assertEqual(result.price_currency, "EUR")
        self.assertEqual(result.ref, self.product.ref)

    def test_multiple_colors_without_selection_are_ambiguous(self):
        ref = bershka.parse_product_url(PRODUCT_URL)
        product = bershka.ProductInfo(
            ref=ref,
            name="Dos colores",
            colors=[
                bershka.ColorInfo(
                    color_id="1",
                    name="Rojo",
                    sizes=[
                        bershka.SizeInfo(
                            label="M",
                            sku="red-m",
                            status=bershka.IN_STOCK,
                            price_amount=10.0,
                            price_currency="EUR",
                        )
                    ],
                ),
                bershka.ColorInfo(
                    color_id="2",
                    name="Azul",
                    sizes=[
                        bershka.SizeInfo(
                            label="M",
                            sku="blue-m",
                            status=bershka.OUT_OF_STOCK,
                            price_amount=10.0,
                            price_currency="EUR",
                        )
                    ],
                ),
            ],
            strategy="fixture",
            fetched_at=datetime.now(timezone.utc),
            selected_color_id=None,
        )
        with self.assertRaises(bershka.BershkaAmbiguousColor) as caught:
            bershka.select_size(product, "M")
        self.assertEqual(caught.exception.kind, "ambiguous_color")
        self.assertIn("Rojo", caught.exception.message)
        self.assertIn("Azul", caught.exception.message)

    def test_single_color_does_not_need_a_selection(self):
        product = bershka.ProductInfo(
            ref=bershka.parse_product_url(PRODUCT_URL),
            name="Un color",
            colors=[
                bershka.ColorInfo(
                    color_id="1",
                    name="Rojo",
                    sizes=[
                        bershka.SizeInfo(
                            label="M",
                            sku="red-m",
                            status=bershka.IN_STOCK,
                            price_amount=10.0,
                            price_currency="EUR",
                        )
                    ],
                )
            ],
            strategy="fixture",
            fetched_at=datetime.now(timezone.utc),
        )
        result = bershka.select_size(product, "M")
        self.assertEqual(result.color_id, "1")

    def test_no_colors_raises_color_not_found(self):
        product = bershka.ProductInfo(
            ref=bershka.parse_product_url(PRODUCT_URL),
            name="Sin colores",
            colors=[],
            strategy="fixture",
            fetched_at=datetime.now(timezone.utc),
        )
        with self.assertRaises(bershka.BershkaColorNotFound) as caught:
            bershka.select_size(product, "M")
        self.assertEqual(caught.exception.kind, "color_not_found")


class LegacyResolutionTests(unittest.TestCase):
    def test_301_is_resolved_without_following_and_keeps_color_id(self):
        session = FakeSession(
            FakeResponse(
                301,
                "",
                {
                    "Location": "/es/jersey-punto-jacquard-print-"
                    "c0p226922698.html"
                },
            )
        )
        product, browser = fetch_fixture(
            session=session,
            url=LEGACY_URL,
        )

        self.assertEqual(product.ref.product_id, "226922698")
        self.assertFalse(product.ref.legacy_l)
        self.assertEqual(product.ref.color_id, "800")
        self.assertEqual(
            product.ref.original_url,
            "https://www.bershka.com/es/jersey-punto-jacquard-print-"
            "c0p226922698.html?colorId=800",
        )
        self.assertEqual(browser.calls[0]["url"], product.ref.original_url)

        url, kwargs = session.calls[0]
        self.assertTrue(url.startswith("https://www.bershka.com/es/"))
        self.assertFalse(kwargs["allow_redirects"])
        self.assertIn("User-Agent", kwargs["headers"])

    def test_200_without_location_uses_the_original_legacy_url(self):
        session = FakeSession(FakeResponse(200, ""))
        product, browser = fetch_fixture(session=session, url=LEGACY_URL)
        self.assertTrue(product.ref.legacy_l)
        self.assertEqual(product.ref.product_id, "03111260810")
        self.assertEqual(browser.calls[0]["url"], LEGACY_URL)

    def test_403_raises_blocked_before_the_browser(self):
        session = FakeSession(FakeResponse(403, "Forbidden"))
        browser = FakeBrowser(FIXTURE_PAYLOAD)
        ref = bershka.parse_product_url(LEGACY_URL)
        with self.assertRaises(bershka.BershkaBlocked) as caught:
            bershka.fetch_product(
                ref,
                session,
                browser=browser,
                min_interval=0,
            )
        self.assertEqual(caught.exception.kind, "blocked")
        self.assertEqual(browser.calls, [])

    def test_429_keeps_retry_after(self):
        session = FakeSession(
            FakeResponse(429, "Too many requests", {"Retry-After": "7"})
        )
        ref = bershka.parse_product_url(LEGACY_URL)
        with self.assertRaises(bershka.BershkaRateLimited) as caught:
            bershka.fetch_product(
                ref,
                session,
                browser=FakeBrowser(FIXTURE_PAYLOAD),
                min_interval=0,
            )
        self.assertEqual(caught.exception.retry_after, 7.0)

    def test_404_raises_not_found(self):
        session = FakeSession(FakeResponse(404, "Not found"))
        ref = bershka.parse_product_url(LEGACY_URL)
        with self.assertRaises(bershka.BershkaNotFound) as caught:
            bershka.fetch_product(
                ref,
                session,
                browser=FakeBrowser(FIXTURE_PAYLOAD),
                min_interval=0,
            )
        self.assertEqual(caught.exception.kind, "not_found")

    def test_server_error(self):
        session = FakeSession(FakeResponse(503, "Unavailable"))
        ref = bershka.parse_product_url(LEGACY_URL)
        with self.assertRaises(bershka.BershkaError) as caught:
            bershka.fetch_product(
                ref,
                session,
                browser=FakeBrowser(FIXTURE_PAYLOAD),
                min_interval=0,
            )
        self.assertEqual(caught.exception.kind, "server_error")

    def test_network_error(self):
        session = FakeSession(requests.Timeout("timed out"))
        ref = bershka.parse_product_url(LEGACY_URL)
        with self.assertRaises(bershka.BershkaError) as caught:
            bershka.fetch_product(
                ref,
                session,
                browser=FakeBrowser(FIXTURE_PAYLOAD),
                min_interval=0,
            )
        self.assertEqual(caught.exception.kind, "network_error")


class BrowserFailureTests(unittest.TestCase):
    def setUp(self):
        self.ref = bershka.parse_product_url(PRODUCT_URL)

    def _fetch(self, error):
        return bershka.fetch_product(
            self.ref,
            FakeSession(),
            browser=FakeBrowser(error),
            min_interval=0,
        )

    def test_no_browser_raises_unavailable(self):
        with self.assertRaises(bershka.BershkaBrowserUnavailable) as caught:
            bershka.fetch_product(
                self.ref,
                FakeSession(),
                min_interval=0,
            )
        self.assertEqual(caught.exception.kind, "browser_unavailable")

    def test_blocked_browser_error(self):
        with self.assertRaises(bershka.BershkaBlocked) as caught:
            self._fetch(
                FakeBrowserError("challenge detected", kind="blocked")
            )
        self.assertEqual(caught.exception.kind, "blocked")
        self.assertIn("challenge detected", caught.exception.message)

    def test_unavailable_browser_error(self):
        with self.assertRaises(
            bershka.BershkaBrowserUnavailable
        ) as caught:
            self._fetch(
                FakeBrowserError(
                    "chromium is missing", kind="browser_unavailable"
                )
            )
        self.assertEqual(caught.exception.kind, "browser_unavailable")
        self.assertIn("chromium is missing", caught.exception.message)

    def test_generic_browser_error(self):
        with self.assertRaises(bershka.BershkaBrowserError) as caught:
            self._fetch(
                FakeBrowserError("navigation failed", kind="browser_error")
            )
        self.assertEqual(caught.exception.kind, "browser_error")
        self.assertIn("navigation failed", caught.exception.message)


class MalformedStateTests(unittest.TestCase):
    def _fetch(self, payload):
        product, _browser = fetch_fixture(payload)
        return product

    def test_missing_product_with_access_denied_is_blocked(self):
        payload = {
            "currentProduct": None,
            "title": "Access Denied",
            "body": "errors.edgesuite.net",
        }
        with self.assertRaises(bershka.BershkaBlocked) as caught:
            self._fetch(payload)
        self.assertEqual(caught.exception.kind, "blocked")

    def test_missing_product_with_404_is_not_found(self):
        payload = {
            "currentProduct": None,
            "title": "Página no encontrada",
            "body": "404",
        }
        with self.assertRaises(bershka.BershkaNotFound) as caught:
            self._fetch(payload)
        self.assertEqual(caught.exception.kind, "not_found")

    def test_missing_product_without_markers_is_schema_changed(self):
        payload = {
            "currentProduct": None,
            "title": "Bershka",
            "body": "Cargando...",
        }
        with self.assertRaises(bershka.BershkaSchemaChanged) as caught:
            self._fetch(payload)
        self.assertEqual(caught.exception.kind, "schema_changed")

    def test_non_dict_payload_is_schema_changed(self):
        with self.assertRaises(bershka.BershkaSchemaChanged) as caught:
            self._fetch("not a payload")
        self.assertEqual(caught.exception.kind, "schema_changed")

    def test_colors_wrong_type_is_schema_changed(self):
        payload = copy.deepcopy(FIXTURE_PAYLOAD)
        payload["currentProduct"]["colors"] = "nope"
        with self.assertRaises(bershka.BershkaSchemaChanged) as caught:
            self._fetch(payload)
        self.assertEqual(caught.exception.kind, "schema_changed")

    def test_size_without_name_is_schema_changed(self):
        payload = copy.deepcopy(FIXTURE_PAYLOAD)
        payload["currentProduct"]["colors"][0]["sizes"][0].pop("name")
        with self.assertRaises(bershka.BershkaSchemaChanged) as caught:
            self._fetch(payload)
        self.assertEqual(caught.exception.kind, "schema_changed")


class CheckTargetTests(unittest.TestCase):
    def test_check_target_dispatches_to_browser_and_select_size(self):
        browser = FakeBrowser(FIXTURE_PAYLOAD)
        result = bershka.check_target(
            PRODUCT_URL,
            "xl",
            FakeSession(),
            color_hint="Negro",
            browser=browser,
            min_interval=0,
        )
        self.assertEqual(result.size_label, "XL")
        self.assertEqual(result.status, bershka.IN_STOCK)
        self.assertTrue(result.low_stock)
        self.assertEqual(result.color_id, "800")
        self.assertEqual(browser.calls[0]["url"], PRODUCT_URL)


class PlaywrightEvaluateValidationTests(unittest.TestCase):
    """The generic ``evaluate`` method validates before starting Chromium."""

    def test_empty_url_is_rejected(self):
        with playwright_browser.PlaywrightBrowser() as browser:
            with self.assertRaises(zara.ZaraBrowserError) as caught:
                browser.evaluate("   ", "() => 1")
        self.assertEqual(caught.exception.kind, "browser_error")
        self.assertIn("empty URL", caught.exception.message)

    def test_empty_expression_is_rejected(self):
        with playwright_browser.PlaywrightBrowser() as browser:
            with self.assertRaises(zara.ZaraBrowserError) as caught:
                browser.evaluate(PRODUCT_URL, "   ")
        self.assertEqual(caught.exception.kind, "browser_error")
        self.assertIn("empty expression", caught.exception.message)

    def test_evaluate_after_close_raises_browser_error(self):
        browser = playwright_browser.PlaywrightBrowser()
        browser.close()
        with self.assertRaises(zara.ZaraBrowserError) as caught:
            browser.evaluate(PRODUCT_URL, "() => 1")
        self.assertEqual(caught.exception.kind, "browser_error")
        self.assertIn("closed", caught.exception.message)

    def test_invalid_timeout_is_rejected(self):
        with playwright_browser.PlaywrightBrowser() as browser:
            with self.assertRaises(zara.ZaraBrowserError):
                browser.evaluate(
                    PRODUCT_URL, "() => 1", timeout_seconds=0
                )


if __name__ == "__main__":
    unittest.main()
