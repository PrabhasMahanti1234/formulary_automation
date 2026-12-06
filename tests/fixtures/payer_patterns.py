"""Five fake payer sites, one per real-world navigation *shape*.

Fixing payers one at a time does not scale: there are hundreds of them and
they redesign. What does scale is noticing that almost every payer's drug list
sits behind one of a small number of navigation shapes, and proving the agent
clears each shape. These five cover what we have actually seen in the wild:

    build_cascade_site()        plan type -> state -> county -> plan name,
                                four DEPENDENT selects, each populated by JS
                                only once the one above it is answered
                                (Aetna; also UnitedHealthcare, Cigna, most
                                Blue Cross plans)
    build_zip_then_cards_site() ZIP -> "Find plans" -> plan cards -> each
                                card's detail page -> that plan's formulary
                                (Humana, and every Medicare plan finder)
    build_direct_list_site()    a plain server-rendered page that just lists
                                the formulary PDFs (small regional payers,
                                most Medicaid PDL pages)
    build_year_radio_site()     plan-type select + REQUIRED plan-year radio
                                group + submit, where 2025 and 2026 give
                                different documents (Humana's drug guide)
    build_two_step_site()       state -> submit -> a NEW page with a plan
                                select -> submit -> the formulary list
                                (multi-page wizards)

Every builder writes real PDFs with `make_formulary_pdf`, plants at least one
DECOY document that looks formulary-adjacent and is not a drug list, and
returns its own ground truth, so a test can assert both "found the right
document" and "never picked the decoy".

Each returns ``{"root": Path, "truth": {...}}`` and is served by the same
`serve()` helper as `fake_payer_site`.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parent))
from make_formulary_pdf import make_formulary_pdf  # noqa: E402
from fake_payer_site import serve  # noqa: E402,F401  (re-exported for tests)

YEAR = 2026


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def _pdf(root: Path, name: str, n_drugs: int = 4, seed: int = 0) -> str:
    """Write one PDF under /assets and return its site-relative URL."""
    target = root / "assets" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    make_formulary_pdf(target, n_drugs=n_drugs, blocks_per_page=1,
                       with_index=False, with_legend=False, wrapped_rows=False,
                       class_headings=False, seed=seed)
    return f"/assets/{name}"


# =====================================================================
# 1. the Aetna shape: four dependent selects
# =====================================================================

# plan type -> state -> county -> plan names. Dict order is the order the site
# renders its options in, and therefore the path an agent with no geography in
# its context takes: first option at every level.
CASCADE: Dict[str, Dict[str, Dict[str, List[str]]]] = {
    "Individual and Family": {
        "New York": {"36061 - New York": ["Acme Silver EPO", "Acme Gold EPO"]},
        "Texas": {"48201 - Harris": ["Acme Bronze HMO"]},
    },
    "Medicare": {
        "New York": {"36061 - New York": ["Acme Medicare Advantage PPO",
                                          "Acme Medicare HMO"]},
        "Texas": {"48201 - Harris": ["Acme Medicare Value HMO"]},
    },
    "Medicaid": {
        "New York": {"36061 - New York": ["Acme Managed Medicaid"]},
    },
}

_CASCADE_HTML = """<!doctype html><html><head><title>Find a drug guide</title></head>
<body>
<h1>Find a drug guide</h1>
<p>Tell us about your plan and we will show you its covered drug list.</p>

<label for="plantype">Select plan type *</label>
<select id="plantype" name="plantype" onchange="onType()">
  <option value="">- Select -</option>
%(type_options)s
</select>

<label for="state">State *</label>
<select id="state" name="state" onchange="onState()" disabled>
  <option value="">- Select -</option>
</select>

<label for="county">County *</label>
<select id="county" name="county" onchange="onCounty()" disabled>
  <option value="">- Select -</option>
</select>

<label for="planname">Plan name *</label>
<select id="planname" name="planname" disabled>
  <option value="">- Select -</option>
</select>

