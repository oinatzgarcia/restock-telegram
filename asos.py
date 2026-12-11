"""ASOS product-page client for the restock Telegram bot.

ASOS blocks plain HTTP clients (403/timeouts), but a product detail page
rendered with a real browser embeds the data the checker needs in two global
JavaScript values::

    window.asos.pdp.config.product = {"productCode": "...", "variants": [...]}
    window.asos.pdp.config.stockPriceResponse = '[{"productId": ..., ...}]'

The first block describes the product and its color/size variants. The second
one is a JavaScript string containing an array with the real stock flags. The
join is ``product.variants[].variantId`` == ``stockPriceResponse[].variants[].id``.
The product ``isAvailable`` flag is *not* used as stock: the reliable values are
``isInStock``, ``isRestockingSoon`` and ``isLowInStock`` from the stock block.

:func:`fetch_product` uses the optional browser adapter (anything exposing
``fetch_html(url) -> str``, such as ``playwright_browser.PlaywrightBrowser``)
when it is supplied, and otherwise falls back to one ``requests`` GET with
browser-like headers. The client never solves challenges and never invents
stock: anything unknown stays ``"unknown"``.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, Sequence
from urllib.parse import urlsplit

import requests

DEFAULT_TIMEOUT = 20.0
DEFAULT_MIN_INTERVAL = 1.5

# Public status strings. Keep these values stable: the runner persists them.
IN_STOCK = "in_stock"
OUT_OF_STOCK = "out_of_stock"
COMING_SOON = "coming_soon"
NOT_FOUND = "not_found"
UNKNOWN = "unknown"

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/142.0.0.0 Safari/537.36"
)
USER_AGENT = _USER_AGENT
_HTML_ACCEPT = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,"
    "image/avif,image/webp,*/*;q=0.8"
)

_PRODUCT_MARKER = "window.asos.pdp.config.product"
_STOCK_MARKER = "window.asos.pdp.config.stockPriceResponse"

# The product object must be the one that starts with "productCode"; ASOS also
# writes other objects under the same namespace (for example tracking data).
_PRODUCT_OBJECT_RE = re.compile(r'^\{\s*"productCode"\s*:')

# ``com`` and ``row`` are three-letter store identifiers; everything else is a
# two-letter locale such as es/us/uk/fr/de/it.
_STORE_CODE_RE = re.compile(r"^[a-z]{2}$")
_EXTRA_STORE_CODES = frozenset({"com", "row"})

_LOCALE_BY_STORE = {
    "es": "es-ES,es;q=0.9,en;q=0.8",
    "us": "en-US,en;q=0.9",
    "uk": "en-GB,en;q=0.9",
    "com": "en-GB,en;q=0.9",
    "au": "en-AU,en;q=0.9",
    "ie": "en-IE,en;q=0.9",
    "de": "de-DE,de;q=0.9,en;q=0.8",
    "fr": "fr-FR,fr;q=0.9,en;q=0.8",
    "it": "it-IT,it;q=0.9,en;q=0.8",
    "nl": "nl-NL,nl;q=0.9,en;q=0.8",
}

# Module-level timestamp shared by every fetch in the process. min_interval is
# applied between consecutive network/browser fetches, never before the first.
_last_fetch_at: float | None = None

_SIMPLE_JS_ESCAPES = {
    "'": "'",
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
}


class AsosError(Exception):
    """Base class for all typed ASOS failures.

    ``kind`` is a stable machine-readable category. ``retry_after`` is set
    when ASOS supplied a usable ``Retry-After`` value.
    """

    def __init__(
        self,
        message: str,
        *,
        kind: str = "asos_error",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.retry_after = retry_after

    def __str__(self) -> str:
        return self.message


class AsosBlocked(AsosError):
    """ASOS (or its edge protection) is blocking the request."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "blocked",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class AsosRateLimited(AsosError):
    """ASOS answered HTTP 429 or explicitly rate-limited the request."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "rate_limited",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class AsosSchemaChanged(AsosError):
    """The product or stock payload no longer matches the known schema."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "schema_changed",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class AsosNotFound(AsosError):
    """The ASOS product page answered HTTP 404."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "not_found",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class AsosSizeNotFound(AsosError):
    """The requested size label is not present for the selected color."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "size_not_found",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class AsosColorNotFound(AsosError):
    """The requested color is not present in the product payload."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "color_not_found",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class AsosAmbiguousColor(AsosError):
    """More than one color is available and no hint disambiguates them."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "ambiguous_color",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class AsosBrowserUnavailable(AsosError):
    """The optional browser backend cannot be started (missing package/browser)."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "browser_unavailable",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class AsosBrowserError(AsosError):
    """The optional browser backend failed while loading the product page."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "browser_error",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class BrowserFetcher(Protocol):
    """Minimal interface implemented by ``playwright_browser.PlaywrightBrowser``."""

    def fetch_html(self, url: str) -> str:
        """Return the rendered HTML for ``url`` or raise a typed error."""


