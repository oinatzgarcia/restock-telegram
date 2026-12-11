"""Network-free tests for the Python Zara client."""

from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import zara  # noqa: E402  (path setup must happen before the import)

FIXTURES = Path(__file__).resolve().parent / "fixtures"

LEGACY_URL = (
    "https://www.zara.com/es/es/cazadora-relaxed-fit-efecto-piel-"
    "p08281401.html?v1=547126797&v2=2436823"
)
BACK_SOON_URL = (
    "https://www.zara.com/es/es/cazadora-relaxed-fit-efecto-piel-"
    "p08281402.html?v1=563359450&v2=2436823"
)
CURRENT_URL = (
    "https://www.zara.com/es/es/limited-edition-100-cashmere-knit-"
    "waistcoat-pT9946345539.html"
)
CATEGORY_URL = (
    "https://www.zara.com/es/es/hombre-precios-especiales-l806.html"
    "?v1=2436823"
)


def load_json(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def load_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeResponse:
    """Minimal ``requests.Response`` stand-in used by the strategy tests."""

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


class URLParsingTests(unittest.TestCase):
    def test_legacy_product_url(self):
        ref = zara.parse_product_url(LEGACY_URL)
        self.assertEqual(ref.original_url, LEGACY_URL)
        self.assertEqual(ref.host, "www.zara.com")
        self.assertEqual(ref.country, "es")
        self.assertEqual(ref.language, "es")
        self.assertEqual(ref.slug, "cazadora-relaxed-fit-efecto-piel")
        self.assertEqual(ref.reference, "08281401")
        self.assertEqual(ref.prefix, "p")
        self.assertEqual(ref.v1, "547126797")
        self.assertEqual(ref.v2, "2436823")

    def test_current_product_url(self):
        ref = zara.parse_product_url(CURRENT_URL)
        self.assertEqual(ref.reference, "9946345539")
        self.assertEqual(ref.prefix, "pT")
        self.assertIsNone(ref.v1)
        self.assertIsNone(ref.v2)
        self.assertEqual(ref.country, "es")
        self.assertEqual(ref.language, "es")

    def test_current_url_keeps_locale_and_is_case_insensitive(self):
        ref = zara.parse_product_url(
            "https://www.zara.com/us/en/long-tulle-gloves-limited-edition-"
            "PT9051074147.html"
        )
        self.assertEqual(ref.country, "us")
        self.assertEqual(ref.language, "en")
        self.assertEqual(ref.reference, "9051074147")
        self.assertEqual(ref.prefix, "pT")

    def test_all_saved_fixture_urls_parse(self):
        urls = load_json("zara_urls.json")
        self.assertGreaterEqual(len(urls), 16)
        for url in urls:
            ref = zara.parse_product_url(url)
            self.assertRegex(ref.reference, r"^\d{6,}$")
            self.assertIn(ref.prefix, {"p", "pT"})

    def test_category_url_rejected(self):
        with self.assertRaises(zara.ZaraError) as caught:
            zara.parse_product_url(CATEGORY_URL)
        self.assertEqual(caught.exception.kind, "not_a_product")

    def test_non_zara_host_rejected(self):
        with self.assertRaises(zara.ZaraError) as caught:
            zara.parse_product_url(
                "https://www.example.com/es/es/cazadora-p08281401.html"
            )
        self.assertEqual(caught.exception.kind, "unsupported_retailer")

    def test_invalid_scheme_rejected(self):
        with self.assertRaises(zara.ZaraError) as caught:
            zara.parse_product_url(
                "ftp://www.zara.com/es/es/cazadora-p08281401.html"
            )
        self.assertEqual(caught.exception.kind, "invalid_url")

    def test_default_locale(self):
        ref = zara.parse_product_url(
            "https://www.zara.com/cazadora-p08281401.html"
        )
        self.assertEqual(ref.country, "es")
        self.assertEqual(ref.language, "es")


class JSONExtractionTests(unittest.TestCase):
    def test_extracts_view_payload_from_embedded_html(self):
        candidates = zara.extract_json_candidates(
            load_text("zara_embedded_pdp.html")
        )
        self.assertTrue(candidates)
        payloads = [
            candidate
            for candidate in candidates
            if isinstance(candidate, dict) and "product" in candidate
        ]
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["product"]["id"], 547102810)

    def test_extracts_application_json_script(self):
        html = (
            '<html><script type="application/json">'
            '{"hello": "world"}'
            "</script></html>"
        )
        self.assertEqual(
            zara.extract_json_candidates(html), [{"hello": "world"}]
        )

    def test_missing_json_raises_schema_changed(self):
        with self.assertRaises(zara.ZaraSchemaChanged):
            zara.extract_json_candidates("<html><body>nothing</body></html>")


