"""Tests del estado persistente y de la máquina de confirmaciones."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import state  # noqa: E402


URL = "https://www.zara.com/es/es/cazadora-p08281401.html?v1=547126797&v2=2436823"


def _now() -> datetime:
    return datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class StateKeyTests(unittest.TestCase):
    def test_normalizes_size_and_color_but_not_url(self) -> None:
        self.assertEqual(
            state.state_key(URL, "  M ", " Negro "),
            f"{URL}|m|negro",
        )

    def test_missing_color_is_empty_suffix(self) -> None:
        self.assertEqual(state.state_key(URL, "38"), f"{URL}|38|")
        self.assertEqual(state.state_key(URL, "38", ""), f"{URL}|38|")
        self.assertEqual(state.state_key(URL, "38", None), f"{URL}|38|")

    def test_size_casefold_and_url_are_exact(self) -> None:
        other_url = URL.replace("https://", "HTTPS://")
        self.assertNotEqual(
            state.state_key(URL, "M"),
            state.state_key(other_url, "M"),
        )
        self.assertEqual(state.state_key(URL, "m"), state.state_key(URL, "M"))


class CooldownTests(unittest.TestCase):
    def test_missing_or_invalid_timestamp_means_elapsed(self) -> None:
        now = _now()
        self.assertTrue(state.cooldown_elapsed(None, 3600, now))
        self.assertTrue(state.cooldown_elapsed("", 3600, now))
        self.assertTrue(state.cooldown_elapsed("no-es-fecha", 3600, now))

    def test_accepts_z_and_offset_timestamps(self) -> None:
        now = _now()
        recent_z = (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
        recent_offset = (now - timedelta(minutes=5)).isoformat()
        old_z = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")

        self.assertFalse(state.cooldown_elapsed(recent_z, 3600, now))
        self.assertFalse(state.cooldown_elapsed(recent_offset, 3600, now))
        self.assertTrue(state.cooldown_elapsed(old_z, 3600, now))

    def test_zero_cooldown_is_always_elapsed(self) -> None:
        now = _now()
        self.assertTrue(
            state.cooldown_elapsed(_iso(now), 0, now)
        )
        self.assertTrue(
            state.cooldown_elapsed(_iso(now), -10, now)
        )


class ApplyObservationTests(unittest.TestCase):
    def test_two_observations_confirm_restock_and_notify_once(self) -> None:
        item = {"status": "out_of_stock"}
        now = _now()

        first = state.apply_observation(
            item,
            "in_stock",
            required_confirmations=2,
            cooldown_seconds=3600,
            notify_when_first_seen=False,
            now=now,
        )
        self.assertFalse(first.confirmed)
        self.assertFalse(first.changed)
        self.assertFalse(first.notify)
        self.assertEqual(first.old_status, "out_of_stock")
        self.assertEqual(first.new_status, "in_stock")
        self.assertEqual(item["status"], "out_of_stock")
        self.assertEqual(item["pending_status"], "in_stock")
        self.assertEqual(item["pending_count"], 1)
        self.assertFalse(item["notification_pending"])
        self.assertEqual(item["notified_chat_ids"], [])
        self.assertEqual(item["last_checked_at"], _iso(now))

        second = state.apply_observation(
            item,
            "in_stock",
            required_confirmations=2,
            cooldown_seconds=3600,
            notify_when_first_seen=False,
            now=now + timedelta(seconds=60),
        )
        self.assertTrue(second.confirmed)
        self.assertTrue(second.changed)
        self.assertTrue(second.notify)
        self.assertEqual(second.old_status, "out_of_stock")
        self.assertEqual(second.new_status, "in_stock")
        self.assertEqual(item["status"], "in_stock")
        self.assertIsNone(item["pending_status"])
        self.assertEqual(item["pending_count"], 0)
        self.assertTrue(item["notification_pending"])
        self.assertEqual(item["notified_chat_ids"], [])
        self.assertEqual(
            item["last_changed_at"], _iso(now + timedelta(seconds=60))
        )

        # El checker marca el aviso como entregado; una tercera observación
        # idéntica no puede volver a notificar.
        item["notification_pending"] = False
        item["notified_chat_ids"] = ["123"]
        item["last_notified_at"] = _iso(now + timedelta(seconds=61))
        third = state.apply_observation(
            item,
            "in_stock",
            required_confirmations=2,
            cooldown_seconds=3600,
            notify_when_first_seen=False,
            now=now + timedelta(seconds=120),
        )
        self.assertTrue(third.confirmed)
        self.assertFalse(third.changed)
        self.assertFalse(third.notify)
        self.assertFalse(item["notification_pending"])
        self.assertEqual(item["notified_chat_ids"], ["123"])

    def test_false_positive_in_stock_to_out_of_stock_does_not_notify(self) -> None:
        item = {"status": "in_stock", "last_notified_at": _iso(_now())}
        now = _now()

        for offset in (0, 60):
            transition = state.apply_observation(
                item,
                "out_of_stock",
                required_confirmations=2,
                cooldown_seconds=0,
                notify_when_first_seen=True,
                now=now + timedelta(seconds=offset),
            )

        self.assertTrue(transition.confirmed)
        self.assertTrue(transition.changed)
        self.assertFalse(transition.notify)
        self.assertEqual(transition.old_status, "in_stock")
        self.assertEqual(transition.new_status, "out_of_stock")
        self.assertEqual(item["status"], "out_of_stock")
        self.assertFalse(item["notification_pending"])

    def test_first_seen_in_stock_does_not_notify_by_default(self) -> None:
        item: dict = {}
        now = _now()

        first = state.apply_observation(
            item,
            "in_stock",
            required_confirmations=2,
            cooldown_seconds=0,
            notify_when_first_seen=False,
            now=now,
        )
        self.assertFalse(first.confirmed)
        self.assertFalse(first.notify)
        self.assertIsNone(item["status"])

        second = state.apply_observation(
            item,
            "in_stock",
            required_confirmations=2,
            cooldown_seconds=0,
            notify_when_first_seen=False,
            now=now + timedelta(seconds=60),
        )
        self.assertTrue(second.confirmed)
        self.assertTrue(second.changed)
        self.assertFalse(second.notify)
        self.assertEqual(second.old_status, None)
        self.assertEqual(item["status"], "in_stock")
        self.assertFalse(item["notification_pending"])
        self.assertEqual(item["notified_chat_ids"], [])

    def test_first_seen_notification_requires_confirmations(self) -> None:
        item: dict = {"notified_chat_ids": ["123"], "notification_pending": False}
        now = _now()

        first = state.apply_observation(
            item,
            "in_stock",
            required_confirmations=2,
            cooldown_seconds=3600,
            notify_when_first_seen=True,
            now=now,
        )
        self.assertFalse(first.confirmed)
        self.assertFalse(first.notify)
        self.assertFalse(item["notification_pending"])

        second = state.apply_observation(
            item,
            "in_stock",
            required_confirmations=2,
            cooldown_seconds=3600,
            notify_when_first_seen=True,
            now=now + timedelta(seconds=60),
        )
        self.assertTrue(second.confirmed)
        self.assertTrue(second.notify)
        self.assertTrue(item["notification_pending"])
        self.assertEqual(item["notified_chat_ids"], [])

    def test_first_seen_in_stock_does_not_notify_without_flag(self) -> None:
        item: dict = {}
        now = _now()
        transition = state.apply_observation(
            item,
            "in_stock",
            required_confirmations=1,
            cooldown_seconds=3600,
            notify_when_first_seen=False,
            now=now,
        )
        self.assertTrue(transition.confirmed)
        self.assertFalse(transition.notify)
        self.assertFalse(item["notification_pending"])

    def test_cooldown_suppresses_restock_notification(self) -> None:
        now = _now()
        item = {
            "status": "out_of_stock",
            "last_notified_at": _iso(now - timedelta(minutes=10)),
        }

        for offset in (0, 60):
            transition = state.apply_observation(
                item,
                "in_stock",
                required_confirmations=2,
                cooldown_seconds=3600,
                notify_when_first_seen=False,
                now=now + timedelta(seconds=offset),
            )

        self.assertTrue(transition.confirmed)
        self.assertTrue(transition.changed)
        self.assertFalse(transition.notify)
        self.assertEqual(item["status"], "in_stock")
        self.assertFalse(item["notification_pending"])

    def test_cooldown_expired_allows_restock_notification(self) -> None:
        now = _now()
        item = {
            "status": "out_of_stock",
            "last_notified_at": _iso(now - timedelta(minutes=90)),
        }
        transitions = []
        for offset in (0, 60):
            transitions.append(
                state.apply_observation(
                    item,
                    "in_stock",
                    required_confirmations=2,
                    cooldown_seconds=3600,
                    notify_when_first_seen=False,
                    now=now + timedelta(seconds=offset),
                )
            )

        self.assertTrue(transitions[-1].notify)
        self.assertTrue(item["notification_pending"])

    def test_different_observation_resets_pending_count(self) -> None:
        item = {"status": "out_of_stock"}
        now = _now()

        state.apply_observation(
            item,
            "in_stock",
            required_confirmations=3,
            cooldown_seconds=0,
            notify_when_first_seen=False,
            now=now,
        )
        self.assertEqual(item["pending_status"], "in_stock")
        self.assertEqual(item["pending_count"], 1)

        # Un estado distinto reinicia el contador a 1, no a 2.
        state.apply_observation(
            item,
            "coming_soon",
            required_confirmations=3,
            cooldown_seconds=0,
            notify_when_first_seen=False,
            now=now + timedelta(seconds=60),
        )
        self.assertEqual(item["pending_status"], "coming_soon")
        self.assertEqual(item["pending_count"], 1)
        self.assertEqual(item["status"], "out_of_stock")

        state.apply_observation(
            item,
            "in_stock",
            required_confirmations=3,
            cooldown_seconds=0,
            notify_when_first_seen=False,
            now=now + timedelta(seconds=120),
        )
        self.assertEqual(item["pending_status"], "in_stock")
        self.assertEqual(item["pending_count"], 1)

    def test_same_status_clears_stale_pending_status(self) -> None:
        item = {
            "status": "in_stock",
            "pending_status": "out_of_stock",
            "pending_count": 1,
        }
        transition = state.apply_observation(
            item,
            "in_stock",
            required_confirmations=2,
            cooldown_seconds=0,
            notify_when_first_seen=False,
            now=_now(),
        )
        self.assertTrue(transition.confirmed)
        self.assertFalse(transition.changed)
        self.assertFalse(transition.notify)
        self.assertIsNone(item["pending_status"])
        self.assertEqual(item["pending_count"], 0)

    def test_idempotent_second_run_does_not_notify_again(self) -> None:
        now = _now()
        item = {"status": "out_of_stock"}

        for offset in (0, 60):
            state.apply_observation(
                item,
                "in_stock",
                required_confirmations=2,
                cooldown_seconds=0,
                notify_when_first_seen=False,
                now=now + timedelta(seconds=offset),
            )

        self.assertTrue(item["notification_pending"])
        # Simula un envío completo y correcto.
        item["notification_pending"] = False
        item["notified_chat_ids"] = ["111", "222"]
        item["last_notified_at"] = _iso(now + timedelta(seconds=61))

        for offset in (120, 180):
            transition = state.apply_observation(
                item,
                "in_stock",
                required_confirmations=2,
                cooldown_seconds=0,
                notify_when_first_seen=False,
                now=now + timedelta(seconds=offset),
            )
            self.assertTrue(transition.confirmed)
            self.assertFalse(transition.changed)
            self.assertFalse(transition.notify)

        self.assertFalse(item["notification_pending"])
        self.assertEqual(item["notified_chat_ids"], ["111", "222"])

    def test_last_checked_at_always_advances(self) -> None:
        item = {"status": "in_stock"}
        now = _now()
        state.apply_observation(
            item,
            "in_stock",
            required_confirmations=1,
            cooldown_seconds=0,
            notify_when_first_seen=False,
            now=now,
        )
        state.apply_observation(
            item,
            "in_stock",
            required_confirmations=1,
            cooldown_seconds=0,
            notify_when_first_seen=False,
            now=now + timedelta(minutes=5),
        )
        self.assertEqual(item["last_checked_at"], _iso(now + timedelta(minutes=5)))


class CheckStatusTests(unittest.TestCase):
    def test_stock_statuses_are_the_existing_five(self) -> None:
        self.assertEqual(
            state.STOCK_STATUSES,
            {
                "in_stock",
                "out_of_stock",
                "coming_soon",
                "not_found",
                "unknown",
            },
        )

    def test_item_shape_defaults_last_check_status(self) -> None:
        item: dict = {"status": "out_of_stock"}
        state._ensure_item_shape(item)
        self.assertIsNone(item["last_check_status"])

    def test_blocked_is_not_a_stock_status(self) -> None:
        item = {"status": "in_stock", "last_check_status": "blocked"}
        with self.assertRaises(ValueError):
            state.apply_observation(
                item,
                "blocked",
                required_confirmations=1,
                cooldown_seconds=0,
                notify_when_first_seen=False,
                now=_now(),
            )
        self.assertEqual(item["status"], "in_stock")
        self.assertEqual(item["last_check_status"], "blocked")


class PersistenceTests(unittest.TestCase):
    def test_missing_file_starts_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            loaded = state.load_state(Path(tmp) / "no-existe.json")
        self.assertEqual(loaded["version"], state.STATE_VERSION)
        self.assertEqual(loaded["items"], {})
        self.assertTrue(loaded["updated_at"].endswith("Z"))

    def test_save_and_load_round_trip_with_nested_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "dir" / "state.json"
            data = state.new_state()
            data["items"]["clave"] = {
                "name": "Cazadora",
                "url": URL,
                "size": "M",
                "color_hint": None,
                "resolved_color": "Negro",
                "status": "out_of_stock",
                "last_check_status": "out_of_stock",
                "pending_status": "in_stock",
                "pending_count": 1,
                "last_checked_at": _iso(_now()),
                "last_changed_at": None,
                "last_price": "29.99 EUR",
                "last_notified_at": None,
                "notification_pending": False,
                "notified_chat_ids": [],
                "last_error": None,
                "last_error_at": None,
                "last_error_notified_at": None,
            }

            state.save_state(path, data)
            loaded = state.load_state(path)

            self.assertEqual(loaded, data)
            self.assertEqual(
                list(path.parent.glob(f".{path.name}.*.tmp")),
                [],
            )

    def test_save_failure_does_not_leave_partial_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            data = state.new_state()
            data["items"]["no-serializable"] = {"bad": object()}

            with self.assertRaises(state.StateError):
                state.save_state(path, data)
            self.assertFalse(path.exists())
            self.assertEqual(
                list(Path(tmp).glob(f".{path.name}.*.tmp")),
                [],
            )

    def test_corrupt_json_raises_state_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("{esto no es json", encoding="utf-8")
            with self.assertRaises(state.StateError) as context:
                state.load_state(path)
            self.assertIn("JSON", str(context.exception))

    def test_items_must_be_object(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(
                json.dumps({"version": 1, "items": []}),
                encoding="utf-8",
            )
            with self.assertRaises(state.StateError) as context:
                state.load_state(path)
            self.assertIn("items", str(context.exception))

    def test_wrong_version_raises_state_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(
                json.dumps({"version": 99, "items": {}}),
                encoding="utf-8",
            )
            with self.assertRaises(state.StateError):
                state.load_state(path)

    def test_root_must_be_object(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("[]", encoding="utf-8")
            with self.assertRaises(state.StateError):
                state.load_state(path)


if __name__ == "__main__":
    unittest.main()
