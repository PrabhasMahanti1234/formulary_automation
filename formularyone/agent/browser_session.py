"""A driveable browser session with document capture.

Two things here matter beyond "open a page":

1. **Cookie-inherited downloads.** Payer PDFs sit behind the same CDN that
   rejects bare HTTP clients. `fetch_bytes()` pulls them through the browser's
   own request context, so the session's cookies, referer and UA come along and
   the download succeeds where a standalone request gets a 403.

2. **Passive document capture.** Some sites hand the PDF to a viewer or open it
   via JS rather than a plain <a href>. Every response that looks like a
   document is recorded as it flies past, so the agent finds those too.
"""
from __future__ import annotations

import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from ..botwall import BotWall, detect_snapshot
from ..config import Settings, get_settings
from ..deadline import Deadline
from .page_state import PageSnapshot, build_snapshot

DOC_CONTENT_TYPES = ("application/pdf", "application/vnd.openxmlformats",
                     "application/vnd.ms-excel", "text/csv", "application/octet-stream")


class BrowserUnavailable(RuntimeError):
    """Playwright (or its browser binary) is not installed."""


def chromium_status() -> Tuple[bool, str]:
    """(available, message). Cheap enough to call before a long run.

    Payer drug lists are overwhelmingly JavaScript-gated, so a missing browser
    binary is not a detail to discover 200 seconds into a crawl -- it is the
    difference between finding the formulary and not.
    """
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return False, ("Playwright is not installed. Run:\n"
                       "    pip install playwright && playwright install chromium")
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            browser.close()
        return True, "chromium ready"
    except Exception as exc:  # noqa: BLE001
        text = str(exc)
        if "Executable doesn" in text or "playwright install" in text:
            return False, ("Chromium is not downloaded yet. Run:\n"
                           "    playwright install chromium")
        return False, f"Chromium could not start: {type(exc).__name__}: {text[:200]}"


def install_chromium(timeout: int = 900) -> Tuple[bool, str]:
    """Run `playwright install chromium` in this interpreter's environment."""
    import subprocess
    try:
        proc = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"],
                              capture_output=True, text=True, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode == 0:
        return True, output[-500:] or "chromium installed"
    return False, output[-800:] or f"exit code {proc.returncode}"


class Action(BaseModel):
    """One navigation step. `ref` refers to an element in the last snapshot."""
    kind: str = Field(description="click | fill | select | check | press | goto | "
                                  "wait | scroll | done | give_up")
    ref: Optional[int] = None
    selector: Optional[str] = None
    value: Optional[str] = None
    reason: str = ""
    # URL of the child frame the target lives in (None = top document). Kept
    # on the action, not just the element, so a recorded recipe can replay a
    # step inside an embedded plan finder.
    frame: Optional[str] = None

    def render(self, context: Dict[str, str]) -> "Action":
        """Substitute {zip}/{year}/... so a recorded step replays for new input."""
        if not self.value:
            return self
        value = self.value
        for key, val in (context or {}).items():
            value = value.replace("{" + key + "}", str(val))
        return self.model_copy(update={"value": value})

    def describe(self) -> str:
        bits = [self.kind]
        if self.ref is not None:
            bits.append(f"ref={self.ref}")
        if self.selector:
            bits.append(f"sel={self.selector[:60]}")
        if self.value:
            bits.append(f"value={self.value[:40]!r}")
        return " ".join(bits)


@dataclass
class CapturedDoc:
    url: str
    content_type: str
    status: int
    size: Optional[int] = None

    def looks_like_document(self) -> bool:
        low = self.url.lower()
        if any(low.endswith(ext) or ext + "?" in low for ext in (".pdf", ".xlsx", ".csv")):
            return True
        return any(ct in (self.content_type or "").lower() for ct in DOC_CONTENT_TYPES)


