"""A `200 OK` is not proof a page exists.

Discovered live on 2026-09-10 while re-verifying every seed in
``config/payers.yaml``:

* ``alignmenthealthplan.com`` serves **HTTP 200 with full site chrome** for
  missing URLs, with the body text "The page you requested was not found."
  Both of Alignment's configured seeds are dead and both pass a
  status-code-only liveness check.
* ``ambetterhealth.com`` does the same, with "we can't seem to find the page".
* ``molinahealthcare.com`` renders a branded "Oops! The web page address you
  are looking for may have moved" page -- which is how two extrapolated
  Molina state pages (FL, NY) were caught as non-existent rather than
  silently added as seeds.
* Worst of the set: ``brighthealthplan.com/member-resources`` returns 200 and
  serves cheerful new-member onboarding copy for a company that **shut down
  all health plan operations on 2024-12-31**. Nothing about the response says
  so.

This matters beyond tidiness. A soft-404 that is treated as a live page gets
crawled, its links get scored, and the run spends real budget on it -- and if
a candidate document is ever verified off such a page, the pipeline records a
confidently wrong URL. The existing bot-wall detector already handles the
mirror image of this problem (a challenge page served as ``200 OK``); this is
the same class of lie told by a CMS payer's own CDN.

The detector is a pure function over ``(status, url, body)`` so it can be
tested against captured markup with no network, and it is deliberately
conservative: it fires only on phrasing that is unambiguous in a page's
*visible* text, because a real formulary index page can easily contain the
word "error" or a "page not found" string inside a script or a nav template.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

__all__ = ["SoftFour", "detect_soft_404", "looks_like_soft_404"]

#: Phrases that only appear on a not-found page. Ordered roughly by how often
#: they were actually seen. Each must be specific enough that a genuine drug
#: list would not contain it.
_PHRASES = (
    "the page you requested was not found",
    "the page you are looking for was not found",
    "the page you're looking for was not found",
    "we can't seem to find the page",
    "we cannot seem to find the page",
    "the web page address you are looking for may have moved",
    "page not found",
    "page cannot be found",
    "page could not be found",
    "we can't find that page",
    "we couldn't find that page",
    "oops! we can't find",
    "sorry, we couldn't find",
    "404 error",
    "error 404",
    "this page doesn't exist",
    "this page does not exist",
    "no longer available at this address",
)

#: Text that says the *company* is gone, not the page. A different problem
#: with the same symptom (HTTP 200), and one worth naming separately: the
#: answer is to stop sweeping the payer, not to fix a URL.
_DEFUNCT_PHRASES = (
    "no longer offering health insurance",
    "will officially shut down all health plan operations",
    "shut down all health plan operations",
    "no longer offering plans",
    "has ceased operations",
    "no longer offers health plans",
    "is winding down",
)

#: Strip anything whose contents are not visible text, so a "page not found"
#: string living in a JS error handler or a hidden template cannot trigger us.
_INVISIBLE = re.compile(
    r"<(script|style|template|noscript)\b[^>]*>.*?</\1>",
    re.I | re.S,
)
_TAGS = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")

#: A real formulary page is substantial. A not-found page is not. Used only as
#: a corroborating signal, never on its own.
_SMALL_PAGE = 24_000

#: Words that suggest this really is a drug-list page, used to veto a match:
#: if the page is large and full of formulary vocabulary, a stray phrase is
#: much more likely to be navigation furniture than a 404.
_FORMULARY_WORDS = ("formulary", "drug list", "prior authorization",
                    "step therapy", "quantity limit", "tier")


def visible_text(body: str) -> str:
    """Lowercased visible text, with markup and invisible elements removed."""
    if not body:
        return ""
    text = _INVISIBLE.sub(" ", body)
    text = _TAGS.sub(" ", text)
    return _WS.sub(" ", text).strip().lower()


@dataclass(frozen=True)
class SoftFour:
    """Why we think a 200 response is not really a page."""

    soft_404: bool = False
    defunct: bool = False
    phrase: Optional[str] = None
    #: What the caller should log. Empty when nothing was detected.
    reason: str = ""

    def __bool__(self) -> bool:
        return self.soft_404 or self.defunct


_NONE = SoftFour()


def detect_soft_404(body: str, *, status: int = 200,
                    url: Optional[str] = None) -> SoftFour:
    """Classify a fetched page as a real page, a soft 404, or a dead payer.

    Only ``2xx`` responses are examined -- a genuine ``404`` needs no help
    being recognised, and calling this on one would just relabel it.
    """
    if not (200 <= status < 300):
        return _NONE

    text = visible_text(body)
    if not text:
        return _NONE

    head = text[:_SMALL_PAGE]

    for phrase in _DEFUNCT_PHRASES:
        if phrase in head:
            where = f" at {url}" if url else ""
            return SoftFour(
                defunct=True, phrase=phrase,
                reason=(f"HTTP {status}{where} but the page says the payer no "
                        f"longer sells plans ({phrase!r}). This is a defunct "
                        f"payer, not a missing document."),
            )

    substantial = len(text) >= _SMALL_PAGE
    formulary_ish = sum(1 for w in _FORMULARY_WORDS if w in text)

    for phrase in _PHRASES:
        if phrase not in head:
            continue
        # A big page that talks like a drug list is almost certainly real, and
        # the phrase is chrome. Require the phrase to be the page's own point.
        if substantial and formulary_ish >= 2:
            continue
        where = f" at {url}" if url else ""
        return SoftFour(
            soft_404=True, phrase=phrase,
            reason=(f"HTTP {status}{where} but the body is a not-found page "
                    f"({phrase!r}). Treating as missing, not as content."),
        )

    return _NONE


def looks_like_soft_404(body: str, *, status: int = 200,
                        url: Optional[str] = None) -> bool:
    """Convenience predicate for call sites that only need the boolean."""
    return bool(detect_soft_404(body, status=status, url=url))
