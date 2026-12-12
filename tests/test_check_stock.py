"""Network-free tests for config parsing and Telegram message helpers."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asos  # noqa: E402
import bershka  # noqa: E402
import check_stock  # noqa: E402
import list_products  # noqa: E402
import state  # noqa: E402
import zara  # noqa: E402

URL = (
    "https://www.zara.com/es/es/cazadora-p08281401.html"
    "?v1=547126797&v2=2436823"
)
ASOS_URL = (
    "https://www.asos.com/es/asos-design/camiseta-estampada/prd/123456789"
)
BERSHKA_URL = (
    "https://www.bershka.com/es/camiseta-basica-c0p123456789.html"
)


def _write_config(directory: Path, **overrides) -> Path:
    document = {
        "telegram_bot_token": "",
        "chat_ids": [],
        "products": [
            {
                "name": "Cazadora",
                "url": URL,
                "size": "M",
                "color": "Negro",
            }
        ],
    }
    document.update(overrides)
    path = directory / "config.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _product() -> check_stock.ProductConfig:
    return check_stock.ProductConfig(
        name="Cazadora", url=URL, size="M", color="Negro"
    )


def _app_config(**overrides) -> check_stock.AppConfig:
    values = {
        "telegram_bot_token": "token",
        "chat_ids": [],
        "request_timeout_seconds": 20.0,
        "min_interval_seconds": 0.0,
        "required_confirmations": 2,
        "cooldown_seconds": 0,
        "error_notify_cooldown_seconds": 0,
        "notify_when_first_seen_in_stock": False,
        "playwright_enabled": False,
        "products": [],
    }
    values.update(overrides)
    return check_stock.AppConfig(**values)


class ConfigTests(unittest.TestCase):
    def _write(self, directory: Path, document: dict) -> Path:
        path = directory / "config.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def test_parses_products_sizes_and_chat_ids(self):
        with tempfile.TemporaryDirectory() as raw_directory:
            directory = Path(raw_directory)
            path = self._write(
                directory,
                {
                    "_comment": "ignored",
                    "telegram_bot_token": "config-token",
                    "chat_ids": [123, "123", " 456 ", None],
                    "required_confirmations": 99,
                    "products": [
                        {
                            "_comment": "ignored",
                            "name": "Producto",
                            "url": "https://www.zara.com/es/es/x-p08281401.html",
                            "sizes": ["M", " m ", "L"],
                            "color": "Negro",
                        },
                        {
                            "name": "Pausado",
                            "url": "https://www.zara.com/es/es/y-p08281402.html",
                            "size": "S",
                            "enabled": False,
                        },
                    ],
                },
            )
            with patch.dict(os.environ, {}, clear=True):
                config = check_stock.load_config(path)

        self.assertEqual(config.telegram_bot_token, "config-token")
        self.assertEqual(config.chat_ids, ["123", "456"])
        self.assertEqual(config.required_confirmations, 5)
        self.assertTrue(config.playwright_enabled)
        self.assertEqual(len(config.products), 2)
        self.assertEqual(
            [(product.size, product.color) for product in config.products],
            [("M", "Negro"), ("L", "Negro")],
        )

    def test_environment_token_wins(self):
        with tempfile.TemporaryDirectory() as raw_directory:
            path = self._write(
                Path(raw_directory),
                {
                    "telegram_bot_token": "config-token",
                    "chat_ids": [1],
                    "products": [],
                },
            )
            with patch.dict(
                os.environ, {"TELEGRAM_BOT_TOKEN": "env-token"}, clear=True
            ):
                config = check_stock.load_config(path)
        self.assertEqual(config.telegram_bot_token, "env-token")

    def test_telegram_token_wins_over_bot_token_and_config(self):
        with tempfile.TemporaryDirectory() as raw_directory:
            path = self._write(
                Path(raw_directory),
                {
                    "telegram_bot_token": "config-token",
                    "chat_ids": [1],
                    "products": [],
                },
            )
            with patch.dict(
                os.environ,
                {
                    "TELEGRAM_TOKEN": "hf-token",
                    "TELEGRAM_BOT_TOKEN": "legacy-token",
                },
                clear=True,
            ):
                config = check_stock.load_config(path)
        self.assertEqual(config.telegram_bot_token, "hf-token")

    def test_chat_ids_env_json_overrides_config(self):
        with tempfile.TemporaryDirectory() as raw_directory:
            path = self._write(
                Path(raw_directory),
                {
                    "telegram_bot_token": "config-token",
                    "chat_ids": [111],
                    "products": [],
                },
            )
            with patch.dict(
                os.environ,
                {"TELEGRAM_CHAT_IDS": '[222, "333", 222]'},
                clear=True,
            ):
                config = check_stock.load_config(path)
        self.assertEqual(config.chat_ids, ["222", "333"])

    def test_chat_ids_env_csv_overrides_config(self):
        with tempfile.TemporaryDirectory() as raw_directory:
            path = self._write(
                Path(raw_directory),
                {
                    "telegram_bot_token": "config-token",
                    "chat_ids": [111],
                    "products": [],
                },
            )
            with patch.dict(
                os.environ,
                {"TELEGRAM_CHAT_IDS": "222, 333, -100123"},
                clear=True,
            ):
                config = check_stock.load_config(path)
        self.assertEqual(config.chat_ids, ["222", "333", "-100123"])

    def test_invalid_chat_ids_env_json_is_config_error(self):
        with tempfile.TemporaryDirectory() as raw_directory:
            path = self._write(
                Path(raw_directory),
                {
                    "telegram_bot_token": "config-token",
                    "chat_ids": [111],
                    "products": [],
                },
            )
            with patch.dict(
                os.environ,
                {"TELEGRAM_CHAT_IDS": "[222,"},
                clear=True,
            ):
                with self.assertRaises(check_stock.ConfigError):
                    check_stock.load_config(path)

    def test_empty_env_values_fall_back_to_config(self):
        with tempfile.TemporaryDirectory() as raw_directory:
            path = self._write(
                Path(raw_directory),
                {
                    "telegram_bot_token": "config-token",
                    "chat_ids": [111],
                    "products": [],
                },
            )
            with patch.dict(
                os.environ,
                {
                    "TELEGRAM_TOKEN": "",
                    "TELEGRAM_BOT_TOKEN": "",
                    "TELEGRAM_CHAT_IDS": "   ",
                },
                clear=True,
            ):
                config = check_stock.load_config(path)
        self.assertEqual(config.telegram_bot_token, "config-token")
        self.assertEqual(config.chat_ids, ["111"])

    def test_missing_product_size_is_error(self):
        with tempfile.TemporaryDirectory() as raw_directory:
            path = self._write(
                Path(raw_directory),
                {
                    "chat_ids": [],
                    "products": [
                        {
                            "url": "https://www.zara.com/es/es/x-p08281401.html"
                        }
                    ],
                },
            )
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(check_stock.ConfigError):
                    check_stock.load_config(path)

    def test_invalid_json_is_config_error(self):
        with tempfile.TemporaryDirectory() as raw_directory:
            path = Path(raw_directory) / "config.json"
            path.write_text("{not json", encoding="utf-8")
            with self.assertRaises(check_stock.ConfigError):
                check_stock.load_config(path)

    def test_playwright_enabled_defaults_true_and_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as raw_directory:
            directory = Path(raw_directory)
            default_dir = directory / "default"
            disabled_dir = directory / "disabled"
            default_dir.mkdir()
            disabled_dir.mkdir()
            default_path = _write_config(default_dir)
            disabled_path = _write_config(disabled_dir, playwright_enabled=False)

            with patch.dict(os.environ, {}, clear=True):
                default_config = check_stock.load_config(default_path)
                disabled_config = check_stock.load_config(disabled_path)

        self.assertTrue(default_config.playwright_enabled)
        self.assertFalse(disabled_config.playwright_enabled)


class MessageTests(unittest.TestCase):
    def test_restock_message_has_all_fields(self):
        message = check_stock.build_restock_message(
            name="Cazadora",
            size="M",
            color="Negro",
            price="29.99 EUR",
            url="https://www.zara.com/es/es/x-p08281401.html",
        )
        for part in (
            "Cazadora",
            "Talla: M",
            "Color: Negro",
            "29.99 EUR",
            "https://www.zara.com/es/es/x-p08281401.html",
        ):
            self.assertIn(part, message)

    def test_restock_message_uses_retailer(self):
        message = check_stock.build_restock_message(
            name="Camiseta",
            size="M",
            color="Negro",
            price="19.99 EUR",
            url=ASOS_URL,
            retailer="ASOS",
        )
        self.assertEqual(message.splitlines()[0], "🟢 Restock en ASOS")
        self.assertIn("Camiseta", message)
        self.assertIn("Talla: M", message)

    def test_error_message_contains_error(self):
        message = check_stock.build_error_message(
            name="Cazadora",
            size="M",
            error_text="blocked: bm-verify",
        )
        self.assertIn("Cazadora", message)
        self.assertIn("Talla: M", message)
        self.assertIn("bm-verify", message)
        self.assertIn("Akamai", message)

    def test_blocked_error_message_has_exact_phrase_and_no_stock(self):
        message = check_stock.build_error_message(
            name="Cazadora",
            size="M",
            error_text="blocked: bm-verify",
            blocked=True,
        )
        self.assertEqual(
            message.splitlines()[0],
            "⚠️ Zara ha bloqueado la comprobación (CAPTCHA). "
            "Reintentando en el próximo ciclo.",
        )
        self.assertEqual(
            check_stock.BLOCKED_NOTICE,
            "⚠️ Zara ha bloqueado la comprobación (CAPTCHA). "
            "Reintentando en el próximo ciclo.",
        )
        self.assertIn("Producto: Cazadora", message)
        self.assertIn("Talla: M", message)
        self.assertIn("bm-verify", message)
        for claim in ("🟢", "Restock en Zara", "in_stock", "En stock"):
            self.assertNotIn(claim, message)

    def test_blocked_error_message_for_asos_uses_retailer(self):
        message = check_stock.build_error_message(
            name="Camiseta",
            size="M",
            error_text="blocked: captcha",
            blocked=True,
            retailer="ASOS",
        )
        self.assertEqual(
            message.splitlines()[0],
            "⚠️ ASOS ha bloqueado la comprobación (CAPTCHA). "
            "Reintentando en el próximo ciclo.",
        )
        self.assertNotEqual(message.splitlines()[0], check_stock.BLOCKED_NOTICE)
        self.assertIn("Producto: Camiseta", message)
        self.assertIn("Talla: M", message)
        self.assertIn("blocked: captcha", message)

    def test_schema_hint_uses_retailer(self):
        message = check_stock.build_error_message(
            name="Camiseta",
            size="M",
            error_text="schema_changed: missing payload",
            retailer="ASOS",
        )
        self.assertIn("ASOS", message)
        self.assertNotIn("Zara", message)

    def test_restock_message_uses_bershka_retailer(self):
        message = check_stock.build_restock_message(
            name="Camiseta",
            size="M",
            color="Negro",
            price="12.99 EUR",
            url=BERSHKA_URL,
            retailer="Bershka",
        )
        self.assertEqual(message.splitlines()[0], "🟢 Restock en Bershka")
        self.assertIn("Camiseta", message)
        self.assertIn("Talla: M", message)
        self.assertIn("Color: Negro", message)
        self.assertIn("12.99 EUR", message)
        self.assertIn(BERSHKA_URL, message)

    def test_blocked_error_message_for_bershka_uses_retailer(self):
        message = check_stock.build_error_message(
            name="Camiseta",
            size="M",
            error_text="blocked: captcha",
            blocked=True,
            retailer="Bershka",
        )
        self.assertEqual(
            message.splitlines()[0],
            "⚠️ Bershka ha bloqueado la comprobación (CAPTCHA). "
            "Reintentando en el próximo ciclo.",
        )
        self.assertIn("Producto: Camiseta", message)
        self.assertIn("Talla: M", message)
        self.assertIn("blocked: captcha", message)
        for claim in ("🟢", "Restock en Bershka", "in_stock", "En stock"):
            self.assertNotIn(claim, message)

    def test_redact_hides_token_and_bot_url(self):
        token = "123456:secret"
        text = (
            "POST https://api.telegram.org/bot123456:secret/sendMessage "
            "failed with token 123456:secret"
        )
        redacted = check_stock.redact(text, token)
        self.assertNotIn(token, redacted)
        self.assertIn("<redacted>", redacted)

    def test_format_price(self):
        self.assertEqual(check_stock.format_price(29.999, "EUR"), "30.00 EUR")
        self.assertEqual(check_stock.format_price(None, "EUR"), None)
        self.assertEqual(check_stock.format_price(float("nan"), "EUR"), None)


class RetailerForUrlTests(unittest.TestCase):
    def test_detects_asos_and_subdomains(self):
        self.assertEqual(check_stock._retailer_for_url(ASOS_URL), "ASOS")
        self.assertEqual(
            check_stock._retailer_for_url("https://www.asos.com/prd/1"),
            "ASOS",
        )
        self.assertEqual(
            check_stock._retailer_for_url("https://ASOS.COM/prd/1"), "ASOS"
        )

    def test_detects_zara_and_subdomains(self):
        self.assertEqual(check_stock._retailer_for_url(URL), "Zara")
        self.assertEqual(
            check_stock._retailer_for_url("https://zara.com/es/x"), "Zara"
        )

    def test_detects_bershka_and_subdomains(self):
        self.assertEqual(check_stock._retailer_for_url(BERSHKA_URL), "Bershka")
        self.assertEqual(
            check_stock._retailer_for_url("https://bershka.com/es/x"), "Bershka"
        )
        self.assertEqual(
            check_stock._retailer_for_url("https://WWW.BERSHKA.COM/es/x"),
            "Bershka",
        )

    def test_bershka_lookalike_hosts_are_not_bershka(self):
        for value in (
            "https://notbershka.com/es/x",
            "https://bershka.com.evil.example/es/x",
            "https://bershka.es/es/x",
        ):
            self.assertEqual(
                check_stock._retailer_for_url(value), "la tienda"
            )

    def test_client_for_url_returns_the_matching_module(self):
        self.assertIs(check_stock._client_for_url(ASOS_URL), asos)
        self.assertIs(check_stock._client_for_url(BERSHKA_URL), bershka)
        self.assertIs(check_stock._client_for_url(URL), zara)
        self.assertIs(
            check_stock._client_for_url("https://example.com/x"), zara
        )

    def test_unknown_or_invalid_url_never_raises(self):
        for value in (
            "",
            "no es una url",
            "https://[broken",
            "https://example.com/x",
            "https://notasos.com/x",
        ):
            self.assertEqual(
                check_stock._retailer_for_url(value), "la tienda"
            )


class AsosIntegrationTests(unittest.TestCase):
    def test_process_url_group_uses_asos_client_for_asos_url(self):
        product = check_stock.ProductConfig(
            name="Camiseta", url=ASOS_URL, size="M", color=None
        )
        config = _app_config(products=[product], required_confirmations=1)
        reference = object()
        product_info = object()
        session = object()
        browser = object()
        result = SimpleNamespace(
            status="out_of_stock",
            color_name="Negro",
            product_name="Camiseta",
            price_amount=19.99,
            price_currency="EUR",
        )

        with tempfile.TemporaryDirectory() as raw_directory:
            state_path = Path(raw_directory) / "state.json"
            state_data = state.new_state()

            with patch.object(
                check_stock.asos, "parse_product_url", return_value=reference
            ) as asos_parse, patch.object(
                check_stock.asos, "fetch_product", return_value=product_info
            ) as asos_fetch, patch.object(
                check_stock.asos, "select_size", return_value=result
            ) as asos_select, patch.object(
                check_stock.zara,
                "parse_product_url",
                side_effect=AssertionError("Zara no debe usarse"),
            ), patch.object(
                check_stock.zara,
                "fetch_product",
                side_effect=AssertionError("Zara no debe usarse"),
            ), patch.object(
                check_stock.zara,
                "select_size",
                side_effect=AssertionError("Zara no debe usarse"),
            ):
                check_stock._process_url_group(
                    config,
                    state_data,
                    state_path,
                    ASOS_URL,
                    [product],
                    session=session,
                    dry_run=False,
                    stats=check_stock.RunStats(),
                    browser=browser,
                )

            loaded = state.load_state(state_path)

        asos_parse.assert_called_once_with(ASOS_URL)
        self.assertIs(asos_fetch.call_args.args[0], reference)
        self.assertIs(asos_fetch.call_args.args[1], session)
        self.assertEqual(asos_fetch.call_args.kwargs["timeout"], 20.0)
        self.assertEqual(asos_fetch.call_args.kwargs["min_interval"], 0.0)
        self.assertIs(asos_fetch.call_args.kwargs["browser"], browser)
        asos_select.assert_called_once_with(product_info, "M", None)

        saved = loaded["items"][state.state_key(ASOS_URL, "M", None)]
        self.assertEqual(saved["last_check_status"], "out_of_stock")
        self.assertEqual(saved["status"], "out_of_stock")
        self.assertEqual(saved["last_price"], "19.99 EUR")

    def test_asos_blocked_fetch_marks_blocked_and_keeps_status(self):
        product = check_stock.ProductConfig(
            name="Camiseta", url=ASOS_URL, size="M", color=None
        )
        config = _app_config(products=[product])

        with tempfile.TemporaryDirectory() as raw_directory:
            state_path = Path(raw_directory) / "state.json"
            state_data = state.new_state()
            _, entry = check_stock._ensure_state_item(state_data, product)
            entry["status"] = "out_of_stock"
            state.save_state(state_path, state_data)

            with patch.object(
                check_stock.asos,
                "parse_product_url",
                return_value=object(),
            ), patch.object(
                check_stock.asos,
                "fetch_product",
                side_effect=asos.AsosBlocked("captcha"),
            ):
                check_stock._process_url_group(
                    config,
                    state_data,
                    state_path,
                    ASOS_URL,
                    [product],
                    session=object(),
                    dry_run=False,
                    stats=check_stock.RunStats(),
                    browser=None,
                )

            loaded = state.load_state(state_path)

        saved = loaded["items"][state.state_key(ASOS_URL, "M", None)]
        self.assertEqual(saved["last_check_status"], "blocked")
        self.assertEqual(saved["status"], "out_of_stock")
        self.assertIn("blocked", saved["last_error"])

    def test_deliver_restock_uses_asos_retailer(self):
        product = check_stock.ProductConfig(
            name="Camiseta", url=ASOS_URL, size="M", color=None
        )
        config = _app_config(chat_ids=["123"])
        entry = {
            "name": "Camiseta",
            "resolved_color": None,
            "last_price": "19.99 EUR",
            "notified_chat_ids": [],
        }
        now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)

        with patch.object(
            check_stock,
            "send_telegram_message",
            return_value=(True, None),
        ) as send:
            outcome = check_stock._deliver_restock(
                config, entry, product, now, False
            )

        self.assertEqual(outcome, "complete")
        message = send.call_args.args[2]
        self.assertEqual(message.splitlines()[0], "🟢 Restock en ASOS")


class BershkaIntegrationTests(unittest.TestCase):
    def test_process_url_group_uses_bershka_client_for_bershka_url(self):
        product = check_stock.ProductConfig(
            name="Camiseta", url=BERSHKA_URL, size="M", color=None
        )
        config = _app_config(products=[product], required_confirmations=1)
        reference = object()
        product_info = object()
        session = object()
        browser = object()
        result = SimpleNamespace(
            status="out_of_stock",
            color_name="Negro",
            product_name="Camiseta",
            price_amount=12.99,
            price_currency="EUR",
        )
        other_mocks = []

        with tempfile.TemporaryDirectory() as raw_directory:
            state_path = Path(raw_directory) / "state.json"
            state_data = state.new_state()

            with patch.object(
                check_stock.bershka,
                "parse_product_url",
                return_value=reference,
            ) as bershka_parse, patch.object(
                check_stock.bershka,
                "fetch_product",
                return_value=product_info,
            ) as bershka_fetch, patch.object(
                check_stock.bershka, "select_size", return_value=result
            ) as bershka_select, ExitStack() as stack:
                for module in (check_stock.asos, check_stock.zara):
                    for name in (
                        "parse_product_url",
                        "fetch_product",
                        "select_size",
                    ):
                        other_mocks.append(
                            stack.enter_context(patch.object(module, name))
                        )
                check_stock._process_url_group(
                    config,
                    state_data,
                    state_path,
                    BERSHKA_URL,
                    [product],
                    session=session,
                    dry_run=False,
                    stats=check_stock.RunStats(),
                    browser=browser,
                )

            loaded = state.load_state(state_path)

        bershka_parse.assert_called_once_with(BERSHKA_URL)
        self.assertIs(bershka_fetch.call_args.args[0], reference)
        self.assertIs(bershka_fetch.call_args.args[1], session)
        self.assertEqual(bershka_fetch.call_args.kwargs["timeout"], 20.0)
        self.assertEqual(bershka_fetch.call_args.kwargs["min_interval"], 0.0)
        self.assertIs(bershka_fetch.call_args.kwargs["browser"], browser)
        bershka_select.assert_called_once_with(product_info, "M", None)
        for mock in other_mocks:
            mock.assert_not_called()

        saved = loaded["items"][state.state_key(BERSHKA_URL, "M", None)]
        self.assertEqual(saved["last_check_status"], "out_of_stock")
        self.assertEqual(saved["status"], "out_of_stock")
        self.assertEqual(saved["last_price"], "12.99 EUR")

    def test_bershka_blocked_fetch_marks_blocked_and_keeps_status(self):
        product = check_stock.ProductConfig(
            name="Camiseta", url=BERSHKA_URL, size="M", color=None
        )
        config = _app_config(products=[product])

        with tempfile.TemporaryDirectory() as raw_directory:
            state_path = Path(raw_directory) / "state.json"
            state_data = state.new_state()
            _, entry = check_stock._ensure_state_item(state_data, product)
            entry["status"] = "out_of_stock"
            state.save_state(state_path, state_data)

            with patch.object(
                check_stock.bershka,
                "parse_product_url",
                return_value=object(),
            ), patch.object(
                check_stock.bershka,
                "fetch_product",
                side_effect=bershka.BershkaBlocked("captcha"),
            ):
                check_stock._process_url_group(
                    config,
                    state_data,
                    state_path,
                    BERSHKA_URL,
                    [product],
                    session=object(),
                    dry_run=False,
                    stats=check_stock.RunStats(),
                    browser=None,
                )

            loaded = state.load_state(state_path)

        saved = loaded["items"][state.state_key(BERSHKA_URL, "M", None)]
        self.assertEqual(saved["last_check_status"], "blocked")
        self.assertEqual(saved["status"], "out_of_stock")
        self.assertIn("blocked", saved["last_error"])


class ErrorNotificationTests(unittest.TestCase):
    def test_blocked_diagnostic_uses_requested_phrase_and_respects_cooldown(
        self,
    ):
        product = _product()
        config = _app_config(
            chat_ids=["123"], error_notify_cooldown_seconds=3600
        )
        entry: dict = {"last_error_notified_at": None}
        now = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)

        with patch.object(
            check_stock,
            "send_telegram_message",
            return_value=(True, None),
        ) as send:
            check_stock._maybe_notify_error(
                config,
                entry,
                product,
                "blocked: bm-verify",
                now,
                False,
                blocked=True,
            )
            check_stock._maybe_notify_error(
                config,
                entry,
                product,
                "blocked: bm-verify",
                now + timedelta(minutes=15),
                False,
                blocked=True,
            )

        self.assertEqual(send.call_count, 1)
        message = send.call_args.args[2]
        self.assertEqual(message.splitlines()[0], check_stock.BLOCKED_NOTICE)
        self.assertIn("Producto: Cazadora", message)
        self.assertIn("Talla: M", message)
        self.assertNotIn("🟢", message)
        self.assertNotIn("in_stock", message)
        self.assertEqual(
            entry["last_error_notified_at"],
            "2026-12-09T12:00:00Z",
        )


class DescribeErrorTests(unittest.TestCase):
    def test_bershka_error_includes_kind_message_and_retry_after(self):
        text = check_stock._describe_error(
            bershka.BershkaRateLimited("slow down", retry_after=30)
        )
        self.assertEqual(text, "rate_limited: slow down (retry_after=30s)")

    def test_bershka_error_without_retry_after(self):
        text = check_stock._describe_error(
            bershka.BershkaSizeNotFound("talla no disponible")
        )
        self.assertEqual(text, "size_not_found: talla no disponible")


class BlockedCheckTests(unittest.TestCase):
    def test_blocked_fetch_persists_marker_and_keeps_confirmed_status(self):
        product = _product()
        config = _app_config(products=[product])

        with tempfile.TemporaryDirectory() as raw_directory:
            state_path = Path(raw_directory) / "state.json"
            state_data = state.new_state()
            _, entry = check_stock._ensure_state_item(state_data, product)
            entry["status"] = "out_of_stock"
            entry["pending_status"] = "in_stock"
            entry["pending_count"] = 1
            state.save_state(state_path, state_data)

            with patch.object(
                check_stock.zara,
                "fetch_product",
                side_effect=zara.ZaraBlocked("bm-verify captcha"),
            ) as fetch:
                check_stock._process_url_group(
                    config,
                    state_data,
                    state_path,
                    product.url,
                    [product],
                    session=object(),
                    dry_run=False,
                    stats=check_stock.RunStats(),
                    browser=None,
                )

            self.assertIsNone(fetch.call_args.kwargs["browser"])
            loaded = state.load_state(state_path)

        saved = loaded["items"][
            state.state_key(product.url, product.size, product.color)
        ]
        self.assertEqual(saved["last_check_status"], "blocked")
        self.assertEqual(saved["status"], "out_of_stock")
        self.assertEqual(saved["pending_status"], "in_stock")
        self.assertEqual(saved["pending_count"], 1)
        self.assertIn("bm-verify", saved["last_error"])
        self.assertIsNotNone(saved["last_error_at"])
        self.assertIsNone(saved["last_error_notified_at"])

    def test_non_blocked_fetch_error_sets_error_marker(self):
        product = _product()
        config = _app_config(products=[product])

        with tempfile.TemporaryDirectory() as raw_directory:
            state_path = Path(raw_directory) / "state.json"
            state_data = state.new_state()
            _, entry = check_stock._ensure_state_item(state_data, product)
            entry["status"] = "out_of_stock"
            state.save_state(state_path, state_data)

            with patch.object(
                check_stock.zara,
                "fetch_product",
                side_effect=zara.ZaraRateLimited("too many requests"),
            ):
                check_stock._process_url_group(
                    config,
                    state_data,
                    state_path,
                    product.url,
                    [product],
                    session=object(),
                    dry_run=False,
                    stats=check_stock.RunStats(),
                    browser=None,
                )

            loaded = state.load_state(state_path)

        saved = loaded["items"][
            state.state_key(product.url, product.size, product.color)
        ]
        self.assertEqual(saved["last_check_status"], "error")
        self.assertEqual(saved["status"], "out_of_stock")

    def test_successful_fetch_sets_last_check_status(self):
        product = _product()
        config = _app_config(products=[product], required_confirmations=1)
        result = SimpleNamespace(
            status="out_of_stock",
            color_name="Negro",
            product_name="Cazadora",
            price_amount=29.99,
            price_currency="EUR",
        )
        browser = object()

        with tempfile.TemporaryDirectory() as raw_directory:
            state_path = Path(raw_directory) / "state.json"
            state_data = state.new_state()

            with patch.object(
                check_stock.zara, "fetch_product", return_value=object()
            ) as fetch, patch.object(
                check_stock.zara, "select_size", return_value=result
            ):
                check_stock._process_url_group(
                    config,
                    state_data,
                    state_path,
                    product.url,
                    [product],
                    session=object(),
                    dry_run=False,
                    stats=check_stock.RunStats(),
                    browser=browser,
                )

            self.assertIs(fetch.call_args.kwargs["browser"], browser)
            loaded = state.load_state(state_path)

        saved = loaded["items"][
            state.state_key(product.url, product.size, product.color)
        ]
        self.assertEqual(saved["last_check_status"], "out_of_stock")
        self.assertEqual(saved["status"], "out_of_stock")
        self.assertEqual(saved["last_price"], "29.99 EUR")


class BrowserLifecycleTests(unittest.TestCase):
    def _result(self) -> SimpleNamespace:
        return SimpleNamespace(
            status="out_of_stock",
            color_name="Negro",
            product_name="Cazadora",
            price_amount=None,
            price_currency=None,
        )

    def test_main_creates_and_closes_browser_when_enabled(self):
        events = []

        class FakeBrowser:
            def __init__(self, *, headless=True):
                events.append(("init", headless))

            def fetch_html(self, url):
                raise AssertionError("fetch_html no debe usarse")

            def close(self):
                events.append(("close", True))

        with tempfile.TemporaryDirectory() as raw_directory:
            directory = Path(raw_directory)
            config_path = _write_config(
                directory,
                telegram_bot_token="token",
                chat_ids=["123"],
                playwright_enabled=True,
                required_confirmations=1,
            )
            state_path = directory / "state.json"

            with patch.dict(os.environ, {}, clear=True), patch.object(
                check_stock, "PlaywrightBrowser", FakeBrowser
            ), patch.object(
                check_stock.zara, "fetch_product", return_value=object()
            ) as fetch, patch.object(
                check_stock.zara, "select_size", return_value=self._result()
            ), patch.object(
                check_stock,
                "send_telegram_message",
                side_effect=AssertionError("sin red"),
            ):
                code = check_stock.main(
                    ["--config", str(config_path), "--state", str(state_path)]
                )

        self.assertEqual(code, 0)
        self.assertEqual(events, [("init", True), ("close", True)])
        self.assertIsInstance(fetch.call_args.kwargs["browser"], FakeBrowser)

    def test_main_does_not_create_browser_when_disabled(self):
        with tempfile.TemporaryDirectory() as raw_directory:
            directory = Path(raw_directory)
            config_path = _write_config(
                directory,
                telegram_bot_token="token",
                chat_ids=["123"],
                playwright_enabled=False,
                required_confirmations=1,
            )
            state_path = directory / "state.json"

            with patch.dict(os.environ, {}, clear=True), patch.object(
                check_stock,
                "PlaywrightBrowser",
                side_effect=AssertionError("no debe crearse el navegador"),
            ), patch.object(
                check_stock.zara, "fetch_product", return_value=object()
            ) as fetch, patch.object(
                check_stock.zara, "select_size", return_value=self._result()
            ), patch.object(
                check_stock,
                "send_telegram_message",
                side_effect=AssertionError("sin red"),
            ):
                code = check_stock.main(
                    ["--config", str(config_path), "--state", str(state_path)]
                )

        self.assertEqual(code, 0)
        self.assertIsNone(fetch.call_args.kwargs["browser"])

    def test_close_browser_is_safe_to_repeat_and_tolerates_errors(self):
        class FakeBrowser:
            def __init__(self):
                self.closed = 0

            def close(self):
                self.closed += 1

        class BrokenBrowser:
            def close(self):
                raise RuntimeError("ya estaba cerrado")

        browser = FakeBrowser()
        check_stock._close_browser(None)
        check_stock._close_browser(browser)
        check_stock._close_browser(browser)
        check_stock._close_browser(BrokenBrowser())
        self.assertEqual(browser.closed, 2)


class DryRunTests(unittest.TestCase):
    def test_dry_run_with_blocked_fetch_writes_no_state(self):
        with tempfile.TemporaryDirectory() as raw_directory:
            directory = Path(raw_directory)
            config_path = _write_config(directory, playwright_enabled=False)
            state_path = directory / "state.json"

            with patch.dict(os.environ, {}, clear=True), patch.object(
                check_stock.zara,
                "fetch_product",
                side_effect=zara.ZaraBlocked("blocked"),
            ), patch.object(
                check_stock,
                "send_telegram_message",
                side_effect=AssertionError("sin red"),
            ):
                code = check_stock.main(
                    [
                        "--dry-run",
                        "--config",
                        str(config_path),
                        "--state",
                        str(state_path),
                    ]
                )

            self.assertEqual(code, 0)
            self.assertFalse(state_path.exists())


class ListProductsTests(unittest.TestCase):
    def test_blocked_status_is_shown_without_network(self):
        product = _product()
        with tempfile.TemporaryDirectory() as raw_directory:
            directory = Path(raw_directory)
            config_path = _write_config(directory, playwright_enabled=False)
            state_path = directory / "state.json"
            state_data = state.new_state()
            _, entry = check_stock._ensure_state_item(state_data, product)
            entry["status"] = "out_of_stock"
            entry["last_check_status"] = "blocked"
            entry["last_error"] = "blocked: bm-verify"
            state.save_state(state_path, state_data)

            output = io.StringIO()
            with patch.object(
                check_stock.zara,
                "fetch_product",
                side_effect=AssertionError("sin red"),
            ), patch.object(
                check_stock,
                "send_telegram_message",
                side_effect=AssertionError("sin red"),
            ), redirect_stdout(output):
                code = list_products.main(
                    ["--config", str(config_path), "--state", str(state_path)]
                )

        self.assertEqual(code, 0)
        text = output.getvalue()
        self.assertIn("blocked", text)
        self.assertIn("Bloqueados: 1", text)
        self.assertIn("Última comprobación con error: 0", text)

    def test_error_check_status_is_shown(self):
        product = _product()
        state_data = state.new_state()
        _, entry = check_stock._ensure_state_item(state_data, product)
        entry["status"] = "in_stock"
        entry["last_check_status"] = "error"

        rows, totals = list_products._build_rows([product], state_data)

        self.assertEqual(rows[0][3], "error")
        self.assertEqual(totals["check_errors"], 1)
        self.assertEqual(totals["in_stock"], 0)


if __name__ == "__main__":
    unittest.main()