class ProductDecodingTests(unittest.TestCase):
    def setUp(self):
        self.normal_ref = zara.parse_product_url(LEGACY_URL)
        self.normal = zara.decode_product_payload(
            load_json("zara_pdp_normal.json"), self.normal_ref
        )

    def test_normal_pdp_name_and_color(self):
        self.assertEqual(self.normal.name, "CAZADORA RELAXED FIT EFECTO PIEL")
        self.assertEqual(len(self.normal.colors), 1)
        color = self.normal.colors[0]
        self.assertEqual(color.color_id, "547126797")
        self.assertEqual(color.name, "Negro")
        self.assertTrue(color.image_url.startswith("https://static.zara.net/"))
        self.assertIn("-p.jpg", color.image_url)

    def test_normal_pdp_sizes_statuses_and_prices(self):
        color = self.normal.colors[0]
        self.assertEqual(
            [size.label for size in color.sizes], ["S", "M", "L", "XL"]
        )
        self.assertEqual(
            [size.status for size in color.sizes],
            ["in_stock", "in_stock", "in_stock", "out_of_stock"],
        )
        self.assertEqual(
            [size.sku for size in color.sizes],
            ["547102811", "547102812", "547102813", "547102815"],
        )
        for size in color.sizes:
            self.assertEqual(size.price_amount, 29.99)
            self.assertEqual(size.price_currency, "EUR")

    def test_low_on_stock_maps_to_in_stock_and_xl_is_out(self):
        statuses = {
            size.label: size.status for size in self.normal.colors[0].sizes
        }
        self.assertEqual(statuses["S"], "in_stock")
        self.assertEqual(statuses["M"], "in_stock")
        self.assertEqual(statuses["L"], "in_stock")
        self.assertEqual(statuses["XL"], "out_of_stock")

    def test_fetched_at_is_timezone_aware_utc(self):
        self.assertIsNotNone(self.normal.fetched_at.tzinfo)
        self.assertEqual(self.normal.fetched_at.utcoffset(), timedelta(0))

    def test_all_sizes_property(self):
        pairs = self.normal.all_sizes
        self.assertEqual(len(pairs), 4)
        self.assertEqual(pairs[0][1].label, "S")

    def test_back_soon_status(self):
        ref = zara.parse_product_url(BACK_SOON_URL)
        product = zara.decode_product_payload(
            load_json("zara_pdp_back_soon.json"), ref
        )
        statuses = {size.label: size.status for size in product.colors[0].sizes}
        self.assertEqual(statuses["XL"], "coming_soon")
        self.assertEqual(statuses["L"], "out_of_stock")

    def test_out_of_stock_fixture(self):
        product = zara.decode_product_payload(
            load_json("zara_pdp_out_of_stock.json"), self.normal_ref
        )
        self.assertEqual(product.colors[0].sizes[0].label, "XL")
        self.assertEqual(product.colors[0].sizes[0].status, "out_of_stock")

    def test_bundle_is_flattened_with_prefixed_ids_and_names(self):
        ref = zara.parse_product_url(CURRENT_URL)
        product = zara.decode_product_payload(
            load_json("zara_bundle.json"), ref
        )
        self.assertEqual(product.name, "LOOK")
        self.assertEqual(len(product.colors), 1)
        color = product.colors[0]
        self.assertEqual(color.color_id, "619010392:619016906")
        self.assertTrue(
            color.name.startswith(
                "FALDA TUL ASIMÉTRICA FLORES LIMITED EDITION"
            )
        )
        self.assertEqual(
            [size.label for size in color.sizes], ["XS", "S", "M", "L"]
        )
        self.assertTrue(
            all(size.status == "in_stock" for size in color.sizes)
        )
        self.assertTrue(
            all(size.price_amount == 249.0 for size in color.sizes)
        )
        self.assertTrue(
            all(size.price_currency == "EUR" for size in color.sizes)
        )

    def test_metadata_fallback(self):
        root = {
            "analyticsData": {"pageType": "PRODUCT_DETAILS"},
            "product": {"id": 1, "detail": {}},
            "productMetaData": [
                {
                    "name": "PRODUCTO META",
                    "colorName": "Negro",
                    "sizeName": "M",
                    "sku": "123456",
                    "availability": "in_stock",
                    "price": 19.99,
                    "currencyCode": "EUR",
                },
                {
                    "name": "PRODUCTO META",
                    "colorName": "Negro",
                    "sizeName": "L",
                    "sku": "123457",
                    "availability": "out_of_stock",
                    "price": 19.99,
                },
            ],
        }
        product = zara.decode_product_payload(root, self.normal_ref)
        self.assertEqual(product.name, "PRODUCTO META")
        self.assertEqual(len(product.colors), 1)
        color = product.colors[0]
        self.assertEqual(color.color_id, "meta:Negro")
        self.assertEqual(color.name, "Negro")
        self.assertEqual(
            [(size.label, size.status) for size in color.sizes],
            [("M", "in_stock"), ("L", "out_of_stock")],
        )
        self.assertEqual(color.sizes[0].sku, "123456")
        self.assertEqual(color.sizes[0].price_amount, 19.99)
        self.assertEqual(color.sizes[0].price_currency, "EUR")

    def test_no_sizes_fixture_decodes_empty_size_list(self):
        product = zara.decode_product_payload(
            load_json("zara_no_sizes.json"), self.normal_ref
        )
        self.assertEqual(product.name, "PRODUCTO SIN TALLAS")
        self.assertEqual(len(product.colors), 1)
        self.assertEqual(product.colors[0].name, "Único")
        self.assertEqual(product.colors[0].sizes, [])

    def test_schema_changed_fixture_raises(self):
        with self.assertRaises(zara.ZaraSchemaChanged):
            zara.decode_product_payload(
                load_json("zara_schema_changed.json"), self.normal_ref
            )

    def test_list_page_is_rejected(self):
        root = {
            "analyticsData": {"pageType": "PRODUCT_LIST"},
            "productGroups": [],
        }
        with self.assertRaises(zara.ZaraError) as caught:
            zara.decode_product_payload(root, self.normal_ref)
        self.assertEqual(caught.exception.kind, "not_a_product")

    def test_missing_product_name_raises_schema_changed(self):
        root = {
            "product": {
                "id": 1,
                "detail": {
                    "colors": [
                        {
                            "id": "1",
                            "name": "Negro",
                            "sizes": [
                                {
                                    "name": "M",
                                    "sku": 1,
                                    "availability": "in_stock",
                                }
                            ],
                        }
                    ]
                },
            }
        }
        with self.assertRaises(zara.ZaraSchemaChanged):
            zara.decode_product_payload(root, self.normal_ref)

    def test_unknown_status_is_allowed(self):
        root = {
            "product": {
                "id": 1,
                "name": "PRODUCTO RARO",
                "detail": {
                    "colors": [
                        {
                            "productId": 2,
                            "name": "Negro",
                            "sizes": [
                                {
                                    "name": "M",
                                    "sku": 3,
                                    "availability": "mystery",
                                }
                            ],
                        }
                    ]
                },
            }
        }
        product = zara.decode_product_payload(root, self.normal_ref)
        self.assertEqual(product.colors[0].sizes[0].status, "unknown")

    def test_out_of_stock_boolean_is_not_inverted(self):
        root = {
            "product": {
                "id": 1,
                "name": "PRODUCTO BOOLEANO",
                "detail": {
                    "colors": [
                        {
                            "productId": 2,
                            "name": "Negro",
                            "sizes": [
                                {"name": "M", "sku": 3, "outOfStock": True}
                            ],
                        }
                    ]
                },
            }
        }
        product = zara.decode_product_payload(root, self.normal_ref)
        self.assertEqual(
            product.colors[0].sizes[0].status, "out_of_stock"
        )

    def test_product_colors_are_used_when_detail_has_none(self):
        root = {
            "product": {
                "id": 1,
                "name": "PRODUCTO CON COLORES ARRIBA",
                "detail": {"reference": "sin-colores", "colors": []},
                "colors": [
                    {
                        "productId": 2,
                        "name": "Negro",
                        "sizes": [
                            {
                                "name": "M",
                                "sku": 3,
                                "availability": "in_stock",
                            }
                        ],
                    }
                ],
            }
        }
        product = zara.decode_product_payload(root, self.normal_ref)
        self.assertEqual(product.colors[0].color_id, "2")
        self.assertEqual(product.colors[0].name, "Negro")
        self.assertEqual(product.colors[0].sizes[0].label, "M")

    def test_nested_size_groups_are_flattened(self):
        root = {
            "product": {
                "id": 1,
                "name": "PRODUCTO CON GRUPOS",
                "detail": {
                    "colors": [
                        {
                            "productId": 2,
                            "name": "Negro",
                            "sizes": [
                                {
                                    "name": "Tallas",
                                    "options": [
                                        {
                                            "name": "S",
                                            "sku": 10,
                                            "availability": "in_stock",
                                        },
                                        {
                                            "name": "M",
                                            "sku": 11,
                                            "availability": "out_of_stock",
                                        },
                                    ],
                                }
                            ],
                        }
                    ]
                },
            }
        }
        product = zara.decode_product_payload(root, self.normal_ref)
        sizes = product.colors[0].sizes
        self.assertEqual([size.label for size in sizes], ["S", "M"])
        self.assertEqual(
            [size.status for size in sizes], ["in_stock", "out_of_stock"]
        )


