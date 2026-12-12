"""Bershka product-page client for the restock Telegram bot.

Bershka is a Nuxt application. The product detail page keeps the data the
checker needs in its Pinia state, not in parseable JSON inside the HTML::

    window.__NUXT__.pinia.productDetail.currentProduct
    window.__NUXT__.pinia.productDetail.selectedColorId
    window.__NUXT__.pinia.info.current.details.locale.currencyCode
    window.__NUXT__.pinia.configuration.base

In production ``window.__NUXT__`` is a Nuxt IIFE, so it must be read with a
real browser through ``page.evaluate``. This client therefore requires the
optional browser adapter (anything exposing
``evaluate(url, expression, *, wait_for=None, timeout_seconds=None)``, such
as ``playwright_browser.PlaywrightBrowser``). There is no HTML fallback: a
missing browser raises :class:`BershkaBrowserUnavailable`.

Legacy ``...-l<digits>`` product/look URLs are resolved with one
``requests.get(..., allow_redirects=False)`` to find the canonical
``...-c<variant>p<digits>.html`` redirect. The browser is never asked to
follow that redirect (it usually ends in a 403).

The client never invents stock. Only the documented Pinia stock values are
mapped to the public status strings; anything unrecognised stays
``"unknown"``. ``isBuyable`` is deliberately not used as stock.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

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
# Public alias so callers can reuse the same user agent for the browser.
USER_AGENT = _USER_AGENT
_HTML_ACCEPT = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,"
    "image/avif,image/webp,*/*;q=0.8"
)

# ``-c0p229089083.html``, ``-c1p229089083.html`` and the longer
# ``-c1010553064p202226942.html`` are all the same modern product format.
_MODERN_PRODUCT_RE = re.compile(r"-c\d+p(\d+)\.html", re.IGNORECASE)
# Legacy product/look links: ``-l03111260810`` or ``-l03111260810.html``.
_LEGACY_PRODUCT_RE = re.compile(r"-l(\d+)(?:\.html)?$", re.IGNORECASE)
_TWO_LETTER_RE = re.compile(r"^[a-z]{2}$")
_NUMERIC_RE = re.compile(r"^\d+$")

# JavaScript run in the browser. It reads the Nuxt/Pinia state and also
# returns the title/body so a blocked or missing page can be classified
# without a second round trip.
_EVALUATE_EXPRESSION = """
() => {
  try {
    const nuxt = window.__NUXT__ || {};
    const pinia = nuxt.pinia || {};
    const productDetail = pinia.productDetail || {};
    const info = pinia.info || {};
    const current = info.current || {};
    const details = current.details || {};
    const locale = details.locale || {};
    const configuration = pinia.configuration || {};
    const product = productDetail.currentProduct;
    return {
      currentProduct: product
        ? JSON.parse(JSON.stringify(product))
        : null,
      selectedColorId: productDetail.selectedColorId ?? null,
      currencyCode: locale.currencyCode || null,
      base: configuration.base
        ? JSON.parse(JSON.stringify(configuration.base))
        : null,
      title: document.title || null,
      body: ((document.body && document.body.innerText) || "").slice(0, 4000)
    };
  } catch (error) {
    return {
      currentProduct: null,
      selectedColorId: null,
      currencyCode: null,
      base: null,
      title: document.title || null,
      body: "evaluate_error: " + String(error)
    };
  }
}
"""

_WAIT_FOR_PRODUCT = (
    "() => Boolean(window.__NUXT__ && window.__NUXT__.pinia && "
    "window.__NUXT__.pinia.productDetail && "
    "window.__NUXT__.pinia.productDetail.currentProduct && "
    "window.__NUXT__.pinia.productDetail.currentProduct.id)"
)

# Module-level timestamp shared by every fetch in the process. min_interval is
# applied between consecutive network/browser operations, never before the
# first one.
_last_fetch_at: float | None = None

class BershkaError(Exception):
    """Base class for all typed Bershka failures.

    ``kind`` is a stable machine-readable category. ``retry_after`` is set
    when Bershka supplied a usable ``Retry-After`` value.
    """

    def __init__(
        self,
        message: str,
        *,
        kind: str = "bershka_error",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.retry_after = retry_after

    def __str__(self) -> str:
        return self.message


class BershkaBlocked(BershkaError):
    """Bershka (or its edge protection) is blocking the request."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "blocked",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class BershkaRateLimited(BershkaError):
    """Bershka answered HTTP 429 or explicitly rate-limited the request."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "rate_limited",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class BershkaSchemaChanged(BershkaError):
    """The Nuxt/Pinia payload no longer matches the known schema."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "schema_changed",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class BershkaNotFound(BershkaError):
    """The Bershka product page does not exist."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "not_found",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class BershkaSizeNotFound(BershkaError):
    """The requested size label is not present for the selected color."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "size_not_found",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class BershkaColorNotFound(BershkaError):
    """The requested color is not present in the product payload."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "color_not_found",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class BershkaAmbiguousColor(BershkaError):
    """More than one color is available and nothing disambiguates them."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "ambiguous_color",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class BershkaBrowserUnavailable(BershkaError):
    """The browser backend is missing; Bershka cannot be fetched without it."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "browser_unavailable",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class BershkaBrowserError(BershkaError):
    """The browser backend failed while loading the product page."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "browser_error",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message, kind=kind, retry_after=retry_after)


