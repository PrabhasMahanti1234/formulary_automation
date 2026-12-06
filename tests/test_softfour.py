"""Soft-404 detection, against the real markup shapes that caused the bug.

Every "dead" fixture below is modelled on a page that actually returned
HTTP 200 during the 2026-09-10 seed audit.
"""
from __future__ import annotations

from formularyone.softfour import (detect_soft_404, looks_like_soft_404,
                                   visible_text)

ALIGNMENT = """
<html><head><title>Alignment Health Plan</title></head><body>
<nav><a href="/">Home</a><a href="/find-care">Find Care</a></nav>
<h1>Page not Found</h1>
<p>The page you requested was not found. Please check the address or use the
menu above.</p>
<footer>Y0141_26471EN_M</footer>
</body></html>
"""

AMBETTER = """
<html><body><header>Ambetter Health</header>
<h2>Hmm...</h2><p>we can't seem to find the page you're looking for.</p>
</body></html>
"""

MOLINA = """
<html><body><div class="branding">Molina Healthcare</div>
<h1>Oops!</h1>
<p>The web page address you are looking for may have moved or is temporarily
unavailable.</p></body></html>
"""

BRIGHT = """
<html><body>
<h1>Bright HealthCare</h1>
<p>Bright Healthcare will officially shut down all health plan operations
effective 12/31/2024. Bright HealthCare is no longer offering health insurance
plans, including Individual and Family (ACA), Medicare Advantage, and Small
Group plans.</p>
</body></html>
"""

# A genuine formulary index page: it happens to contain the words "page not
# found" inside a script, and plenty of formulary vocabulary.
REAL_FORMULARY = """
<html><head><title>2026 Formularies</title>
<script>window.onerror=function(){console.log("page not found")}</script>
</head><body>
<h1>2026 Medicare Formulary and Drug List</h1>
<p>Select your plan to view the comprehensive formulary. Drugs may be subject
to prior authorization, step therapy or a quantity limit, and are grouped by
tier.</p>
<ul>
<li><a href="/2026MedicareStandard.pdf">2026 Medicare Standard Formulary</a></li>
<li><a href="/2026MedicareEnhanced.pdf">2026 Medicare Enhanced Formulary</a></li>
</ul>
""" + ("<p>tier 1 preferred generic drug list prior authorization</p>" * 400) + """
</body></html>
"""


# -- the cases that broke the seed audit -----------------------------------

def test_alignment_soft_404_is_caught():
    r = detect_soft_404(ALIGNMENT, status=200,
                        url="https://www.alignmenthealthplan.com/plan-documents")
    assert r.soft_404 is True
    assert r.defunct is False
    assert bool(r) is True
    assert "not-found" in r.reason
    assert "alignmenthealthplan.com" in r.reason


def test_ambetter_soft_404_is_caught():
    assert detect_soft_404(AMBETTER).soft_404 is True


def test_molina_branded_404_is_caught():
    """This is what proved Molina was never bot-walled, only mis-seeded."""
    r = detect_soft_404(MOLINA)
    assert r.soft_404 is True
    assert "moved" in (r.phrase or "")


def test_bright_is_reported_as_defunct_not_as_a_missing_page():
    """A different problem with the same symptom: the company is gone."""
    r = detect_soft_404(BRIGHT, url="https://brighthealthplan.com/pharmacy")
    assert r.defunct is True
    assert r.soft_404 is False
    assert "defunct payer" in r.reason
    assert "not a missing document" in r.reason


def test_defunct_is_checked_before_soft_404():
    """A shutdown notice on a 'page not found' template is still a shutdown."""
    mixed = "<html><body><h1>Page not found</h1><p>Bright HealthCare " \
            "is no longer offering health insurance plans.</p></body></html>"
    r = detect_soft_404(mixed)
    assert r.defunct is True and r.soft_404 is False


# -- the false positives it must not produce -------------------------------

def test_a_real_formulary_page_is_not_flagged():
    """The veto that keeps this usable: big page + formulary vocabulary."""
    assert detect_soft_404(REAL_FORMULARY).soft_404 is False
    assert looks_like_soft_404(REAL_FORMULARY) is False


def test_phrases_hidden_in_script_tags_do_not_fire():
    page = ("<html><body><h1>2026 Drug List</h1>"
            "<script>var msg = 'page not found';</script>"
            "<p>Formulary tiers.</p></body></html>")
    assert detect_soft_404(page).soft_404 is False


def test_phrases_in_style_and_template_tags_do_not_fire():
    for tag in ("style", "template", "noscript"):
        page = (f"<html><body><h1>Drug List</h1><{tag}>page not found"
                f"</{tag}><p>tier</p></body></html>")
        assert detect_soft_404(page).soft_404 is False, tag


def test_a_genuine_404_status_is_left_alone():
    """No relabelling: a real 404 already speaks for itself."""
    assert detect_soft_404(ALIGNMENT, status=404).soft_404 is False
    assert detect_soft_404(BRIGHT, status=404).defunct is False


def test_non_2xx_statuses_are_ignored():
    for status in (301, 302, 403, 410, 500, 503):
        assert bool(detect_soft_404(ALIGNMENT, status=status)) is False, status


def test_empty_and_none_bodies_are_safe():
    for body in ("", None, "   ", "<html></html>"):
        assert bool(detect_soft_404(body)) is False


def test_a_short_page_mentioning_formulary_once_is_still_a_404():
    """One stray keyword must not buy immunity -- the veto needs two, and size."""
    page = ("<html><body><h1>Page not found</h1>"
            "<p>Looking for your formulary?</p></body></html>")
    assert detect_soft_404(page).soft_404 is True


# -- helper ----------------------------------------------------------------

def test_visible_text_strips_markup_and_invisible_elements():
    text = visible_text("<div>Hello <b>World</b>"
                        "<script>secret()</script></div>")
    assert "hello world" in text
    assert "secret" not in text


def test_visible_text_collapses_whitespace():
    assert visible_text("<p>a\n\n   b\t c</p>") == "a b c"
