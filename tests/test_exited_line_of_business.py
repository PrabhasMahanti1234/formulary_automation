"""A payer can leave a line of business without going out of business.

`defunct` is all-or-nothing, and Oscar Health is neither: it exited Medicare
Advantage while still selling ACA individual plans. So hioscar.com answers
every request normally, every liveness check passes, and a Medicare run walks
the whole tier ladder to its deadline and reports a timeout -- which reads as
"the crawler is too slow" when the truth is that no Oscar Part D formulary has
ever existed to find. These tests pin the third member of the family that
already contains the service-area and defunct short-circuits: a correct answer
wearing a failure's clothes.
"""

from formularyone.discovery.registry import PayerRecipe, get_registry


def _recipe(**kw):
    base = dict(payer_id="x", name="X Health")
    base.update(kw)
    return PayerRecipe.model_validate(base)


def test_a_payer_that_left_medicare_is_recognised():
    assert _recipe(exited_lobs=["medicare"]).has_exited("medicare")


def test_the_family_prefix_covers_the_specific_lobs():
    """`exited_lobs: [medicare]` should not have to list every Medicare flavour."""
    r = _recipe(exited_lobs=["medicare"])
    assert r.has_exited("medicare_advantage")
    assert r.has_exited("medicare_pdp")


def test_leaving_one_line_says_nothing_about_another():
    """The whole point of the field: the company is still trading."""
    r = _recipe(exited_lobs=["medicare"])
    assert not r.has_exited("aca_individual")


def test_a_specific_exit_is_not_widened_into_the_family():
    r = _recipe(exited_lobs=["medicare_pdp"])
    assert r.has_exited("medicare_pdp")
    assert r.has_exited("medicare")  # the family is asked about, not claimed


def test_the_default_is_silence():
    """Absent evidence, no payer is assumed to have left anything."""
    r = _recipe()
    assert not r.has_exited("medicare")
    assert not r.has_exited("")


def test_blank_entries_are_ignored():
    assert not _recipe(exited_lobs=["", "  "]).has_exited("medicare")


# -- the configured instance -------------------------------------------------

def test_oscar_is_marked_as_having_left_medicare():
    oscar = get_registry().find("Oscar Health")
    assert oscar is not None
    assert oscar.has_exited("medicare")


def test_oscar_is_not_marked_defunct():
    """It still sells ACA plans. DEFUNCT would be a different, wrong claim."""
    oscar = get_registry().find("Oscar Health")
    assert not oscar.defunct


def test_a_payer_that_still_sells_medicare_is_untouched():
    """Guards the blast radius: this must not quietly retire working payers."""
    for name in ("Humana", "Aetna", "CDPHP"):
        payer = get_registry().find(name)
        assert payer is not None, name
        assert not payer.has_exited("medicare"), name
