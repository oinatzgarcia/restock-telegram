"""Optional headless Playwright Chromium backend for :mod:`zara`.

This module is the strategy ``d`` adapter used by :func:`zara.fetch_product`
when the ``requests`` strategies are blocked by Akamai or cannot find the
embedded product payload.

Playwright and ``playwright-stealth`` are imported lazily on the first
:meth:`PlaywrightBrowser.fetch_html` call. Importing this module never imports
Playwright, launches a browser or touches the network. If Playwright is
missing, the first fetch raises :class:`zara.ZaraBrowserUnavailable`.

The browser is launched once and reused for every fetch of the run, then
closed by :meth:`PlaywrightBrowser.close` (also via the context-manager API).
This adapter only renders the page and returns honest HTML; it does not solve
challenges or invent stock. A CAPTCHA/Akamai page is surfaced as
:class:`zara.ZaraBlocked`.
"""

from __future__ import annotations

import random
import threading
from typing import Any

import zara

_CHROMIUM_ARGS = (
    "--disable-blink-features=AutomationControlled",
    "--disable-dev-shm-usage",
)

# Stealth already patches navigator.webdriver, but this script keeps the
# baseline when playwright-stealth is not installed or its API changes.
_MANUAL_INIT_SCRIPT = """
(() => {
  try {
    Object.defineProperty(navigator, "webdriver", { get: () => undefined });
  } catch (error) {
    /* navigator.webdriver is not configurable in this browser build. */
  }
})();
"""

_VIEWPORT = {"width": 1440, "height": 900}
_TIMEZONE = "Europe/Madrid"
_PAYLOAD_WAIT_MS = 8000
_MIN_JITTER_MS = 1000
_MAX_JITTER_MS = 3000
_MAX_ERROR_CHARS = 300