@dataclass(frozen=True)
class ProductRef:
    """Parsed identity of an ASOS product URL."""

    original_url: str
    host: str
    store: str
    product_id: str
    slug: str


@dataclass
class SizeInfo:
    """One size/variant of a color.

    ``status`` is always one of ``in_stock``, ``out_of_stock``,
    ``coming_soon``, ``not_found`` or ``unknown``.
    """

    label: str
    sku: str
    status: str
    price_amount: float | None
    price_currency: str | None
    quantity: int | None = None
    low_stock: bool = False


@dataclass
class ColorInfo:
    """One color variant with its sizes and optional image."""

    color_id: str
    name: str
    sizes: list[SizeInfo]
    image_url: str | None = None


@dataclass
class ProductInfo:
    """Decoded product payload returned by :func:`fetch_product`."""

    ref: ProductRef
    name: str
    colors: list[ColorInfo]
    strategy: str
    fetched_at: datetime

    @property
    def all_sizes(self) -> list[tuple[ColorInfo, SizeInfo]]:
        """Flatten every color/size pair, preserving payload order."""

        return [
            (color, size) for color in self.colors for size in color.sizes
        ]


@dataclass
class SizeResult:
    """Result of resolving one requested size for one color."""

    product_name: str
    product_url: str
    color_id: str
    color_name: str
    size_label: str
    sku: str
    status: str
    price_amount: float | None
    price_currency: str | None
    ref: ProductRef
    low_stock: bool = False


# ---------------------------------------------------------------------------
# Small value helpers
# ---------------------------------------------------------------------------