class BrowserEvaluator(Protocol):
    """Minimal interface implemented by ``playwright_browser.PlaywrightBrowser``."""

    def evaluate(
        self,
        url: str,
        expression: str,
        *,
        wait_for: str | None = None,
        timeout_seconds: float | None = None,
    ) -> Any:
        """Load ``url`` and return the JavaScript expression result."""


@dataclass(frozen=True)
class ProductRef:
    """Parsed identity of a Bershka product URL."""

    original_url: str
    host: str
    store: str
    product_id: str
    slug: str
    color_id: str | None
    legacy_l: bool


@dataclass
class SizeInfo:
    """One size of a color.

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
    selected_color_id: str | None = None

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


def _normalize_label(value: Any) -> str:
    return " ".join(str(value).split()).casefold()


# ---------------------------------------------------------------------------
# URL parsing
# ---------------------------------------------------------------------------


def is_bershka_host(host: str) -> bool:
    """Return ``True`` for ``bershka.com`` and its subdomains."""

    if not isinstance(host, str):
        return False
    candidate = host.strip().lower().rstrip(".")
    return candidate == "bershka.com" or candidate.endswith(".bershka.com")


def _canonical_url(
    scheme: str, netloc: str, path: str, color_id: str | None
) -> str:
    query = urlencode([("colorId", color_id)]) if color_id else ""
    return urlunsplit((scheme, netloc, path, query, ""))


def parse_product_url(url: str) -> ProductRef:
    """Parse a Bershka product URL without touching the network.

    Modern product URLs contain ``-c<variant>p<digits>.html`` (the variant
    segment can be longer). Legacy product/look URLs contain
    ``-l<digits>`` with or without ``.html``; they are marked with
    ``legacy_l=True`` because they must be resolved through a 301 first.

    Only a numeric ``colorId`` query parameter is kept; the hash and every
    other query parameter are dropped from the canonical URL.
    """

    if not isinstance(url, str) or not url.strip():
        raise BershkaError(
            "The Bershka product URL is empty.", kind="invalid_url"
        )
    cleaned = url.strip()
    try:
        parts = urlsplit(cleaned)
    except ValueError as exc:
        raise BershkaError(
            f"The Bershka URL is not valid: {cleaned}", kind="invalid_url"
        ) from exc

    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise BershkaError(
            f"Unsupported URL scheme {parts.scheme!r}; use http or https.",
            kind="invalid_url",
        )

    try:
        host = (parts.hostname or "").lower()
    except ValueError as exc:
        raise BershkaError(
            f"The Bershka URL has an invalid host: {cleaned}",
            kind="invalid_url",
        ) from exc
    if not is_bershka_host(host):
        raise BershkaError(
            f"Unsupported retailer host {host or cleaned!r}; only "
            "bershka.com and its subdomains are supported.",
            kind="unsupported_retailer",
        )

    path = parts.path.rstrip("/")
    if not path:
        path = "/"
    components = [item for item in path.split("/") if item]
    filename = components[-1] if components else ""

    color_id: str | None = None
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower() != "colorid":
            continue
        candidate = value.strip()
        if _NUMERIC_RE.fullmatch(candidate):
            color_id = candidate
        break

    modern = _MODERN_PRODUCT_RE.search(filename)
    if modern is not None:
        slug = filename[: modern.start()].strip("-")
        return ProductRef(
            original_url=_canonical_url(
                scheme, parts.netloc, path, color_id
            ),
            host=host,
            store=_store(components),
            product_id=modern.group(1),
            slug=slug,
            color_id=color_id,
            legacy_l=False,
        )

    legacy = _LEGACY_PRODUCT_RE.search(filename)
    if legacy is not None:
        slug = filename[: legacy.start()].strip("-")
        return ProductRef(
            original_url=_canonical_url(
                scheme, parts.netloc, path, color_id
            ),
            host=host,
            store=_store(components),
            product_id=legacy.group(1),
            slug=slug,
            color_id=color_id,
            legacy_l=True,
        )

    raise BershkaError(
        "The link does not point to a Bershka product detail page: its last "
        f"path component {filename!r} does not match "
        "-c<variant>p<digits>.html or -l<digits>.",
        kind="not_a_product",
    )


def _store(components: list[str]) -> str:
    if components and _TWO_LETTER_RE.fullmatch(components[0].lower()):
        return components[0].lower()
    return ""


# ---------------------------------------------------------------------------
# Stock decoding
# ---------------------------------------------------------------------------


def _map_stock(value: Any) -> tuple[str, bool] | None:
    """Map a Pinia/visibility stock value to ``(status, low_stock)``.

    Returns ``None`` for values that are not recognised so the caller can try
    the next source (for example ``types[].skus[].visibilityValue``).
    """

    text = _as_str(value)
    if text is None:
        return None
    key = (
        text.strip()
        .lower()
        .replace("_", "")
        .replace("-", "")
        .replace(" ", "")
    )
    if not key:
        return None
    if key in {"instock", "show", "available", "limitedavailability"}:
        return IN_STOCK, False
    if key in {"lowonstock", "lowstock", "runningout"}:
        return IN_STOCK, True
    if key in {"comingsoon", "backsoon"}:
        return COMING_SOON, False
    if key in {"outofstock", "soldout", "unavailable", "notavailable"}:
        return OUT_OF_STOCK, False
    if key in {"notfound", "discontinued"}:
        return NOT_FOUND, False
    if key == "unknown":
        return UNKNOWN, False
    return None


def _status_rank(status: str, low_stock: bool) -> int:
    if status == IN_STOCK:
        return 5 if not low_stock else 4
    if status == COMING_SOON:
        return 3
    if status == OUT_OF_STOCK:
        return 2
    if status == NOT_FOUND:
        return 1
    return 0


def _size_types(size: dict[str, Any]) -> list[dict[str, Any]]:
    raw = size.get("types")
    if isinstance(raw, list):
        return [entry for entry in raw if isinstance(entry, dict)]
    if isinstance(raw, dict):
        return [raw]
    return []


def _first_sku(size: dict[str, Any]) -> str | None:
    for entry in _size_types(size):
        sku = _as_str(entry.get("sku"))
        if sku and sku.strip():
            return sku.strip()
        skus = entry.get("skus")
        if isinstance(skus, list):
            for item in skus:
                if not isinstance(item, dict):
                    continue
                sku = _as_str(item.get("sku"))
                if sku and sku.strip():
                    return sku.strip()
    sku = _as_str(size.get("sku"))
    if sku and sku.strip():
        return sku.strip()
    return None


def _visibility_candidate(
    size: dict[str, Any],
) -> tuple[str, bool, str | None] | None:
    """Pick the best stock value from ``types[].skus[].visibilityValue``."""

    best: tuple[str, bool, str | None] | None = None
    for entry in _size_types(size):
        candidates: list[tuple[str, bool, str | None]] = []
        skus = entry.get("skus")
        if isinstance(skus, list):
            for item in skus:
                if not isinstance(item, dict):
                    continue
                mapped = _map_stock(item.get("visibilityValue"))
                if mapped is None:
                    continue
                sku = _as_str(item.get("sku"))
                candidates.append(
                    (mapped[0], mapped[1], sku.strip() if sku else None)
                )
        if not candidates:
            mapped = _map_stock(entry.get("stock"))
            if mapped is not None:
                sku = _as_str(entry.get("sku"))
                candidates.append(
                    (mapped[0], mapped[1], sku.strip() if sku else None)
                )
        for candidate in candidates:
            if best is None or _status_rank(
                candidate[0], candidate[1]
            ) > _status_rank(best[0], best[1]):
                best = candidate
    return best


def _size_stock(size: dict[str, Any]) -> tuple[str, bool, str | None]:
    """Resolve one size entry to ``(status, low_stock, sku)``.

    The Pinia ``stock`` value wins when it is recognised. Only when it is
    missing/unrecognised does the client inspect
    ``types[].skus[].visibilityValue``.
    """

    sku = _first_sku(size)
    mapped = _map_stock(size.get("stock"))
    if mapped is not None:
        status, low_stock = mapped
        if status == IN_STOCK and _as_bool(size.get("isLowStock")):
            low_stock = True
        return status, low_stock, sku

    fallback = _visibility_candidate(size)
    if fallback is not None:
        status, low_stock, visibility_sku = fallback
        if status == IN_STOCK and _as_bool(size.get("isLowStock")):
            low_stock = True
        return status, low_stock, visibility_sku or sku

    return UNKNOWN, False, sku


def _price_from(
    value: Any, currency: str | None
) -> tuple[float, str | None] | None:
    if not isinstance(value, dict):
        return None
    amount = _as_float(value.get("minPrice"))
    if amount is None:
        return None
    return round(amount / 100.0, 2), currency


def _color_image(color: dict[str, Any]) -> str | None:
    for key in (
        "imageUrl",
        "image",
        "mainImage",
        "image_url",
        "thumbnail",
    ):
        raw = color.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _decode_sizes(
    color: dict[str, Any],
    fallback_price: tuple[float, str | None] | None,
    currency: str | None,
) -> list[SizeInfo]:
    raw_sizes = color.get("sizes")
    if raw_sizes is None:
        return []
    if not isinstance(raw_sizes, list):
        raise BershkaSchemaChanged(
            "The Bershka color 'sizes' is not a list.",
            kind="schema_changed",
        )

    grouped: dict[str, SizeInfo] = {}
    order: list[str] = []

    for index, size in enumerate(raw_sizes):
        if not isinstance(size, dict):
            raise BershkaSchemaChanged(
                f"Bershka size entry {index} is not a JSON object.",
                kind="schema_changed",
            )
        label = _clean_text(size.get("name"))
        if not label:
            raise BershkaSchemaChanged(
                f"Bershka size entry {index} has no name.",
                kind="schema_changed",
            )

        status, low_stock, sku = _size_stock(size)
        price = _price_from(size.get("price"), currency)
        if price is None:
            price = fallback_price
        price_amount = price[0] if price is not None else None
        price_currency = price[1] if price is not None else None

        key = _normalize_label(label)
        existing = grouped.get(key)
        if existing is None:
            grouped[key] = SizeInfo(
                label=label,
                sku=sku or label,
                status=status,
                price_amount=price_amount,
                price_currency=price_currency,
                quantity=None,
                low_stock=low_stock,
            )
            order.append(key)
            continue

        # Duplicate labels are merged: in_stock beats low/coming/out/unknown,
        # and a plain in_stock also clears the low-stock flag.
        if _status_rank(status, low_stock) > _status_rank(
            existing.status, existing.low_stock
        ):
            existing.status = status
            existing.low_stock = low_stock
            if sku:
                existing.sku = sku
        if existing.price_amount is None and price_amount is not None:
            existing.price_amount = price_amount
            existing.price_currency = price_currency
        if (
            (not existing.sku or existing.sku == existing.label)
            and sku
        ):
            existing.sku = sku

    return [grouped[key] for key in order]


def _decode_colors(
    product: dict[str, Any], currency: str | None
) -> list[ColorInfo]:
    raw_colors = product.get("colors")
    if raw_colors is None:
        raw_colors = []
    if not isinstance(raw_colors, list):
        raise BershkaSchemaChanged(
            "The Bershka product 'colors' is not a list.",
            kind="schema_changed",
        )

    fallback_price = _price_from(product.get("price"), currency)
    colors_by_id: dict[str, ColorInfo] = {}
    order: list[str] = []

    for index, color in enumerate(raw_colors):
        if not isinstance(color, dict):
            raise BershkaSchemaChanged(
                f"Bershka color entry {index} is not a JSON object.",
                kind="schema_changed",
            )
        color_id = _as_str(color.get("id"))
        if color_id is None or not color_id.strip():
            raise BershkaSchemaChanged(
                f"Bershka color entry {index} has no id.",
                kind="schema_changed",
            )
        color_id = color_id.strip()
        name = _clean_text(color.get("name")) or "Color"
        sizes = _decode_sizes(color, fallback_price, currency)

        existing = colors_by_id.get(color_id)
        if existing is None:
            existing = ColorInfo(
                color_id=color_id,
                name=name,
                sizes=[],
                image_url=_color_image(color),
            )
            colors_by_id[color_id] = existing
            order.append(color_id)
        elif existing.image_url is None:
            existing.image_url = _color_image(color)
        existing.sizes.extend(sizes)

    return [colors_by_id[color_id] for color_id in order]


def _missing_product_error(payload: dict[str, Any]) -> BershkaError:
    title = _as_str(payload.get("title")) or ""
    body = _as_str(payload.get("body")) or ""
    haystack = f"{title}\n{body}".lower()

    if (
        "access denied" in haystack
        or "permission" in haystack
        or "errors.edgesuite.net" in haystack
    ):
        return BershkaBlocked(
            "Bershka blocked the browser request (access denied/challenge "
            "page without product data).",
            kind="blocked",
        )
    if (
        "404" in haystack
        or "not found" in haystack
        or "no encontrado" in haystack
        or "no encontrada" in haystack
    ):
        return BershkaNotFound(
            "Bershka product page not found (HTTP 404 page without product "
            "data).",
            kind="not_found",
        )
    return BershkaSchemaChanged(
        "The Bershka page has no "
        "window.__NUXT__.pinia.productDetail.currentProduct payload.",
        kind="schema_changed",
    )


def _decode_payload(
    payload: Any,
    ref: ProductRef,
    *,
    strategy: str,
    fetched_at: datetime,
) -> ProductInfo:
    if not isinstance(payload, dict):
        raise BershkaSchemaChanged(
            "The browser did not return a Bershka Nuxt/Pinia payload object.",
            kind="schema_changed",
        )

    product = payload.get("currentProduct")
    if not isinstance(product, dict) or not product:
        raise _missing_product_error(payload)

    currency = _as_str(payload.get("currencyCode"))
    if currency is not None:
        currency = currency.strip() or None

    selected = payload.get("selectedColorId")
    selected_color_id = _as_str(selected)
    if selected_color_id is not None:
        selected_color_id = selected_color_id.strip() or None

    name = _clean_text(product.get("name"))
    if not name:
        name = " ".join(ref.slug.replace("-", " ").split())

    return ProductInfo(
        ref=ref,
        name=name,
        colors=_decode_colors(product, currency),
        strategy=strategy,
        fetched_at=fetched_at,
        selected_color_id=selected_color_id,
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


def _request_headers() -> dict[str, str]:
    return {
        "User-Agent": _USER_AGENT,
        "Accept": _HTML_ACCEPT,
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Upgrade-Insecure-Requests": "1",
    }


def _header(headers: Any, name: str) -> str:
    if not headers:
        return ""
    for key, value in headers.items():
        if str(key).lower() == name.lower():
            return str(value)
    return ""


def _http_error(
    status: int, headers: Any, ref: ProductRef
) -> BershkaError:
    if status == 403:
        return BershkaBlocked(
            "Bershka blocked the request with HTTP 403. Stop and back off.",
            kind="blocked",
        )
    if status == 429:
        retry_after = _retry_after(headers)
        message = "Bershka rate-limited the request with HTTP 429."
        if retry_after is not None:
            message += f" Retry after {retry_after:g} s."
        return BershkaRateLimited(
            message, kind="rate_limited", retry_after=retry_after
        )
    if status == 404:
        return BershkaNotFound(
            f"Bershka product page not found (HTTP 404): {ref.original_url}",
            kind="not_found",
        )
    if 500 <= status <= 599:
        return BershkaError(
            f"Bershka returned server error HTTP {status}.",
            kind="server_error",
            retry_after=_retry_after(headers),
        )
    return BershkaError(
        f"Bershka product page returned unexpected HTTP {status}.",
        kind="unexpected_status",
    )


def _keep_color_id(ref: ProductRef, color_id: str | None) -> ProductRef:
    """Keep the caller's colorId when a 301 Location does not carry it."""

    if not color_id or ref.color_id:
        return ref
    parts = urlsplit(ref.original_url)
    return replace(
        ref,
        color_id=color_id,
        original_url=_canonical_url(
            parts.scheme, parts.netloc, parts.path, color_id
        ),
    )