class BlockDetectionTests(unittest.TestCase):
    def test_blocked_html_fixture_raises(self):
        with self.assertRaises(zara.ZaraBlocked):
            zara.detect_block(200, load_text("zara_blocked.html"))

    def test_forbidden_and_rate_limited(self):
        with self.assertRaises(zara.ZaraBlocked):
            zara.detect_block(403, "")
        with self.assertRaises(zara.ZaraRateLimited):
            zara.detect_block(429, "")

    def test_server_error_is_not_reported_as_block(self):
        with self.assertRaises(zara.ZaraError) as caught:
            zara.detect_block(503, "")
        self.assertEqual(caught.exception.kind, "server_error")

    def test_404_is_not_a_block(self):
        zara.detect_block(404, "not found")

    def test_short_akamai_marker_is_a_block(self):
        with self.assertRaises(zara.ZaraBlocked):
            zara.detect_block(200, "<html>akamai challenge</html>")

    def test_short_captcha_marker_is_a_block(self):
        with self.assertRaises(zara.ZaraBlocked):
            zara.detect_block(200, "<html>please solve the captcha</html>")

    def test_giant_product_html_is_not_a_false_positive(self):
        giant = (
            "<html><body>"
            + ("x" * 130_000)
            + " akamai captcha access denied </body></html>"
        )
        zara.detect_block(200, giant)

    def test_decoy_payload_is_detected(self):
        payload = load_json("zara_decoy_availability.json")
        self.assertTrue(zara.is_decoy_payload(payload))
        with self.assertRaises(zara.ZaraDecoy):
            zara.detect_block(200, json.dumps(payload))

    def test_normal_product_payload_is_not_decoy(self):
        self.assertFalse(
            zara.is_decoy_payload(load_json("zara_pdp_normal.json"))
        )

    def test_unknown_sku_payload_is_not_decoy(self):
        self.assertFalse(
            zara.is_decoy_payload(
                {
                    "skusAvailability": [
                        {"sku": 123, "availability": "in_stock"}
                    ]
                }
            )
        )