def _short_message(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    if not text:
        return exc.__class__.__name__
    return text[:_MAX_ERROR_CHARS]


class PlaywrightBrowser:
    """Lazy, reusable headless Chromium page renderer.

    ``timeout_seconds`` applies to the initial navigation. Raising
    :class:`zara.ZaraBrowserUnavailable` means Playwright or its Chromium build
    is missing; :class:`zara.ZaraBrowserError` means the browser started but
    the page could not be loaded.
    """

    def __init__(
        self,
        *,
        headless: bool = True,
        timeout_seconds: float = 45.0,
        locale: str = "es-ES",
    ) -> None:
        self._headless = bool(headless)
        self._timeout_seconds = float(timeout_seconds)
        if self._timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be greater than zero")
        self._locale = locale
        self._lock = threading.RLock()
        self._manager: Any | None = None
        self._playwright: Any | None = None
        self._browser: Any | None = None
        self._context: Any | None = None
        self._closed = False

    # -- public API ---------------------------------------------------------

    def fetch_html(self, url: str) -> str:
        """Render ``url`` and return the final DOM HTML.

        Raises :class:`zara.ZaraBlocked` when the rendered page still looks
        like an Akamai/CAPTCHA challenge, :class:`zara.ZaraBrowserUnavailable`
        when Chromium cannot be started and :class:`zara.ZaraBrowserError` for
        navigation/timeout failures.
        """

        if not isinstance(url, str) or not url.strip():
            raise zara.ZaraBrowserError(
                "The browser fallback was asked to open an empty URL.",
                kind="browser_error",
            )

        with self._lock:
            self._ensure_started()
            context = self._context
            if context is None:
                raise zara.ZaraBrowserError(
                    "The Playwright browser is not available.",
                    kind="browser_error",
                )

            page: Any | None = None
            try:
                page = context.new_page()
                response = page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=self._timeout_ms,
                )
                try:
                    page.wait_for_function(
                        "() => Boolean(window.zara && "
                        "window.zara.viewPayload)",
                        timeout=_PAYLOAD_WAIT_MS,
                    )
                except Exception:
                    # The payload can appear later in the page lifecycle; the
                    # HTML may still contain it when read below.
                    pass
                page.wait_for_timeout(
                    random.randint(_MIN_JITTER_MS, _MAX_JITTER_MS)
                )
                html = page.content()
                status = int(getattr(response, "status", 200) or 200)
            except Exception as exc:
                raise self._navigation_error(url, exc) from exc
            finally:
                if page is not None:
                    try:
                        page.close()
                    except Exception:
                        pass

        if not isinstance(html, str) or not html.strip():
            raise zara.ZaraBrowserError(
                f"Playwright returned an empty document for {url}.",
                kind="browser_error",
            )

        # A real browser can still receive the Akamai interstitial or a
        # CAPTCHA. Surface it as a block instead of handing challenge HTML to
        # the JSON decoder, which would report a misleading schema change.
        zara.detect_block(status, html)
        return html

    def evaluate(
        self,
        url: str,
        expression: str,
        *,
        wait_for: str | None = None,
        timeout_seconds: float | None = None,
    ) -> Any:
        """Load ``url`` and return the result of a JavaScript ``expression``.

        This is the generic escape hatch used by non-Zara clients (for
        example Bershka) that need values from a page's JavaScript runtime.
        It uses the same lock, context, user agent and stealth setup as
        :meth:`fetch_html`.

        ``wait_for`` is an optional JavaScript predicate for
        ``page.wait_for_function``. A timeout while waiting is ignored: the
        expression is still evaluated so the caller can classify a block or
        a 404 page from the returned title/body. Navigation failures raise
        :class:`zara.ZaraBrowserUnavailable` / :class:`zara.ZaraBlocked` /
        :class:`zara.ZaraBrowserError` exactly like :meth:`fetch_html`.
        """

        if not isinstance(url, str) or not url.strip():
            raise zara.ZaraBrowserError(
                "The browser was asked to evaluate an empty URL.",
                kind="browser_error",
            )
        if not isinstance(expression, str) or not expression.strip():
            raise zara.ZaraBrowserError(
                "The browser was asked to evaluate an empty expression.",
                kind="browser_error",
            )

        if timeout_seconds is None:
            navigation_timeout_ms = self._timeout_ms
        else:
            try:
                seconds = float(timeout_seconds)
            except (TypeError, ValueError) as exc:
                raise zara.ZaraBrowserError(
                    "The browser evaluation timeout is not a number: "
                    f"{timeout_seconds!r}",
                    kind="browser_error",
                ) from exc
            if seconds <= 0:
                raise zara.ZaraBrowserError(
                    "The browser evaluation timeout must be greater than "
                    "zero.",
                    kind="browser_error",
                )
            navigation_timeout_ms = max(1, int(seconds * 1000))

        with self._lock:
            self._ensure_started()
            context = self._context
            if context is None:
                raise zara.ZaraBrowserError(
                    "The Playwright browser is not available.",
                    kind="browser_error",
                )

            page: Any | None = None
            try:
                page = context.new_page()
                page.goto(
                    url,
                    wait_until="domcontentloaded",
                    timeout=navigation_timeout_ms,
                )
                if wait_for:
                    try:
                        page.wait_for_function(
                            wait_for,
                            timeout=min(
                                _PAYLOAD_WAIT_MS, navigation_timeout_ms
                            ),
                        )
                    except Exception:
                        # A 404/blocked page never gets the payload. Let the
                        # caller inspect title/body instead of failing here.
                        pass
                page.wait_for_timeout(
                    random.randint(_MIN_JITTER_MS, _MAX_JITTER_MS)
                )
                result = page.evaluate(expression)
            except Exception as exc:
                raise self._navigation_error(url, exc) from exc
            finally:
                if page is not None:
                    try:
                        page.close()
                    except Exception:
                        pass

        return result

    def close(self) -> None:
        """Close the browser and Playwright; safe to call more than once."""

        with self._lock:
            if self._closed:
                return
            self._closed = True

            context, self._context = self._context, None
            browser, self._browser = self._browser, None
            manager, self._manager = self._manager, None
            self._playwright = None

            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
            if manager is not None:
                try:
                    manager.__exit__(None, None, None)
                except Exception:
                    pass

    def __enter__(self) -> "PlaywrightBrowser":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # -- internals ----------------------------------------------------------

    @property
    def _timeout_ms(self) -> int:
        return max(1, int(self._timeout_seconds * 1000))

    def _ensure_started(self) -> None:
        if self._context is not None:
            return
        if self._closed:
            raise zara.ZaraBrowserError(
                "The Playwright browser has already been closed.",
                kind="browser_error",
            )

        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise zara.ZaraBrowserUnavailable(
                "Playwright is not installed; install the 'playwright' "
                "package and its Chromium browser to enable the browser "
                "fallback.",
                kind="browser_unavailable",
            ) from exc

        manager = self._stealth_manager(sync_playwright)

        playwright = None
        browser = None
        context = None
        try:
            playwright = manager.start()
            browser = playwright.chromium.launch(
                headless=self._headless,
                args=list(_CHROMIUM_ARGS),
            )
            language = self._locale.split("-")[0] or "es"
            context = browser.new_context(
                user_agent=zara.USER_AGENT,
                locale=self._locale,
                timezone_id=_TIMEZONE,
                viewport=dict(_VIEWPORT),
                extra_http_headers={
                    "Accept-Language": (
                        f"{self._locale},{language};q=0.9,en;q=0.8"
                    ),
                },
            )
            context.add_init_script(_MANUAL_INIT_SCRIPT)
        except Exception as exc:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
            try:
                manager.__exit__(None, None, None)
            except Exception:
                pass
            raise self._start_error(exc) from exc

        self._manager = manager
        self._playwright = playwright
        self._browser = browser
        self._context = context

    def _stealth_manager(self, sync_playwright: Any) -> Any:
        """Build the Playwright manager, applying stealth when possible."""

        try:
            from playwright_stealth import Stealth
        except ImportError:
            Stealth = None  # type: ignore[assignment]

        if Stealth is not None:
            try:
                language = self._locale.split("-")[0] or "es"
                stealth = Stealth(
                    navigator_user_agent_override=zara.USER_AGENT,
                    navigator_platform_override="MacIntel",
                    navigator_languages_override=(self._locale, language),
                )
                return stealth.use_sync(sync_playwright())
            except Exception:
                # Older/newer playwright-stealth versions may not expose the
                # same constructor/use_sync API. Fall back to the manual script.
                pass

        return sync_playwright()

    @staticmethod
    def _start_error(exc: BaseException) -> zara.ZaraError:
        message = _short_message(exc)
        lowered = message.lower()
        missing_markers = (
            "executable doesn't exist",
            "browser executable",
            "please run the following command",
            "playwright install",
            "host system is missing dependencies",
            "looks like playwright was just installed",
            "no such file or directory",
        )
        if any(marker in lowered for marker in missing_markers):
            return zara.ZaraBrowserUnavailable(
                "Playwright's Chromium browser is not available: "
                f"{message}. Run 'playwright install chromium'.",
                kind="browser_unavailable",
            )
        return zara.ZaraBrowserError(
            f"Could not start the Playwright Chromium browser: {message}",
            kind="browser_error",
        )

    @staticmethod
    def _navigation_error(url: str, exc: BaseException) -> zara.ZaraError:
        message = _short_message(exc)
        lowered = message.lower()
        block_markers = (
            "captcha",
            "access denied",
            "request blocked",
            "bm-verify",
            "interstitial",
        )
        if any(marker in lowered for marker in block_markers):
            return zara.ZaraBlocked(
                f"Playwright reached a Zara block/challenge page for {url}: "
                f"{message}",
                kind="blocked",
            )
        return zara.ZaraBrowserError(
            f"Playwright failed to load {url}: {message}",
            kind="browser_error",
        )