def _resolve_legacy(
    ref: ProductRef,
    session: requests.Session,
    *,
    timeout: float,
    min_interval: float,
) -> ProductRef:
    """Resolve a legacy ``-l<digits>`` URL without following the 301."""

    _pace(min_interval)
    try:
        response = session.get(
            ref.original_url,
            headers=_request_headers(),
            allow_redirects=False,
            timeout=float(timeout),
        )
    except (requests.RequestException, OSError) as exc:
        raise BershkaError(
            f"Network error while resolving the Bershka legacy URL: {exc}",
            kind="network_error",
        ) from exc

    status = int(getattr(response, "status_code", 0))
    headers = getattr(response, "headers", {}) or {}
    location = _header(headers, "location")

    if location:
        resolved = parse_product_url(urljoin(ref.original_url, location))
        return _keep_color_id(resolved, ref.color_id)
    if 200 <= status < 300:
        return ref
    raise _http_error(status, headers, ref)


def _browser_error(exc: BaseException) -> BershkaError:
    kind = getattr(exc, "kind", None)
    detail = getattr(exc, "message", None) or str(exc) or type(exc).__name__

    if kind == "blocked":
        return BershkaBlocked(
            f"Bershka blocked the browser request: {detail}",
            kind="blocked",
        )
    if kind == "browser_unavailable":
        return BershkaBrowserUnavailable(
            f"Bershka browser backend unavailable: {detail}",
            kind="browser_unavailable",
        )
    return BershkaBrowserError(
        f"Bershka browser fetch failed: {detail}",
        kind="browser_error",
    )


