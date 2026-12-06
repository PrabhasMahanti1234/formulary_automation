"""A local payer site built out of the shapes that broke the old navigator.

Every page here reproduces a pattern seen on a real payer site during the
live walkthroughs (rounds 6-8), in miniature and with no real branding:

    /                  hub page under a cookie-consent overlay that covers it
                       until answered ("Accept all" / "Reject all")
    /find-plans        ZIP form (pre-filled with an IP-geolocated guess,
                       as UHC's is) -> plan cards, only 3 at a time behind a
                       "Show more plans" button, with stand-alone drug plans
                       on a separate "Prescription Drug Plans" tab
                       (UHC / Wellcare / SCAN: "Showing 10 of 160 plans")
    /plans/2026/<id>   one plan's page. A visible "Pharmacy directory" link is
                       the decoy; the formulary sits inside a collapsed
                       "Plan resources" accordion (UHC), behind a signed
                       download URL with no file extension (SCAN)
    /drug-lists        State -> County -> Plan cascade. The State select is a
                       native <select> hidden behind a custom widget (Select2,
                       Alignment); County is populated by JS after State;
                       the Plan picker lists every plan (Aetna, Alignment)
    /embedded          the plan finder lives inside an <iframe> (vendor shops)
    /wizard            custom ARIA combobox wizard, no native selects (SCAN)
    /api/delivery/<k>  signed document endpoint: PDF bytes, no extension

One plan (H7777-005) is sold in the ZIP but never listed by the finder; its
page exists at the site's own URL pattern -- the case URL-template inference
exists for.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Tuple
from urllib.parse import parse_qs, urlparse

MA_PLANS = [
    {"id": "H1111-001", "name": "Harbor Value (HMO)", "formulary": "F1"},
    {"id": "H1111-002", "name": "Harbor Plus (HMO)", "formulary": "F1"},
    {"id": "H1111-003", "name": "Harbor Choice (PPO)", "formulary": "F2"},
    {"id": "H2222-010", "name": "Lighthouse Giveback (PPO)", "formulary": "F2"},
    {"id": "H2222-011", "name": "Lighthouse Dual Complete (HMO D-SNP)", "formulary": "F3"},
    {"id": "H2222-012", "name": "Lighthouse Chronic Care (HMO C-SNP)", "formulary": "F3"},
]
PDP_PLANS = [
    {"id": "S3333-001", "name": "Anchor Rx Basic (PDP)", "formulary": "F4"},
]
UNLISTED = [
    {"id": "H7777-005", "name": "Tidewater Essentials (HMO)", "formulary": "F5"},
]
ALL_PLANS = MA_PLANS + PDP_PLANS + UNLISTED
LISTED = MA_PLANS + PDP_PLANS

STATES = {"New York": ["Kings", "New York", "Queens"], "New Jersey": ["Bergen", "Essex"]}

_CONSENT = """
<div id="consent" style="position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:999">
 <div style="background:#fff;margin:80px auto;width:420px;padding:20px">
  <p>We use cookies to improve your experience. Manage your privacy preferences.</p>
  <button id="accept" onclick="document.getElementById('consent').remove()">Accept all cookies</button>
  <button id="reject" onclick="document.getElementById('consent').remove()">Reject all</button>
 </div>
