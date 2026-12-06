"""Optional Playwright agent for ZIP-gated and JS-driven plan pickers.

Off by default (`settings.enable_browser`). Playwright is imported *inside*
the methods so that importing this module -- or the whole discovery package --
never requires it. When it is missing or its browsers are not installed, the
agent raises `BrowserUnavailable`, which the resolver catches so tier 4 simply
does not contribute candidates.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urljoin, urlparse

from ..config import Settings, get_settings
from ..models import Candidate

ZIP_SELECTORS: Sequence[str] = (
    "input[name*='zip' i]", "input[id*='zip' i]", "input[placeholder*='zip' i]",
    "input[aria-label*='zip' i]", "input[name*='postal' i]",
    "input[data-testid*='zip' i]",
)
SUBMIT_SELECTORS: Sequence[str] = (
    "button[type='submit']", "input[type='submit']",
    "button:has-text('Continue')", "button:has-text('Search')",
    "button:has-text('Go')", "button:has-text('Submit')",
    "button:has-text('Find plans')", "a:has-text('Continue')",
)
DOC_LINK_RE = re.compile(r"\.(pdf|xlsx|xls|csv)(\?|#|$)", re.I)
FORMULARY_TEXT_RE = re.compile(
    r"formular|drug list|druglist|drug guide|prescription drug|pdl|"
    r"covered drugs|medication list|pharmacy", re.I)

ACCEPT_SELECTORS: Sequence[str] = (
    "button:has-text('Accept')", "button:has-text('I agree')",
    "button:has-text('Continue')", "#onetrust-accept-btn-handler",
)


class BrowserUnavailable(RuntimeError):
    """Playwright (or its browser binaries) are not installed/usable."""


class BrowserAgent:
    """Drives a headless page far enough to reveal formulary links."""

    def __init__(self, settings: Optional[Settings] = None,
                 headless: bool = True, timeout_ms: int = 20000,
                 max_clicks: int = 8):
        self.s = settings or get_settings()
        self.headless = headless
        self.timeout_ms = timeout_ms
        self.max_clicks = max_clicks

    # -- lazy import ---------------------------------------------------------
    @staticmethod
    def _sync_playwright():
        try:
            from playwright.sync_api import sync_playwright  # noqa: WPS433
        except Exception as exc:  # ImportError, or a broken install
            raise BrowserUnavailable(
                "playwright is not installed; `pip install playwright && "
                f"playwright install chromium` ({type(exc).__name__}: {exc})") from exc
        return sync_playwright

    @classmethod
    def available(cls) -> bool:
        try:
            cls._sync_playwright()
        except BrowserUnavailable:
            return False
        return True

    # -- main ----------------------------------------------------------------
    def find_formulary_links(self, url: str, zip_code: Optional[str] = None,
                             plan_hint: Optional[str] = None,
                             max_pages: int = 4) -> List[Candidate]:
        sync_playwright = self._sync_playwright()
        found: Dict[str, Candidate] = {}
        network_pdfs: List[str] = []

        def offer(link: str, text: str, prior: float, note: str) -> None:
            if not link:
                return
            link = urljoin(url, link)
            if not link.lower().startswith(("http://", "https://")):
                return
            existing = found.get(link)
            if existing and existing.prior >= prior:
                return
            found[link] = Candidate(
                url=link, method="browser_agent", anchor_text=(text or "")[:200] or None,
                prior=prior, referrer=url, notes=note)

        try:
            with sync_playwright() as pw:
                try:
                    browser = pw.chromium.launch(headless=self.headless)
                except Exception as exc:
                    raise BrowserUnavailable(
                        f"could not launch chromium: {type(exc).__name__}: {exc}") from exc
                try:
                    context = browser.new_context(
                        user_agent=self.s.user_agent,
                        accept_downloads=False,
                        viewport={"width": 1440, "height": 1000})
                    page = context.new_page()
                    page.set_default_timeout(self.timeout_ms)

                    def on_response(response):
                        try:
                            rurl = response.url
                            ctype = (response.headers or {}).get("content-type", "")
                        except Exception:
                            return
                        if DOC_LINK_RE.search(rurl) or "pdf" in (ctype or "").lower():
                            network_pdfs.append(rurl)

                    page.on("response", on_response)
                    page.goto(url, wait_until="domcontentloaded")
                    self._dismiss_banners(page)

                    if zip_code:
                        self._fill_zip(page, zip_code)

                    self._harvest(page, offer, "initial")

                    # Click plan/pharmacy links that look like they lead onward.
                    visited = 0
                    for target in self._clickable_targets(page, plan_hint):
                        if visited >= min(self.max_clicks, max_pages * 3):
                            break
                        visited += 1
                        try:
                            target.click(timeout=self.timeout_ms // 2)
                            page.wait_for_load_state("domcontentloaded",
                                                     timeout=self.timeout_ms)
                            self._harvest(page, offer, "after-click")
                        except Exception:
                            continue

                    for rurl in network_pdfs:
                        offer(rurl, "", 0.55, "observed in network responses")
                finally:
                    try:
                        browser.close()
                    except Exception:
                        pass
        except BrowserUnavailable:
            raise
        except Exception as exc:
            raise BrowserUnavailable(
                f"browser session failed: {type(exc).__name__}: {exc}") from exc

        return sorted(found.values(), key=lambda c: -c.prior)

    # -- steps ---------------------------------------------------------------
    def _dismiss_banners(self, page) -> None:
        for sel in ACCEPT_SELECTORS:
            try:
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible():
                    loc.click(timeout=2500)
                    break
            except Exception:
                continue

    def _fill_zip(self, page, zip_code: str) -> None:
        for sel in ZIP_SELECTORS:
            try:
                loc = page.locator(sel).first
                if not loc.count():
                    continue
                loc.fill(zip_code, timeout=4000)
                for submit in SUBMIT_SELECTORS:
                    try:
                        btn = page.locator(submit).first
                        if btn.count() and btn.is_visible():
                            btn.click(timeout=4000)
                            break
                    except Exception:
                        continue
                else:
                    loc.press("Enter")
                page.wait_for_load_state("networkidle", timeout=self.timeout_ms)
                return
            except Exception:
                continue

    def _harvest(self, page, offer, note: str) -> None:
        try:
            rows = page.eval_on_selector_all(
                "a, [data-href], [data-url], [download]",
                """els => els.map(e => ({
                    href: e.getAttribute('href') || e.getAttribute('data-href')
                          || e.getAttribute('data-url') || '',
                    text: (e.innerText || e.getAttribute('aria-label') || '').trim()
                }))""")
        except Exception:
            rows = []
        for row in rows or []:
            href, text = (row.get("href") or "").strip(), row.get("text") or ""
            if not href or href.lower().startswith(("javascript:", "mailto:", "tel:", "#")):
                continue
            is_doc = bool(DOC_LINK_RE.search(href))
            says_formulary = bool(FORMULARY_TEXT_RE.search(f"{href} {text}"))
            if not (is_doc or says_formulary):
                continue
            prior = 0.5 + (0.3 if is_doc else 0.0) + (0.15 if says_formulary else 0.0)
            offer(href, text, min(0.95, prior), f"{note} link")

    def _clickable_targets(self, page, plan_hint: Optional[str]):
        selectors = []
        if plan_hint:
            safe = plan_hint.replace("'", " ")[:40]
            selectors.append(f"a:has-text('{safe}')")
        selectors += [
            "a:has-text('Drug list')", "a:has-text('Formulary')",
            "a:has-text('Prescription drug')", "a:has-text('Pharmacy')",
            "a:has-text('Plan documents')", "button:has-text('Drug list')",
        ]
        out = []
        for sel in selectors:
            try:
                loc = page.locator(sel)
                for i in range(min(loc.count(), 3)):
                    out.append(loc.nth(i))
            except Exception:
                continue
        return out


def browser_candidates(url: str, zip_code: Optional[str] = None,
                       plan_hint: Optional[str] = None,
                       settings: Optional[Settings] = None) -> List[Candidate]:
    """Convenience wrapper; propagates BrowserUnavailable to the caller."""
    return BrowserAgent(settings=settings).find_formulary_links(
        url, zip_code=zip_code, plan_hint=plan_hint)