def fetch_product(
    ref: ProductRef,
    session: requests.Session,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    min_interval: float = DEFAULT_MIN_INTERVAL,
    browser: BrowserEvaluator | None = None,
) -> ProductInfo:
    """Fetch and decode a Bershka product.

    A browser is mandatory because the product lives in the Nuxt/Pinia
    runtime state. A legacy ``-l<digits>`` URL is first resolved with one
    non-redirecting HTTP request; the canonical ``-c...p....html`` URL is
    then rendered by the browser. ``min_interval`` is applied between
    consecutive network/browser operations in the process through a global
    timestamp, and only sleeps when the interval has not elapsed yet.
    """

    fetched_at = _utc_now()

    if ref.legacy_l:
        ref = _resolve_legacy(
            ref,
            session,
            timeout=timeout,
            min_interval=min_interval,
        )

    if browser is None:
        raise BershkaBrowserUnavailable(
            "Bershka needs the Playwright browser: its product data lives in "
            "window.__NUXT__.pinia and cannot be read from plain HTML.",
            kind="browser_unavailable",
        )

    _pace(min_interval)
    try:
        payload = browser.evaluate(
            ref.original_url,
            _EVALUATE_EXPRESSION,
            wait_for=_WAIT_FOR_PRODUCT,
            timeout_seconds=float(timeout),
        )
    except BershkaError:
        raise
    except Exception as exc:
        raise _browser_error(exc) from exc

    return _decode_payload(
        payload,
        ref,
        strategy="browser",
        fetched_at=fetched_at,
    )


