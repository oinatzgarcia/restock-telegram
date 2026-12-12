#!/usr/bin/env python3
"""Comprueba el stock de Zara, ASOS y Bershka y avisa por Telegram.

Flujo de una ejecución:

1. Carga ``config.json`` (token, chats, tiempos y productos).
2. Agrupa los objetivos por URL exacta para pedir cada ficha una sola vez.
3. Aplica cada observación al estado persistente con confirmaciones y cooldown.
4. Envía los avisos pendientes por chat, sin repetir los ya entregados.
5. Guarda el estado de forma atómica después de cada objetivo.

Los errores de Zara, ASOS y Bershka se registran y, como mucho, se notifican
al primer chat; nunca hacen fallar el workflow completo.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
from urllib3.util.retry import Retry
from requests.adapters import HTTPAdapter

import asos
import bershka
import state
import zara

try:  # El fallback de navegador es opcional; Playwright se importa en lazy.
    from playwright_browser import PlaywrightBrowser
except ImportError:  # pragma: no cover - solo si el módulo no está instalado
    PlaywrightBrowser = None

__version__ = "1.0.0"

TELEGRAM_TIMEOUT_SECONDS = 20.0
TELEGRAM_MAX_TEXT_LENGTH = 4096
STATUS_VALUES = state.STOCK_STATUSES
BLOCKED_NOTICE = (
    "⚠️ Zara ha bloqueado la comprobación (CAPTCHA). "
    "Reintentando en el próximo ciclo."
)

logger = logging.getLogger("restock")


class ConfigError(Exception):
    """La configuración no existe, no es JSON válido o tiene valores inválidos."""


class FatalError(Exception):
    """Un fallo que obliga a terminar la ejecución (estado, configuración)."""


@dataclass(frozen=True)
class ProductConfig:
    name: str
    url: str
    size: str
    color: str | None = None


@dataclass(frozen=True)
class AppConfig:
    telegram_bot_token: str = field(repr=False)
    chat_ids: list[str] = field(default_factory=list)
    request_timeout_seconds: float = 20.0
    min_interval_seconds: float = 2.0
    required_confirmations: int = 2
    cooldown_seconds: int = 1800
    error_notify_cooldown_seconds: int = 21600
    notify_when_first_seen_in_stock: bool = False
    playwright_enabled: bool = True
    products: list[ProductConfig] = field(default_factory=list)


@dataclass
class RunStats:
    targets: int = 0
    checked: int = 0
    errors: int = 0
    notifications_completed: int = 0
    notifications_pending: int = 0


# ---------------------------------------------------------------------------
# Configuración
# ---------------------------------------------------------------------------


def _read_json_object(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"No se pudo leer {path}: {exc}") from exc

    try:
        document = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"JSON no válido en {path} (línea {exc.lineno}, "
            f"columna {exc.colno}): {exc.msg}"
        ) from exc

    if not isinstance(document, dict):
        raise ConfigError(f"{path} debe contener un objeto JSON")
    return document


def _config_number(
    document: dict[str, Any],
    key: str,
    default: float,
    *,
    minimum: float | None = None,
) -> float:
    value = document.get(key, default)
    if value is None:
        value = default
    if isinstance(value, bool):
        raise ConfigError(f"'{key}' debe ser un número")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"'{key}' debe ser un número") from exc
    if not math.isfinite(number):
        raise ConfigError(f"'{key}' debe ser un número finito")
    if minimum is not None and number < minimum:
        raise ConfigError(f"'{key}' debe ser mayor o igual que {minimum}")
    return number


def _config_int(
    document: dict[str, Any],
    key: str,
    default: int,
) -> int:
    number = _config_number(document, key, float(default))
    return int(number)


def _config_bool(
    document: dict[str, Any],
    key: str,
    default: bool,
) -> bool:
    value = document.get(key, default)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in {"true", "1", "yes", "on", "si", "sí"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    raise ConfigError(f"'{key}' debe ser true o false")


def _coerce_text(value: Any, field_name: str) -> str:
    if isinstance(value, bool):
        raise ConfigError(f"'{field_name}' debe ser texto")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return str(value)
    if isinstance(value, str):
        return value.strip()
    raise ConfigError(f"'{field_name}' debe ser texto o un identificador")


def _normalize_chat_ids(raw: Any, field_name: str) -> list[str]:
    """Normaliza una lista de IDs de chat a cadenas únicas."""

    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError(f"{field_name} debe ser una lista")

    chat_ids: list[str] = []
    seen: set[str] = set()
    for index, value in enumerate(raw):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ConfigError(
                f"{field_name}[{index}] debe ser un entero o una cadena"
            )
        text = str(value).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        chat_ids.append(text)
    return chat_ids


def _parse_chat_ids(document: dict[str, Any]) -> list[str]:
    return _normalize_chat_ids(document.get("chat_ids", []), "'chat_ids'")


def _parse_env_chat_ids(raw: str) -> list[str]:
    """Acepta ``[123, 456]`` o ``123,456`` en ``TELEGRAM_CHAT_IDS``."""

    text = raw.strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError(
                "TELEGRAM_CHAT_IDS no es JSON válido "
                f"(línea {exc.lineno}, columna {exc.colno}): {exc.msg}"
            ) from exc
        if not isinstance(parsed, list):
            raise ConfigError(
                "TELEGRAM_CHAT_IDS debe ser una lista JSON o IDs separados "
                "por comas"
            )
        return _normalize_chat_ids(parsed, "TELEGRAM_CHAT_IDS")

    parts = [part.strip() for part in text.split(",") if part.strip()]
    return _normalize_chat_ids(parts, "TELEGRAM_CHAT_IDS")


def _env_token() -> str:
    """Devuelve el token del entorno, con prioridad para ``TELEGRAM_TOKEN``."""

    for name in ("TELEGRAM_TOKEN", "TELEGRAM_BOT_TOKEN"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def _parse_product_sizes(
    raw_product: dict[str, Any],
    index: int,
) -> list[str]:
    sizes: list[str] = []
    raw_sizes = raw_product.get("sizes")
    if raw_sizes is not None:
        if not isinstance(raw_sizes, list):
            raise ConfigError(f"'products[{index}].sizes' debe ser una lista")
        for item_index, value in enumerate(raw_sizes):
            if value is None:
                continue
            text = _coerce_text(value, f"products[{index}].sizes[{item_index}]")
            if text:
                sizes.append(text)

    if not sizes and raw_product.get("size") is not None:
        text = _coerce_text(raw_product.get("size"), f"products[{index}].size")
        if text:
            sizes = [text]

    if not sizes:
        raise ConfigError(
            f"'products[{index}]' necesita 'size' o 'sizes' no vacío"
        )

    unique: list[str] = []
    seen: set[str] = set()
    for size in sizes:
        normalized = size.casefold()
        if normalized in seen:
            continue
        seen.add(normalized)
        unique.append(size)
    return unique


def _parse_products(document: dict[str, Any]) -> list[ProductConfig]:
    raw_products = document.get("products", [])
    if raw_products is None:
        raw_products = []
    if not isinstance(raw_products, list):
        raise ConfigError("'products' debe ser una lista")

    products: list[ProductConfig] = []
    for index, raw_product in enumerate(raw_products):
        if not isinstance(raw_product, dict):
            raise ConfigError(f"'products[{index}]' debe ser un objeto")

        # Las claves que empiezan por "_" son comentarios. Al leer solo las
        # claves conocidas ya se ignoran, pero "enabled" se evalúa aparte.
        if not _config_bool(raw_product, "enabled", True):
            continue

        raw_url = raw_product.get("url")
        if not isinstance(raw_url, str) or not raw_url.strip():
            raise ConfigError(f"'products[{index}].url' es obligatorio")
        url = raw_url.strip()

        raw_name = raw_product.get("name")
        name = ""
        if raw_name is not None:
            name = _coerce_text(raw_name, f"products[{index}].name")
        if not name:
            name = url

        raw_color = raw_product.get("color")
        color: str | None = None
        if raw_color is not None:
            text = _coerce_text(raw_color, f"products[{index}].color")
            color = text or None

        for size in _parse_product_sizes(raw_product, index):
            products.append(
                ProductConfig(name=name, url=url, size=size, color=color)
            )

    return products


def load_config(path: str | Path) -> AppConfig:
    """Carga y valida ``config.json`` con soporte de secretos de entorno.

    El token se lee de ``TELEGRAM_TOKEN`` y, si no existe, de
    ``TELEGRAM_BOT_TOKEN``. Los chats se leen de ``TELEGRAM_CHAT_IDS`` como
    lista JSON o como IDs separados por comas. Si esas variables no existen,
    se usan ``telegram_bot_token`` y ``chat_ids`` de ``config.json``. Las
    claves que empiezan por ``_`` se ignoran.
    """

    document = _read_json_object(Path(path))

    raw_config_token = document.get("telegram_bot_token", "")
    if raw_config_token is None:
        raw_config_token = ""
    if not isinstance(raw_config_token, str):
        raise ConfigError("'telegram_bot_token' debe ser una cadena")
    token = _env_token() or raw_config_token.strip()

    raw_env_chat_ids = os.environ.get("TELEGRAM_CHAT_IDS")
    if raw_env_chat_ids is not None and raw_env_chat_ids.strip():
        chat_ids = _parse_env_chat_ids(raw_env_chat_ids)
    else:
        chat_ids = _parse_chat_ids(document)

    request_timeout = _config_number(
        document, "request_timeout_seconds", 20.0, minimum=0.001
    )
    min_interval = max(
        0.0,
        _config_number(document, "min_interval_seconds", 2.0),
    )
    required = _config_int(document, "required_confirmations", 2)
    required = min(5, max(1, required))
    cooldown_minutes = max(
        0.0,
        _config_number(document, "cooldown_minutes", 30.0),
    )
    error_cooldown_minutes = max(
        0.0,
        _config_number(document, "error_notify_cooldown_minutes", 360.0),
    )
    notify_first_seen = _config_bool(
        document, "notify_when_first_seen_in_stock", False
    )
    playwright_enabled = _config_bool(document, "playwright_enabled", True)
    products = _parse_products(document)

    return AppConfig(
        telegram_bot_token=token,
        chat_ids=chat_ids,
        request_timeout_seconds=request_timeout,
        min_interval_seconds=min_interval,
        required_confirmations=required,
        cooldown_seconds=int(round(cooldown_minutes * 60)),
        error_notify_cooldown_seconds=int(round(error_cooldown_minutes * 60)),
        notify_when_first_seen_in_stock=notify_first_seen,
        playwright_enabled=playwright_enabled,
        products=products,
    )


# ---------------------------------------------------------------------------
# Utilidades de tiempo, logs y red
# ---------------------------------------------------------------------------


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


_BOT_URL_RE = re.compile(r"(/bot)[^/\s]+(/sendMessage)")


def redact(text: str, token: str) -> str:
    """Elimina el token de un texto antes de escribirlo en logs."""

    cleaned = str(text)
    if token:
        cleaned = cleaned.replace(token, "<redacted>")
    return _BOT_URL_RE.sub(r"\1<redacted>\2", cleaned)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _mask_chat_id(chat_id: str) -> str:
    """Enmascara un chat ID para que no aparezca completo en logs públicos."""

    text = str(chat_id)
    return f"…{text[-4:]}" if len(text) > 4 else "…"


def _chat_state_id(chat_id: str) -> str:
    """Hash estable para el estado; evita guardar el chat ID en caché."""

    return hashlib.sha256(str(chat_id).encode("utf-8")).hexdigest()


def configure_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
        force=True,
    )
    # Nuestro logger puede ser verboso, pero los loggers de urllib3/requests
    # escriben URLs completas. En una petición a Telegram esa URL contiene el
    # token: nunca deben subir de WARNING.
    logging.getLogger("restock").setLevel(level)
    for noisy in ("urllib3", "requests", "http.client"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    for handler in logging.getLogger().handlers:
        if handler.formatter is not None:
            handler.formatter.converter = time.gmtime


def build_session() -> requests.Session:
    """Sesión HTTP para Zara, ASOS y Bershka con reintentos solo en GET.

    Los POST de Telegram se hacen fuera de esta sesión para no reintentarlos
    nunca: un reintento ciego podría duplicar mensajes.
    """

    retry = Retry(
        total=3,
        connect=3,
        read=3,
        status=3,
        backoff_factor=0.75,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
        raise_on_status=True,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session = requests.Session()
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def format_price(amount: Any, currency: Any) -> str | None:
    """Formatea un precio como ``29.99 EUR`` (o ``29.99 €``)."""

    if amount is None:
        return None
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    code = "" if currency is None else str(currency).strip()
    return f"{value:.2f} {code}".strip()


def _retailer_for_url(url: str) -> str:
    """Devuelve ``"ASOS"``, ``"Bershka"``, ``"Zara"`` o ``"la tienda"``.

    Reconoce ``asos.com``, ``bershka.com`` y ``zara.com`` junto con sus
    subdominios. Nunca lanza: una URL ausente, inválida o de otro host se
    trata como tienda genérica.
    """

    try:
        host = (urlsplit(str(url)).hostname or "").strip().lower().rstrip(".")
    except (TypeError, ValueError):
        return "la tienda"
    if host == "asos.com" or host.endswith(".asos.com"):
        return "ASOS"
    if host == "bershka.com" or host.endswith(".bershka.com"):
        return "Bershka"
    if host == "zara.com" or host.endswith(".zara.com"):
        return "Zara"
    return "la tienda"


def _client_for_url(url: str) -> Any:
    """Devuelve el módulo cliente (``asos``, ``bershka`` o ``zara``).

    Una URL de otro host se trata como Zara, igual que antes de añadir
    Bershka: ``parse_product_url`` será quien rechace la URL.
    """

    retailer = _retailer_for_url(url)
    if retailer == "ASOS":
        return asos
    if retailer == "Bershka":
        return bershka
    return zara


def build_restock_message(
    name: str,
    size: str,
    color: str | None,
    price: str | None,
    url: str,
    retailer: str = "Zara",
) -> str:
    return "\n".join(
        [
            f"🟢 Restock en {retailer}",
            name,
            f"Talla: {size}",
            f"Color: {color or 'no especificado'}",
            f"Precio: {price or 'no disponible'}",
            url,
            "Vigilado por Restock",
        ]
    )


def build_error_message(
    name: str,
    size: str,
    error_text: str,
    blocked: bool = False,
    retailer: str = "Zara",
) -> str:
    if blocked:
        return "\n".join(
            [
                f"⚠️ {retailer} ha bloqueado la comprobación (CAPTCHA). "
                "Reintentando en el próximo ciclo.",
                f"Producto: {name}",
                f"Talla: {size}",
                f"Error: {error_text}",
                "El estado confirmado no cambia; no es un problema de talla.",
            ]
        )

    lower = error_text.casefold()
    if "browser" in lower or "playwright" in lower or "chromium" in lower:
        hint = (
            "El fallback de navegador falló. Comprueba que Chromium esté "
            "instalado con 'python -m playwright install chromium'."
        )
    elif any(token in lower for token in ("blocked", "akamai", "bm-verify", "403")):
        hint = (
            "Akamai bloqueó también la petición del navegador; no es un "
            "problema de talla."
        )
    elif "size_not_found" in lower:
        hint = (
            "La talla no aparece en la ficha. Copia la etiqueta exacta o "
            "revisa el color."
        )
    elif "ambiguous_color" in lower or "color_not_found" in lower:
        hint = "Añade 'color' con la etiqueta exacta de la ficha."
    elif "schema" in lower or "json" in lower:
        hint = (
            f"El formato ha cambiado o {retailer} devolvió algo inesperado; "
            "revisa los logs de la ejecución."
        )
    else:
        hint = "Revisa la URL, la talla y el color en config.json."

    return "\n".join(
        [
            "⚠️ Restock: error de comprobación",
            f"Producto: {name}",
            f"Talla: {size}",
            f"Error: {error_text}",
            hint,
        ]
    )


def send_telegram_message(
    token: str,
    chat_id: str,
    text: str,
) -> tuple[bool, str | None]:
    """Envía un mensaje y devuelve ``(ok, error_saneado)``.

    El token forma parte de la URL de la Bot API. Cualquier excepción de
    ``requests`` se sanea antes de devolverla o registrarla.
    """

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": _truncate(text, TELEGRAM_MAX_TEXT_LENGTH),
        "disable_web_page_preview": False,
    }

    try:
        response = requests.post(
            url,
            json=payload,
            timeout=TELEGRAM_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        detail = f"{type(exc).__name__}: {exc}"
        return False, _truncate(redact(detail, token), 500)

    try:
        body = response.json()
    except ValueError:
        detail = f"HTTP {response.status_code}: respuesta no JSON"
        return False, detail

    if response.status_code != 200 or not isinstance(body, dict) or not body.get("ok"):
        description = ""
        retry_after = None
        if isinstance(body, dict):
            description = str(body.get("description") or "").strip()
            parameters = body.get("parameters")
            if isinstance(parameters, dict):
                retry_after = parameters.get("retry_after")
        detail = description or f"HTTP {response.status_code}"
        if retry_after is not None:
            detail += f" (retry_after={retry_after}s)"
        return False, _truncate(redact(detail, token), 500)

    return True, None


# ---------------------------------------------------------------------------
# Estado
# ---------------------------------------------------------------------------


def _corrupt_backup_path(state_path: Path) -> Path:
    stamp = _utcnow().strftime("%Y%m%dT%H%M%SZ")
    candidate = state_path.with_name(f"{state_path.name}.corrupt-{stamp}")
    counter = 1
    while candidate.exists():
        candidate = state_path.with_name(
            f"{state_path.name}.corrupt-{stamp}-{counter}"
        )
        counter += 1
    return candidate


def load_state_for_run(state_path: Path, dry_run: bool) -> dict[str, Any]:
    """Carga el estado, apartando un archivo corrupto cuando sea necesario."""

    if not state_path.exists():
        logger.info("No existe %s; se empieza con un estado nuevo.", state_path)
        return state.new_state()

    try:
        return state.load_state(state_path)
    except state.StateError as exc:
        logger.warning("Estado no válido en %s: %s", state_path, exc)
        if dry_run:
            logger.warning(
                "Dry run: se usa un estado nuevo en memoria; "
                "no se renombra el archivo corrupto."
            )
            return state.new_state()

        backup = _corrupt_backup_path(state_path)
        try:
            os.replace(state_path, backup)
        except OSError as rename_exc:
            raise FatalError(
                f"No se pudo apartar el estado corrupto {state_path}: "
                f"{rename_exc}"
            ) from rename_exc
        logger.warning(
            "Estado corrupto renombrado a %s; se empieza de cero.", backup
        )
        return state.new_state()
    except OSError as exc:
        raise FatalError(f"No se pudo leer el estado {state_path}: {exc}") from exc


def _persist_state(
    state_data: dict[str, Any],
    state_path: Path,
    dry_run: bool,
    *,
    now: datetime | None = None,
) -> None:
    if dry_run:
        return
    state_data["updated_at"] = _iso(now or _utcnow())
    try:
        state.save_state(state_path, state_data)
    except (state.StateError, OSError) as exc:
        raise FatalError(
            f"No se pudo guardar el estado en {state_path}: {exc}"
        ) from exc


def _ensure_state_item(
    state_data: dict[str, Any],
    product: ProductConfig,
) -> tuple[str, dict[str, Any]]:
    key = state.state_key(product.url, product.size, product.color)
    items = state_data.get("items")
    if not isinstance(items, dict):
        raise FatalError("El estado no contiene un objeto 'items' válido")

    entry = items.get(key)
    if not isinstance(entry, dict):
        entry = {}
        items[key] = entry

    entry["name"] = product.name
    entry["url"] = product.url
    entry["size"] = product.size
    entry["color_hint"] = product.color
    entry.setdefault("resolved_color", None)
    entry.setdefault("status", None)
    entry.setdefault("last_check_status", None)
    entry.setdefault("pending_status", None)
    entry.setdefault("pending_count", 0)
    entry.setdefault("last_checked_at", None)
    entry.setdefault("last_changed_at", None)
    entry.setdefault("last_price", None)
    entry.setdefault("last_notified_at", None)
    entry.setdefault("last_error", None)
    entry.setdefault("last_error_at", None)
    entry.setdefault("last_error_notified_at", None)
    entry.setdefault("notification_pending", False)
    entry["notification_pending"] = bool(entry.get("notification_pending"))

    raw_notified = entry.get("notified_chat_ids")
    notified: list[str] = []
    if isinstance(raw_notified, list):
        for chat_id in raw_notified:
            text = str(chat_id).strip()
            if text and text not in notified:
                notified.append(text)
    entry["notified_chat_ids"] = notified
    return key, entry


# ---------------------------------------------------------------------------
# Avisos
# ---------------------------------------------------------------------------


def _deliver_restock(
    config: AppConfig,
    entry: dict[str, Any],
    product: ProductConfig,
    now: datetime,
    dry_run: bool,
) -> str:
    """Intenta completar el aviso de restock pendiente.

    Devuelve ``"complete"`` si todos los chats actuales están cubiertos y
    ``"partial"`` si queda alguno para la siguiente ejecución.
    """

    name = str(entry.get("name") or product.name)
    color = entry.get("resolved_color") or product.color
    price = entry.get("last_price")
    message = build_restock_message(
        name=name,
        size=product.size,
        color=color,
        price=price,
        url=product.url,
        retailer=_retailer_for_url(product.url),
    )

    raw_notified = entry.get("notified_chat_ids")
    notified: list[str] = []
    if isinstance(raw_notified, list):
        for chat_id in raw_notified:
            text = str(chat_id).strip()
            if text and text not in notified:
                notified.append(text)
    entry["notified_chat_ids"] = notified
    notified_set = set(notified)

    current_chat_ids = list(config.chat_ids)
    if not current_chat_ids:
        if dry_run:
            logger.info(
                "DRY RUN: no hay chat_ids; mensaje de restock que se enviaría:\n%s",
                message,
            )
            entry["notification_pending"] = False
            entry["last_notified_at"] = _iso(now)
            return "complete"
        entry["notification_pending"] = True
        logger.warning(
            "No hay chat_ids configurados; el aviso de %s | talla %s queda pendiente.",
            name,
            product.size,
        )
        return "partial"

    missing = [
        chat_id
        for chat_id in current_chat_ids
        if _chat_state_id(chat_id) not in notified_set
    ]
    if not missing:
        entry["notification_pending"] = False
        entry["last_notified_at"] = _iso(now)
        logger.info(
            "Aviso de restock ya entregado a todos los chats | %s | talla %s",
            name,
            product.size,
        )
        return "complete"

    failures = 0
    for chat_id in missing:
        if dry_run:
            logger.info(
                "DRY RUN: se enviaría aviso de restock al chat %s:\n%s",
                _mask_chat_id(chat_id),
                message,
            )
            ok = True
            detail = None
        else:
            ok, detail = send_telegram_message(
                config.telegram_bot_token, chat_id, message
            )

        if ok:
            state_chat_id = _chat_state_id(chat_id)
            if state_chat_id not in notified_set:
                notified.append(state_chat_id)
                notified_set.add(state_chat_id)
            entry["notified_chat_ids"] = notified
            logger.info(
                "Aviso de restock entregado | %s | talla %s | chat %s",
                name,
                product.size,
                _mask_chat_id(chat_id),
            )
        else:
            failures += 1
            logger.warning(
                "No se pudo enviar el aviso de restock | %s | talla %s | "
                "chat %s | %s",
                name,
                product.size,
                _mask_chat_id(chat_id),
                detail or "error desconocido",
            )

    if {_chat_state_id(chat_id) for chat_id in current_chat_ids}.issubset(
        notified_set
    ):
        entry["notification_pending"] = False
        entry["last_notified_at"] = _iso(now)
        logger.info(
            "Aviso de restock completado para todos los chats | %s | talla %s",
            name,
            product.size,
        )
        return "complete"

    entry["notification_pending"] = True
    logger.warning(
        "Aviso de restock pendiente | %s | talla %s | fallos=%d | "
        "se reintentará en la próxima ejecución",
        name,
        product.size,
        failures,
    )
    return "partial"


def _maybe_notify_error(
    config: AppConfig,
    entry: dict[str, Any],
    product: ProductConfig,
    error_text: str,
    now: datetime,
    dry_run: bool,
    blocked: bool = False,
) -> None:
    if not state.cooldown_elapsed(
        entry.get("last_error_notified_at"),
        config.error_notify_cooldown_seconds,
        now,
    ):
        logger.info(
            "Diagnóstico de error en cooldown | %s | talla %s",
            product.name,
            product.size,
        )
        return

    message = build_error_message(
        name=str(entry.get("name") or product.name),
        size=product.size,
        error_text=error_text,
        blocked=blocked,
        retailer=_retailer_for_url(product.url),
    )

    if not config.chat_ids:
        if dry_run:
            logger.info(
                "DRY RUN: no hay chat_ids; diagnóstico de error que se "
                "enviaría:\n%s",
                message,
            )
            entry["last_error_notified_at"] = _iso(now)
        else:
            logger.warning(
                "No hay chat_ids; no se puede enviar el diagnóstico de %s.",
                product.name,
            )
        return

    chat_id = config.chat_ids[0]
    if dry_run:
        logger.info(
            "DRY RUN: se enviaría diagnóstico de error al chat %s:\n%s",
            _mask_chat_id(chat_id),
            message,
        )
        entry["last_error_notified_at"] = _iso(now)
        return

    ok, detail = send_telegram_message(
        config.telegram_bot_token, chat_id, message
    )
    if ok:
        entry["last_error_notified_at"] = _iso(now)
        logger.info(
            "Diagnóstico de error enviado | %s | talla %s | chat %s",
            product.name,
            product.size,
            _mask_chat_id(chat_id),
        )
    else:
        logger.warning(
            "No se pudo enviar el diagnóstico de error | %s | talla %s | "
            "chat %s | %s",
            product.name,
            product.size,
            _mask_chat_id(chat_id),
            detail or "error desconocido",
        )


def _describe_error(exc: BaseException) -> str:
    if isinstance(
        exc, (zara.ZaraError, asos.AsosError, bershka.BershkaError)
    ):
        kind = getattr(exc, "kind", None) or type(exc).__name__
        message = getattr(exc, "message", None) or str(exc)
        text = f"{kind}: {message}" if message else str(kind)
        retry_after = getattr(exc, "retry_after", None)
        if retry_after is not None:
            try:
                text += f" (retry_after={float(retry_after):g}s)"
            except (TypeError, ValueError):
                text += f" (retry_after={retry_after})"
        return text

    name = type(exc).__name__
    message = str(exc).strip()
    return f"{name}: {message}" if message else name


# ---------------------------------------------------------------------------
# Comprobación de un producto
# ---------------------------------------------------------------------------


def _fail_item(
    config: AppConfig,
    state_data: dict[str, Any],
    state_path: Path,
    product: ProductConfig,
    entry: dict[str, Any],
    error_text: str,
    now: datetime,
    dry_run: bool,
    stats: RunStats,
    blocked: bool = False,
) -> None:
    entry["last_checked_at"] = _iso(now)
    entry["last_check_status"] = "blocked" if blocked else "error"
    entry["last_error"] = error_text
    entry["last_error_at"] = _iso(now)
    stats.errors += 1
    logger.error(
        "[ERROR] %s | talla %s | color %s | %s",
        product.name,
        product.size,
        product.color or "—",
        error_text,
    )
    _maybe_notify_error(
        config,
        entry,
        product,
        error_text,
        now,
        dry_run,
        blocked=blocked,
    )
    _persist_state(state_data, state_path, dry_run, now=now)


def _handle_result(
    config: AppConfig,
    state_data: dict[str, Any],
    state_path: Path,
    product: ProductConfig,
    entry: dict[str, Any],
    result: Any,
    now: datetime,
    dry_run: bool,
    stats: RunStats,
) -> None:
    raw_status = getattr(result, "status", None)
    if raw_status in STATUS_VALUES:
        observed = raw_status
    else:
        logger.warning(
            "Estado desconocido %r para %s | talla %s; se trata como unknown",
            raw_status,
            product.name,
            product.size,
        )
        observed = "unknown"

    resolved_color = getattr(result, "color_name", None)
    if resolved_color:
        entry["resolved_color"] = resolved_color

    entry["last_check_status"] = observed

    product_name = getattr(result, "product_name", None)
    if product_name and product.name == product.url:
        entry["name"] = str(product_name)

    price = format_price(
        getattr(result, "price_amount", None),
        getattr(result, "price_currency", None),
    )
    if price:
        entry["last_price"] = price

    transition = state.apply_observation(
        entry,
        observed,
        required_confirmations=config.required_confirmations,
        cooldown_seconds=config.cooldown_seconds,
        notify_when_first_seen=config.notify_when_first_seen_in_stock,
        now=now,
    )
    stats.checked += 1

    if transition.confirmed:
        if transition.changed:
            detail = (
                f"cambio confirmado desde {transition.old_status or 'sin estado'}"
            )
        else:
            detail = "sin cambios"
    else:
        detail = (
            f"pendiente {entry.get('pending_count', 0)}/"
            f"{config.required_confirmations}"
        )

    logger.info(
        "[STOCK] %s | talla %s | color %s | %s (%s)",
        entry.get("name") or product.name,
        product.size,
        entry.get("resolved_color") or product.color or "—",
        observed,
        detail,
    )

    if transition.notify:
        logger.info(
            "Restock confirmado | %s | talla %s | preparando aviso",
            entry.get("name") or product.name,
            product.size,
        )

    # Guardar antes de enviar: si el proceso muere durante el envío, el aviso
    # queda marcado como pendiente y se puede reintentar.
    _persist_state(state_data, state_path, dry_run, now=now)

    if entry.get("notification_pending"):
        if observed == "in_stock":
            outcome = _deliver_restock(
                config, entry, product, now, dry_run
            )
            if outcome == "complete":
                stats.notifications_completed += 1
            else:
                stats.notifications_pending += 1
        else:
            logger.warning(
                "Se descarta el aviso pendiente | %s | talla %s | "
                "el estado actual es %s",
                entry.get("name") or product.name,
                product.size,
                observed,
            )
            entry["notification_pending"] = False
            entry["notified_chat_ids"] = []

        _persist_state(state_data, state_path, dry_run, now=now)


def _process_url_group(
    config: AppConfig,
    state_data: dict[str, Any],
    state_path: Path,
    url: str,
    products: list[ProductConfig],
    session: requests.Session,
    dry_run: bool,
    stats: RunStats,
    browser: Any | None = None,
) -> None:
    logger.info(
        "Comprobando URL | %s | %d objetivo(s)",
        url,
        len(products),
    )

    client = _client_for_url(url)

    try:
        reference = client.parse_product_url(url)
    except Exception as exc:  # noqa: BLE001 - un producto no debe tumbar el run
        error_text = _describe_error(exc)
        logger.error("[ERROR] URL no válida | %s | %s", url, error_text)
        logger.debug("Detalle del error de URL", exc_info=True)
        for product in products:
            _, entry = _ensure_state_item(state_data, product)
            _fail_item(
                config,
                state_data,
                state_path,
                product,
                entry,
                error_text,
                _utcnow(),
                dry_run,
                stats,
                blocked=False,
            )
        return

    try:
        product_info = client.fetch_product(
            reference,
            session,
            timeout=config.request_timeout_seconds,
            min_interval=config.min_interval_seconds,
            browser=browser,
        )
        logger.info(
            "Ficha leída | %s | estrategia %s",
            url,
            getattr(product_info, "strategy", "?"),
        )
    except Exception as exc:  # noqa: BLE001 - un producto no debe tumbar el run
        error_text = _describe_error(exc)
        blocked = isinstance(
            exc, (zara.ZaraBlocked, asos.AsosBlocked, bershka.BershkaBlocked)
        )
        logger.error("[ERROR] No se pudo leer la ficha | %s | %s", url, error_text)
        logger.debug("Detalle del error de ficha", exc_info=True)
        for product in products:
            _, entry = _ensure_state_item(state_data, product)
            _fail_item(
                config,
                state_data,
                state_path,
                product,
                entry,
                error_text,
                _utcnow(),
                dry_run,
                stats,
                blocked=blocked,
            )
        return

    for product in products:
        _, entry = _ensure_state_item(state_data, product)
        try:
            result = client.select_size(
                product_info, product.size, product.color
            )
        except Exception as exc:  # noqa: BLE001 - un producto no debe tumbar el run
            error_text = _describe_error(exc)
            logger.debug(
                "Detalle del error de talla/color para %s",
                product.name,
                exc_info=True,
            )
            _fail_item(
                config,
                state_data,
                state_path,
                product,
                entry,
                error_text,
                _utcnow(),
                dry_run,
                stats,
                blocked=False,
            )
            continue

        _handle_result(
            config,
            state_data,
            state_path,
            product,
            entry,
            result,
            _utcnow(),
            dry_run,
            stats,
        )


# ---------------------------------------------------------------------------
# Entrada principal
# ---------------------------------------------------------------------------


def _dedupe_products(products: list[ProductConfig]) -> list[ProductConfig]:
    unique: list[ProductConfig] = []
    seen: set[str] = set()
    for product in products:
        key = state.state_key(product.url, product.size, product.color)
        if key in seen:
            logger.warning(
                "Objetivo duplicado ignorado | %s | talla %s | color %s",
                product.name,
                product.size,
                product.color or "—",
            )
            continue
        seen.add(key)
        unique.append(product)
    return unique


def _group_products(
    products: list[ProductConfig],
) -> list[tuple[str, list[ProductConfig]]]:
    grouped: dict[str, list[ProductConfig]] = {}
    for product in products:
        grouped.setdefault(product.url, []).append(product)
    return list(grouped.items())


def _build_browser(enabled: bool) -> Any | None:
    """Crea el fallback de navegador solo si está habilitado y disponible."""

    if not enabled:
        return None
    if PlaywrightBrowser is None:
        logger.warning(
            "playwright_enabled=true pero playwright_browser no está "
            "disponible; se comprobará sin navegador."
        )
        return None
    try:
        return PlaywrightBrowser(headless=True)
    except Exception as exc:  # noqa: BLE001 - el checker sigue sin navegador
        logger.warning(
            "No se pudo crear el navegador Playwright: %s",
            _describe_error(exc),
        )
        return None


def _close_browser(browser: Any | None) -> None:
    """Cierra el navegador sin tumbar la ejecución si ya estaba cerrado."""

    if browser is None:
        return
    close = getattr(browser, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception as exc:  # noqa: BLE001 - cerrar nunca debe fallar el run
        logger.warning(
            "No se pudo cerrar el navegador Playwright: %s",
            _describe_error(exc),
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Comprueba el stock de Zara, ASOS y Bershka y envía avisos de "
            "reposición por Telegram."
        )
    )
    parser.add_argument(
        "--config",
        default="config.json",
        metavar="PATH",
        help="Ruta de config.json (por defecto: config.json)",
    )
    parser.add_argument(
        "--state",
        default="state.json",
        metavar="PATH",
        help="Ruta del estado persistente (por defecto: state.json)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="No envía Telegram ni escribe el estado; muestra lo que haría",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Muestra logs de depuración",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.verbose)

    config_path = Path(args.config)
    state_path = Path(args.state)
    dry_run = bool(args.dry_run)

    try:
        config = load_config(config_path)
    except ConfigError as exc:
        logger.error("Configuración no válida: %s", exc)
        return 1

    if not dry_run:
        if not config.telegram_bot_token:
            logger.error(
                "Falta el token de Telegram. Define TELEGRAM_TOKEN (o "
                "TELEGRAM_BOT_TOKEN) o telegram_bot_token en %s.",
                config_path,
            )
            return 1
        if not config.chat_ids:
            logger.error(
                "No hay chat_ids. Define TELEGRAM_CHAT_IDS o chat_ids en %s "
                "y no es un dry-run.",
                config_path,
            )
            return 1
    else:
        if not config.telegram_bot_token:
            logger.warning(
                "Dry run: no hay token de Telegram; no se enviará nada."
            )
        if not config.chat_ids:
            logger.warning(
                "Dry run: no hay chat_ids; se mostrarán los mensajes por stdout."
            )

    products = _dedupe_products(config.products)
    groups = _group_products(products)
    logger.info(
        "Configuración cargada | %d objetivo(s) | %d URL(s) | %d chat(s)",
        len(products),
        len(groups),
        len(config.chat_ids),
    )
    if not products:
        logger.warning("No hay productos habilitados; no se comprobará nada.")

    stats = RunStats(targets=len(products))
    browser: Any | None = None
    try:
        state_data = load_state_for_run(state_path, dry_run)
        session = build_session()
        browser = _build_browser(config.playwright_enabled)
        try:
            for index, (url, group_products) in enumerate(groups):
                if index > 0 and config.min_interval_seconds > 0:
                    logger.debug(
                        "Pausa de %.2f s entre URLs",
                        config.min_interval_seconds,
                    )
                    time.sleep(config.min_interval_seconds)
                _process_url_group(
                    config,
                    state_data,
                    state_path,
                    url,
                    group_products,
                    session,
                    dry_run,
                    stats,
                    browser=browser,
                )
        finally:
            try:
                session.close()
            finally:
                _close_browser(browser)
                browser = None

        _persist_state(state_data, state_path, dry_run, now=_utcnow())
    except FatalError as exc:
        logger.error("%s", exc)
        return 1

    logger.info(
        "Resumen | objetivos=%d | comprobados=%d | errores=%d | "
        "avisos_completos=%d | avisos_pendientes=%d",
        stats.targets,
        stats.checked,
        stats.errors,
        stats.notifications_completed,
        stats.notifications_pending,
    )
    if dry_run:
        logger.info(
            "Dry run completado: no se envió nada a Telegram y no se escribió %s.",
            state_path,
        )
    else:
        logger.info("Estado guardado en %s.", state_path)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