class SelectSizeTests(unittest.TestCase):
    def setUp(self):
        self.ref = zara.parse_product_url(LEGACY_URL)
        self.product = zara.decode_product_payload(
            load_json("zara_pdp_normal.json"), self.ref
        )

    def test_happy_path_is_case_insensitive_and_trims(self):
        result = zara.select_size(self.product, " m ")
        self.assertEqual(result.product_name, "CAZADORA RELAXED FIT EFECTO PIEL")
        self.assertEqual(result.product_url, LEGACY_URL)
        self.assertEqual(result.color_id, "547126797")
        self.assertEqual(result.color_name, "Negro")
        self.assertEqual(result.size_label, "M")
        self.assertEqual(result.sku, "547102812")
        self.assertEqual(result.status, "in_stock")
        self.assertEqual(result.price_amount, 29.99)
        self.assertEqual(result.price_currency, "EUR")
        self.assertEqual(result.ref, self.ref)

    def test_v1_selects_the_color(self):
        result = zara.select_size(self.product, "XL")
        self.assertEqual(result.color_id, "547126797")
        self.assertEqual(result.status, "out_of_stock")

    def test_color_hint_by_name(self):
        result = zara.select_size(self.product, "S", "negro")
        self.assertEqual(result.color_name, "Negro")

    def test_color_hint_by_id(self):
        result = zara.select_size(self.product, "S", "547126797")
        self.assertEqual(result.color_name, "Negro")

    def test_size_not_found_lists_available_sizes(self):
        with self.assertRaises(zara.ZaraSizeNotFound) as caught:
            zara.select_size(self.product, "XXL")
        self.assertEqual(caught.exception.kind, "size_not_found")
        self.assertIn("S, M, L, XL", caught.exception.message)

    def test_color_not_found(self):
        with self.assertRaises(zara.ZaraColorNotFound) as caught:
            zara.select_size(self.product, "M", "Blanco")
        self.assertEqual(caught.exception.kind, "color_not_found")
        self.assertIn("Negro", caught.exception.message)

    def test_ambiguous_color_without_hint_or_v1(self):
        ref = zara.parse_product_url(
            "https://www.zara.com/es/es/cazadora-p08281401.html"
        )
        product = zara.ProductInfo(
            ref=ref,
            name="PRODUCTO MULTICOLOR",
            colors=[
                zara.ColorInfo(
                    "1",
                    "Negro",
                    [
                        zara.SizeInfo(
                            label="M",
                            sku="1",
                            status="in_stock",
                            price_amount=10.0,
                            price_currency="EUR",
                        )
                    ],
                ),
                zara.ColorInfo(
                    "2",
                    "Blanco",
                    [
                        zara.SizeInfo(
                            label="M",
                            sku="2",
                            status="out_of_stock",
                        )
                    ],
                ),
            ],
            strategy="direct",
            fetched_at=datetime.now(timezone.utc),
        )
        with self.assertRaises(zara.ZaraAmbiguousColor) as caught:
            zara.select_size(product, "M")
        self.assertEqual(caught.exception.kind, "ambiguous_color")
        self.assertIn("Negro", caught.exception.message)
        self.assertIn("Blanco", caught.exception.message)

        result = zara.select_size(product, "M", "Blanco")
        self.assertEqual(result.color_id, "2")
        self.assertEqual(result.status, "out_of_stock")