def _as_str(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return str(value)
    return None


def _clean_text(value: Any) -> str:
    text = _as_str(value)
    if text is None:
        return ""
    return " ".join(text.split())


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        raw = value.strip().replace(",", ".")
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError:
            return None
    return None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError:
            return None
    return None


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if value == 1:
            return True
        if value == 0:
            return False
        return None
    if isinstance(value, str):
        key = value.strip().lower()
        if key in {"true", "1", "yes"}:
            return True
        if key in {"false", "0", "no"}:
            return False
    return None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _retry_after(headers: Any) -> float | None:
    if not headers:
        return None
    raw: str | None = None
    for key, value in headers.items():
        if str(key).lower() == "retry-after":
            raw = str(value).strip()
            break
    if not raw:
        return None

    try:
        return max(0.0, float(raw))
    except ValueError:
        pass

    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


# ---------------------------------------------------------------------------
# URL parsing
# ---------------------------------------------------------------------------


def is_asos_host(host: str) -> bool:
    """Return ``True`` for ``asos.com`` and its subdomains."""

    if not isinstance(host, str):
        return False
    candidate = host.strip().lower().rstrip(".")
    return candidate == "asos.com" or candidate.endswith(".asos.com")


def _is_store_code(component: str) -> bool:
    candidate = component.lower()
    return bool(_STORE_CODE_RE.fullmatch(candidate)) or (
        candidate in _EXTRA_STORE_CODES
    )


def parse_product_url(url: str) -> ProductRef:
    """Parse an ASOS product URL.

    Accepts ``http``/``https`` URLs on ``asos.com`` or a subdomain whose path
    contains ``/prd/<digits>`` (with or without a trailing slash). Category
    URLs raise :class:`AsosError` with ``kind="not_a_product"``; other hosts
    raise it with ``kind="unsupported_retailer"``.
    """

    if not isinstance(url, str) or not url.strip():
        raise AsosError("The ASOS product URL is empty.", kind="invalid_url")
    cleaned = url.strip()
    try:
        parts = urlsplit(cleaned)
    except ValueError as exc:
        raise AsosError(
            f"The ASOS URL is not valid: {cleaned}", kind="invalid_url"
        ) from exc

    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise AsosError(
            f"Unsupported URL scheme {parts.scheme!r}; use http or https.",
            kind="invalid_url",
        )

    try:
        host = (parts.hostname or "").lower()
    except ValueError as exc:
        raise AsosError(
            f"The ASOS URL has an invalid host: {cleaned}",
            kind="invalid_url",
        ) from exc
    if not is_asos_host(host):
        raise AsosError(
            f"Unsupported retailer host {host or cleaned!r}; only asos.com "
            "and its subdomains are supported.",
            kind="unsupported_retailer",
        )

    components = [item for item in parts.path.split("/") if item]
    product_index: int | None = None
    for index in range(len(components) - 1):
        if components[index].lower() != "prd":
            continue
        if components[index + 1].isdigit():
            product_index = index
            break

    if product_index is None:
        raise AsosError(
            "The link does not point to an ASOS product detail page: its path "
            "does not contain /prd/<digits>.",
            kind="not_a_product",
        )

    product_id = components[product_index + 1]
    slug = components[product_index - 1] if product_index > 0 else ""
    store = ""
    if components and _is_store_code(components[0]):
        store = components[0].lower()

    canonical_path = "/" + "/".join(components[: product_index + 2])
    original_url = f"{scheme}://{parts.netloc}{canonical_path}"

    return ProductRef(
        original_url=original_url,
        host=host,
        store=store,
        product_id=product_id,
        slug=slug,
    )


# ---------------------------------------------------------------------------
# Embedded JavaScript extraction
# ---------------------------------------------------------------------------


def _scan_balanced_object(text: str, start: int) -> tuple[str, int] | None:
    """Return the first balanced JSON object at or after ``start``.

    The scanner ignores braces inside double-quoted strings and honours
    backslash escapes.
    """

    index = start
    while index < len(text) and text[index] != "{":
        index += 1
    if index >= len(text):
        return None

    begin = index
    depth = 0
    in_string = False
    escaped = False

    while index < len(text):
        character = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
        else:
            if character == '"':
                in_string = True
            elif character == "{":
                depth += 1
            elif character == "}":
                depth -= 1
                if depth == 0:
                    return text[begin : index + 1], index + 1
        index += 1
    return None


def _extract_product_data(html: str) -> dict[str, Any]:
    search_from = 0
    while True:
        marker_index = html.find(_PRODUCT_MARKER, search_from)
        if marker_index < 0:
            break
        scanned = _scan_balanced_object(
            html, marker_index + len(_PRODUCT_MARKER)
        )
        if scanned is not None:
            raw, end = scanned
            if _PRODUCT_OBJECT_RE.match(raw):
                try:
                    payload = json.loads(raw)
                except (json.JSONDecodeError, ValueError):
                    payload = None
                if isinstance(payload, dict):
                    return payload
            search_from = end
        else:
            search_from = marker_index + len(_PRODUCT_MARKER)

    raise AsosSchemaChanged(
        "The HTML did not contain a window.asos.pdp.config.product object "
        'starting with "productCode".',
        kind="schema_changed",
    )


def _decode_js_string(raw: str) -> str:
    """Decode the escapes of a JavaScript string literal (without quotes)."""

    result: list[str] = []
    index = 0
    length = len(raw)

    while index < length:
        character = raw[index]
        if character != "\\":
            result.append(character)
            index += 1
            continue

        index += 1
        if index >= length:
            result.append("\\")
            break
        escape = raw[index]

        if escape == "u":
            digits = raw[index + 1 : index + 5]
            if len(digits) == 4 and all(
                character in "0123456789abcdefABCDEF" for character in digits
            ):
                code = int(digits, 16)
                index += 5
                if 0xD800 <= code <= 0xDBFF and raw[index : index + 2] == "\\u":
                    low_digits = raw[index + 2 : index + 6]
                    if len(low_digits) == 4 and all(
                        character in "0123456789abcdefABCDEF"
                        for character in low_digits
                    ):
                        low = int(low_digits, 16)
                        if 0xDC00 <= low <= 0xDFFF:
                            code = (
                                0x10000
                                + ((code - 0xD800) << 10)
                                + (low - 0xDC00)
                            )
                            index += 6
                result.append(chr(code))
                continue
            result.append("u")
            index += 1
            continue

        if escape == "x":
            digits = raw[index + 1 : index + 3]
            if len(digits) == 2 and all(
                character in "0123456789abcdefABCDEF" for character in digits
            ):
                result.append(chr(int(digits, 16)))
                index += 3
                continue
            result.append("x")
            index += 1
            continue

        if escape == "\n":
            index += 1
            continue
        if escape == "\r":
            index += 1
            if index < length and raw[index] == "\n":
                index += 1
            continue
        if escape == "0" and (
            index + 1 >= length or not raw[index + 1].isdigit()
        ):
            result.append("\0")
            index += 1
            continue

        result.append(_SIMPLE_JS_ESCAPES.get(escape, escape))
        index += 1

    return "".join(result)


def _extract_stock_payload(html: str) -> Any:
    search_from = 0
    while True:
        marker_index = html.find(_STOCK_MARKER, search_from)
        if marker_index < 0:
            break

        position = marker_index + len(_STOCK_MARKER)
        while position < len(html) and html[position].isspace():
            position += 1
        if position >= len(html) or html[position] != "=":
            search_from = marker_index + len(_STOCK_MARKER)
            continue

        position += 1
        while position < len(html) and html[position].isspace():
            position += 1
        if position >= len(html) or html[position] not in {"'", '"'}:
            search_from = marker_index + len(_STOCK_MARKER)
            continue

        quote = html[position]
        position += 1
        characters: list[str] = []
        escaped = False
        closed = False

        while position < len(html):
            character = html[position]
            if escaped:
                characters.append("\\")
                characters.append(character)
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                closed = True
                break
            else:
                characters.append(character)
            position += 1

        if not closed:
            raise AsosSchemaChanged(
                "The ASOS stockPriceResponse JavaScript string is not "
                "terminated.",
                kind="schema_changed",
            )

        decoded = _decode_js_string("".join(characters))
        try:
            payload = json.loads(decoded)
        except (json.JSONDecodeError, ValueError) as exc:
            raise AsosSchemaChanged(
                f"The ASOS stockPriceResponse is not valid JSON: {exc}",
                kind="schema_changed",
            ) from exc
        if not isinstance(payload, (dict, list)):
            raise AsosSchemaChanged(
                "The ASOS stockPriceResponse is neither an object nor a list.",
                kind="schema_changed",
            )
        return payload

    raise AsosSchemaChanged(
        "The HTML did not contain window.asos.pdp.config.stockPriceResponse.",
        kind="schema_changed",
    )


# ---------------------------------------------------------------------------
# Product decoding
# ---------------------------------------------------------------------------


def _price_from(value: Any) -> tuple[float, str | None] | None:
    if not isinstance(value, dict):
        return None

    # ASOS often puts the currency at the top level and only the amount inside
    # "current", for example {"currency": "EUR", "current": {"value": 63.74}}.
    top_level_currency = _as_str(value.get("currency"))

    current = value.get("current")
    if isinstance(current, dict):
        amount = _as_float(current.get("value"))
        currency = _as_str(current.get("currency")) or top_level_currency
    else:
        amount = _as_float(value.get("value"))
        currency = top_level_currency

    if amount is None:
        return None
    return amount, currency


def _find_stock_product(payload: Any, product_id: str) -> dict[str, Any]:
    if isinstance(payload, list):
        entries = payload
    elif isinstance(payload, dict):
        entries = [payload]
    else:
        raise AsosSchemaChanged(
            "The ASOS stockPriceResponse has an unexpected shape.",
            kind="schema_changed",
        )

    wanted = _as_int(product_id)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if _as_int(entry.get("productId")) == wanted and wanted is not None:
            return entry

    raise AsosSchemaChanged(
        f"The ASOS stockPriceResponse has no entry for productId "
        f"{product_id}.",
        kind="schema_changed",
    )


def _stock_status(discontinued: bool, stock: dict[str, Any] | None) -> str:
    if discontinued:
        return NOT_FOUND
    if stock is None:
        return UNKNOWN
    if _as_bool(stock.get("isInStock")):
        return IN_STOCK
    if _as_bool(stock.get("isRestockingSoon")):
        return COMING_SOON
    return OUT_OF_STOCK


def _decode_product(
    product: dict[str, Any],
    stock_payload: Any,
    ref: ProductRef,
    *,
    strategy: str,
    fetched_at: datetime,
) -> ProductInfo:
    stock_product = _find_stock_product(stock_payload, ref.product_id)

    stock_variants: dict[int, dict[str, Any]] = {}
    raw_stock_variants = stock_product.get("variants")
    if isinstance(raw_stock_variants, list):
        for entry in raw_stock_variants:
            if not isinstance(entry, dict):
                continue
            variant_id = _as_int(entry.get("id"))
            if variant_id is not None and variant_id not in stock_variants:
                stock_variants[variant_id] = entry

    fallback_price = _price_from(stock_product.get("productPrice"))
    discontinued = bool(_as_bool(product.get("isDiscontinued")))

    variants = product.get("variants")
    if variants is None:
        variants = []
    if not isinstance(variants, list):
        raise AsosSchemaChanged(
            "The ASOS product 'variants' is not a list.",
            kind="schema_changed",
        )

    colors_by_id: dict[str, ColorInfo] = {}
    color_order: list[str] = []

    for index, variant in enumerate(variants):
        if not isinstance(variant, dict):
            raise AsosSchemaChanged(
                f"ASOS product variant {index} is not a JSON object.",
                kind="schema_changed",
            )

        label = _clean_text(variant.get("size")) or _clean_text(
            variant.get("brandSize")
        )
        if not label:
            raise AsosSchemaChanged(
                f"ASOS product variant {index} has no size/brandSize label.",
                kind="schema_changed",
            )

        variant_id = _as_int(variant.get("variantId"))
        stock = (
            stock_variants.get(variant_id)
            if variant_id is not None
            else None
        )

        colour_name = _clean_text(variant.get("colour")) or "Color"
        colour_way_id = _as_str(variant.get("colourWayId"))
        color_id = (
            colour_way_id.strip()
            if colour_way_id and colour_way_id.strip()
            else colour_name
        )

        sku = _as_str(variant.get("sku"))
        if sku is None or not sku.strip():
            sku = str(variant_id) if variant_id is not None else label
        else:
            sku = sku.strip()

        status = _stock_status(discontinued, stock)

        price_amount: float | None = None
        price_currency: str | None = None
        variant_price = _price_from(stock.get("price")) if stock else None
        if variant_price is not None:
            price_amount, price_currency = variant_price
            if price_currency is None and fallback_price is not None:
                price_currency = fallback_price[1]
        elif fallback_price is not None:
            price_amount, price_currency = fallback_price

        quantity = _as_int(stock.get("quantity")) if stock else None
        low_stock = (
            bool(_as_bool(stock.get("isLowInStock"))) if stock else False
        )

        size = SizeInfo(
            label=label,
            sku=sku,
            status=status,
            price_amount=price_amount,
            price_currency=price_currency,
            quantity=quantity,
            low_stock=low_stock,
        )

        color = colors_by_id.get(color_id)
        if color is None:
            color = ColorInfo(
                color_id=color_id,
                name=colour_name,
                sizes=[],
                image_url=None,
            )
            colors_by_id[color_id] = color
            color_order.append(color_id)
        color.sizes.append(size)

    name = _clean_text(product.get("name"))
    if not name:
        name = " ".join(ref.slug.replace("-", " ").split())

    return ProductInfo(
        ref=ref,
        name=name,
        colors=[colors_by_id[color_id] for color_id in color_order],
        strategy=strategy,
        fetched_at=fetched_at,
    )


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


def _pace(min_interval: float) -> None:
    """Sleep only when the global minimum interval between fetches demands it."""

    global _last_fetch_at

    interval = max(0.0, float(min_interval))
    now = time.monotonic()
    if interval > 0 and _last_fetch_at is not None:
        wait = _last_fetch_at + interval - now
        if wait > 0:
            time.sleep(wait)
    _last_fetch_at = time.monotonic()


def _locale_header(store: str) -> str:
    return _LOCALE_BY_STORE.get(
        store.lower(), "en-GB,en;q=0.9"
    )


def _request_headers(ref: ProductRef) -> dict[str, str]:
    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": _HTML_ACCEPT,
        "Accept-Language": _locale_header(ref.store),
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Upgrade-Insecure-Requests": "1",
    }
    if ref.store:
        headers["Referer"] = f"https://www.asos.com/{ref.store}/"
    return headers


