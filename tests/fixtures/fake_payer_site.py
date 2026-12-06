"""A local, JavaScript-driven payer site that mirrors Humana's real navigation.

Static crawling cannot reach the documents on this site, by construction --
exactly like the real one:

    /plans          ZIP input -> JS renders plan cards (contract ids, premiums)
                    each card has a "View plan details" link
    /plan/<id>      plan detail page: THIS plan's own formulary PDF, a
                    low-value decoy (a claim form) beside it, and a link on to
                    the drug guide finder
    /drug-guides    a "plan type" <select> + a plan-year radio group +
                    a "Find Drug Guide" button; only after submitting does JS
                    render the table of Comprehensive / PA / Step Therapy PDFs
    /assets/*.pdf   the actual documents

Used by the agent tests to prove the navigator can drive a multi-step,
JS-gated flow and come out with real drug rows.
"""
from __future__ import annotations

import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional, Tuple

PLANS = [
    {"id": "H5970-031", "name": "Direct Choice Giveback (PPO)", "premium": "$0.00",
     "type": "Medicare Advantage Plan", "group": "GRP 02"},
    {"id": "H3533-035", "name": "Gold Plus (HMO)", "premium": "$22.00",
     "type": "Medicare Advantage Plan", "group": "GRP 03"},
    {"id": "H5970-016", "name": "USAA Honor Giveback (PPO)", "premium": "$0.00",
     "type": "Medicare Advantage Plan", "group": "GRP 06"},
]

_INDEX = """<!doctype html><html><head><title>Acme Medicare</title></head><body>
<h1>Acme Medicare</h1>
<p>Shop Medicare Advantage and prescription drug plans.</p>
<ul>
  <li><a href="/plans">Find plans in your area</a></li>
  <li><a href="/drug-guides">Drug guides &amp; formularies</a></li>
</ul>
</body></html>"""

_PLANS = """<!doctype html><html><head><title>Shop plans</title></head><body>
<h1>Find a plan</h1>
<label for="zip">ZIP code</label>
<input id="zip" name="zip" type="text" placeholder="Enter ZIP code">
<button id="findplans" onclick="render()">Find plans</button>
<div id="results"></div>
<script>
const PLANS = %(plans_json)s;
function render() {
  const z = document.getElementById('zip').value.trim();
  if (!/^\\d{5}$/.test(z)) { document.getElementById('results').innerHTML =
     '<p>Please enter a valid ZIP code.</p>'; return; }
  let html = '<h2>Showing ' + PLANS.length + ' of ' + PLANS.length +
             ' plans in your ZIP code</h2>';
  for (const p of PLANS) {
    html += '<div class="card"><h3>' + p.type + ' &bull; ' + p.id + '</h3>' +
            '<p>Acme ' + p.name + '</p><p>Monthly premium ' + p.premium + '</p>' +
            '<a href="/plan/' + p.id + '">View plan details</a></div>';
  }
  document.getElementById('results').innerHTML = html;
}
</script>
</body></html>"""

# Each plan publishes its OWN drug list here -- the only way to get a
# plan-level formulary out of a payer that does not publish one shared table.
# The claim form beside it is the trap: it is a PDF, it says "prescription
# drug", and it is not a drug list. Picking it is the failure mode the
# drill-down has to avoid, so it lives on every plan page.
_PLAN_DETAIL = """<!doctype html><html><head><title>%(id)s details</title></head><body>
<h1>Acme %(name)s</h1>
<p>Medicare Advantage Plan &bull; %(id)s</p>
<p>Plan type group: %(group)s</p>
<h2>Prescription drug coverage</h2>
<p>To see which drugs this plan covers, view the drug guide.</p>
<ul>
  <li><a href="/assets/%(id)s-%(year)s-comprehensive.pdf">%(year)s Comprehensive Formulary (drug list) - English</a></li>
  <li><a href="/assets/%(id)s-claim-form.pdf">Prescription drug claim form</a></li>
</ul>
<a href="/drug-guides">Find your drug guide</a>
</body></html>"""

_DRUG_GUIDES = """<!doctype html><html><head><title>Drug guides</title></head><body>
<h1>Find your drug guide</h1>
<p>* Required fields</p>
<label for="plantype">Select plan type</label>
<select id="plantype" name="plantype">
  <option value="">- Select -</option>
  <option value="individual">Individual Medicare</option>
  <option value="group">Group Medicare</option>
  <option value="pdp">Prescription Drug Plan</option>
</select>
<fieldset>
  <legend>Select plan year *</legend>
  <label for="y2025">2025</label>
  <input type="radio" id="y2025" name="planyear" value="2025">
  <label for="y2026">2026</label>
  <input type="radio" id="y2026" name="planyear" value="2026">
</fieldset>
<button id="findguide" onclick="show()">Find Drug Guide</button>
<div id="guides"></div>
<script>
const GROUPS = %(groups_json)s;
function show() {
  const t = document.getElementById('plantype').value;
  const yEl = document.querySelector('input[name=planyear]:checked');
  const g = document.getElementById('guides');
  if (!t || !yEl) { g.innerHTML = '<p>Please select a plan type and plan year.</p>'; return; }
  const y = yEl.value;
  let html = '<table><tr><th>Plan Type</th><th>Drug Guides</th></tr>';
  for (const grp of GROUPS) {
    const slug = grp.toLowerCase().replace(' ', '');
    html += '<tr><td>' + grp + '</td><td>' +
      '<a href="/assets/' + slug + '-' + y + '-comprehensive.pdf">Comprehensive - English</a><br>' +
      '<a href="/assets/' + slug + '-' + y + '-pa.pdf">Prior Authorization - English</a><br>' +
      '<a href="/assets/' + slug + '-' + y + '-st.pdf">Step Therapy - English</a>' +
      '</td></tr>';
  }
  html += '</table>';
  g.innerHTML = html;
}
</script>
</body></html>"""