class FetchStrategyTests(unittest.TestCase):
    def setUp(self):
        self.ref = zara.parse_product_url(LEGACY_URL)
        self.embedded_html = load_text("zara_embedded_pdp.html")
        self.normal_json = load_text("zara_pdp_normal.json")

    def test_html_strategy_c_success(self):
        session = FakeSession(
            FakeResponse(
                200,
                self.embedded_html,
                {"Content-Type": "text/html; charset=utf-8"},
            )
        )
        product = zara.fetch_product(self.ref, session, min_interval=0)
        self.assertEqual(product.strategy, "c")
        self.assertEqual(product.name, "CAZADORA RELAXED FIT EFECTO PIEL")
        self.assertEqual(len(session.calls), 1)

        url, kwargs = session.calls[0]
        self.assertEqual(url, LEGACY_URL)
        self.assertIn("text/html", kwargs["headers"]["Accept"])
        self.assertIn("Mozilla/5.0", kwargs["headers"]["User-Agent"])
        self.assertIn("es-ES", kwargs["headers"]["Accept-Language"])
        self.assertEqual(
            kwargs["headers"]["Referer"], "https://www.zara.com/es/es/"
        )
        self.assertEqual(kwargs["timeout"], zara.DEFAULT_TIMEOUT)

    def test_json_content_type_on_c_success(self):
        session = FakeSession(
            FakeResponse(
                200,
                self.normal_json,
                {"Content-Type": "application/json"},
            )
        )
        product = zara.fetch_product(self.ref, session, min_interval=0)
        self.assertEqual(product.strategy, "c")
        self.assertEqual(len(session.calls), 1)

    def test_ajax_strategy_b_fallback(self):
        session = FakeSession(
            FakeResponse(
                200,
                "<html><body>no payload</body></html>",
                {"Content-Type": "text/html"},
            ),
            FakeResponse(
                200, self.normal_json, {"Content-Type": "application/json"}
            ),
        )
        product = zara.fetch_product(self.ref, session, min_interval=0)
        self.assertEqual(product.strategy, "b")
        self.assertEqual(len(session.calls), 2)

        ajax_url, kwargs = session.calls[1]
        self.assertIn("ajax=true", ajax_url)
        self.assertIn("v1=547126797", ajax_url)
        self.assertIn("v2=2436823", ajax_url)
        self.assertIn("application/json", kwargs["headers"]["Accept"])

    def test_blocked_html_fails_fast(self):
        session = FakeSession(
            FakeResponse(
                200,
                load_text("zara_blocked.html"),
                {"Content-Type": "text/html"},
            )
        )
        with self.assertRaises(zara.ZaraBlocked):
            zara.fetch_product(self.ref, session, min_interval=0)
        self.assertEqual(len(session.calls), 1)

    def test_decoy_payload_fails_fast(self):
        session = FakeSession(
            FakeResponse(
                200,
                load_text("zara_decoy_availability.json"),
                {"Content-Type": "application/json"},
            )
        )
        with self.assertRaises(zara.ZaraDecoy):
            zara.fetch_product(self.ref, session, min_interval=0)
        self.assertEqual(len(session.calls), 1)

    def test_403_fails_fast(self):
        session = FakeSession(FakeResponse(403, ""))
        with self.assertRaises(zara.ZaraBlocked):
            zara.fetch_product(self.ref, session, min_interval=0)
        self.assertEqual(len(session.calls), 1)

    def test_429_exposes_retry_after(self):
        session = FakeSession(
            FakeResponse(429, "", {"Retry-After": "9"})
        )
        with self.assertRaises(zara.ZaraRateLimited) as caught:
            zara.fetch_product(self.ref, session, min_interval=0)
        self.assertEqual(caught.exception.retry_after, 9.0)
        self.assertEqual(len(session.calls), 1)

    def test_network_error_is_typed(self):
        session = FakeSession(requests.ConnectionError("boom"))
        with self.assertRaises(zara.ZaraError) as caught:
            zara.fetch_product(self.ref, session, min_interval=0)
        self.assertEqual(caught.exception.kind, "network")
        self.assertEqual(len(session.calls), 1)

    def test_server_error_fails_fast(self):
        session = FakeSession(FakeResponse(500, ""))
        with self.assertRaises(zara.ZaraError) as caught:
            zara.fetch_product(self.ref, session, min_interval=0)
        self.assertEqual(caught.exception.kind, "server_error")
        self.assertEqual(len(session.calls), 1)

    def test_detail_candidates_are_capped_and_404s_are_skipped(self):
        responses = [
            FakeResponse(
                200,
                "<html><body>no payload</body></html>",
                {"Content-Type": "text/html"},
            ),
            FakeResponse(
                200,
                "<html><body>no payload</body></html>",
                {"Content-Type": "text/html"},
            ),
        ]
        responses.extend(
            FakeResponse(
                404,
                '{"message": "not found"}',
                {"Content-Type": "application/json"},
            )
            for _ in range(8)
        )
        session = FakeSession(*responses)

        with self.assertRaises(zara.ZaraSchemaChanged):
            zara.fetch_product(self.ref, session, min_interval=0)

        detail_calls = [
            url for url, _ in session.calls if "/itxrest/" in url
        ]
        self.assertEqual(len(detail_calls), 8)
        self.assertTrue(
            all("/availability" not in url for url, _ in session.calls)
        )

    def test_detail_endpoint_strategy_a_success(self):
        session = FakeSession(
            FakeResponse(
                200,
                "<html><body>no payload</body></html>",
                {"Content-Type": "text/html"},
            ),
            FakeResponse(
                200,
                "<html><body>no payload</body></html>",
                {"Content-Type": "text/html"},
            ),
            FakeResponse(
                404,
                '{"message": "not found"}',
                {"Content-Type": "application/json"},
            ),
            FakeResponse(
                200, self.normal_json, {"Content-Type": "application/json"}
            ),
        )
        product = zara.fetch_product(self.ref, session, min_interval=0)
        self.assertEqual(product.strategy, "a")
        self.assertEqual(product.name, "CAZADORA RELAXED FIT EFECTO PIEL")
        self.assertEqual(len(session.calls), 4)
        self.assertIn(
            "/product/id/08281401/detail", session.calls[2][0]
        )
        self.assertIn(
            "/product/id/547126797/detail", session.calls[3][0]
        )

    def test_check_target_end_to_end(self):
        session = FakeSession(
            FakeResponse(
                200,
                self.embedded_html,
                {"Content-Type": "text/html"},
            )
        )
        result = zara.check_target(
            LEGACY_URL,
            "M",
            session,
            color_hint="Negro",
            min_interval=0,
        )
        self.assertEqual(result.sku, "547102812")
        self.assertEqual(result.status, "in_stock")
        self.assertEqual(result.color_name, "Negro")
        self.assertEqual(len(session.calls), 1)