<button id="findguide" onclick="findGuide()">Find drug guide</button>
<div id="results"></div>

<script>
const TREE = %(tree_json)s;
const YEAR = "%(year)s";
const DECOY = "%(decoy)s";

function reset(el) {
  el.innerHTML = '<option value="">- Select -</option>';
  el.disabled = true;
}
function fill(el, values) {
  let html = '<option value="">- Select -</option>';
  for (const v of values) { html += '<option value="' + v + '">' + v + '</option>'; }
  el.innerHTML = html;
  el.disabled = false;
}
function typeEl()   { return document.getElementById('plantype'); }
function stateEl()  { return document.getElementById('state'); }
function countyEl() { return document.getElementById('county'); }
function planEl()   { return document.getElementById('planname'); }

// Each handler populates ONLY the next control, exactly like a server-driven
// cascade: nothing below it exists until the level above is answered.
function onType() {
  reset(countyEl()); reset(planEl());
  const t = typeEl().value;
  if (!t) { reset(stateEl()); return; }
  fill(stateEl(), Object.keys(TREE[t]));
}
function onState() {
  reset(planEl());
  const t = typeEl().value, s = stateEl().value;
  if (!t || !s) { reset(countyEl()); return; }
  fill(countyEl(), Object.keys(TREE[t][s]));
}
function onCounty() {
  const t = typeEl().value, s = stateEl().value, c = countyEl().value;
  if (!t || !s || !c) { reset(planEl()); return; }
  fill(planEl(), TREE[t][s][c]);
}
function slug(s) {
  return s.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
}
function findGuide() {
  const p = planEl().value;
  const r = document.getElementById('results');
  if (!p) { r.innerHTML = '<p>Please complete every field above.</p>'; return; }
  r.innerHTML = '<h2>' + p + ' &mdash; ' + YEAR + ' drug guide</h2>' +
    '<ul>' +
    '<li><a href="/assets/' + slug(p) + '-' + YEAR + '-comprehensive.pdf">' +
      YEAR + ' Comprehensive Formulary (drug list) - English</a></li>' +
    '<li><a href="' + DECOY + '">Prescription drug claim form</a></li>' +
    '</ul>';
}
</script>
</body></html>"""


def build_cascade_site(root: Path, year: int = YEAR) -> Dict[str, Any]:
    """plan type -> state -> county -> plan name, then the plan's drug guide."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)

    formularies: Dict[str, str] = {}
    by_plan_type: Dict[str, List[str]] = {}
    seed = 0
    for plan_type, states in CASCADE.items():
        by_plan_type[plan_type] = []
        for counties in states.values():
            for plans in counties.values():
                for plan in plans:
                    seed += 1
                    url = _pdf(root, f"{slug(plan)}-{year}-comprehensive.pdf",
                               seed=seed)
                    formularies[plan] = url
                    by_plan_type[plan_type].append(url)

    decoy = _pdf(root, "prescription-claim-form.pdf", n_drugs=2, seed=901)

    options = "\n".join(f'  <option value="{t}">{t}</option>' for t in CASCADE)
    (root / "index.html").write_text(_CASCADE_HTML % {
        "type_options": options, "tree_json": json.dumps(CASCADE),
        "year": year, "decoy": decoy}, encoding="utf-8")

    # The path an agent with no geography in its context takes: first option at
    # every level of the cascade.
    first_type = next(iter(CASCADE))
    first_state = next(iter(CASCADE[first_type]))
    first_county = next(iter(CASCADE[first_type][first_state]))
    default_plan = CASCADE[first_type][first_state][first_county][0]

    return {"root": root, "truth": {
        "start": "/index.html",
        "year": year,
        "formularies": formularies,
        "by_plan_type": by_plan_type,
        "default_plan": default_plan,
        "default_doc": formularies[default_plan],
        # steering the cascade with context instead of taking first-of-each
        "texas_context": {"state": "Texas", "county": "48201"},
        "texas_doc": formularies["Acme Bronze HMO"],
        "decoys": [decoy],
    }}