class BrowserSession:
    """Thin, synchronous Playwright wrapper. Use as a context manager."""

    def __init__(self, settings: Optional[Settings] = None, headless: bool = True,
                 timeout_ms: Optional[int] = None, downloads_dir: Optional[Path] = None,
                 user_agent: Optional[str] = None,
                 deadline: Optional[Deadline] = None):
        self.s = settings or get_settings()
        self.headless = headless
        # Settings-driven rather than a 30s literal: one dead URL used to cost
        # 30s x 3 attempts, which is a fifth of a whole run for a page that
        # was never going to load.
        self.timeout_ms = int(timeout_ms if timeout_ms is not None
                              else getattr(self.s, "browser_timeout_ms", 20000))
        # The run's wall clock. Every blocking wait below asks it how long it
        # may take, so no single navigation can outlive the run that owns it.
        self.deadline = deadline or Deadline(None, name="browser")
        # Every challenge page this session ran into, so the caller can report
        # BLOCKED instead of the misleading "no document found".
        self.botwalls: List[BotWall] = []
        self.downloads_dir = Path(downloads_dir or (Path(self.s.data_dir) / "browser_downloads"))
        self.downloads_dir.mkdir(parents=True, exist_ok=True)
        self.user_agent = user_agent or self.s.user_agent
        self._pw = None
        self._browser = None
        self._context = None
        self.page = None
        self.captured: List[CapturedDoc] = []
        self.action_log: List[Action] = []

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> "BrowserSession":
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:  # noqa: BLE001
            raise BrowserUnavailable(
                "Playwright is not installed. Run: pip install playwright && "
                "playwright install chromium") from exc
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(headless=self.headless)
        except Exception as exc:  # noqa: BLE001
            self._pw.stop()
            raise BrowserUnavailable(
                "Chromium could not start. Run: playwright install chromium "
                f"({type(exc).__name__}: {exc})") from exc
        self._context = self._browser.new_context(
            user_agent=self.user_agent,
            accept_downloads=True,
            viewport={"width": 1440, "height": 900},
            locale="en-US",
        )
        self._context.set_default_timeout(self.timeout_ms)
        self.page = self._context.new_page()
        self._watch(self.page)
        return self

    def _watch(self, page: Any) -> None:
        """Hook a page's responses, downloads and JS dialogs.

        A JS ``alert()``/``confirm()`` blocks every later Playwright call on
        the page until someone answers it, so a site that pops one ("You are
        leaving our website") used to freeze the agent until the step timed
        out. Dialogs are dismissed (the cautious answer). A click that starts
        a *download* instead of a navigation is recorded as a captured
        document, since that is exactly what a formulary link often is.
        """
        try:
            page.on("response", self._on_response)
        except Exception:  # noqa: BLE001
            pass
        try:
            page.on("dialog", lambda dialog: _safe(dialog.dismiss))
        except Exception:  # noqa: BLE001
            pass
        try:
            page.on("download", self._on_download)
        except Exception:  # noqa: BLE001
            pass

    def _on_download(self, download: Any) -> None:
        try:
            url = download.url
            name = (download.suggested_filename or "").lower()
            ctype = "application/pdf" if name.endswith(".pdf") else "application/octet-stream"
            if not any(d.url == url for d in self.captured):
                self.captured.append(CapturedDoc(url=url, content_type=ctype, status=200))
        except Exception:  # noqa: BLE001
            pass

    def _on_response(self, response: Any) -> None:
        try:
            ctype = (response.headers or {}).get("content-type", "")
            doc = CapturedDoc(url=response.url, content_type=ctype,
                              status=response.status)
            if doc.looks_like_document():
                if not any(d.url == doc.url for d in self.captured):
                    self.captured.append(doc)
        except Exception:
            pass

    def close(self) -> None:
        for closer in (self._context, self._browser):
            try:
                if closer:
                    closer.close()
            except Exception:
                pass
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass
        self._pw = self._browser = self._context = self.page = None

    def __enter__(self) -> "BrowserSession":
        return self.start()

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- navigation ---------------------------------------------------------
    def _settle(self, extra_ms: Optional[int] = None) -> None:
        """Best-effort wait for the page to stop changing.

        The `networkidle` wait used to be given 6 seconds. On a payer site it
        essentially never fires -- analytics, chat widgets and ad beacons keep
        the network busy indefinitely -- so that 6s was not a timeout, it was
        a fixed cost paid on every one of the ~30 page loads in a run. Capping
        it at `settle_idle_ms` (1.5s by default) keeps the benefit for sites
        that do go quiet and stops the rest from bleeding minutes.
        """
        idle_ms = int(getattr(self.s, "settle_idle_ms", 1500))
        if extra_ms is None:
            extra_ms = int(getattr(self.s, "settle_extra_ms", 250))
        try:
            self.page.wait_for_load_state(
                "domcontentloaded",
                timeout=self.deadline.ms(self.timeout_ms, floor_ms=2000))
        except Exception:
            pass
        if idle_ms > 0:
            try:
                self.page.wait_for_load_state(
                    "networkidle",
                    timeout=self.deadline.ms(idle_ms, floor_ms=300))
            except Exception:
                pass
        if extra_ms:
            try:
                self.page.wait_for_timeout(min(int(extra_ms), 2000))
            except Exception:
                pass

    def goto(self, url: str, attempts: int = 2) -> PageSnapshot:
        """Navigate, tolerating a previous failed navigation.

        When a goto fails (dead host, unsafe port, DNS), Chromium keeps loading
        its own error page in the background, and that in-flight navigation
        "interrupts" the very next goto. So a single dead URL -- a stale recipe
        or a 404 seed -- would otherwise poison every later step in the session.
        Retrying after a short settle clears it.
        """
        last: Optional[Exception] = None
        for attempt in range(max(1, attempts)):
            if self.deadline.dead:
                raise TimeoutError(f"run budget exhausted before opening {url}")
            try:
                self.page.goto(url, wait_until="domcontentloaded",
                               timeout=self.deadline.ms(self.timeout_ms,
                                                        floor_ms=3000))
                self._settle()
                snapshot = self.snapshot()
                self.note_botwall(snapshot)
                return snapshot
            except Exception as exc:  # noqa: BLE001
                last = exc
                try:
                    self.page.wait_for_timeout(300 * (attempt + 1))
                except Exception:
                    pass
        raise last if last else RuntimeError(f"could not navigate to {url}")

    def note_botwall(self, snapshot: PageSnapshot) -> Optional[BotWall]:
        """Record a challenge page if this is one, and hand it back.

        A challenge that renders is the expensive kind: nothing errored, so
        the navigator would spend its entire step budget clicking around an
        interstitial. Seeing it here turns 150 wasted seconds into an
        immediate, correctly-labelled BLOCKED.
        """
        wall = detect_snapshot(snapshot)
        if wall and not any(w.vendor == wall.vendor for w in self.botwalls):
            self.botwalls.append(wall)
        return wall

    @property
    def blocked(self) -> bool:
        return any(w.solid for w in self.botwalls)

    def snapshot(self) -> PageSnapshot:
        return build_snapshot(self.page)

    def act(self, action: Action, snapshot: Optional[PageSnapshot] = None) -> PageSnapshot:
        """Execute one action and return the resulting snapshot.

        Raises ValueError for an unusable action so the caller (the navigator)
        can feed the message back to the model and let it try something else.
        """
        selector = action.selector
        element = None
        if action.ref is not None and snapshot is not None:
            element = snapshot.by_ref(action.ref)
            if element is None:
                raise ValueError(f"no element with ref={action.ref} on this page")
            selector = selector or element.selector

        kind = (action.kind or "").lower()
        if kind == "goto":
            if not action.value:
                raise ValueError("goto needs a URL in `value`")
            return self.goto(action.value)

        if kind in ("done", "give_up"):
            return snapshot or self.snapshot()

        if kind == "wait":
            self.page.wait_for_timeout(int(action.value or 1200))
            self._settle(0)
            return self.snapshot()

        if kind == "scroll":
            self.page.mouse.wheel(0, int(action.value or 1200))
            self.page.wait_for_timeout(250)
            return self.snapshot()

        if not selector:
            raise ValueError(f"action '{kind}' needs a ref or selector")
        frame_url = (element.frame if element is not None else None) or action.frame
        scope = self._frame_scope(frame_url)
        locator = scope.locator(selector).first

        if kind == "click":
            # A click may open a new tab (common for PDF links) or a download.
            try:
                locator.scroll_into_view_if_needed(timeout=4000)
            except Exception:
                pass
            before = len(self._context.pages)
            self._click(locator)
            self._settle()
            if len(self._context.pages) > before:  # follow a popup
                self.page = self._context.pages[-1]
                self._watch(self.page)
                self._settle()
        elif kind == "fill":
            locator.fill(action.value or "", timeout=self.timeout_ms)
        elif kind == "select":
            value = action.value or ""
            proxied = bool(getattr(element, "proxied", False))
            quick = min(self.timeout_ms, 4000) if proxied else self.timeout_ms
            try:
                locator.select_option(label=value, timeout=quick)
            except Exception:
                try:
                    locator.select_option(value=value, timeout=quick)
                except Exception:
                    try:
                        locator.select_option(index=_index_of_option(element, value),
                                              timeout=quick)
                    except Exception:
                        # A native select hidden behind Select2/Chosen fails
                        # Playwright's visibility check. Set it the way the
                        # widget itself does: choose the option, fire
                        # input/change, and let jQuery know if it is there
                        # (Select2 listens through jQuery, not the DOM event).
                        if not _js_select(locator, value):
                            raise
            self._settle(200)
        elif kind == "check":
            locator.check(timeout=self.timeout_ms)
            self._settle(200)
        elif kind == "press":
            locator.press(action.value or "Enter", timeout=self.timeout_ms)
            self._settle()
        else:
            raise ValueError(f"unsupported action kind: {action.kind!r}")

        self.action_log.append(action)
        return self.snapshot()

    # -- helpers --------------------------------------------------------------
    def _frame_scope(self, frame_url: Optional[str]) -> Any:
        """The page, or the child frame an element was read from."""
        if not frame_url:
            return self.page
        try:
            frames = [f for f in self.page.frames if f is not self.page.main_frame]
        except Exception:  # noqa: BLE001
            return self.page
        for frame in frames:
            if (frame.url or "") == frame_url:
                return frame
        base = frame_url.split("?")[0].split("#")[0]
        for frame in frames:
            if (frame.url or "").split("?")[0].split("#")[0] == base:
                return frame
        return self.page

    def _click(self, locator: Any) -> None:
        """Click; if something is sitting on top of the target, work around it.

        Sticky headers, chat launchers and cookie bars routinely intercept the
        pointer ("element ... intercepts pointer events"), which used to fail
        the step outright. Escape closes most overlays; failing that, the
        element is clicked through the DOM, which is what a keyboard user's
        Enter does anyway.
        """
        try:
            locator.click(timeout=self.timeout_ms)
            return
        except Exception as exc:  # noqa: BLE001
            text = str(exc)
            if not any(sig in text for sig in ("intercepts pointer", "not visible",
                                                "outside of the viewport",
                                                "Timeout", "not stable")):
                raise
            first = exc
        try:
            self.page.keyboard.press("Escape")
            locator.click(timeout=min(self.timeout_ms, 3000))
            return
        except Exception:  # noqa: BLE001
            pass
        try:
            locator.evaluate("el => el.click()")
            return
        except Exception:  # noqa: BLE001
            raise first

    # -- document retrieval -------------------------------------------------
    def fetch_bytes(self, url: str, max_bytes: Optional[int] = None) -> Optional[bytes]:
        """Download through the browser context so cookies/UA come along."""
        try:
            # Documents are large and slow; give them more than a page load
            # but never more than the run has left.
            resp = self._context.request.get(
                url, timeout=self.deadline.ms(max(self.timeout_ms, 45000),
                                              floor_ms=5000))
            if resp.status >= 400:
                return None
            body = resp.body()
            if max_bytes and len(body) > max_bytes:
                return body[:max_bytes]
            return body
        except Exception:
            return None

    def save_document(self, url: str, dest_dir: Optional[Path] = None) -> Optional[Path]:
        body = self.fetch_bytes(url)
        if not body:
            return None
        dest_dir = Path(dest_dir or self.downloads_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        import hashlib
        digest = hashlib.sha256(body).hexdigest()
        suffix = ".pdf" if body[:5] == b"%PDF-" else Path(url.split("?")[0]).suffix or ".bin"
        path = dest_dir / f"{digest[:16]}{suffix}"
        if not path.exists():
            path.write_bytes(body)
        return path

    def captured_documents(self) -> List[CapturedDoc]:
        return [d for d in self.captured if d.looks_like_document()]


def _index_of_option(element: Any, value: str) -> int:
    options = getattr(element, "options", None) or []
    low = (value or "").strip().lower()
    for i, opt in enumerate(options):
        if low and low in (opt or "").strip().lower():
            return i
    return 0


def _safe(fn: Any) -> None:
    try:
        fn()
    except Exception:  # noqa: BLE001
        pass


_JS_SELECT = r"""
(el, wanted) => {
  const norm = (t) => (t || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const w = norm(wanted);
  let idx = -1;
  const opts = Array.from(el.options || []);
  idx = opts.findIndex(o => norm(o.textContent) === w || norm(o.value) === w);
  if (idx < 0) idx = opts.findIndex(o => norm(o.textContent).includes(w));
  if (idx < 0) return false;
  el.selectedIndex = idx;
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  try { if (window.jQuery) window.jQuery(el).val(opts[idx].value).trigger('change'); } catch (e) {}
  return true;
}
"""


def _js_select(locator: Any, value: str) -> bool:
    try:
        return bool(locator.evaluate(_JS_SELECT, value))
    except Exception:  # noqa: BLE001
        return False