def _response_text(response: Any) -> str:
    text = getattr(response, "text", None)
    if isinstance(text, str):
        return text
    content = getattr(response, "content", b"")
    if isinstance(content, (bytes, bytearray)):
        return bytes(content).decode("utf-8", errors="replace")
    return ""


def _check_response(status: int, headers: Any, ref: ProductRef) -> None:
    if status == 403:
        raise AsosBlocked(
            "ASOS blocked the request with HTTP 403. Stop and back off.",
            kind="blocked",
        )
    if status == 429:
        retry_after = _retry_after(headers)
        message = "ASOS rate-limited the request with HTTP 429."
        if retry_after is not None:
            message += f" Retry after {retry_after:g} s."
        raise AsosRateLimited(
            message, kind="rate_limited", retry_after=retry_after
        )
    if status == 404:
        raise AsosNotFound(
            f"ASOS product page not found (HTTP 404): {ref.original_url}",
            kind="not_found",
        )
    if 500 <= status <= 599:
        raise AsosError(
            f"ASOS returned server error HTTP {status}.",
            kind="server_error",
            retry_after=_retry_after(headers),
        )
    if status != 200:
        raise AsosError(
            f"ASOS product page returned unexpected HTTP {status}.",
            kind="unexpected_status",
        )


def _browser_error(exc: BaseException) -> AsosError:
    kind = getattr(exc, "kind", None)
    detail = getattr(exc, "message", None) or str(exc) or type(exc).__name__

    if kind == "blocked":
        return AsosBlocked(
            f"ASOS blocked the browser request: {detail}",
            kind="blocked",
        )
    if kind == "browser_unavailable":
        return AsosBrowserUnavailable(
            f"ASOS browser backend unavailable: {detail}",
            kind="browser_unavailable",
        )
    return AsosBrowserError(
        f"ASOS browser fetch failed: {detail}",
        kind="browser_error",
    )