# =====================================================================
# 2. the Humana/plan-finder shape: ZIP -> cards -> per-plan detail
# =====================================================================

CARD_PLANS = [
    {"id": "H1234-001", "name": "Acme Choice (PPO)", "premium": "$0.00",
     "type": "Medicare Advantage Plan"},
    {"id": "H1234-002", "name": "Acme Value (HMO)", "premium": "$18.00",
     "type": "Medicare Advantage Plan"},
    {"id": "S5678-045", "name": "Acme Rx Saver (PDP)", "premium": "$4.50",
     "type": "Prescription Drug Plan"},
]

_CARDS_HTML = """<!doctype html><html><head><title>Find plans</title></head><body>
<h1>Find plans in your area</h1>
<label for="zip">ZIP code</label>
<input id="zip" name="zip" type="text" placeholder="Enter your ZIP code">
<button id="findplans" onclick="render()">Find plans</button>
<div id="results"></div>
<script>
const PLANS = %(plans_json)s;
function render() {
  const z = document.getElementById('zip').value.trim();
  const r = document.getElementById('results');
  if (!/^\\d{5}$/.test(z)) { r.innerHTML = '<p>Please enter a valid ZIP code.</p>'; return; }
  let html = '<h2>' + PLANS.length + ' plans available in ' + z + '</h2>';
  for (const p of PLANS) {
    html += '<div class="card"><h3>' + p.type + ' &bull; ' + p.id + '</h3>' +
            '<p>' + p.name + '</p><p>Monthly premium ' + p.premium + '</p>' +
            '<a href="/plan/' + p.id + '.html">View plan details</a></div>';
  }
  r.innerHTML = html;
}
</script>
</body></html>"""

# The claim form is the trap: a PDF, on the plan's own page, whose label says
# "prescription drug". Picking it instead of the formulary is the failure mode
# every per-plan drill-down has to avoid.
_CARD_DETAIL_HTML = """<!doctype html><html><head><title>%(id)s</title></head><body>
<h1>%(name)s</h1>
<p>%(type)s &bull; %(id)s</p>
<h2>Prescription drug coverage</h2>
<ul>
  <li><a href="%(formulary)s">%(year)s Comprehensive Formulary (drug list)</a></li>
  <li><a href="%(decoy)s">Prescription drug claim form</a></li>
</ul>
</body></html>"""


def build_zip_then_cards_site(root: Path, year: int = YEAR) -> Dict[str, Any]:
    """ZIP -> JS plan cards -> each plan's own detail page and formulary."""
    root = Path(root)
    (root / "plan").mkdir(parents=True, exist_ok=True)

    (root / "index.html").write_text(
        _CARDS_HTML % {"plans_json": json.dumps(CARD_PLANS)}, encoding="utf-8")

    formularies: Dict[str, str] = {}
    decoys: List[str] = []
    for i, plan in enumerate(CARD_PLANS):
        formulary = _pdf(root, f"{plan['id']}-{year}-comprehensive.pdf", seed=100 + i)
        decoy = _pdf(root, f"{plan['id']}-claim-form.pdf", n_drugs=2, seed=200 + i)
        formularies[plan["id"]] = formulary
        decoys.append(decoy)
        (root / "plan" / f"{plan['id']}.html").write_text(
            _CARD_DETAIL_HTML % {**plan, "year": year, "formulary": formulary,
                                 "decoy": decoy}, encoding="utf-8")

    return {"root": root, "truth": {
        "start": "/index.html",
        "year": year,
        "contracts": sorted(p["id"] for p in CARD_PLANS),
        "formularies": formularies,
        "decoys": decoys,
    }}


# =====================================================================
# 3. the plain-list shape: no form at all
# =====================================================================

