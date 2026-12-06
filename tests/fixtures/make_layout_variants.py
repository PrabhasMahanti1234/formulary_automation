"""Synthetic fixtures for the layout families that broke the parser.

Each builder here reproduces one *structural* trap found in a real payer
document, with exact ground truth returned alongside the PDF so tests compare
against what was written rather than against a hand-transcribed expectation.
The real documents these were reduced from are 1-10 MB and cannot be shipped.

* :func:`make_top_header_pdf` -- the Aetna trap. Two independent failures
  live here: the repeated column header sits *inside* the default 40pt top
  furniture band, and the front matter contains prose mentioning a drug name
  on one line and a tier on another, which a text-level "is this a data
  page?" test happily accepts.
* :func:`make_list_format_pdf` -- the Cigna shape. A multi-column abridged
  PDL with no tier column: bold therapeutic-class headings (including wrapped
  ones and ``(Cont.)`` continuations), entries wrapping onto indented lines,
  requirement codes in trailing parentheses, a stated lowercase/CAPITALS
  case convention, plus a side callout box that must *not* become drug rows.
* :func:`make_long_frontmatter_pdf` -- the CDPHP trap. Many pages of front
  matter and a long back-matter index around the drug list, so that the
  inferred page range is much wider than the range that actually holds rows.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import pymupdf

PAGE_W, PAGE_H = 612.0, 792.0
MARGIN = 40.0
FONT_BODY = "helv"
FONT_BOLD = "Helvetica-Bold"

__all__ = [
    "make_top_header_pdf", "make_list_format_pdf", "make_long_frontmatter_pdf",
]


def _save(doc, path: Union[str, Path]) -> int:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    n = doc.page_count
    doc.close()
    return n


# ---------------------------------------------------------------------------
# 1. Column header inside the top furniture band
# ---------------------------------------------------------------------------
_TOP_HEADER_Y = 30.0          # baseline; the row's bbox is y 22..32, i.e. well
                              # inside LayoutTemplate.header_band's 40pt default
_TOP_CONTENT_TOP = 56.0
_TOP_LINE_H = 12.0
_TOP_ROWS_PER_PAGE = 18

#: Front matter whose *text* satisfies a naive "mentions a drug name and a
#: tier" data-page test while containing no table at all.
_TOP_FRONT_MATTER = [
    "If you have general questions about prescription drug coverage, please",
    "call Member Services. You can ask us to waive a coverage restriction or",
    "quantity limit on your drug. To find out the drug name of a covered",
    "product, use the alphabetical listing that begins on the next section.",
    "",
    "Your cost share depends on which tier the drug is placed in. Tier",
    "placement is reviewed annually by the plan's pharmacy committee.",
]

_TOP_LEGEND = [("PA", "Prior Authorization required"),
               ("QL", "Quantity Limit applies"),
               ("ST", "Step Therapy required"),
               ("MO", "Mail Order available")]


def _top_columns() -> Tuple[float, float, float]:
    return MARGIN, 300.0, 400.0


def make_top_header_pdf(path: Union[str, Path], n_front_pages: int = 3,
                        n_data_pages: int = 4) -> Dict[str, Any]:
    """Build a formulary whose column header sits inside the top band.

    Drug names wrap over up to three physical lines, exactly as the real
    document does, so the tier-sentinel continuation rule is exercised once
    the column geometry is right.

    Returns ``{"records", "legend", "first_data_page", "last_data_page",
    "n_pages"}``; each record is ``{"name", "tier", "requirements",
    "therapeutic_class"}``.
    """
    doc = pymupdf.open()
    name_x, tier_x, req_x = _top_columns()

    for i in range(n_front_pages):
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_text((MARGIN, 60), f"About your 2026 drug list ({i + 1})",
                         fontsize=13, fontname=FONT_BOLD)
        y = 90.0
        for line in _TOP_FRONT_MATTER:
            if line:
                page.insert_text((MARGIN, y), line, fontsize=9, fontname=FONT_BODY)
            y += 14.0
        y += 14.0
        for code, desc in _TOP_LEGEND:
            page.insert_text((MARGIN, y), f"{code} - {desc}", fontsize=9, fontname=FONT_BODY)
            y += 14.0

    # (name lines, tier, requirements) -- the name is written over 1-3 lines
    classes: List[Tuple[str, List[Tuple[List[str], str, str]]]] = [
        ("OPIOID ANALGESICS", [
            (["buprenorphine patch weekly", "10mcg/hr, 15mcg/hr,", "5mcg/hr, 7.5mcg/hr"],
             "4", "QL (4 EA per 28 days) PA MO"),
            (["fentanyl patch 72 hour", "12mcg/hr, 25mcg/hr"], "4", "QL (10 EA per 30 days) PA"),
            (["methadone hcl tablet 10mg"], "3", "QL (90 EA per 30 days) MO"),
            (["morphine sulfate er tablet", "30mg, 60mg, 100mg"], "3", "MO"),
        ]),
        ("ANTIDIABETIC AGENTS", [
            (["metformin hcl tablet 500mg"], "1", ""),
            (["glipizide tablet 5mg, 10mg"], "1", "MO"),
            (["insulin glargine solution", "100 unit/ml"], "5", "PA MO"),
            (["sitagliptin tablet 100mg"], "2", "ST"),
        ]),
        ("CARDIOVASCULAR AGENTS", [
            (["amlodipine besylate tablet", "2.5mg, 5mg, 10mg"], "1", ""),
            (["atorvastatin calcium tablet", "10mg, 20mg, 40mg, 80mg"], "1", "MO"),
            (["sacubitril/valsartan tablet", "24mg; 26mg, 49mg; 51mg,", "97mg; 103mg"],
             "5", "PA QL (60 EA per 30 days)"),
            (["carvedilol tablet 3.125mg"], "2", ""),
        ]),
    ]

    lines: List[Tuple[str, str, str]] = []       # physical lines, in order
    records: List[Dict[str, Any]] = []
    for cls, drugs in classes:
        lines.append((cls, "", ""))
        for name_lines, tier, req in drugs:
            for j, part in enumerate(name_lines):
                lines.append((part, tier if j == 0 else "", req if j == 0 else ""))
            records.append({"name": " ".join(name_lines), "tier": tier,
                            "requirements": req, "therapeutic_class": cls})

    first_data_page = n_front_pages + 1
    page = None
    row_i = 0
    for idx, (nm, tier, req) in enumerate(lines):
        if idx % _TOP_ROWS_PER_PAGE == 0:
            page = doc.new_page(width=PAGE_W, height=PAGE_H)
            page.insert_text((name_x, _TOP_HEADER_Y), "Drug name",
                             fontsize=7.5, fontname=FONT_BOLD)
            page.insert_text((tier_x, _TOP_HEADER_Y), "Drug tier",
                             fontsize=7.5, fontname=FONT_BOLD)
            page.insert_text((req_x, _TOP_HEADER_Y), "Requirements/Limits",
                             fontsize=7.5, fontname=FONT_BOLD)
            row_i = 0
        y = _TOP_CONTENT_TOP + row_i * _TOP_LINE_H
        if nm:
            page.insert_text((name_x, y), nm, fontsize=8, fontname=FONT_BODY)
        if tier:
            page.insert_text((tier_x, y), tier, fontsize=8, fontname=FONT_BODY)
        if req:
            page.insert_text((req_x, y), req, fontsize=8, fontname=FONT_BODY)
        row_i += 1

    last_data_page = doc.page_count
    # pad the file out so the requested data-page count is honoured
    while doc.page_count - n_front_pages < n_data_pages:
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_text((name_x, _TOP_HEADER_Y), "Drug name", fontsize=7.5, fontname=FONT_BOLD)
        page.insert_text((tier_x, _TOP_HEADER_Y), "Drug tier", fontsize=7.5, fontname=FONT_BOLD)
        page.insert_text((req_x, _TOP_HEADER_Y), "Requirements/Limits",
                         fontsize=7.5, fontname=FONT_BOLD)
        page.insert_text((name_x, _TOP_CONTENT_TOP), "zolpidem tartrate tablet 5mg",
                         fontsize=8, fontname=FONT_BODY)
        page.insert_text((tier_x, _TOP_CONTENT_TOP), "2", fontsize=8, fontname=FONT_BODY)
        page.insert_text((req_x, _TOP_CONTENT_TOP), "QL (30 EA per 30 days)",
                         fontsize=8, fontname=FONT_BODY)
        records.append({"name": "zolpidem tartrate tablet 5mg", "tier": "2",
                        "requirements": "QL (30 EA per 30 days)",
                        "therapeutic_class": classes[-1][0]})
        last_data_page = doc.page_count

    n_pages = _save(doc, path)
    return {
        "records": records,
        "legend": dict(_TOP_LEGEND),
        "first_data_page": first_data_page,
        "last_data_page": last_data_page,
        "tier_domain": sorted({r["tier"] for r in records}),
        "n_pages": n_pages,
    }


# ---------------------------------------------------------------------------
# 2. List format (no tier column)
# ---------------------------------------------------------------------------
_LIST_TITLE = "Sample Health National Preferred 3-Tier Prescription Drug List"
_LIST_CASE_RULE = ("Generic medications are listed in all lowercase letters and "
                   "brand-name medications are listed in all CAPITAL letters.")
_LIST_COL_X = (36.0, 222.0, 408.0)
_LIST_INDENT = 8.0
_LIST_TOP = 70.0
_LIST_LINE_H = 15.0
_LIST_BOTTOM = 660.0
_LIST_BODY_SIZE = 9.0
_LIST_HEAD_SIZE = 11.0

#: ``(class heading, [(entry lines, expected name, codes)])``. An entry whose
#: text is given as several lines is written wrapped, with every line after
#: the first indented -- that indent is the only signal the parser has.
_LIST_CONTENT: List[Tuple[str, List[Tuple[List[str], str, Optional[str]]]]] = [
    ("AIDS/HIV", [
        (["APRETUDE"], "APRETUDE", None),
        (["BIKTARVY"], "BIKTARVY", None),
        (["PREZISTA ORAL SUSPENSION; 75", "MG, 150 MG TABLET"],
         "PREZISTA ORAL SUSPENSION; 75 MG, 150 MG TABLET", None),
    ]),
    ("Allergy/Nasal Sprays", [
        (["azelastine 0.1% spray (QL)"], "azelastine 0.1% spray", "QL"),
        (["epinephrine auto-injector (QL) (by", "MYLAN SPECIALTY, TEVA USA)"],
         "epinephrine auto-injector (by MYLAN SPECIALTY, TEVA USA)", "QL"),
        (["GRASTEK (PA)"], "GRASTEK", "PA"),
    ]),
    ("Asthma/COPD/Respiratory", [
        (["OFEV (PA, QL)"], "OFEV", "PA, QL"),
        (["TRACLEER 32 MG TABLET FOR", "SUSPENSION (PA, QL)"],
         "TRACLEER 32 MG TABLET FOR SUSPENSION", "PA, QL"),
        (["UPTRAVI TABLET, TITRATION PACK", "(PA, QL)"],
         "UPTRAVI TABLET, TITRATION PACK", "PA, QL"),
        (["XOLAIR (PA, QL)"], "XOLAIR", "PA, QL"),
    ]),
    ("Blood Pressure/\nHeart Medications", [
        (["amlodipine"], "amlodipine", None),
        (["labetalol 100 mg, 200 mg, 300 mg", "tablet"],
         "labetalol 100 mg, 200 mg, 300 mg tablet", None),
        (["ENTRESTO SPRINKLE (QL)"], "ENTRESTO SPRINKLE", "QL"),
        (["metoprolol er"], "metoprolol er", None),
    ]),
    ("Cancer", [
        (["ALECENSA (PA, QL)"], "ALECENSA", "PA, QL"),
        (["YONSA (PA, QL)"], "YONSA", "PA, QL"),
        (["ZELBORAF (PA, QL)"], "ZELBORAF", "PA, QL"),
        (["methotrexate tablet; 50 mg/2 ml,", "250 mg/10 ml vial"],
         "methotrexate tablet; 50 mg/2 ml, 250 mg/10 ml vial", None),
    ]),
    ("Cholesterol Medications", [
        (["atorvastatin (QL)"], "atorvastatin", "QL"),
        (["fenofibrate tablet (ST)"], "fenofibrate tablet", "ST"),
        (["NEXLETOL (PA)"], "NEXLETOL", "PA"),
        (["REPATHA PUSHTRONEX, SURECLICK,", "SYRINGE (PA)"],
         "REPATHA PUSHTRONEX, SURECLICK, SYRINGE", "PA"),
        (["rosuvastatin (QL)"], "rosuvastatin", "QL"),
    ]),
    ("Cold/Cough Medications", [
        (["benzonatate"], "benzonatate", None),
        (["brompheniramine-", "pseudoephedrine-dm"],
         "brompheniramine-pseudoephedrine-dm", None),
    ]),
    ("Diabetes", [
        (["FARXIGA (QL, ST)"], "FARXIGA", "QL, ST"),
        (["metformin er (QL)"], "metformin er", "QL"),
        (["OMNIPOD 5 (G6-LIBRE 2 PLUS) (QL)"], "OMNIPOD 5 (G6-LIBRE 2 PLUS)", "QL"),
        (["PAXLOVID (EUA)"], "PAXLOVID", "EUA"),
    ]),
    ("Skin Conditions", [
        (["clindamycin gel, lotion, solution"], "clindamycin gel, lotion, solution", None),
        (["DUPIXENT (PA, QL)"], "DUPIXENT", "PA, QL"),
        (["triamcinolone cream, ointment"], "triamcinolone cream, ointment", None),
    ]),
]

#: A callout box that shares no left edge with the drug columns. Its prose
#: must never reach the records.
_LIST_SIDE_BOX = [
    "View your drug list online, 24/7",
    "This document was last updated on 10/01/2025. Go online",
    "to see the most up-to-date information about the",
    "medications your plan covers.",
]


def _case_of(name: str) -> Optional[str]:
    letters = [c for c in name if c.isalpha()]
    if not letters:
        return None
    return "generic" if any(c.islower() for c in letters) else "brand"


class _ListPager:
    """Fills three text columns top-to-bottom, then starts a new page."""

    def __init__(self, doc):
        self.doc = doc
        self.page_index: Optional[int] = None
        self.col = 0
        self.y = _LIST_TOP
        self.data_pages: List[int] = []

    def _new_page(self) -> None:
        page = self.doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_text((MARGIN, 40.0), _LIST_TITLE, fontsize=12, fontname=FONT_BOLD)
        page.insert_text((MARGIN, PAGE_H - 30.0), _LIST_CASE_RULE,
                         fontsize=8, fontname=FONT_BODY)
        self.page_index = page.number
        self.data_pages.append(page.number + 1)
        self.col = 0
        self.y = _LIST_TOP

    def _room_for(self, n_lines: int) -> None:
        """Reserve ``n_lines`` in the current column without splitting them."""
        if self.page_index is None:
            self._new_page()
            return
        if self.y + n_lines * _LIST_LINE_H <= _LIST_BOTTOM:
            return
        self.col += 1
        self.y = _LIST_TOP
        if self.col >= len(_LIST_COL_X):
            self._new_page()

    def write(self, text: str, *, bold: bool, indent: bool) -> None:
        page = self.doc[self.page_index]
        x = _LIST_COL_X[self.col] + (_LIST_INDENT if indent else 0.0)
        page.insert_text((x, self.y), text,
                         fontsize=_LIST_HEAD_SIZE if bold else _LIST_BODY_SIZE,
                         fontname=FONT_BOLD if bold else FONT_BODY)
        self.y += _LIST_LINE_H


def make_list_format_pdf(path: Union[str, Path], repeat: int = 3) -> Dict[str, Any]:
    """Build a list-format (no tier column) PDL and return exact ground truth.

    ``repeat`` re-emits the class list that many times with a numeric suffix
    on each class name, so the document is several pages long and a class
    genuinely splits across a column/page boundary (which is what makes the
    ``(Cont.)`` heading appear).

    Returns ``{"records", "classes", "case_rule", "column_starts",
    "first_data_page", "last_data_page", "n_pages"}``; each record is
    ``{"name", "requirements", "therapeutic_class", "case_convention"}``.
    """
    doc = pymupdf.open()
    cover = doc.new_page(width=PAGE_W, height=PAGE_H)
    cover.insert_text((MARGIN, 120), _LIST_TITLE, fontsize=16, fontname=FONT_BOLD)
    cover.insert_text((MARGIN, 160), "Coverage as of January 1, 2026",
                      fontsize=10, fontname=FONT_BODY)
    cover.insert_text((MARGIN, 200), _LIST_CASE_RULE, fontsize=10, fontname=FONT_BODY)
    cover.insert_text((MARGIN, 230), "Medications are listed in alphabetical order by condition.",
                      fontsize=10, fontname=FONT_BODY)

    pager = _ListPager(doc)
    records: List[Dict[str, Any]] = []
    classes: List[str] = []
    side_box_done = False

    for rep in range(repeat):
        for cls, entries in _LIST_CONTENT:
            cls_name = cls if rep == 0 else f"{cls} {rep + 1}"
            head_lines = cls_name.split("\n")
            # A heading that wraps is rejoined the way a reader reads it:
            # a trailing "/" or "-" was part of the token, anything else
            # took a space at the line break.
            display = head_lines[0]
            for extra in head_lines[1:]:
                display += extra if display.endswith(("-", "/")) else " " + extra
            # a heading plus at least its first entry must stay together
            pager._room_for(len(head_lines) + 1)
            started_on = pager.page_index
            started_col = pager.col
            for i, hl in enumerate(head_lines):
                pager.write(hl, bold=True, indent=False)
            classes.append(display)
            for lines, name, codes in entries:
                pager._room_for(len(lines))
                if (pager.page_index, pager.col) != (started_on, started_col):
                    # the class continues in a new column/page: repeat the
                    # heading with a "(Cont.)" marker, as real PDLs do
                    for i, hl in enumerate(head_lines):
                        suffix = " (Cont.)" if i == len(head_lines) - 1 else ""
                        pager.write(hl + suffix, bold=True, indent=False)
                    started_on, started_col = pager.page_index, pager.col
                for i, line in enumerate(lines):
                    pager.write(line, bold=False, indent=i > 0)
                records.append({"name": name, "requirements": codes,
                                "therapeutic_class": display,
                                "case_convention": _case_of(name)})
            if not side_box_done and pager.page_index is not None:
                page = doc[pager.page_index]
                y = 300.0
                for line in _LIST_SIDE_BOX:
                    page.insert_text((285.8, y), line, fontsize=8, fontname=FONT_BODY)
                    y += 14.0
                side_box_done = True

    first_data_page = pager.data_pages[0]
    last_data_page = pager.data_pages[-1]

    back = doc.new_page(width=PAGE_W, height=PAGE_H)
    back.insert_text((MARGIN, 100), "Legal notices", fontsize=13, fontname=FONT_BOLD)
    back.insert_text((MARGIN, 130),
                     "Sample Health reserves the right to make changes to this drug list.",
                     fontsize=9, fontname=FONT_BODY)

    n_pages = _save(doc, path)
    return {
        "records": records,
        "classes": classes,
        "case_rule": _LIST_CASE_RULE,
        "column_starts": list(_LIST_COL_X),
        "first_data_page": first_data_page,
        "last_data_page": last_data_page,
        "n_pages": n_pages,
    }


# ---------------------------------------------------------------------------
# 3. Long front matter + a long back-matter index
# ---------------------------------------------------------------------------
_FM_HEADER_Y = 88.0
_FM_CONTENT_TOP = 112.0
_FM_LINE_H = 16.0
_FM_ROWS_PER_PAGE = 24
_FM_NAME_X, _FM_TIER_X, _FM_REQ_X = 54.0, 330.0, 420.0

_FM_STEMS = ["acetaminophen", "amoxicillin", "atenolol", "budesonide", "cetirizine",
             "clopidogrel", "duloxetine", "enalapril", "famotidine", "gabapentin",
             "hydralazine", "ibuprofen", "lamotrigine", "metoprolol", "naproxen",
             "olanzapine", "pantoprazole", "quetiapine", "ranitidine", "sertraline",
             "tamsulosin", "valsartan", "warfarin", "zonisamide"]
_FM_FORMS = ["tab", "cap", "tab dr", "cap er 24h", "sol"]
_FM_STRENGTHS = ["5 mg", "10 mg", "25 mg", "50 mg", "100 mg", "200 mg"]
_FM_REQS = ["", "QL 30 / 30 DAYS", "PA", "QLC 90 / 84 DAYS", "ST"]


def make_long_frontmatter_pdf(path: Union[str, Path], n_front_pages: int = 7,
                              n_data_pages: int = 12, n_index_pages: int = 20
                              ) -> Dict[str, Any]:
    """Build a drug list buried between long front matter and a long index.

    The point of the fixture is the *page range*: a page-coverage check that
    measures missing pages against the template's inferred first/last data
    page reports every front- and back-matter page as a hole, and the index
    at the end as one enormous gap.

    Returns ``{"records", "legend", "first_data_page", "last_data_page",
    "n_index_pages", "n_pages"}``.
    """
    doc = pymupdf.open()
    for i in range(n_front_pages):
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_text((MARGIN, 70), f"Commercial Clinical Formulary 2026 ({i + 1})",
                         fontsize=13, fontname=FONT_BOLD)
        y = 110.0
        for line in [
            "Non-discrimination notice: this plan complies with applicable Federal",
            "civil rights laws. If you need help understanding the drug name of a",
            "covered product, or which tier it is placed in, call Member Services.",
            "This formulary may change during the plan year.",
        ]:
            page.insert_text((MARGIN, y), line, fontsize=9, fontname=FONT_BODY)
            y += 16.0
        y += 16.0
        for code, desc in [("PA", "Prior Authorization required"),
                           ("QL", "Quantity Limit applies"),
                           ("ST", "Step Therapy required")]:
            page.insert_text((MARGIN, y), f"{code} - {desc}", fontsize=9, fontname=FONT_BODY)
            y += 16.0

    records: List[Dict[str, Any]] = []
    first_data_page = n_front_pages + 1
    idx = 0
    for p in range(n_data_pages):
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_text((_FM_NAME_X, _FM_HEADER_Y), "DRUG NAME",
                         fontsize=8, fontname=FONT_BOLD)
        page.insert_text((_FM_TIER_X, _FM_HEADER_Y), "DRUG TIER",
                         fontsize=8, fontname=FONT_BOLD)
        page.insert_text((_FM_REQ_X, _FM_HEADER_Y), "REQUIREMENTS/LIMITS",
                         fontsize=8, fontname=FONT_BOLD)
        for r in range(_FM_ROWS_PER_PAGE):
            stem = _FM_STEMS[idx % len(_FM_STEMS)]
            name = (f"{stem} {_FM_STRENGTHS[idx % len(_FM_STRENGTHS)]} "
                    f"{_FM_FORMS[idx % len(_FM_FORMS)]}")
            tier = str((idx % 5) + 1)
            req = _FM_REQS[idx % len(_FM_REQS)]
            y = _FM_CONTENT_TOP + r * _FM_LINE_H
            page.insert_text((_FM_NAME_X, y), name, fontsize=8, fontname=FONT_BODY)
            page.insert_text((_FM_TIER_X, y), tier, fontsize=8, fontname=FONT_BODY)
            if req:
                page.insert_text((_FM_REQ_X, y), req, fontsize=8, fontname=FONT_BODY)
            records.append({"name": name, "tier": tier, "requirements": req,
                            "therapeutic_class": None})
            idx += 1
    last_data_page = doc.page_count

    names = sorted({r["name"].split(" ")[0] for r in records})
    per_page = 40
    for i in range(n_index_pages):
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        page.insert_text((MARGIN, 70), "Alphabetical listing of drugs",
                         fontsize=12, fontname=FONT_BOLD)
        for j in range(per_page):
            nm = names[(i * per_page + j) % len(names)]
            y = 100.0 + j * 15.0
            page.insert_text((MARGIN, y), nm, fontsize=8, fontname=FONT_BODY)
            page.insert_text((MARGIN + 220, y), str((i * per_page + j) % 97 + 1),
                             fontsize=8, fontname=FONT_BODY)

    n_pages = _save(doc, path)
    return {
        "records": records,
        "legend": {"PA": "Prior Authorization required",
                   "QL": "Quantity Limit applies",
                   "ST": "Step Therapy required"},
        "first_data_page": first_data_page,
        "last_data_page": last_data_page,
        "n_index_pages": n_index_pages,
        "n_pages": n_pages,
    }
