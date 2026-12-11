"""Zara product-page client for the restock Telegram bot.

This module is a dependency-light Python translation of the verified F1 Zara
logic from ``RestockKit``. It uses the standard library plus ``requests``;
Playwright is optional and only needed for strategy ``d``.

Fetch order
-----------
``c``
    Fetch the product page as HTML with browser-like headers and extract an
    embedded JSON payload (``window.zara.viewPayload``, ``viewPayload``,
    ``__NEXT_DATA__``, ``__INITIAL_STATE__`` or an application/json script
    tag).
``b``
    Fetch the same product URL with ``ajax=true`` and
    ``Accept: application/json``.
``a``
    Try the unverified ``itxrest`` detail endpoint candidates from the F1
    ``zara_config.json``. These are kept as a last resort; F1 observed 404s
    and edge rejections on them. At most eight candidates are attempted.
``d``
    Optional headless Playwright Chromium fallback. The rendered HTML goes
    through the same block detection and embedded-JSON decoding as ``c``.

A caller can supply the strategy ``d`` browser. It is only attempted after
the ``requests`` strategies fail, and specifically after an Akamai/403 block
when a browser is available. If Zara returns an Akamai challenge, a CAPTCHA or HTTP 403/429 and
no browser is supplied, the client raises :class:`ZaraBlocked` /
:class:`ZaraRateLimited` and stops. The client never solves a challenge,
injects challenge JavaScript, reuses browser cookies or pretends that a
browser session exists.

The ``.../availability`` endpoint is never used. F1 verified that it returns
a fixed decoy payload with known SKUs for real, unrelated and nonexistent
products, and Zara's ``robots.txt`` disallows it. :func:`is_decoy_payload`
and :func:`detect_block` reject that payload if it ever shows up.

The client never invents stock. Only the documented Zara availability values
are mapped to the public status strings; anything unrecognised stays
``"unknown"`` instead of crashing the whole product.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, Sequence
from urllib.parse import (
    parse_qsl,
    quote,
    unquote,
    urlencode,
    urlsplit,
    urlunsplit,
)

import requests

DEFAULT_TIMEOUT = 20.0
DEFAULT_MIN_INTERVAL = 1.5

DEFAULT_CURRENCY = "EUR"

# Public status strings. Keep these values stable: the runner persists them.
IN_STOCK = "in_stock"
OUT_OF_STOCK = "out_of_stock"
COMING_SOON = "coming_soon"
NOT_FOUND = "not_found"
UNKNOWN = "unknown"

# Akamai challenge pages and product pages are wildly different in size. The
# size guard avoids false positives from words such as "akamai", "captcha" or
# "access denied" inside the JavaScript of a real product page.
_CHALLENGE_BODY_LIMIT = 120_000

# F1 verified that these SKUs are the fixed decoy returned by the
# /itxrest/.../availability endpoint. Never use that endpoint as stock.
_DECOY_SKUS = frozenset({450244943, 450244945, 450244946})

_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/142.0.0.0 Safari/537.36"
)
# Public alias so the optional Playwright backend sends the same user agent.
USER_AGENT = _USER_AGENT
_HTML_ACCEPT = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,"
    "image/avif,image/webp,*/*;q=0.8"
)
_JSON_ACCEPT = "application/json, text/plain, */*"

_PRODUCT_URL_RE = re.compile(r"^(.*)-p(T?)(\d{6,})\.html$", re.IGNORECASE)
_TWO_LETTER_RE = re.compile(r"^[A-Za-z]{2}$")
_SCRIPT_JSON_RE = re.compile(
    r"<script\b[^>]*\btype\s*=\s*[\"']application/(?:ld\+)?json[^\"']*[\"'][^>]*>",
    re.IGNORECASE,
)
_SCRIPT_CLOSE_RE = re.compile(r"</script\s*>", re.IGNORECASE)

# The F1 detail endpoint candidates, in their original order. Every
# placeholder is filled from the product reference and the v1/v2 IDs.
# ``storeID`` and ``catalogID`` have no verified default, so candidates are
# only generated when the URL provides v2 (the same source the Swift
# ``idCandidates`` configuration used).
_DETAIL_ENDPOINTS: tuple[str, ...] = (
    "https://www.zara.com/itxrest/1/catalog/store/{storeID}/product/id/"
    "{productID}/detail?languageId=-1",
    "https://www.zara.com/itxrest/2/catalog/store/{storeID}/{catalogID}/product/"
    "{productID}/detail?languageId=-1",
    "https://www.zara.com/itxrest/3/catalog/store/{storeID}/{catalogID}/product/"
    "{productID}/detail?languageId=-1",
    "https://www.zara.com/itxrest/2/catalog/store/{storeID}/{catalogID}/product/"
    "{productID}",
)
_MAX_ENDPOINT_CANDIDATES = 8


class ZaraError(Exception):
    """Base class for all typed Zara failures.

    ``kind`` is a stable machine-readable category. ``retry_after`` is set
    when Zara supplied a usable ``Retry-After`` value.
    """

    def __init__(
        self,
        message: str,
        *,
        kind: str = "zara_error",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.retry_after = retry_after

    def __str__(self) -> str:
        return self.message


class ZaraBlocked(ZaraError):
    """Zara (usually Akamai) is blocking the request."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "blocked",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class ZaraRateLimited(ZaraError):
    """Zara answered HTTP 429 or explicitly rate-limited the request."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "rate_limited",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class ZaraSchemaChanged(ZaraError):
    """The payload no longer matches the known Zara schema."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "schema_changed",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class ZaraSizeNotFound(ZaraError):
    """The requested size label is not present for the selected color."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "size_not_found",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class ZaraColorNotFound(ZaraError):
    """The requested color or the v1 color ID is not present."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "color_not_found",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class ZaraAmbiguousColor(ZaraError):
    """More than one color is available and no hint/v1 disambiguates them."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "ambiguous_color",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class ZaraDecoy(ZaraError):
    """The known fake availability payload was returned; refuse to use it."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "decoy",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class ZaraBrowserUnavailable(ZaraError):
    """The optional browser backend cannot be started (missing package/browser)."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "browser_unavailable",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class ZaraBrowserError(ZaraError):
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
    """Minimal interface implemented by ``playwright_browser.PlaywrightBrowser``.

    Keeping the browser behind a protocol lets tests inject a fake browser and
    keeps this module free of a hard Playwright dependency.
    """

    def fetch_html(self, url: str) -> str:
        """Return the rendered HTML for ``url`` or raise a typed Zara error."""


@dataclass(frozen=True)
class ProductRef:
    """Parsed identity and locale of a Zara product URL."""

    original_url: str
    host: str
    country: str
    language: str
    slug: str
    reference: str
    prefix: str
    v1: str | None
    v2: str | None


@dataclass
class SizeInfo:
    """One size/variant of a color.

    ``status`` is always one of ``in_stock``, ``out_of_stock``,
    ``coming_soon``, ``not_found`` or ``unknown``.
    """

    label: str
    sku: str
    status: str
    price_amount: float | None = None
    price_currency: str | None = None
    quantity: int | None = None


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


# ---------------------------------------------------------------------------
# Small JSON helpers (tolerant keys, no external schema library)
# ---------------------------------------------------------------------------


def _normalize_key(key: str) -> str:
    return (
        key.lower()
        .replace("_", "")
        .replace("-", "")
        .replace(" ", "")
    )


def _first_value(obj: Any, keys: Sequence[str]) -> Any:
    """Return the first matching value, ignoring key case/underscores/dashes.

    Key priority follows the ``keys`` order, like the Swift ``TolerantJSON``
    helper used in F1.
    """

    if not isinstance(obj, dict):
        return None
    for key in keys:
        wanted = _normalize_key(key)
        for existing, value in obj.items():
            if _normalize_key(str(existing)) == wanted:
                return value
    return None


def _has_key(obj: Any, keys: Sequence[str]) -> bool:
    if not isinstance(obj, dict):
        return False
    wanted = {_normalize_key(key) for key in keys}
    return any(_normalize_key(str(key)) in wanted for key in obj)


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _as_str(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer() and abs(value) <= 9_223_372_036_854_775_807:
            return str(int(value))
        return str(value)
    return None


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
    number = _as_float(value)
    if number is None:
        return None
    try:
        return int(number)
    except (ValueError, OverflowError):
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
        if key in {"true", "1", "yes", "si", "sí"}:
            return True
        if key in {"false", "0", "no"}:
            return False
    return None


def _normalize_status(value: Any) -> str | None:
    """Map a Zara availability value to a public status string.

    Returns ``None`` for values that are not recognised, so the caller can
    fall back to quantity or ``"unknown"``.
    """

    if value is None:
        return None
    if isinstance(value, bool):
        return IN_STOCK if value else OUT_OF_STOCK
    if isinstance(value, (int, float)):
        if value == 1:
            return IN_STOCK
        if value == 0:
            return OUT_OF_STOCK
        return None
    if not isinstance(value, str):
        return None

    key = (
        value.strip()
        .lower()
        .replace("_", "")
        .replace("-", "")
        .replace(" ", "")
    )
    if key in {
        "instock",
        "available",
        "lowonstock",
        "lowstock",
        "limitedavailability",
        "yes",
        "true",
        "1",
    }:
        return IN_STOCK
    if key in {
        "outofstock",
        "soldout",
        "unavailable",
        "notavailable",
        "no",
        "false",
        "0",
    }:
        return OUT_OF_STOCK
    if key in {"comingsoon", "backsoon", "soon", "proximamente", "próximamente"}:
        return COMING_SOON
    if key in {"notfound", "notexists", "discontinued"}:
        return NOT_FOUND
    if key in {"unknown", ""}:
        return UNKNOWN
    return None


def _objects(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [entry for entry in value if isinstance(entry, dict)]
    if isinstance(value, dict):
        return [value]
    return []


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# URL parsing
# ---------------------------------------------------------------------------


def _is_zara_host(host: str) -> bool:
    return host == "zara.com" or host.endswith(".zara.com")


def parse_product_url(url: str) -> ProductRef:
    """Parse a Zara product URL.

    Accepts both the legacy ``...-p08281401.html?v1=...&v2=...`` format and
    the current ``...-pT9946345539.html`` format. Category URLs such as
    ``...-l806.html`` raise :class:`ZaraError` with ``kind="not_a_product"``.
    """

    if not isinstance(url, str) or not url.strip():
        raise ZaraError("The Zara product URL is empty.", kind="invalid_url")
    cleaned = url.strip()
    try:
        parts = urlsplit(cleaned)
    except ValueError as exc:
        raise ZaraError(
            f"The Zara URL is not valid: {cleaned}", kind="invalid_url"
        ) from exc
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ZaraError(
            f"Unsupported URL scheme {parts.scheme!r}; use http or https.",
            kind="invalid_url",
        )

    try:
        host = (parts.hostname or "").lower()
    except ValueError as exc:
        raise ZaraError(
            f"The Zara URL has an invalid host: {cleaned}",
            kind="invalid_url",
        ) from exc
    if not _is_zara_host(host):
        raise ZaraError(
            f"Unsupported retailer host {host or cleaned!r}; only zara.com "
            "and its subdomains are supported.",
            kind="unsupported_retailer",
        )

    filename = unquote(parts.path.rsplit("/", 1)[-1])
    match = _PRODUCT_URL_RE.match(filename)
    if match is None:
        raise ZaraError(
            "The link does not point to a Zara product detail page: the last "
            f"path component {filename!r} does not match -p<digits>.html or "
            "-pT<digits>.html.",
            kind="not_a_product",
        )

    slug = match.group(1)
    prefix = "pT" if match.group(2) else "p"
    reference = match.group(3)

    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    v1 = query.get("v1") or None
    v2 = query.get("v2") or None

    path_components = [
        component for component in parts.path.split("/") if component
    ]
    # Drop the product filename and keep the possible /country/language/ prefix.
    path_components = path_components[:-1]
    country = "es"
    language = "es"
    if path_components and _TWO_LETTER_RE.fullmatch(path_components[0]):
        country = path_components[0].lower()
        if (
            len(path_components) > 1
            and _TWO_LETTER_RE.fullmatch(path_components[1])
        ):
            language = path_components[1].lower()

    return ProductRef(
        original_url=cleaned,
        host=host,
        country=country,
        language=language,
        slug=slug,
        reference=reference,
        prefix=prefix,
        v1=v1,
        v2=v2,
    )


# ---------------------------------------------------------------------------
# Embedded JSON extraction
# ---------------------------------------------------------------------------


def _scan_balanced(text: str, start: int) -> tuple[str, int] | None:
    """Return the first balanced object/array at or after ``start``.

    The scanner ignores braces inside JSON strings and honours backslash
    escapes, matching the Swift ``BalancedJSONScanner`` behaviour.
    """

    index = start
    while index < len(text) and text[index] not in "{[":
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
            elif character in "{[":
                depth += 1
            elif character in "}]":
                depth -= 1
                if depth == 0:
                    return text[begin : index + 1], index + 1
        index += 1
    return None


def extract_json_candidates(html: str) -> list[Any]:
    """Extract parsed JSON values embedded in a Zara HTML page.

    It looks for the F1 markers (``zara.viewPayload``, ``viewPayload``,
    ``__NEXT_DATA__``, ``__INITIAL_STATE__``) using a balanced-brace scanner,
    then for ``application/json`` / ``application/ld+json`` script bodies.
    Candidates are returned in discovery order and de-duplicated.

    Raises :class:`ZaraSchemaChanged` when no JSON can be found.
    """

    if not isinstance(html, str) or not html:
        raise ZaraSchemaChanged(
            "Cannot extract embedded JSON from an empty HTML document."
        )

    candidates: list[Any] = []

    def add(candidate: Any) -> None:
        for existing in candidates:
            if existing == candidate:
                return
        candidates.append(candidate)

    for marker in (
        "zara.viewPayload",
        "viewPayload",
        "__NEXT_DATA__",
        "__INITIAL_STATE__",
    ):
        search_from = 0
        while True:
            marker_index = html.find(marker, search_from)
            if marker_index < 0:
                break
            scanned = _scan_balanced(html, marker_index + len(marker))
            if scanned is None:
                search_from = marker_index + len(marker)
                continue
            raw, end = scanned
            try:
                add(json.loads(raw))
            except (json.JSONDecodeError, ValueError):
                pass
            search_from = end

    for match in _SCRIPT_JSON_RE.finditer(html):
        closing = _SCRIPT_CLOSE_RE.search(html, match.end())
        if closing is None:
            continue
        raw = html[match.end() : closing.start()].strip()
        if not raw:
            continue
        try:
            add(json.loads(raw))
        except (json.JSONDecodeError, ValueError):
            continue

    if not candidates:
        raise ZaraSchemaChanged(
            "The HTML did not contain window.zara.viewPayload, viewPayload, "
            "__NEXT_DATA__, __INITIAL_STATE__ or a JSON script tag."
        )
    return candidates


# ---------------------------------------------------------------------------
# Block / decoy detection
# ---------------------------------------------------------------------------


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


def _maybe_json(text: str) -> Any:
    stripped = text.lstrip()
    if not stripped or stripped[0] not in "{[":
        return None
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None


def is_decoy_payload(payload: Any) -> bool:
    """Return ``True`` for the known fixed SKU-availability decoy payload.

    The decoy is a bare ``skusAvailability`` array with the F1-verified SKUs
    (450244943, 450244945, 450244946). A real product payload has a
    ``product``/``name``/``colors``/``detail`` key, so it is never treated as
    a decoy.
    """

    if not isinstance(payload, dict):
        return False
    raw = _first_value(
        payload, ["skusAvailability", "skuAvailability", "availability"]
    )
    if not isinstance(raw, list):
        return False
    if _has_key(payload, ["product", "name", "colors", "detail"]):
        return False

    skus: list[int] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        sku = _as_int(_first_value(entry, ["sku", "id"]))
        if sku is not None:
            skus.append(sku)
    if not skus:
        return False
    return set(skus).issubset(_DECOY_SKUS)


def detect_block(status_code: int, body: str) -> None:
    """Raise a typed error when a response is a block, rate limit or decoy.

    ``403`` raises :class:`ZaraBlocked`, ``429`` raises
    :class:`ZaraRateLimited`, ``5xx`` raises :class:`ZaraError` with
    ``kind="server_error"`` and the known decoy JSON raises
    :class:`ZaraDecoy`. ``404`` is deliberately not a block: callers decide
    whether to skip it (detail candidates) or surface it as not found.
    """

    if status_code == 403:
        raise ZaraBlocked(
            "Zara blocked the request with HTTP 403 (Akamai/edge "
            "protection). Stop and back off.",
            kind="blocked",
        )
    if status_code == 429:
        raise ZaraRateLimited(
            "Zara rate-limited the request with HTTP 429. Stop and back off.",
            kind="rate_limited",
        )
    if 500 <= status_code <= 599:
        raise ZaraError(
            f"Zara returned server error HTTP {status_code}.",
            kind="server_error",
        )
    if status_code == 404:
        return

    text = _as_text(body)
    lower = text.lower()

    if "bm-verify" in lower or "interstitial/ic.html" in lower:
        raise ZaraBlocked(
            "Zara returned an Akamai challenge/interstitial page "
            "(bm-verify) without product data.",
            kind="blocked",
        )
    if "no service match" in lower or "your request is blocked" in lower:
        raise ZaraBlocked(
            "Zara's edge rejected the request ('no service match' / "
            "'your request is blocked').",
            kind="blocked",
        )

    short_body = len(text) < _CHALLENGE_BODY_LIMIT
    if short_body and "access denied" in lower:
        raise ZaraBlocked(
            "Zara returned an access-denied page.",
            kind="blocked",
        )
    if short_body and "captcha" in lower:
        raise ZaraBlocked(
            "Zara returned a CAPTCHA/challenge page without product data.",
            kind="blocked",
        )
    if short_body and "akamai" in lower:
        raise ZaraBlocked(
            "Zara returned a short Akamai challenge page.",
            kind="blocked",
        )

    payload = _maybe_json(text)
    if payload is not None and is_decoy_payload(payload):
        raise ZaraDecoy(
            "Zara returned the known fake SKU-availability payload (decoy). "
            "Refusing to use it as stock; the availability endpoint is not a "
            "stock source.",
            kind="decoy",
        )


def _check_response(status: int, body: str, headers: Any) -> None:
    """Apply HTTP-level block detection, preserving Retry-After."""

    if status == 403:
        raise ZaraBlocked(
            "Zara blocked the request with HTTP 403 (Akamai/edge "
            "protection). Stop and back off.",
            kind="blocked",
        )
    if status == 429:
        retry_after = _retry_after(headers)
        message = "Zara rate-limited the request with HTTP 429."
        if retry_after is not None:
            message += f" Retry after {retry_after:g} s."
        raise ZaraRateLimited(
            message, kind="rate_limited", retry_after=retry_after
        )
    if 500 <= status <= 599:
        raise ZaraError(
            f"Zara returned server error HTTP {status}.",
            kind="server_error",
            retry_after=_retry_after(headers),
        )
    if status == 404:
        return
    detect_block(status, body)


# ---------------------------------------------------------------------------
# Product decoding
# ---------------------------------------------------------------------------


def _currency_code(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        raw = _as_str(
            _first_value(value, ["code", "currencyCode", "currency"])
        )
        return raw.strip() if raw and raw.strip() else None
    return None


def _currency_for(color: Any, root: Any) -> str:
    pricing = _first_value(color, ["pricing"])
    if isinstance(pricing, dict):
        price = _first_value(pricing, ["price"])
        if isinstance(price, dict):
            code = _currency_code(_first_value(price, ["currency"]))
            if code:
                return code
        code = _currency_code(price)
        if code:
            return code

    code = _currency_code(_first_value(color, ["currencyCode", "currency"]))
    if code:
        return code

    analytics = _first_value(root, ["analyticsData"])
    if isinstance(analytics, dict):
        page = _first_value(analytics, ["page"])
        if isinstance(page, dict):
            code = _currency_code(
                _first_value(page, ["currency", "currencyCode"])
            )
            if code:
                return code

    client = _first_value(root, ["clientAppConfig"])
    if isinstance(client, dict):
        formatter = _first_value(client, ["formatterConfig"])
        if isinstance(formatter, dict):
            code = _currency_code(_first_value(formatter, ["currency"]))
            if code:
                return code

    return DEFAULT_CURRENCY


def _exponent_for(color: Any, root: Any) -> int:
    pricing = _first_value(color, ["pricing"])
    if isinstance(pricing, dict):
        price = _first_value(pricing, ["price"])
        if isinstance(price, dict):
            currency = _first_value(price, ["currency"])
            if isinstance(currency, dict):
                exponent = _as_int(_first_value(currency, ["exponent"]))
                if exponent is not None:
                    return exponent

    analytics = _first_value(root, ["analyticsData"])
    if isinstance(analytics, dict):
        page = _first_value(analytics, ["page"])
        if isinstance(page, dict):
            exponent = _as_int(_first_value(page, ["exponent"]))
            if exponent is not None:
                return exponent
    return -2


def _scaled_amount(value: Any, exponent: int, currency: str) -> float | None:
    raw = _as_float(value)
    if raw is None or not currency:
        return None
    try:
        return round(raw * (10.0**exponent), 2)
    except OverflowError:
        return None


def _decode_color_price(
    color: Any, root: Any
) -> tuple[float, str] | None:
    value = _first_value(color, ["price", "amount"])
    if value is None:
        pricing = _first_value(color, ["pricing"])
        if isinstance(pricing, dict):
            price = _first_value(pricing, ["price"])
            if isinstance(price, dict):
                value = _first_value(price, ["value"])
            elif price is not None:
                value = price
    if value is None:
        return None

    currency = _currency_for(color, root)
    amount = _scaled_amount(value, _exponent_for(color, root), currency)
    if amount is None:
        return None
    return amount, currency


def _image_url_from_item(item: Any) -> str | None:
    if not isinstance(item, dict):
        return None
    extra = _first_value(item, ["extraInfo"])
    raw: Any = None
    if isinstance(extra, dict):
        raw = _first_value(
            extra, ["deliveryUrl", "url", "path", "deliveryPath"]
        )
    if raw is None:
        raw = _first_value(item, ["deliveryUrl", "url"])
    text = _as_str(raw)
    if not text:
        return None
    text = text.strip().replace("{width}", "500")
    if text.startswith("//"):
        text = "https:" + text
    parts = urlsplit(text)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    return text


def _resolve_image(color: Any, product: Any, root: Any) -> str | None:
    for source in (color, product, root):
        if not isinstance(source, dict):
            continue
        for key in ("xmedia", "mainImgs", "colorSelectorMedias"):
            items = _first_value(source, [key])
            if not isinstance(items, list):
                continue
            for item in items:
                url = _image_url_from_item(item)
                if url is not None:
                    return url
    return None


def _decode_size(
    size: Any,
    index: int,
    color: Any,
    root: Any,
    color_price: tuple[float, str] | None,
) -> SizeInfo:
    if not isinstance(size, dict):
        raise ZaraSchemaChanged(
            f"Size entry {index} is not a JSON object."
        )

    label = _as_str(
        _first_value(
            size, ["name", "sizeName", "label", "size", "displayName", "value"]
        )
    )
    if not label or not label.strip():
        raise ZaraSchemaChanged(
            f"Size entry {index} has no label/name; cannot identify the size."
        )

    sku = _as_str(
        _first_value(size, ["sku", "sizeId", "variantId", "id", "reference"])
    ) or label
    quantity = _as_int(
        _first_value(size, ["quantity", "stock", "units", "availableQuantity"])
    )

    status: str | None = None
    for key in (
        "availability",
        "availabilityType",
        "stockStatus",
        "status",
        "inStock",
        "isInStock",
        "available",
        "isAvailable",
    ):
        value = _first_value(size, [key])
        if value is None:
            continue
        normalized = _normalize_status(value)
        if normalized is not None:
            status = normalized
            break

    if status is None:
        out_value = _first_value(size, ["outOfStock"])
        if out_value is not None:
            flag = _as_bool(out_value)
            if flag is not None:
                status = OUT_OF_STOCK if flag else IN_STOCK
            else:
                status = _normalize_status(out_value)

    if status is None:
        if quantity is not None:
            status = IN_STOCK if quantity > 0 else OUT_OF_STOCK
        else:
            status = UNKNOWN

    price_amount: float | None = None
    price_currency: str | None = None
    size_price_value = _first_value(size, ["price", "amount", "value"])
    if size_price_value is not None:
        currency = _currency_for(color, root)
        amount = _scaled_amount(
            size_price_value, _exponent_for(color, root), currency
        )
        if amount is not None:
            price_amount = amount
            price_currency = currency
    if price_amount is None and color_price is not None:
        price_amount, price_currency = color_price

    return SizeInfo(
        label=label,
        sku=sku,
        status=status,
        price_amount=price_amount,
        price_currency=price_currency,
        quantity=quantity,
    )


def _decode_sizes(
    color: Any,
    root: Any,
    color_price: tuple[float, str] | None,
) -> list[SizeInfo]:
    raw = _first_value(
        color, ["sizes", "sizeOptions", "variants", "sizeGroups"]
    )
    if raw is None:
        return []

    if isinstance(raw, list):
        objects: list[Any] = []
        for entry in raw:
            if not isinstance(entry, dict):
                raise ZaraSchemaChanged(
                    "A size entry is not a JSON object."
                )
            nested = _first_value(entry, ["options", "items", "values", "sizes"])
            has_own_identity = _first_value(
                entry,
                [
                    "sku",
                    "sizeId",
                    "variantId",
                    "availability",
                    "availabilityType",
                    "stockStatus",
                    "quantity",
                    "inStock",
                ],
            ) is not None
            if isinstance(nested, list) and not has_own_identity:
                objects.extend(nested)
            else:
                objects.append(entry)
    elif isinstance(raw, dict):
        nested = _first_value(raw, ["options", "items", "values", "sizes"])
        if not isinstance(nested, list):
            raise ZaraSchemaChanged(
                "Zara sizes object has no options/items/values/sizes array."
            )
        objects = nested
    else:
        raise ZaraSchemaChanged(
            "Zara sizes is neither a list nor an object with options."
        )

    return [
        _decode_size(size, index, color, root, color_price)
        for index, size in enumerate(objects)
    ]


def _decode_color(
    color: Any,
    root: Any,
    product: Any,
    *,
    name_prefix: str | None = None,
    id_prefix: str | None = None,
) -> ColorInfo:
    raw_name = _as_str(
        _first_value(color, ["name", "colorName", "displayName", "label"])
    )
    name = raw_name.strip() if raw_name and raw_name.strip() else "Color"

    base_id = _as_str(
        _first_value(
            color, ["productId", "colorId", "colorID", "id", "reference"]
        )
    ) or name
    color_id = f"{id_prefix}:{base_id}" if id_prefix else base_id
    display_name = f"{name_prefix} · {name}" if name_prefix else name

    color_price = _decode_color_price(color, root)
    sizes = _decode_sizes(color, root, color_price)
    image_url = _resolve_image(color, product, root)

    return ColorInfo(
        color_id=color_id,
        name=display_name,
        sizes=sizes,
        image_url=image_url,
    )


def _decode_bundle_products(
    bundles: Sequence[dict[str, Any]], root: Any, product: Any
) -> list[ColorInfo]:
    result: list[ColorInfo] = []
    for bundle in bundles:
        bundle_name = _as_str(
            _first_value(bundle, ["name", "productName", "displayName"])
        ) or "Product"
        bundle_id = _as_str(
            _first_value(bundle, ["id", "productId"])
        ) or bundle_name

        detail = _first_value(bundle, ["detail"])
        source = detail if isinstance(detail, dict) else bundle
        colors_value = _first_value(source, ["colors", "color"])

        if isinstance(colors_value, list) and colors_value:
            for color in colors_value:
                if isinstance(color, dict):
                    result.append(
                        _decode_color(
                            color,
                            root,
                            product,
                            name_prefix=bundle_name,
                            id_prefix=bundle_id,
                        )
                    )
        elif isinstance(colors_value, dict):
            result.append(
                _decode_color(
                    colors_value,
                    root,
                    product,
                    name_prefix=bundle_name,
                    id_prefix=bundle_id,
                )
            )
        else:
            result.append(
                _decode_color(
                    bundle,
                    root,
                    product,
                    name_prefix=bundle_name,
                    id_prefix=bundle_id,
                )
            )
    return result


def _decode_colors(product: Any, root: Any) -> list[ColorInfo]:
    detail = _first_value(product, ["detail", "productDetail"])
    containers: list[Any] = []
    if isinstance(detail, dict):
        containers.append(detail)
    containers.append(product)

    raw: Any = None
    for container in containers:
        value = _first_value(container, ["colors", "colorOptions", "color"])
        if value is None:
            continue
        raw = value
        # An empty detail.colors should not hide product.colors.
        if not (isinstance(value, list) and len(value) == 0):
            break

    if raw is None:
        for container in containers:
            if (
                _first_value(
                    container, ["sizes", "sizeOptions", "variants"]
                )
                is not None
            ):
                return [_decode_color(container, root, product)]
        raise ZaraSchemaChanged(
            "Zara payload has no colors list and no sizes at the color level."
        )

    if isinstance(raw, list):
        color_objects = raw
    elif isinstance(raw, dict):
        color_objects = [raw]
    else:
        raise ZaraSchemaChanged(
            "Zara 'colors' is neither a list nor an object."
        )

    result: list[ColorInfo] = []
    for color in color_objects:
        if not isinstance(color, dict):
            continue
        bundle_value = _first_value(
            color, ["bundleProducts", "bundleProduct", "products"]
        )
        bundles = _objects(bundle_value)
        sizes_value = _first_value(color, ["sizes", "sizeOptions", "variants"])
        has_sizes = isinstance(sizes_value, list) and len(sizes_value) > 0

        if not has_sizes and bundles:
            result.extend(_decode_bundle_products(bundles, root, product))
        else:
            result.append(_decode_color(color, root, product))
    return result


def _decode_metadata(root: Any) -> tuple[str | None, list[ColorInfo]]:
    entries = _first_value(root, ["productMetaData", "productMetadata"])
    if not isinstance(entries, list) or not entries:
        return None, []

    name: str | None = None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        candidate = _as_str(_first_value(entry, ["name", "productName"]))
        if candidate and candidate.strip():
            name = candidate
            break

    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        color_name = _as_str(
            _first_value(entry, ["colorName", "color"])
        ) or "Color"
        grouped.setdefault(color_name, []).append(entry)

    colors: list[ColorInfo] = []
    for color_name, group in grouped.items():
        sizes: list[SizeInfo] = []
        for entry in group:
            label = _as_str(
                _first_value(entry, ["sizeName", "size", "name"])
            )
            if not label or not label.strip():
                # productMetaData is a flat mirror; entries without a size
                # label are not useful but must not discard a usable fallback.
                continue
            sku = _as_str(_first_value(entry, ["sku", "sizeId"])) or label
            status = _normalize_status(
                _first_value(entry, ["availability", "stockStatus"])
            ) or UNKNOWN
            currency = (
                _as_str(_first_value(entry, ["currencyCode", "currency"]))
                or DEFAULT_CURRENCY
            )
            price = _as_float(_first_value(entry, ["price", "amount"]))
            if price is not None:
                price = round(price, 2)
            sizes.append(
                SizeInfo(
                    label=label,
                    sku=sku,
                    status=status,
                    price_amount=price,
                    price_currency=currency if price is not None else None,
                    quantity=None,
                )
            )
        colors.append(
            ColorInfo(
                color_id=f"meta:{color_name}",
                name=color_name,
                sizes=sizes,
                image_url=None,
            )
        )
    return name, colors


def _reject_list_page(root: Any) -> None:
    analytics = _first_value(root, ["analyticsData"])
    page_type = _as_str(_first_value(analytics, ["pageType"]))
    if page_type:
        upper = page_type.upper()
        if "LIST" in upper or "CATEGORY" in upper:
            raise ZaraError(
                f"Zara payload is a category/list page ({page_type}), not a "
                "product detail page.",
                kind="not_a_product",
            )


def _locate_product(root: Any) -> tuple[dict[str, Any], Any]:
    if not isinstance(root, dict):
        raise ZaraSchemaChanged("Zara payload is not a JSON object.")

    product = _first_value(root, ["product"])
    if isinstance(product, dict):
        return product, root

    if any(
        _has_key(root, [key])
        for key in ("detail", "colors", "productMetaData")
    ):
        return root, root

    raise ZaraSchemaChanged(
        "Zara payload has no product object (and no detail/colors/"
        "productMetaData at the root)."
    )


def _decode_product_payload(
    root: Any,
    ref: ProductRef,
    *,
    strategy: str,
    fetched_at: datetime,
) -> ProductInfo:
    _reject_list_page(root)
    if is_decoy_payload(root):
        raise ZaraDecoy(
            "Refusing to decode the known fake SKU-availability payload "
            "(decoy) as a product.",
            kind="decoy",
        )

    product, payload_root = _locate_product(root)
    metadata_name, metadata_colors = _decode_metadata(payload_root)

    name = _as_str(
        _first_value(product, ["name", "productName", "displayName"])
    )
    if not name and metadata_name:
        name = metadata_name
    if not name or not name.strip():
        raise ZaraSchemaChanged(
            "Zara product has no name (product.name/productName/"
            "displayName and productMetaData[].name are missing)."
        )

    try:
        colors = _decode_colors(product, payload_root)
    except ZaraSchemaChanged:
        if not metadata_colors:
            raise ZaraSchemaChanged(
                "Zara colors could not be decoded and productMetaData did not "
                "provide a fallback."
            ) from None
        colors = []

    if not colors and metadata_colors:
        colors = metadata_colors

    return ProductInfo(
        ref=ref,
        name=name,
        colors=colors,
        strategy=strategy,
        fetched_at=fetched_at,
    )


def decode_product_payload(root: Any, ref: ProductRef) -> ProductInfo:
    """Decode an already-parsed Zara payload into a :class:`ProductInfo`.

    This helper is network-free and is what the fetch strategies use after
    extracting JSON from HTML or from an endpoint. The returned ``strategy``
    is ``"direct"`` because the caller supplied the payload itself.
    """

    return _decode_product_payload(
        root,
        ref,
        strategy="direct",
        fetched_at=_utc_now(),
    )


# ---------------------------------------------------------------------------
# HTTP strategies
# ---------------------------------------------------------------------------


def _accept_language(country: str, language: str) -> str:
    return f"{language}-{country.upper()},{language};q=0.9,en;q=0.8"


def _request_headers(
    ref: ProductRef, accept: str, *, json_mode: bool
) -> dict[str, str]:
    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": accept,
        "Accept-Language": _accept_language(ref.country, ref.language),
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Referer": f"https://www.zara.com/{ref.country}/{ref.language}/",
    }
    if json_mode:
        headers.update(
            {
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Site": "same-origin",
            }
        )
    else:
        headers.update(
            {
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "none",
                "Upgrade-Insecure-Requests": "1",
            }
        )
    return headers


def _header(headers: Any, name: str) -> str:
    if not headers:
        return ""
    for key, value in headers.items():
        if str(key).lower() == name.lower():
            return str(value)
    return ""


def _response_text(response: Any) -> str:
    text = getattr(response, "text", None)
    if isinstance(text, str):
        return text
    content = getattr(response, "content", b"")
    if isinstance(content, (bytes, bytearray)):
        return bytes(content).decode("utf-8", errors="replace")
    return ""


def _parse_json_body(body: str) -> Any:
    stripped = body.strip()
    if not stripped:
        raise ZaraSchemaChanged("Zara returned an empty response body.")
    try:
        return json.loads(stripped)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ZaraSchemaChanged(
            f"Zara response is not valid JSON: {exc}"
        ) from exc


class _Fetcher:
    """Small request wrapper that applies pacing, headers and timeouts.

    A new instance is created per :func:`fetch_product` call, so the attempt
    counter is local and there is no global mutable state.
    """

    def __init__(
        self, session: requests.Session, timeout: float, min_interval: float
    ) -> None:
        self._session = session
        self._timeout = float(timeout)
        self._min_interval = max(0.0, float(min_interval))
        self._attempts = 0

    def get(
        self, url: str, headers: dict[str, str]
    ) -> tuple[int, str, Any]:
        # Pace only between attempts, never before the first one.
        if self._attempts > 0 and self._min_interval > 0:
            time.sleep(self._min_interval)
        self._attempts += 1

        try:
            response = self._session.get(
                url,
                headers=headers,
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise ZaraError(
                f"Network error while requesting Zara: {exc}", kind="network"
            ) from exc

        status = int(getattr(response, "status_code", 0))
        response_headers = getattr(response, "headers", {}) or {}
        body = _response_text(response)
        _check_response(status, body, response_headers)
        return status, body, response_headers


def _is_fatal(error: ZaraError) -> bool:
    return isinstance(
        error, (ZaraBlocked, ZaraRateLimited, ZaraDecoy)
    ) or error.kind in {
        "blocked",
        "rate_limited",
        "decoy",
        "network",
        "server_error",
    }


def _fetch_html(
    ref: ProductRef, fetcher: _Fetcher, fetched_at: datetime
) -> ProductInfo:
    status, body, headers = fetcher.get(
        ref.original_url,
        _request_headers(ref, _HTML_ACCEPT, json_mode=False),
    )
    if status == 404:
        raise ZaraError(
            f"Zara product page not found (HTTP 404): {ref.original_url}",
            kind="not_found",
        )
    if not 200 <= status < 300:
        raise ZaraError(
            f"Zara product page returned unexpected HTTP {status}.",
            kind="unexpected_status",
        )

    content_type = _header(headers, "content-type").lower()
    stripped = body.lstrip()
    if "json" in content_type or stripped.startswith(("{", "[")):
        try:
            payload = _parse_json_body(body)
        except ZaraSchemaChanged:
            payload = None
        if payload is not None:
            return _decode_product_payload(
                payload,
                ref,
                strategy="c",
                fetched_at=fetched_at,
            )

    candidates = extract_json_candidates(body)
    last_error: ZaraError | None = None
    for candidate in candidates:
        try:
            return _decode_product_payload(
                candidate,
                ref,
                strategy="c",
                fetched_at=fetched_at,
            )
        except ZaraDecoy:
            raise
        except ZaraError as exc:
            last_error = exc
    if last_error is not None:
        raise last_error
    raise ZaraSchemaChanged(
        "The HTML contained JSON candidates but none was a decodable product."
    )


def _ajax_url(url: str) -> str:
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    if not any(name.lower() == "ajax" for name, _ in query):
        query.append(("ajax", "true"))
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )


def _fetch_ajax(
    ref: ProductRef, fetcher: _Fetcher, fetched_at: datetime
) -> ProductInfo:
    url = _ajax_url(ref.original_url)
    status, body, _ = fetcher.get(
        url,
        _request_headers(ref, _JSON_ACCEPT, json_mode=True),
    )
    if status == 404:
        raise ZaraError(
            f"Zara AJAX product page not found (HTTP 404): {url}",
            kind="not_found",
        )
    if not 200 <= status < 300:
        raise ZaraError(
            f"Zara AJAX request returned unexpected HTTP {status}.",
            kind="unexpected_status",
        )

    return _decode_product_payload(
        _parse_json_body(body),
        ref,
        strategy="b",
        fetched_at=fetched_at,
    )


def _unique(values: Sequence[str | None]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text and text not in result:
            result.append(text)
    return result


def _detail_candidate_urls(ref: ProductRef) -> list[str]:
    """Build the F1 ``itxrest`` detail candidates, capped at eight."""

    product_ids = _unique([ref.reference, ref.v1, ref.v2])
    # zara_config.json has null defaults for storeID/catalogID. v2 is the
    # only verified candidate source, so without v2 there are no A URLs.
    store_ids = _unique([ref.v2])
    catalog_ids = _unique([ref.v2])
    if not product_ids or not store_ids:
        return []

    urls: list[str] = []
    seen: set[str] = set()
    for template in _DETAIL_ENDPOINTS:
        needs_catalog = "{catalogID}" in template
        catalogs = catalog_ids if needs_catalog else [""]
        for product_id in product_ids:
            for store_id in store_ids:
                for catalog_id in catalogs:
                    if needs_catalog and not catalog_id:
                        continue
                    values = {
                        "productID": product_id,
                        "storeID": store_id,
                        "catalogID": catalog_id,
                        "reference": ref.reference,
                        "v1": ref.v1 or "",
                        "v2": ref.v2 or "",
                    }
                    rendered = template
                    for key, value in values.items():
                        rendered = rendered.replace(
                            "{" + key + "}", quote(str(value), safe="")
                        )
                    if rendered in seen:
                        continue
                    seen.add(rendered)
                    urls.append(rendered)
                    if len(urls) >= _MAX_ENDPOINT_CANDIDATES:
                        return urls
    return urls


def _fetch_detail_endpoints(
    ref: ProductRef, fetcher: _Fetcher, fetched_at: datetime
) -> ProductInfo:
    urls = _detail_candidate_urls(ref)
    if not urls:
        raise ZaraError(
            "No itxrest detail candidates can be built for this URL (the "
            "F1 configuration has no verified default storeID/catalogID and "
            "the URL has no v2).",
            kind="not_applicable",
        )

    last_error: ZaraError | None = None
    for url in urls:
        status, body, headers = fetcher.get(
            url,
            _request_headers(ref, _JSON_ACCEPT, json_mode=True),
        )
        if status == 404:
            # 404 is expected on these unverified endpoints; keep looking.
            continue
        if not 200 <= status < 300:
            continue

        content_type = _header(headers, "content-type").lower()
        stripped = body.lstrip()
        if "json" not in content_type and not stripped.startswith(("{", "[")):
            continue

        try:
            payload = _parse_json_body(body)
        except ZaraSchemaChanged as exc:
            last_error = exc
            continue

        try:
            return _decode_product_payload(
                payload,
                ref,
                strategy="a",
                fetched_at=fetched_at,
            )
        except ZaraDecoy:
            raise
        except ZaraError as exc:
            last_error = exc

    if last_error is not None:
        raise last_error
    raise ZaraError(
        "No itxrest detail candidate returned a decodable product.",
        kind="not_applicable",
    )


def _fetch_browser(
    ref: ProductRef, browser: BrowserFetcher, fetched_at: datetime
) -> ProductInfo:
    """Strategy ``d``: render the product page with the optional browser."""

    try:
        html = browser.fetch_html(ref.original_url)
    except ZaraError:
        raise
    except Exception as exc:
        raise ZaraBrowserError(
            "The browser fallback failed while loading the Zara product page: "
            f"{exc}",
            kind="browser_error",
        ) from exc

    if not isinstance(html, str) or not html.strip():
        raise ZaraSchemaChanged(
            "The browser fallback returned an empty HTML document."
        )

    # A real browser can still land on an Akamai/CAPTCHA page. Reuse the same
    # detector as the requests strategies so a challenge is never decoded as
    # stock.
    detect_block(200, html)

    candidates = extract_json_candidates(html)
    last_error: ZaraError | None = None
    for candidate in candidates:
        try:
            return _decode_product_payload(
                candidate,
                ref,
                strategy="d",
                fetched_at=fetched_at,
            )
        except ZaraDecoy:
            raise
        except ZaraError as exc:
            last_error = exc
    if last_error is not None:
        raise last_error
    raise ZaraSchemaChanged(
        "The browser-rendered HTML contained JSON candidates but none was a "
        "decodable product."
    )


def _error_priority(error: ZaraError) -> int:
    """Rank failures so a broken fallback is not hidden by a blocked request."""

    kind = error.kind
    if kind == "browser_unavailable":
        return 0
    if kind == "browser_error":
        return 1
    if isinstance(error, ZaraBlocked) or kind == "blocked":
        return 2
    if isinstance(error, ZaraRateLimited) or kind == "rate_limited":
        return 3
    if isinstance(error, ZaraDecoy) or kind == "decoy":
        return 4
    return 5


def _final_strategy_error(errors: Sequence[ZaraError]) -> ZaraError:
    meaningful = [error for error in errors if error.kind != "not_applicable"]
    if meaningful:
        best = min(_error_priority(error) for error in meaningful)
        for error in reversed(meaningful):
            if _error_priority(error) == best:
                return error
    summary = " | ".join(
        f"{error.kind}: {error.message}" for error in errors
    )
    return ZaraError(
        f"None of the Zara fetch strategies succeeded. {summary}",
        kind="all_strategies_failed",
    )


def fetch_product(
    ref: ProductRef,
    session: requests.Session,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    min_interval: float = DEFAULT_MIN_INTERVAL,
    browser: BrowserFetcher | None = None,
) -> ProductInfo:
    """Fetch and decode a Zara product.

    The strategies are tried in the order ``c`` (HTML), ``b`` (AJAX) and
    ``a`` (itxrest detail candidates). Akamai challenges, 403/429, decoys,
    network errors and 5xx responses fail fast instead of hammering the site
    with the remaining strategies. A fresh :class:`_Fetcher` enforces
    ``min_interval`` between all attempts of this call.

    When ``browser`` is supplied, an Akamai/403 block in the ``requests``
    strategies skips the remaining HTTP attempts and renders the product page
    with strategy ``d``. Schema/no-payload/not-found failures try ``d`` after
    all HTTP strategies are exhausted. The browser is never asked for stock
    data directly: its HTML goes through the same block detection and payload
    decoding as strategy ``c``.
    """

    fetcher = _Fetcher(session, timeout, min_interval)
    fetched_at = _utc_now()
    errors: list[ZaraError] = []

    strategies = (
        _fetch_html,
        _fetch_ajax,
        _fetch_detail_endpoints,
    )
    for function in strategies:
        try:
            return function(ref, fetcher, fetched_at)
        except ZaraError as exc:
            errors.append(exc)
            if browser is not None and isinstance(exc, ZaraBlocked):
                # Akamai blocked the HTTP client; stop hammering it and let a
                # real browser try the page.
                break
            if _is_fatal(exc):
                raise

    if browser is None:
        raise _final_strategy_error(errors)

    try:
        return _fetch_browser(ref, browser, fetched_at)
    except ZaraError as exc:
        errors.append(exc)

    raise _final_strategy_error(errors)


# ---------------------------------------------------------------------------
# Target resolution
# ---------------------------------------------------------------------------


def _format_color_list(colors: Sequence[ColorInfo]) -> str:
    return ", ".join(f"{color.name} ({color.color_id})" for color in colors)


def _choose_color(
    product: ProductInfo, color_hint: str | None
) -> ColorInfo:
    if color_hint is not None and color_hint.strip():
        wanted = color_hint.strip().casefold()
        for color in product.colors:
            if (
                color.color_id.casefold() == wanted
                or color.name.strip().casefold() == wanted
            ):
                return color
        available = _format_color_list(product.colors) or "(none)"
        raise ZaraColorNotFound(
            f"Color {color_hint!r} was not found. Available colors: "
            f"{available}.",
            kind="color_not_found",
        )

    if product.ref.v1:
        wanted = product.ref.v1.strip().casefold()
        for color in product.colors:
            if color.color_id.casefold() == wanted:
                return color

    if len(product.colors) == 1:
        return product.colors[0]

    if not product.colors:
        raise ZaraColorNotFound(
            "The product payload contains no colors, so the requested size "
            "cannot be resolved.",
            kind="color_not_found",
        )

    raise ZaraAmbiguousColor(
        "Multiple colors are available and the product URL does not select "
        f"one. Provide color_hint. Available colors: "
        f"{_format_color_list(product.colors)}.",
        kind="ambiguous_color",
    )


def select_size(
    product: ProductInfo,
    size_label: str,
    color_hint: str | None = None,
) -> SizeResult:
    """Select one size from an already-decoded product.

    The color is chosen by ``color_hint`` (color ID or name, case-insensitive),
    then by ``product.ref.v1`` (color product ID), then by the single color if
    there is only one. Multiple colors without a match raise
    :class:`ZaraAmbiguousColor`.
    """

    color = _choose_color(product, color_hint)

    wanted = size_label.strip().casefold()
    for size in color.sizes:
        if size.label.strip().casefold() == wanted:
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
            )

    available = ", ".join(size.label for size in color.sizes) or "(none)"
    raise ZaraSizeNotFound(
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
    """Parse a Zara URL, fetch the product and select the requested size."""

    ref = parse_product_url(url)
    product = fetch_product(
        ref,
        session,
        timeout=timeout,
        min_interval=min_interval,
        browser=browser,
    )
    return select_size(product, size_label, color_hint)