_DIRECT_HTML = """<!doctype html><html><head><title>Drug lists</title></head><body>
<h1>%(year)s drug lists</h1>
<p>Choose your plan's covered drug list below.</p>
<ul>
%(rows)s
</ul>
<h2>Other resources</h2>
<ul>
  <li><a href="%(directory)s">%(year)s Provider Directory</a></li>
  <li><a href="%(sob)s">Summary of Benefits</a></li>
</ul>
</body></html>"""

DIRECT_PLANS = ["Acme Community HMO", "Acme Statewide PPO", "Acme Essential PDP"]


def build_direct_list_site(root: Path, year: int = YEAR) -> Dict[str, Any]:
    """A server-rendered page that simply lists a formulary PDF per plan."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)

    formularies: Dict[str, str] = {}
    rows = []
    for i, plan in enumerate(DIRECT_PLANS):
        url = _pdf(root, f"{slug(plan)}-{year}-comprehensive.pdf", seed=300 + i)
        formularies[plan] = url
        rows.append(f'  <li>{plan} &mdash; '
                    f'<a href="{url}">{year} Comprehensive Formulary</a></li>')

    directory = _pdf(root, f"{year}-provider-directory.pdf", n_drugs=2, seed=401)
    sob = _pdf(root, f"{year}-summary-of-benefits.pdf", n_drugs=2, seed=402)

    (root / "index.html").write_text(_DIRECT_HTML % {
        "year": year, "rows": "\n".join(rows), "directory": directory,
        "sob": sob}, encoding="utf-8")

    return {"root": root, "truth": {
        "start": "/index.html",
        "year": year,
        "formularies": formularies,
        "decoys": [directory, sob],
    }}


# =====================================================================
# 4. the Humana drug-guide shape: plan type + REQUIRED plan-year radios
# =====================================================================

RADIO_PLAN_TYPES = ["Medicare Advantage", "Prescription Drug Plan", "Group Medicare"]
RADIO_YEARS = ["2025", "2026"]

_RADIO_HTML = """<!doctype html><html><head><title>Drug guide finder</title></head>
<body>
<h1>Find your drug guide</h1>
<p>* Required fields</p>
<label for="plantype">Plan type *</label>
<select id="plantype" name="plantype">
  <option value="">- Select -</option>
%(type_options)s
</select>
<fieldset>
  <legend>Plan year *</legend>
%(year_radios)s
</fieldset>
<button id="showguide" onclick="show()">Show drug list</button>
<div id="results"></div>
<script>
function slug(s) {
  return s.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
}
function show() {
  const t = document.getElementById('plantype').value;
  const y = document.querySelector('input[name=planyear]:checked');
  const r = document.getElementById('results');
  if (!t || !y) { r.innerHTML = '<p>Please choose a plan type and a plan year.</p>'; return; }
  const base = slug(t) + '-' + y.value;
  r.innerHTML = '<h2>' + t + ' &mdash; ' + y.value + '</h2><ul>' +
    '<li><a href="/assets/' + base + '-comprehensive.pdf">Comprehensive Formulary - English</a></li>' +
    '<li><a href="/assets/' + base + '-pa.pdf">Prior Authorization criteria</a></li>' +
    '</ul>';
}
</script>
</body></html>"""


def build_year_radio_site(root: Path, year: int = YEAR) -> Dict[str, Any]:
    """A plan-type select plus a required plan-year radio group."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)

    formularies: Dict[str, str] = {}
    decoys: List[str] = []
    seed = 500
    for plan_type in RADIO_PLAN_TYPES:
        for plan_year in RADIO_YEARS:
            seed += 1
            base = f"{slug(plan_type)}-{plan_year}"
            formularies[f"{plan_type}|{plan_year}"] = _pdf(
                root, f"{base}-comprehensive.pdf", seed=seed)
            decoys.append(_pdf(root, f"{base}-pa.pdf", n_drugs=2, seed=seed + 40))

    type_options = "\n".join(f'  <option value="{t}">{t}</option>'
                             for t in RADIO_PLAN_TYPES)
    year_radios = "\n".join(
        f'  <label for="y{y}">{y}</label>'
        f'<input type="radio" id="y{y}" name="planyear" value="{y}">'
        for y in RADIO_YEARS)
    (root / "index.html").write_text(_RADIO_HTML % {
        "type_options": type_options, "year_radios": year_radios},
        encoding="utf-8")

    default_type = RADIO_PLAN_TYPES[0]
    return {"root": root, "truth": {
        "start": "/index.html",
        "year": year,
        "plan_types": RADIO_PLAN_TYPES,
        "years": RADIO_YEARS,
        "formularies": formularies,
        "default_type": default_type,
        "decoys": decoys,
    }}