</div>"""

_HUB = """<!doctype html><html><head><title>Harbor Health Medicare</title></head><body>
%(consent)s
<h1>Harbor Health Medicare</h1>
<p>Shop Medicare Advantage and prescription drug plans.</p>
<a href="/find-plans">Find plans in your area</a>
<a href="/drug-lists">Drug lists (formularies)</a>
<a href="/about">About us</a><a href="/news">News</a><a href="/careers">Careers</a>
<a href="/contact">Contact</a><a href="/privacy">Privacy</a><a href="/legal">Legal</a>
</body></html>"""

_FIND = """<!doctype html><html><head><title>Find a plan</title></head><body>
<h1>Find a plan</h1>
<label for="zip">ZIP code</label><input id="zip" name="zip" type="tel" value="60000">
<button id="go" onclick="go()">View plans</button>
<div id="tabs"></div><div id="results"></div><div id="more"></div>
<script>
const MA = %(ma)s, PDP = %(pdp)s;
let shown = 0, tab = 'ma';
function card(p) {
  return '<div class="card"><h3>' + p.id + '</h3><p>' + p.name + '</p>' +
    '<a href="/plans/2026/' + p.id + '">View plan details</a></div>';
}
function render() {
  const list = tab === 'ma' ? MA : PDP;
  document.getElementById('results').innerHTML =
    '<p>Showing ' + Math.min(shown, list.length) + ' of ' + list.length + ' plans</p>' +
    list.slice(0, shown).map(card).join('');
  document.getElementById('more').innerHTML = shown < list.length ?
    '<button id="showmore" onclick="more()">Show more plans</button>' : '';
}
function more() { shown += 3; render(); }
function pick(t) {
  tab = t; shown = 3;
  document.getElementById('tab-ma').setAttribute('aria-selected', t === 'ma');
  document.getElementById('tab-pdp').setAttribute('aria-selected', t === 'pdp');
  render();
}
function go() {
  if (!/^\\d{5}$/.test(document.getElementById('zip').value)) return;
  document.getElementById('tabs').innerHTML =
    '<div role="tablist"><button role="tab" id="tab-ma" aria-selected="true" onclick="pick(\\'ma\\')">Medicare Advantage Plans</button>' +
    '<button role="tab" id="tab-pdp" aria-selected="false" onclick="pick(\\'pdp\\')">Prescription Drug Plans</button></div>';
  shown = 3; render();
}
</script></body></html>"""

_DETAIL = """<!doctype html><html><head><title>%(name)s</title></head><body>
<h1>%(name)s</h1><p>Plan ID %(id)s &bull; 2026</p>
<a href="/pharmacy-directory">Pharmacy directory</a>
<a href="/find-plans">Back to plans</a>
<h2><button id="res-btn" aria-expanded="false" aria-controls="res" onclick="toggle(this)">Plan resources</button></h2>
<div id="res"></div>
<script>
// The section's links are only rendered when it is opened -- nothing to find
// in the DOM until the accordion is clicked (as on the real sites).
function toggle(btn) {
  const r = document.getElementById('res');
  if (btn.getAttribute('aria-expanded') === 'true') { r.innerHTML = ''; btn.setAttribute('aria-expanded', 'false'); return; }
  r.innerHTML =
    '<a href="/api/delivery/%(formulary)s?intent=Download&rendition=downloadOriginal&sig=abc" ' +
    'aria-label="2026 %(name)s Formulary - English Download">Formulary (List of Covered Drugs)</a> ' +
    '<a href="/docs/%(id)s-eoc.pdf">Evidence of Coverage</a> ' +
    '<a href="/docs/%(id)s-sb.pdf">Summary of Benefits</a>';
  btn.setAttribute('aria-expanded', 'true');
}
</script>
</body></html>"""

_PHARMACY = """<!doctype html><html><head><title>Pharmacy directory</title></head><body>
<h1>Find a pharmacy</h1><label for="pz">ZIP</label><input id="pz" type="text">
<a href="/docs/pharmacy-directory.pdf">Pharmacy Directory (PDF)</a></body></html>"""

_CASCADE = """<!doctype html><html><head><title>Drug lists</title>
<style>.select2-hidden-accessible{position:absolute!important;width:1px!important;height:1px!important;overflow:hidden;clip:rect(0 0 0 0);border:0;padding:0;margin:-1px}
.select2-container{display:inline-block;border:1px solid #999;padding:4px;min-width:160px}</style></head><body>
<h1>Find your drug list</h1>
<label for="st">State</label>
<select id="st" class="select2-hidden-accessible" aria-hidden="true">
  <option value="">Select a state</option>%(state_opts)s
</select><span class="select2 select2-container" id="st-ui">Select a state</span>
<label for="co">County</label><select id="co" disabled><option value="">Select a county</option></select>
<label for="pl">Plan name</label><select id="pl" disabled><option value="">Select a plan</option></select>
<button id="get" onclick="show()">Get drug list</button>
<div id="out"></div>
<script>
const STATES = %(states)s, PLANS = %(plans)s;
document.getElementById('st').addEventListener('change', function () {
  const co = document.getElementById('co');
  const list = STATES[this.value] || [];
  co.innerHTML = '<option value="">Select a county</option>' + list.map(c => '<option>' + c + '</option>').join('');
  co.disabled = !list.length;
  document.getElementById('st-ui').textContent = this.value || 'Select a state';
});
document.getElementById('co').addEventListener('change', function () {
  const pl = document.getElementById('pl');
  pl.innerHTML = '<option value="">Select a plan</option>' + PLANS.map(p => '<option value="' + p.formulary + '">' + p.name + '</option>').join('');
  pl.disabled = false;
});
function show() {
  const pl = document.getElementById('pl');
  if (!pl.value) { document.getElementById('out').innerHTML = '<p>Please choose a plan.</p>'; return; }
  const name = pl.options[pl.selectedIndex].text;
  document.getElementById('out').innerHTML =
    '<a href="/formularies/' + pl.value + '-2026-comprehensive.pdf">2026 Comprehensive Formulary - ' + name + '</a>';
}
</script></body></html>"""

_EMBED = """<!doctype html><html><head><title>Shop plans</title></head><body>
<h1>Shop plans</h1><iframe src="/frame-finder" width="900" height="700" title="plan finder"></iframe>
</body></html>"""

_WIZARD = """<!doctype html><html><head><title>Plan finder</title></head><body>
<h1>Plan finder</h1>
<div>State: <div role="combobox" id="cb-state" tabindex="0" aria-expanded="false" aria-label="State"
  onclick="openList('state')" style="border:1px solid #333;padding:4px;width:200px"></div>
  <div role="listbox" id="lb-state" hidden></div></div>
<div>County: <div role="combobox" id="cb-county" tabindex="0" aria-expanded="false" aria-label="County"
  onclick="openList('county')" style="border:1px solid #333;padding:4px;width:200px"></div>
  <div role="listbox" id="lb-county" hidden></div></div>
<button id="cont" onclick="cont()">Continue</button>
<div id="results"></div>
<script>
const STATES = %(states)s, PLANS = %(plans)s;
let chosen = {state: '', county: ''};
function opts(kind) { return kind === 'state' ? Object.keys(STATES) : (STATES[chosen.state] || []); }
function openList(kind) {
  const lb = document.getElementById('lb-' + kind);
  lb.innerHTML = opts(kind).map(o => '<div role="option" onclick="choose(\\'' + kind + '\\', this.textContent)">' + o + '</div>').join('');
  lb.hidden = false; document.getElementById('cb-' + kind).setAttribute('aria-expanded', 'true');
}
function choose(kind, v) {
  chosen[kind] = v; const cb = document.getElementById('cb-' + kind);
  cb.textContent = v; cb.setAttribute('aria-expanded', 'false');
  document.getElementById('lb-' + kind).hidden = true;
}
function cont() {
  if (!chosen.state || !chosen.county) return;
  document.getElementById('results').innerHTML = PLANS.map(p =>
    '<div><h3>' + p.id + ' ' + p.name + '</h3><a href="/plans/2026/' + p.id + '">View plan details</a></div>').join('');
}
</script></body></html>"""


def _pdf(title: str) -> bytes:
    """A tiny valid PDF (the agent only needs PDF bytes, not a parseable table)."""
    body = f"BT /F1 12 Tf 72 720 Td ({title}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length " + str(len(body)).encode() + b" >>\nstream\n" + body + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    return bytes(out)


def _page(path: str, query: Dict[str, List[str]]) -> Tuple[int, str, bytes]:
    html = "text/html; charset=utf-8"
    by_id = {p["id"]: p for p in ALL_PLANS}
    if path in ("/", "/index.html"):
        return 200, html, (_HUB % {"consent": _CONSENT}).encode()
    if path == "/find-plans":
        return 200, html, (_FIND % {"ma": json.dumps(MA_PLANS),
                                    "pdp": json.dumps(PDP_PLANS)}).encode()
    if path.startswith("/plans/2026/"):
        plan = by_id.get(path.rsplit("/", 1)[-1])
        if plan:
            return 200, html, (_DETAIL % plan).encode()
    if path == "/pharmacy-directory":
        return 200, html, _PHARMACY.encode()
    if path == "/drug-lists":
        opts = "".join(f"<option>{s}</option>" for s in STATES)
        return 200, html, (_CASCADE % {"state_opts": opts, "states": json.dumps(STATES),
                                       "plans": json.dumps(LISTED)}).encode()
    if path == "/embedded":
        return 200, html, _EMBED.encode()
    if path == "/frame-finder":
        return 200, html, (_FIND % {"ma": json.dumps(MA_PLANS),
                                    "pdp": json.dumps(PDP_PLANS)}).encode()
    if path == "/wizard":
        return 200, html, (_WIZARD % {"states": json.dumps(STATES),
                                      "plans": json.dumps(MA_PLANS[:3])}).encode()
    if path.startswith("/api/delivery/"):
        key = path.rsplit("/", 1)[-1]
        return 200, "application/pdf", _pdf(f"Formulary {key}")
    if path.startswith("/formularies/") or path.startswith("/docs/"):
        return 200, "application/pdf", _pdf(path.rsplit("/", 1)[-1])
    return 404, html, b"<html><body><h1>Not found</h1></body></html>"


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        status, ctype, body = _page(parsed.path, parse_qs(parsed.query))
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        if ctype == "application/pdf" and parsed.path.startswith("/api/delivery/"):
            self.send_header("Content-Disposition", 'attachment; filename="formulary.pdf"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        status, ctype, body = _page(parsed.path, parse_qs(parsed.query))
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()

    def log_message(self, *args) -> None:
        return


def serve(port: int = 0) -> Tuple[str, ThreadingHTTPServer]:
    server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}", server