def build_site(root: Path, drugs_per_doc: int = 40, year: int = 2026,
               seed: int = 3) -> Dict[str, object]:
    """Write the fake site to `root`. Returns metadata incl. ground truth."""
    import json
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from make_formulary_pdf import make_formulary_pdf

    root = Path(root)
    (root / "assets").mkdir(parents=True, exist_ok=True)
    groups = sorted({p["group"] for p in PLANS})

    (root / "index.html").write_text(_INDEX, encoding="utf-8")
    (root / "plans.html").write_text(
        _PLANS % {"plans_json": json.dumps(PLANS)}, encoding="utf-8")
    (root / "drug-guides.html").write_text(
        _DRUG_GUIDES % {"groups_json": json.dumps(groups)}, encoding="utf-8")
    plan_dir = root / "plan"
    plan_dir.mkdir(exist_ok=True)
    for plan in PLANS:
        (plan_dir / f"{plan['id']}.html").write_text(
            _PLAN_DETAIL % {**plan, "year": year}, encoding="utf-8")

    # -- per-plan documents (what the drill-down goal has to come back with) --
    plan_docs: Dict[str, str] = {}
    plan_decoys: Dict[str, str] = {}
    plan_truth: Dict[str, int] = {}
    for i, plan in enumerate(PLANS):
        target = root / "assets" / f"{plan['id']}-{year}-comprehensive.pdf"
        gt = make_formulary_pdf(target, n_drugs=drugs_per_doc, blocks_per_page=2,
                                with_index=True, with_legend=True,
                                wrapped_rows=True, class_headings=True,
                                seed=seed + 50 + i)
        plan_docs[plan["id"]] = f"/assets/{target.name}"
        plan_truth[target.name] = len(gt["records"])
        decoy = root / "assets" / f"{plan['id']}-claim-form.pdf"
        make_formulary_pdf(decoy, n_drugs=3, blocks_per_page=1, with_index=False,
                           with_legend=False, wrapped_rows=False,
                           class_headings=False, seed=7 + i)
        plan_decoys[plan["id"]] = f"/assets/{decoy.name}"

    truth: Dict[str, int] = {}
    for i, grp in enumerate(groups):
        slug = grp.lower().replace(" ", "")
        target = root / "assets" / f"{slug}-{year}-comprehensive.pdf"
        gt = make_formulary_pdf(target, n_drugs=drugs_per_doc, blocks_per_page=2,
                                with_index=True, with_legend=True,
                                wrapped_rows=True, class_headings=True, seed=seed + i)
        truth[target.name] = len(gt["records"])
        # PA / ST criteria docs exist but are NOT drug lists -- the agent should
        # prefer the comprehensive one, and QA should reject these if parsed.
        for kind in ("pa", "st"):
            other = root / "assets" / f"{slug}-{year}-{kind}.pdf"
            make_formulary_pdf(other, n_drugs=6, blocks_per_page=1,
                               with_index=False, with_legend=False,
                               wrapped_rows=False, class_headings=False, seed=99 + i)
    return {"groups": groups, "plans": PLANS, "truth": truth, "year": year,
            # ground truth for the drill-down: plan id -> that plan's own drug
            # list, and the claim-form decoy that must never be chosen for it.
            "plan_docs": plan_docs, "plan_decoys": plan_decoys,
            "plan_truth": plan_truth}


class _Handler(SimpleHTTPRequestHandler):
    """Maps pretty URLs (/plans, /plan/<id>, /drug-guides) onto files."""

    def translate_path(self, path: str) -> str:  # noqa: D102
        clean = path.split("?", 1)[0].split("#", 1)[0]
        if clean in ("/", "/index.html"):
            clean = "/index.html"
        elif clean == "/plans":
            clean = "/plans.html"
        elif clean == "/drug-guides":
            clean = "/drug-guides.html"
        elif clean.startswith("/plan/") and not clean.endswith(".html"):
            clean = clean + ".html"
        return super().translate_path(clean)

    def log_message(self, *args) -> None:  # keep test output clean
        return


def serve(root: Path, port: int = 0) -> Tuple[str, ThreadingHTTPServer]:
    """Start the fake site. Returns (base_url, server); call server.shutdown()."""
    handler = partial(_Handler, directory=str(root))
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return f"http://127.0.0.1:{server.server_port}", server
