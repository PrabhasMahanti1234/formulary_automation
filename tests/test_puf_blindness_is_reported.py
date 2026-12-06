"""A government path that cannot run must say so, not return nothing quietly.

Both halves of the government path -- the `split_puf_satisfied` pre-check and
govfallback's post-failure rescue -- look plans up by `formulary_id`. The CMS
Landscape file does not supply one; the Part D PUF's own plan-information
table does. So on a database where the PUF has never been ingested, every plan
has `formulary_id = None`, both halves return nothing for every plan, and they
do it silently -- a result indistinguishable from "CMS has no drug data for
this plan" when the truth is "CMS was never asked".

That silence is not hypothetical. The shipped database sat at 5,979 plans with
no formulary_id and 13,368 drug records, none from CMS, while the government
path was being reported as a delivered feature. The fallback already says this
out loud; the pre-check did not, and a run's recorded evidence did not either.
"""

import formulary_scraper as fs


class FakeWall:
    vendor = "Cloudflare"

    def __str__(self):  # pragma: no cover - cosmetic
        return "Cloudflare"


def test_a_blind_run_records_why_the_government_path_gave_nothing():
    ev = fs._run_evidence([], puf_blind=True)
    assert ev is not None
    joined = " ".join(ev)
    assert "formulary_id" in joined
    assert "PUF" in joined


def test_the_note_names_the_cause_not_just_the_symptom():
    """An operator reading run_status.json must not conclude CMS has nothing."""
    ev = fs._run_evidence([], puf_blind=True)
    assert "not been ingested" in " ".join(ev)


def test_a_run_with_formulary_ids_says_nothing_about_the_puf():
    assert fs._run_evidence([], puf_blind=False) is None


def test_bot_walls_and_puf_blindness_are_both_recorded():
    """Two independent facts about one run; neither may hide the other."""
    ev = fs._run_evidence([FakeWall()], puf_blind=True)
    assert len(ev) == 2
    assert any("bot wall" in line for line in ev)
    assert any("formulary_id" in line for line in ev)


def test_a_clean_run_carries_no_evidence():
    assert fs._run_evidence([]) is None
    assert fs._run_evidence([], puf_blind=False) is None


def test_the_run_tells_the_operator_the_exact_command():
    """The fix is one command; a diagnostic that withholds it wastes the finding."""
    import inspect
    src = inspect.getsource(fs)
    assert "sync-medicare" in src
    assert "--contract-year" in src