def _decode_html(
    html: str,
    ref: ProductRef,
    *,
    strategy: str,
    fetched_at: datetime,
) -> ProductInfo:
    if not isinstance(html, str) or not html.strip():
        raise AsosSchemaChanged(
            "The ASOS product page is empty; no product payload to decode.",
            kind="schema_changed",
        )
    product = _extract_product_data(html)
    stock_payload = _extract_stock_payload(html)
    return _decode_product(
        product,
        stock_payload,
        ref,
        strategy=strategy,
        fetched_at=fetched_at,
    )


def fetch_product(
    ref: ProductRef,
    session: requests.Session,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    min_interval: float = DEFAULT_MIN_INTERVAL,
    browser: BrowserFetcher | None = None,
) -> ProductInfo:
    """Fetch and decode an ASOS product.

    When ``browser`` is supplied its ``fetch_html`` is used; otherwise one
    ``session.get`` with browser-like headers is attempted. ``min_interval``
    is applied between consecutive fetches in the process through a global
    timestamp, and only sleeps when the interval has not elapsed yet.
    """

    fetched_at = _utc_now()

    if browser is not None:
        _pace(min_interval)
        try:
            html = browser.fetch_html(ref.original_url)
        except AsosError:
            raise
        except Exception as exc:
            raise _browser_error(exc) from exc
        return _decode_html(
            html,
            ref,
            strategy="browser",
            fetched_at=fetched_at,
        )

    _pace(min_interval)
    try:
        response = session.get(
            ref.original_url,
            headers=_request_headers(ref),
            timeout=float(timeout),
        )
    except (requests.RequestException, OSError) as exc:
        raise AsosError(
            f"Network error while requesting ASOS: {exc}",
            kind="network_error",
        ) from exc

    status = int(getattr(response, "status_code", 0))
    response_headers = getattr(response, "headers", {}) or {}
    _check_response(status, response_headers, ref)
    body = _response_text(response)
    return _decode_html(
        body,
        ref,
        strategy="html",
        fetched_at=fetched_at,
    )