# =====================================================================
# 5. the multi-page wizard: state -> submit -> plan -> submit -> list
# =====================================================================

WIZARD_STATES = ["New York", "Texas"]
WIZARD_PLANS = [("Acme Choice PPO", "acme-choice-ppo"),
                ("Acme Value HMO", "acme-value-hmo")]

_STEP1_HTML = """<!doctype html><html><head><title>Where do you live?</title></head>
<body>
<h1>Find your drug list</h1>
<form action="/step2.html" method="get">
  <label for="state">State *</label>
  <select id="state" name="state">
    <option value="">- Select -</option>
%(state_options)s
  </select>
  <button id="continue" type="submit">Continue</button>
</form>
</body></html>"""

_STEP2_HTML = """<!doctype html><html><head><title>Choose your plan</title></head>
<body>
<h1>Choose your plan</h1>
<label for="plan">Plan *</label>
<select id="plan" name="plan">
  <option value="">- Select -</option>
%(plan_options)s
</select>
<button id="showlist" onclick="go()">View drug list</button>
<script>
function go() {
  const v = document.getElementById('plan').value;
  if (!v) { return; }
  location.href = '/formulary-' + v + '.html';
}
</script>
</body></html>"""

_STEP3_HTML = """<!doctype html><html><head><title>%(name)s drug list</title></head>
<body>
<h1>%(name)s</h1>
<h2>%(year)s covered drugs</h2>
<ul>
  <li><a href="%(formulary)s">%(year)s Comprehensive Formulary (drug list)</a></li>
  <li><a href="%(decoy)s">Step Therapy criteria</a></li>
</ul>
</body></html>"""


def build_two_step_site(root: Path, year: int = YEAR) -> Dict[str, Any]:
    """A genuine multi-page wizard: each submit lands on a NEW page."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)

    state_options = "\n".join(f'    <option value="{s}">{s}</option>'
                              for s in WIZARD_STATES)
    plan_options = "\n".join(f'  <option value="{code}">{name}</option>'
                             for name, code in WIZARD_PLANS)
    (root / "index.html").write_text(
        _STEP1_HTML % {"state_options": state_options}, encoding="utf-8")
    (root / "step2.html").write_text(
        _STEP2_HTML % {"plan_options": plan_options}, encoding="utf-8")

    formularies: Dict[str, str] = {}
    decoys: List[str] = []
    for i, (name, code) in enumerate(WIZARD_PLANS):
        formulary = _pdf(root, f"{code}-{year}-comprehensive.pdf", seed=600 + i)
        decoy = _pdf(root, f"{code}-{year}-st.pdf", n_drugs=2, seed=700 + i)
        formularies[name] = formulary
        decoys.append(decoy)
        (root / f"formulary-{code}.html").write_text(
            _STEP3_HTML % {"name": name, "year": year, "formulary": formulary,
                           "decoy": decoy}, encoding="utf-8")

    return {"root": root, "truth": {
        "start": "/index.html",
        "year": year,
        "formularies": formularies,
        "default_plan": WIZARD_PLANS[0][0],
        "default_doc": formularies[WIZARD_PLANS[0][0]],
        "decoys": decoys,
    }}


BUILDERS = {
    "cascade": build_cascade_site,
    "zip_then_cards": build_zip_then_cards_site,
    "direct_list": build_direct_list_site,
    "year_radio": build_year_radio_site,
    "two_step": build_two_step_site,
}
