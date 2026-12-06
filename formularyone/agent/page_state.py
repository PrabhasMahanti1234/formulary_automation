"""Compact, token-efficient snapshots of a live page.

An LLM navigating a payer site does not need the DOM; it needs "what can I
click, type into, or select here, and what does this page say". This module
produces exactly that: a numbered list of interactive elements plus a trimmed
text digest, small enough to send on every step of a navigation loop.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

DOC_EXTENSIONS = (".pdf", ".xlsx", ".xls", ".csv", ".docx")

# URL shapes that mean "this is a file download" even with no extension.
_DOWNLOAD_INTENT_RE = re.compile(
    r"[?&](?:intent|rendition)=download|[?&]download(?:=|&|$)|"
    r"/api/delivery/|/download/|/downloads?\?|/getdocument|/documentviewer|"
    r"content-disposition=attachment|/(?:dam|assets)/[^?#]*\?[^#]*(?:download|attachment)")

# JS that runs in the page and returns the interactive inventory. Kept in one
# place so the selector strategy is auditable: prefer a stable id/test id, then
# name, then a scoped nth-of-type path, so a recorded recipe can be replayed.
_INVENTORY_JS = r"""
() => {
  const out = [];
  const seen = new Set();
  const cssEscape = (s) => (window.CSS && CSS.escape) ? CSS.escape(s) : String(s).replace(/[^\w-]/g, '\\$&');

  // Every element in the document AND inside open shadow roots. Web-component
  // payer sites (plan finders built as custom elements) render their whole
  // form inside a shadow root that document.querySelectorAll never sees.
  const deepAll = (selector) => {
    const found = [];
    const walk = (root, depth) => {
      if (!root || depth > 6) return;
      try { root.querySelectorAll(selector).forEach(el => found.push(el)); } catch (e) {}
      let hosts = [];
      try { hosts = root.querySelectorAll('*'); } catch (e) {}
      hosts.forEach(el => { if (el.shadowRoot) walk(el.shadowRoot, depth + 1); });
    };
    walk(document, 0);
    return found;
  };

  const isVisible = (el) => {
    const st = window.getComputedStyle(el);
    if (st.visibility === 'hidden' || st.display === 'none' || parseFloat(st.opacity) === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  };

  // A native <select> hidden behind a custom widget (Select2, Chosen,
  // selectize, nice-select, bootstrap-select) is still the control that holds
  // the value. Treat it as visible when the widget standing in for it is.
  const proxyFor = (el) => {
    if (el.tagName.toLowerCase() !== 'select' || isVisible(el)) return null;
    const cls = (el.className || '') + '';
    const sib = el.nextElementSibling;
    const parent = el.parentElement;
    const candidates = [sib, parent, parent && parent.querySelector('.select2, .select2-container, .chosen-container, .selectize-control, .nice-select, .bootstrap-select, .dropdown-toggle')];
    if (/select2-hidden-accessible|chosen|selectized|nice-select|selectpicker/.test(cls) || candidates.some(c => c && c !== el && /select2|chosen|selectize|nice-select|bootstrap-select|dropdown/.test((c.className || '') + ''))) {
      for (const c of candidates) { if (c && c !== el && isVisible(c)) return c; }
    }
    return null;
  };

  const accName = (el) => {
    const pick = (v) => (v || '').replace(/\s+/g, ' ').trim();
    let n = pick(el.getAttribute('aria-label'));
    if (n) return n;
    const root = el.getRootNode ? el.getRootNode() : document;
    const byId = (id) => (root && root.getElementById) ? root.getElementById(id) : document.getElementById(id);
    const labelledby = el.getAttribute('aria-labelledby');
    if (labelledby) {
      const parts = labelledby.split(/\s+/).map(id => {
        const t = byId(id); return t ? pick(t.innerText || t.textContent) : '';
      }).filter(Boolean);
      if (parts.length) return parts.join(' ');
    }
    if (el.id) {
      let lab = null;
      try { lab = (root.querySelector ? root : document).querySelector(`label[for="${cssEscape(el.id)}"]`); } catch (e) {}
      if (lab) { const t = pick(lab.innerText || lab.textContent); if (t) return t; }
    }
    const wrapLabel = el.closest('label');
    if (wrapLabel) { const t = pick(wrapLabel.innerText || wrapLabel.textContent); if (t) return t; }
    const tag = el.tagName.toLowerCase();
    if (tag !== 'select') {
      let t = pick(el.innerText || el.textContent);
      if (t) return t;
    }
    let t = pick(el.getAttribute('placeholder')) || pick(el.getAttribute('title'))
        || pick(el.getAttribute('value')) || pick(el.getAttribute('name'));
    if (!t && tag === 'select') {
      // An unlabelled select: the nearest preceding text is its question.
      let prev = el.previousElementSibling;
      while (prev && !t) { t = pick(prev.innerText || prev.textContent).slice(0, 80); prev = prev.previousElementSibling; }
    }
    return t || '';
  };

  const selectorFor = (el) => {
    if (el.id && document.querySelectorAll(`#${cssEscape(el.id)}`).length <= 1) return `#${cssEscape(el.id)}`;
    for (const attr of ['data-testid', 'data-test-id', 'data-test', 'data-qa', 'data-automation-id']) {
      const v = el.getAttribute(attr);
      if (v && document.querySelectorAll(`[${attr}="${cssEscape(v)}"]`).length <= 1) {
        return `[${attr}="${cssEscape(v)}"]`;
      }
    }
    const nm = el.getAttribute('name');
    if (nm) {
      const same = document.querySelectorAll(`${el.tagName.toLowerCase()}[name="${cssEscape(nm)}"]`);
      if (same.length === 1) return `${el.tagName.toLowerCase()}[name="${cssEscape(nm)}"]`;
      const idx = Array.from(same).indexOf(el);
      if (idx >= 0) return `${el.tagName.toLowerCase()}[name="${cssEscape(nm)}"] >> nth=${idx}`;
    }
    // structural fallback: tag chain with nth-of-type
    const parts = [];
    let node = el;
    while (node && node.nodeType === 1 && parts.length < 6) {
      const tag = node.tagName.toLowerCase();
      if (tag === 'html' || tag === 'body') break;
      const parent = node.parentElement;
      if (!parent) break;
      const sibs = Array.from(parent.children).filter(c => c.tagName === node.tagName);
      const i = sibs.indexOf(node) + 1;
      parts.unshift(sibs.length > 1 ? `${tag}:nth-of-type(${i})` : tag);
      node = parent;
    }
    return parts.join(' > ') || el.tagName.toLowerCase();
  };

  const push = (el, role) => {
    if (seen.has(el)) return;
    seen.add(el);
    const proxy = proxyFor(el);
    const vis = proxy ? true : isVisible(el);
    const name = accName(el).slice(0, 160);
    const href = el.getAttribute && el.getAttribute('href');
    let value = null, options = null;
    const tag = el.tagName.toLowerCase();
    if (tag === 'select') {
      options = Array.from(el.options).map(o => (o.textContent || '').replace(/\s+/g,' ').trim()).slice(0, 120);
      const opt = el.options[el.selectedIndex];
      value = opt ? (opt.textContent || '').replace(/\s+/g,' ').trim() || el.value : el.value;
    } else if (tag === 'input' || tag === 'textarea') {
      value = el.value;
    } else if (role === 'combobox') {
      // A custom combobox shows its current choice as its own text.
      value = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 80) || null;
    }
    const disabled = !!(el.disabled || el.getAttribute('aria-disabled') === 'true');
    let resolvedHref = null;
    if (href && !/^\s*javascript:/i.test(href)) {
      try { resolvedHref = new URL(href, document.baseURI).href; } catch (e) { resolvedHref = null; }
    }
    out.push({
      role, name,
      tag,
      attr_name: (el.getAttribute && el.getAttribute('name')) || null,
      type: el.getAttribute ? (el.getAttribute('type') || null) : null,
      href: resolvedHref,
      value, options, disabled, visible: vis,
      checked: (el.checked === true) || el.getAttribute('aria-checked') === 'true'
               || el.getAttribute('aria-selected') === 'true',
      selector: selectorFor(el),
      aria_role: el.getAttribute ? el.getAttribute('role') : null,
      aria_expanded: el.getAttribute ? el.getAttribute('aria-expanded') : null,
      aria_controls: el.getAttribute ? el.getAttribute('aria-controls') : null,
      haspopup: el.getAttribute ? el.getAttribute('aria-haspopup') : null,
      proxied: !!proxy,
      in_shadow: !!(el.getRootNode && el.getRootNode() !== document),
      download: el.hasAttribute ? el.hasAttribute('download') : false,
    });
  };

  deepAll('a[href]').forEach(el => push(el, 'link'));
  deepAll('button, [role=button], input[type=submit], input[type=button]')
    .forEach(el => push(el, 'button'));
  deepAll('input:not([type=submit]):not([type=button]):not([type=hidden]), textarea')
    .forEach(el => {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      push(el, t === 'radio' ? 'radio' : (t === 'checkbox' ? 'checkbox' : 'input'));
    });
  deepAll('select').forEach(el => push(el, 'select'));
  deepAll('[role=combobox]').forEach(el => push(el, 'combobox'));
  deepAll('[role=tab], [role=menuitem], [role=option], summary')
    .forEach(el => push(el, 'button'));
  // Accordion headers are often a bare <h3>/<div> with a click handler: the
  // one consistent signal is aria-expanded, whatever the label says.
  deepAll('[aria-expanded]').forEach(el => push(el, 'button'));
  return out;
}
"""

_TEXT_JS = r"""
() => {
  const kill = ['script','style','noscript','svg','nav','footer','header'];
  const clone = document.body ? document.body.cloneNode(true) : null;
  if (!clone) return '';
  kill.forEach(t => clone.querySelectorAll(t).forEach(n => n.remove()));
  return (clone.innerText || '').replace(/[ \t]+/g, ' ').replace(/\n{3,}/g, '\n\n').trim();
}
"""


@dataclass
class Element:
    ref: int
    role: str
    name: str
    tag: str = ""
    type: Optional[str] = None
    # The DOM `name=` attribute, verbatim. Radios are grouped by it and by
    # nothing else -- that is what the browser does, and guessing the grouping
    # from a CSS selector makes the agent either click every option in a group
    # in turn or refuse to answer a second group on the same page.
    attr_name: Optional[str] = None
    href: Optional[str] = None
    value: Optional[str] = None
    options: Optional[List[str]] = None
    disabled: bool = False
    visible: bool = True
    checked: bool = False
    selector: str = ""
    # "true"/"false" when the element toggles hidden content (accordion,
    # disclosure, dropdown); None when it does not say.
    # The element's own ARIA role attribute (tab, option, combobox, ...), kept
    # separately from `role`, which is our coarse action class.
    aria_role: Optional[str] = None
    aria_expanded: Optional[str] = None
    aria_controls: Optional[str] = None
    haspopup: Optional[str] = None
    # A native <select> standing behind a custom widget (Select2 & co).
    proxied: bool = False
    in_shadow: bool = False
    download: bool = False
    # Which frame the element lives in: None for the top document, otherwise
    # that frame's URL (stable across reloads, unlike a frame index).
    frame: Optional[str] = None

    def is_document(self) -> bool:
        """Does this link hand back a file rather than a page?

        An extension is the usual tell, but not the only one. Signed CDN/DAM
        delivery endpoints (SCAN's Sitecore Content Hub:
        ``/api/delivery/...?intent=Download&rendition=downloadOriginal...``)
        carry no extension at all -- the type is only in the response's
        Content-Disposition -- and were silently dropped before the document
        classifier ever saw them. The markers are deliberately narrow so an
        ordinary same-page anchor (``#formulary-faq``) is never swept in.
        """
        if not self.href:
            return False
        low = self.href.lower()
        path = low.split("#", 1)[0]
        if any(ext in path for ext in DOC_EXTENSIONS):
            return True
        if self.download and path.startswith(("http://", "https://")):
            return True
        return bool(_DOWNLOAD_INTENT_RE.search(path))

    def is_collapsed_disclosure(self) -> bool:
        """An accordion / disclosure section that is currently closed."""
        return (self.aria_expanded or "").strip().lower() == "false"

    def describe(self) -> str:
        bits = [f"[{self.ref}]", self.role]
        if self.type and self.role in ("input", "radio", "checkbox"):
            bits.append(f"({self.type})")
        name = self.name or "(no label)"
        bits.append(f'"{name[:90]}"')
        if self.options:
            shown = ", ".join(o[:28] for o in self.options[:8])
            bits.append(f"options=[{shown}{' ...' if len(self.options) > 8 else ''}]")
        if self.value:
            bits.append(f"value={self.value[:30]!r}")
        if self.checked:
            bits.append("checked")
        if self.disabled:
            bits.append("DISABLED")
        if self.aria_expanded is not None:
            bits.append("expanded" if self.aria_expanded == "true" else "COLLAPSED")
        if self.proxied:
            bits.append("(custom dropdown)")
        if self.frame:
            bits.append("[in frame]")
        if self.href:
            bits.append(f"-> {self.href[:110]}")
        return " ".join(bits)


@dataclass
class PageSnapshot:
    url: str
    title: str
    elements: List[Element] = field(default_factory=list)
    text: str = ""
    error: Optional[str] = None

    def by_ref(self, ref: int) -> Optional[Element]:
        for el in self.elements:
            if el.ref == ref:
                return el
        return None

    def document_links(self) -> List[Element]:
        return [el for el in self.elements if el.is_document()]

    def interactive(self, include_links: bool = True) -> List[Element]:
        out = []
        for el in self.elements:
            if not el.visible or el.disabled:
                continue
            if el.role == "link" and not include_links:
                continue
            out.append(el)
        return out

    def to_prompt(self, max_elements: int = 70, max_text: int = 1400,
                  include_links: bool = True) -> str:
        """Compact page description for an LLM step."""
        els = self.interactive(include_links=include_links)
        # Documents and form controls matter most; links are legion, so rank.
        def rank(el: Element) -> tuple:
            doc = 0 if el.is_document() else 1
            form = 0 if el.role in ("input", "select", "radio", "checkbox", "button") else 1
            return (doc, form, el.ref)
        els = sorted(els, key=rank)[:max_elements]
        lines = [f"URL: {self.url}", f"TITLE: {self.title}", "", "INTERACTIVE ELEMENTS:"]
        lines.extend("  " + el.describe() for el in sorted(els, key=lambda e: e.ref))
        text = (self.text or "")[:max_text]
        if text:
            lines += ["", "VISIBLE TEXT (truncated):", text]
        return "\n".join(lines)


def _read_frame(target: Any) -> List[Dict[str, Any]]:
    try:
        return target.evaluate(_INVENTORY_JS) or []
    except Exception:  # noqa: BLE001 - a detached/cross-origin frame is skipped
        return []


def build_snapshot(page: Any, max_elements: int = 600,
                   include_frames: bool = True) -> PageSnapshot:
    """Read a Playwright page -- and its visible child frames -- into a snapshot.

    Plan finders are often embedded: a payer page that is only a shell around
    an ``<iframe>`` hosted by a shopping-tool vendor. Reading the top document
    alone saw an empty page there, so every child frame with an http(s) URL is
    read too, and each element remembers which frame it came from.
    """
    try:
        url = page.url
    except Exception:
        url = ""
    try:
        title = page.title()
    except Exception:
        title = ""
    elements: List[Element] = []
    error = None
    sources: List[Tuple[Optional[str], Any]] = [(None, page)]
    if include_frames:
        try:
            main = page.main_frame
            for frame in page.frames:
                if frame is main:
                    continue
                furl = getattr(frame, "url", "") or ""
                if not furl.startswith(("http://", "https://")):
                    continue
                if _IGNORED_FRAME_RE.search(furl):
                    continue
                sources.append((furl, frame))
        except Exception:  # noqa: BLE001
            pass
    texts: List[str] = []
    try:
        for frame_url, target in sources:
            raw = page.evaluate(_INVENTORY_JS) if frame_url is None else _read_frame(target)
            for item in raw or []:
                if len(elements) >= max_elements:
                    break
                elements.append(Element(
                    ref=len(elements),
                    role=str(item.get("role") or "unknown"),
                    name=str(item.get("name") or ""),
                    tag=str(item.get("tag") or ""),
                    type=item.get("type"),
                    attr_name=item.get("attr_name"),
                    href=item.get("href"),
                    value=item.get("value"),
                    options=item.get("options"),
                    disabled=bool(item.get("disabled")),
                    visible=bool(item.get("visible")),
                    checked=bool(item.get("checked")),
                    selector=str(item.get("selector") or ""),
                    aria_role=item.get("aria_role"),
                    aria_expanded=item.get("aria_expanded"),
                    aria_controls=item.get("aria_controls"),
                    haspopup=item.get("haspopup"),
                    proxied=bool(item.get("proxied")),
                    in_shadow=bool(item.get("in_shadow")),
                    download=bool(item.get("download")),
                    frame=frame_url,
                ))
            try:
                texts.append((target.evaluate(_TEXT_JS) if frame_url else page.evaluate(_TEXT_JS)) or "")
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001
        error = f"inventory failed: {type(exc).__name__}: {exc}"
    text = "\n\n".join(t for t in texts if t)
    return PageSnapshot(url=url, title=title, elements=elements, text=text, error=error)


# Analytics, ads, chat and consent-manager frames: never where a plan finder is.
_IGNORED_FRAME_RE = re.compile(
    r"doubleclick|googletagmanager|google-analytics|googlesyndication|facebook|"
    r"youtube|vimeo|recaptcha|hcaptcha|onetrust|cookielaw|trustarc|livechat|"
    r"liveperson|salesforce-sites|qualtrics|hotjar|adobedtm|demdex|bing\.com", re.I)


CONTRACT_TOKEN_RE = re.compile(r"\b([HRS]\d{4})\s*[-–]?\s*(\d{3})\b")


def contract_tokens(text: str) -> List[str]:
    """`H5970-031` / `PPO H5970 031` style plan identifiers found in text."""
    out: List[str] = []
    for match in CONTRACT_TOKEN_RE.finditer(text or ""):
        token = f"{match.group(1).upper()}-{match.group(2)}"
        if token not in out:
            out.append(token)
    return out