# ---------------------------------------------------------------------------
# Target resolution
# ---------------------------------------------------------------------------


def _format_color_list(colors: Sequence[ColorInfo]) -> str:
    return ", ".join(f"{color.name} ({color.color_id})" for color in colors)


def _choose_color(
    product: ProductInfo, color_hint: str | None
) -> ColorInfo:
    if color_hint is not None and str(color_hint).strip():
        wanted = " ".join(str(color_hint).split()).casefold()
        for color in product.colors:
            if (
                " ".join(color.color_id.split()).casefold() == wanted
                or " ".join(color.name.split()).casefold() == wanted
            ):
                return color
        available = _format_color_list(product.colors) or "(none)"
        raise AsosColorNotFound(
            f"Color {color_hint!r} was not found. Available colors: "
            f"{available}.",
            kind="color_not_found",
        )

    if len(product.colors) == 1:
        return product.colors[0]

    if not product.colors:
        raise AsosColorNotFound(
            "The product payload contains no colors, so the requested size "
            "cannot be resolved.",
            kind="color_not_found",
        )

    raise AsosAmbiguousColor(
        "Multiple colors are available and no color_hint was provided. "
        f"Available colors: {_format_color_list(product.colors)}.",
        kind="ambiguous_color",
    )


def _normalize_size_label(value: str) -> str:
    return " ".join(str(value).split()).casefold()