class BrowserFallbackTests(unittest.TestCase):
    """Strategy D must only use honest browser HTML, never invented stock."""

    def setUp(self):
        self.ref = zara.parse_product_url(LEGACY_URL)
        self.embedded_html = load_text("zara_embedded_pdp.html")
        self.no_payload_html = (
            "<html><body><p>normal page without payload</p></body></html>"
        )

    def test_blocked_requests_skip_b_and_a_and_use_browser(self):
        session = FakeSession(
            FakeResponse(
                200,
                load_text("zara_blocked.html"),
                {"Content-Type": "text/html"},
            )
        )
        browser = FakeBrowser(self.embedded_html)

        product = zara.fetch_product(
            self.ref, session, min_interval=0, browser=browser
        )

        self.assertEqual(product.strategy, "d")
        self.assertEqual(product.name, "CAZADORA RELAXED FIT EFECTO PIEL")
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(browser.calls, [LEGACY_URL])

    def test_no_payload_requests_try_browser_after_all_http_strategies(self):
        responses = [
            FakeResponse(
                200, self.no_payload_html, {"Content-Type": "text/html"}
            ),
            FakeResponse(
                200, self.no_payload_html, {"Content-Type": "text/html"}
            ),
        ]
        responses.extend(
            FakeResponse(
                404,
                '{"message": "not found"}',
                {"Content-Type": "application/json"},
            )
            for _ in range(8)
        )
        session = FakeSession(*responses)
        browser = FakeBrowser(self.embedded_html)

        product = zara.fetch_product(
            self.ref, session, min_interval=0, browser=browser
        )

        self.assertEqual(product.strategy, "d")
        self.assertEqual(len(session.calls), 10)
        self.assertEqual(browser.calls, [LEGACY_URL])

    def test_browser_captcha_page_raises_blocked(self):
        pages = (
            "<html><body>Please solve the CAPTCHA to continue."
            "</body></html>",
            '<html><body><a href="/?bm-verify=token">verify</a>'
            "</body></html>",
        )
        for page in pages:
            with self.subTest(page=page):
                session = FakeSession(
                    FakeResponse(
                        200,
                        load_text("zara_blocked.html"),
                        {"Content-Type": "text/html"},
                    )
                )
                browser = FakeBrowser(page)

                with self.assertRaises(zara.ZaraBlocked) as caught:
                    zara.fetch_product(
                        self.ref,
                        session,
                        min_interval=0,
                        browser=browser,
                    )

                self.assertEqual(caught.exception.kind, "blocked")
                self.assertEqual(len(browser.calls), 1)

    def test_browser_page_without_payload_raises_schema_changed(self):
        responses = [
            FakeResponse(
                200, self.no_payload_html, {"Content-Type": "text/html"}
            ),
            FakeResponse(
                200, self.no_payload_html, {"Content-Type": "text/html"}
            ),
        ]
        responses.extend(
            FakeResponse(
                404,
                '{"message": "not found"}',
                {"Content-Type": "application/json"},
            )
            for _ in range(8)
        )
        session = FakeSession(*responses)
        browser = FakeBrowser(self.no_payload_html)

        with self.assertRaises(zara.ZaraSchemaChanged):
            zara.fetch_product(
                self.ref, session, min_interval=0, browser=browser
            )

        self.assertEqual(len(browser.calls), 1)

    def test_browser_unavailable_is_reported_over_earlier_block(self):
        session = FakeSession(
            FakeResponse(
                200,
                load_text("zara_blocked.html"),
                {"Content-Type": "text/html"},
            )
        )
        browser = FakeBrowser(
            zara.ZaraBrowserUnavailable(
                "Playwright is not installed.", kind="browser_unavailable"
            )
        )

        with self.assertRaises(zara.ZaraBrowserUnavailable) as caught:
            zara.fetch_product(
                self.ref, session, min_interval=0, browser=browser
            )

        self.assertEqual(caught.exception.kind, "browser_unavailable")
        self.assertEqual(len(browser.calls), 1)

    def test_successful_requests_never_touch_the_browser(self):
        session = FakeSession(
            FakeResponse(
                200,
                self.embedded_html,
                {"Content-Type": "text/html"},
            )
        )
        browser = FakeBrowser()

        product = zara.fetch_product(
            self.ref, session, min_interval=0, browser=browser
        )

        self.assertEqual(product.strategy, "c")
        self.assertEqual(browser.calls, [])

    def test_rate_limit_still_fails_fast_with_browser(self):
        session = FakeSession(
            FakeResponse(429, "", {"Retry-After": "7"})
        )
        browser = FakeBrowser()

        with self.assertRaises(zara.ZaraRateLimited) as caught:
            zara.fetch_product(
                self.ref, session, min_interval=0, browser=browser
            )

        self.assertEqual(caught.exception.retry_after, 7.0)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(browser.calls, [])

    def test_check_target_accepts_browser(self):
        session = FakeSession(
            FakeResponse(
                200,
                load_text("zara_blocked.html"),
                {"Content-Type": "text/html"},
            )
        )
        browser = FakeBrowser(self.embedded_html)

        result = zara.check_target(
            LEGACY_URL,
            "M",
            session,
            color_hint="Negro",
            min_interval=0,
            browser=browser,
        )

        self.assertEqual(result.sku, "547102812")
        self.assertEqual(result.status, "in_stock")
        self.assertEqual(browser.calls, [LEGACY_URL])


if __name__ == "__main__":
    unittest.main()