# ---------------------------------------------------------------------------
# Target resolution
# ---------------------------------------------------------------------------


def _format_color_list(colors: list[ColorInfo]) -> str:
    return ", ".join(f"{color.name} ({color.color_id})" for color in colors)


def _find_color(product: ProductInfo, value: Any) -> ColorInfo | None:
    wanted = _normalize_label(value)
    if not wanted:
        return None
    for color in product.colors:
        if (
            _normalize_label(color.color_id) == wanted
            or _normalize_label(color.name) == wanted
        ):
            return color
    return None


def _choose_color(
    product: ProductInfo, color_hint: str | None
) -> ColorInfo:
    if color_hint is not None and str(color_hint).strip():
        color = _find_color(product, color_hint)
        if color is not None:
            return color
        available = _format_color_list(product.colors) or "(none)"
        raise BershkaColorNotFound(
            f"Color {color_hint!r} was not found. Available colors: "
            f"{available}.",
            kind="color_not_found",
        )

    # The URL colorId wins over the state's selectedColorId. An unknown
    # value falls through to the next source, as Bershka's own state does.
    had_selection = False
    for candidate in (product.ref.color_id, product.selected_color_id):
        if candidate is None or not str(candidate).strip():
            continue
        had_selection = True
        color = _find_color(product, candidate)
        if color is not None:
            return color

    if len(product.colors) == 1:
        return product.colors[0]

    if not product.colors:
        raise BershkaColorNotFound(
            "The product payload contains no colors, so the requested size "
            "cannot be resolved.",
            kind="color_not_found",
        )

    if had_selection:
        # A stale/invalid colorId (or selectedColorId) behaves like Bershka's
        # own page: it falls back to the first color instead of failing.
        return product.colors[0]

    raise BershkaAmbiguousColor(
        "Multiple colors are available and the URL/state does not select "
        f"one. Available colors: {_format_color_list(product.colors)}.",
        kind="ambiguous_color",
    )


def select_size(
    product: ProductInfo,
    size_label: str,
    color_hint: str | None = None,
) -> SizeResult:
    """Select one size from an already-decoded product.

    The color is chosen by ``color_hint`` (color ID or name, case-insensitive
    and space-collapsed), then the URL's ``colorId``, then the state's
    ``selected_color_id``, then the single color. Multiple colors without a
    match raise :class:`BershkaAmbiguousColor`. The size match is exact but
    case-insensitive, ignoring leading/trailing and repeated spaces.
    """

    color = _choose_color(product, color_hint)
    wanted = _normalize_label(size_label)

    for size in color.sizes:
        if _normalize_label(size.label) == wanted:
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
    raise BershkaSizeNotFound(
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
    browser: BrowserEvaluator | None = None,
) -> SizeResult:
    """Parse a Bershka URL, fetch the product and select the requested size."""

    ref = parse_product_url(url)
    product = fetch_product(
        ref,
        session,
        timeout=timeout,
        min_interval=min_interval,
        browser=browser,
    )
    return select_size(product, size_label, color_hint)
