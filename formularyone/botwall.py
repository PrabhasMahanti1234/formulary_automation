"""Recognise a bot-mitigation challenge page for what it is.

Why this module exists
----------------------
Roughly three quarters of a 55-payer sweep timed out at the harness ceiling.
Almost none of them were *slow*: they were **blocked**, and blocked in the one
way that costs the most time. A CDN challenge is not a 403 you can bail on --
it is a 200 OK carrying a "checking your browser" interstitial that reloads
itself, holds the connection open, never reaches ``networkidle``, and so eats
every timeout budget the crawler owns before yielding nothing. The run then
gets killed and reported as "broken", which is the wrong diagnosis: the site
was found, the document exists, the door was shut.

So the fix is not a longer timeout, it is *recognising the wall in the first
response* and spending the remaining budget on a channel that can still win
(the payer API adapter, the search tier, a sibling document) instead of
re-knocking on a door that is not going to open.

Detection is deliberately signature-based and offline -- no LLM, no network
call, nothing that can itself hang. Vendors are identified from three cheap
sources, in order of trustworthiness:

1. **Response headers** -- ``cf-mitigated``, ``x-datadome``, ``server:
   akamaighost``. Hard to fake accidentally; near-zero false positives.
2. **Body markers** -- ``/cdn-cgi/challenge-platform/``,
   ``_Incapsula_Resource``, ``captcha-delivery.com``. Specific strings that
   only appear in the vendor's own interstitial.
3. **Title / phrasing** -- "Just a moment...", "Please verify you are a
   human". Weakest, so these only count as a wall when the body is also small
   enough to be an interstitial rather than a real page that happens to
   mention the phrase.

A real formulary page is thousands of elements of drug names. A challenge page
is a spinner and a script tag. ``SMALL_BODY`` encodes that difference.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, Optional

__all__ = ["BotWall", "detect", "detect_snapshot", "is_wall", "CHALLENGE_STATUSES"]

# Statuses a mitigation layer returns when it refuses outright rather than
# serving an interstitial. 503 is included because Cloudflare's "under attack"
# mode answers with 503 + a challenge body.
CHALLENGE_STATUSES = frozenset({403, 429, 503})

# Below this many bytes a page cannot be a formulary, a plan roster, or any
# other page worth navigating -- so a challenge phrase in it is meaningful
# rather than incidental.
SMALL_BODY = 60_000


@dataclass(frozen=True)
class BotWall:
    """A detected challenge. ``confidence`` is 0..1; 0.8+ is act-on-it solid."""
    vendor: str
    confidence: float
    evidence: str
    status: Optional[int] = None

    def __str__(self) -> str:  # pragma: no cover - display only
        return f"{self.vendor} bot protection ({self.evidence})"

    @property
    def solid(self) -> bool:
        """Confident enough to abandon this channel and spend budget elsewhere."""
        return self.confidence >= 0.8


# -- header signatures (vendor, header name, value substring or None) --------
_HEADER_SIGNS = (
    ("Cloudflare", "cf-mitigated", None),
    ("Cloudflare", "cf-chl-bypass", None),
    ("DataDome", "x-datadome", None),
    ("DataDome", "x-datadome-cid", None),
    ("PerimeterX", "x-px-block", None),
    ("Imperva", "x-iinfo", None),
    ("Akamai", "server", "akamaighost"),
    ("Cloudflare", "server", "cloudflare"),
)

# -- body signatures: (vendor, regex, confidence) ----------------------------
# Strong markers -- the vendor's own asset paths and incident strings. These
# do not appear on pages that merely happen to be served through that CDN.
_BODY_SIGNS = (
    ("Cloudflare", re.compile(r"/cdn-cgi/challenge-platform/", re.I), 0.97),
    ("Cloudflare", re.compile(r"cf[-_]chl[-_](?:opt|jschl|tk)", re.I), 0.95),
    ("Cloudflare", re.compile(r"Checking your browser before accessing", re.I), 0.95),
    ("Cloudflare", re.compile(r"Enable JavaScript and cookies to continue", re.I), 0.9),
    ("DataDome", re.compile(r"captcha-delivery\.com", re.I), 0.97),
    ("DataDome", re.compile(r"\bdatadome\b", re.I), 0.85),
    ("Imperva", re.compile(r"_Incapsula_Resource", re.I), 0.97),
    ("Imperva", re.compile(r"Incapsula incident ID", re.I), 0.97),
    ("PerimeterX", re.compile(r"px-captcha|/px/captcha|perimeterx", re.I), 0.95),
    ("Akamai", re.compile(r"errors\.edgesuite\.net", re.I), 0.95),
    ("Akamai", re.compile(r"Reference\s*#\d+\.[0-9a-f]+\.\d+\.[0-9a-f]+", re.I), 0.9),
    ("Akamai", re.compile(r"akamai[- ]?(?:bot|ghost)[- ]?manager", re.I), 0.9),
    ("F5", re.compile(r"The requested URL was rejected", re.I), 0.92),
    ("Kasada", re.compile(r"kpsdk|/149e9513-01fa-4fb0-aad4-566afd725d1b/", re.I), 0.92),
    ("Queue-it", re.compile(r"queue-it\.net", re.I), 0.9),
    ("hCaptcha", re.compile(r"hcaptcha\.com/captcha", re.I), 0.85),
    ("reCAPTCHA", re.compile(r"google\.com/recaptcha/api2/(?:bframe|anchor)", re.I), 0.8),
)

# Weak markers -- ordinary English that only means "wall" on a tiny page.
_PHRASE_SIGNS = (
    ("Cloudflare", re.compile(r"<title>\s*Just a moment\.?\.?\.?\s*</title>", re.I), 0.95),
    ("Cloudflare", re.compile(r"Attention Required!\s*\|\s*Cloudflare", re.I), 0.97),
    ("generic", re.compile(r"Please verify you are a human", re.I), 0.8),
    ("generic", re.compile(r"Pardon (?:Our|the) Interruption", re.I), 0.85),
    ("generic", re.compile(r"Access (?:to this page has been )?[Dd]enied", re.I), 0.7),
    ("generic", re.compile(r"You (?:don'?t|do not) have permission to access", re.I), 0.75),
    ("generic", re.compile(r"unusual (?:traffic|activity) from your (?:computer|network)", re.I), 0.8),
    ("generic", re.compile(r"<title>[^<]{0,40}(?:Bot|Robot) (?:Check|Detection)", re.I), 0.85),
    ("generic", re.compile(r"Your request has been blocked", re.I), 0.8),
)


def _norm_headers(headers: Optional[Dict[str, str]]) -> Dict[str, str]:
    return {str(k).lower(): str(v) for k, v in (headers or {}).items()}


def _as_text(body: object) -> str:
    if body is None:
        return ""
    if isinstance(body, bytes):
        return body[:200_000].decode("utf-8", "ignore")
    return str(body)[:200_000]


def detect(status: Optional[int] = None,
           headers: Optional[Dict[str, str]] = None,
           body: object = None,
           url: str = "") -> Optional[BotWall]:
    """Return a :class:`BotWall` when this response is a challenge, else None.

    Every argument is optional so this works on a full HTTP response, on a
    browser snapshot with only rendered text, or on a bare status code.
    """
    head = _norm_headers(headers)
    text = _as_text(body)
    size = len(text)
    blocked_status = status in CHALLENGE_STATUSES if status is not None else False

    # 1. Headers. A vendor header plus a refusing status is conclusive; the
    #    header alone only tells us who the CDN is, which is not a block --
    #    half the healthcare internet is behind Akamai and serves fine.
    for vendor, name, needle in _HEADER_SIGNS:
        value = head.get(name)
        if value is None:
            continue
        if needle and needle not in value.lower():
            continue
        if name in ("cf-mitigated", "cf-chl-bypass", "x-datadome-cid", "x-px-block"):
            return BotWall(vendor, 0.95, f"{name} header", status)
        if blocked_status:
            return BotWall(vendor, 0.9, f"HTTP {status} from {vendor}", status)

    # 2. Body markers -- vendor-specific, trustworthy at any page size.
    for vendor, pattern, confidence in _BODY_SIGNS:
        if pattern.search(text):
            return BotWall(vendor, confidence, f"{vendor} challenge markup", status)

    # 3. Phrases -- only on a body too small to be a real page, or alongside a
    #    refusing status. Otherwise a formulary page containing the words
    #    "access denied" in its appeals section would read as a wall.
    if size <= SMALL_BODY or blocked_status:
        for vendor, pattern, confidence in _PHRASE_SIGNS:
            if pattern.search(text):
                bump = 0.05 if blocked_status else 0.0
                return BotWall(vendor if vendor != "generic" else "bot protection",
                               min(confidence + bump, 0.99),
                               "challenge page text", status)

    # 4. A refusing status with essentially no body. Not attributable to a
    #    vendor, but it is still a wall and still worth abandoning early.
    if blocked_status and size < 2_000:
        return BotWall("bot protection", 0.8,
                       f"HTTP {status} with an empty body", status)

    return None


def detect_snapshot(snapshot: object) -> Optional[BotWall]:
    """Same check against a rendered browser page.

    A challenge that survives into the browser is the expensive kind: the page
    "loaded", so nothing upstream failed, and the navigator would happily spend
    its whole step budget clicking around an interstitial.
    """
    title = getattr(snapshot, "title", "") or ""
    text = getattr(snapshot, "text", "") or ""
    url = getattr(snapshot, "url", "") or ""
    html = getattr(snapshot, "html", "") or ""
    blob = f"<title>{title}</title>\n{html}\n{text}"
    wall = detect(body=blob, url=url)
    if wall:
        return wall
    # Challenge hosts the page may have been redirected to.
    if re.search(r"captcha-delivery\.com|/cdn-cgi/l/chk_jschl|geo\.captcha", url, re.I):
        return BotWall("bot protection", 0.9, "redirected to a captcha host")
    return None


def is_wall(status: Optional[int] = None, headers: Optional[Dict[str, str]] = None,
            body: object = None, url: str = "") -> bool:
    """Convenience boolean for callers that only need yes/no."""
    wall = detect(status=status, headers=headers, body=body, url=url)
    return bool(wall and wall.solid)