def select_size(
    product: ProductInfo,
    size_label: str,
    color_hint: str | None = None,
) -> SizeResult:
    """Select one size from an already-decoded product.

    The color is chosen by ``color_hint`` (color ID or name, case-insensitive),
    or by the single color if there is only one. Multiple colors without a
    hint raise :class:`AsosAmbiguousColor`. The size match is exact but
    case-insensitive, ignoring leading/trailing and repeated spaces.
    """

    color = _choose_color(product, color_hint)
    wanted = _normalize_size_label(size_label)

    for size in color.sizes:
        if _normalize_size_label(size.label) == wanted:
            return SizeResult(
                product_name=product.name,
                product_url=product.ref.original_url,
                color_id=color.color_id,
                color_name=color.name,
                size_label=size.label,
                sku=size.sku,
                status=size.status,
                price_amount=size.price_amount,
                price_currency=size.price_currency,
                ref=product.ref,
                low_stock=size.low_stock,
            )

    available = ", ".join(size.label for size in color.sizes) or "(none)"
    raise AsosSizeNotFound(
        f"Size {size_label!r} was not found for color {color.name!r}. "
        f"Available sizes: {available}.",
        kind="size_not_found",
    )


def check_target(
    url: str,
    size_label: str,
    session: requests.Session,
    *,
    color_hint: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    min_interval: float = DEFAULT_MIN_INTERVAL,
    browser: BrowserFetcher | None = None,
) -> SizeResult:
    """Parse an ASOS URL, fetch the product and select the requested size."""

    ref = parse_product_url(url)
    product = fetch_product(
        ref,
        session,
        timeout=timeout,
        min_interval=min_interval,
        browser=browser,
    )
    return select_size(product, size_label, color_hint)
