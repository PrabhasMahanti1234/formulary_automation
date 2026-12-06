"""The plans CSV has one row per plan sold in the ZIP, with ITS OWN document.

Pins the two output bugs behind "the tool only returns one plan":
roster plans without a document were dropped as soon as the browser agent
found anything, and every site plan card was handed the run's single best PDF.
"""
from __future__ import annotations

from types import SimpleNamespace

from formularyone.reconcile import coverage_summary, merge_plan_rows


def _roster(contract, pbp, name, **extra):
    return {"payer_name": "Harbor", "plan_name": name, "contract_id": contract,
            "plan_id": pbp, "formulary_url": "", "drug_record_count": 0, **extra}


def _doc(url, contract="", pbp="", name="", count=10):
    return {"payer_name": "Harbor", "plan_name": name, "contract_id": contract,
            "plan_id": pbp, "formulary_url": url, "url_method": "browser_agent",
            "drug_record_count": count, "extract_status": "ok"}


ROSTER = [_roster("H1111", "001", "Harbor Value (HMO)"),
          _roster("H1111", "002", "Harbor Plus (HMO)"),
          _roster("H2222", "010", "Lighthouse Giveback (PPO)"),
          _roster("S3333", "001", "Anchor Rx Basic (PDP)")]


def test_every_roster_plan_keeps_its_row_even_without_a_document():
    rows = merge_plan_rows(ROSTER, [_doc("https://x/f1.pdf", "H1111", "001")])
    assert len(rows) == 4
    by = {(r["contract_id"], r["plan_id"]): r for r in rows}
    assert by[("H1111", "001")]["formulary_url"] == "https://x/f1.pdf"
    assert "matched by plan id" in by[("H1111", "001")]["url_method"]
    for key in [("H1111", "002"), ("H2222", "010"), ("S3333", "001")]:
        assert by[key]["formulary_url"] == ""
        assert by[key]["extract_status"].startswith("no document found")


def test_a_shared_document_reaches_every_plan_that_linked_it():
    rows = merge_plan_rows(ROSTER, [_doc("https://x/f1.pdf", "H1111", "001")],
                           also_for={"https://x/f1.pdf": ["H1111-002"]})
    by = {(r["contract_id"], r["plan_id"]): r for r in rows}
    assert by[("H1111", "002")]["formulary_url"] == "https://x/f1.pdf"
    assert "same document" in by[("H1111", "002")]["url_method"]


def test_a_document_tagged_only_by_plan_name_is_matched_by_name():
    rows = merge_plan_rows(ROSTER, [_doc("https://x/f4.pdf", name="Anchor Rx Basic (PDP)")],
                           also_names={"https://x/f4.pdf": ["Lighthouse Giveback (PPO)"]})
    by = {(r["contract_id"], r["plan_id"]): r for r in rows}
    assert by[("S3333", "001")]["formulary_url"] == "https://x/f4.pdf"
    assert by[("H2222", "010")]["formulary_url"] == "https://x/f4.pdf"
    assert len(rows) == 4                     # attached, not appended


def test_an_ambiguous_name_is_not_guessed():
    roster = [_roster("H1111", "001", "Harbor Value (HMO)"),
              _roster("H1111", "009", "Harbor Value (HMO)")]    # same marketing name
    rows = merge_plan_rows(roster, [_doc("https://x/f.pdf", name="Harbor Value")])
    assert [r["formulary_url"] for r in rows[:2]] == ["", ""]
    assert rows[2]["formulary_url"] == "https://x/f.pdf"       # kept as its own row
    assert "not tied to a specific plan" in rows[2]["extract_status"]


def test_site_plan_cards_never_receive_another_plans_document():
    cards = [SimpleNamespace(contract_plan="H2222-010", name="Lighthouse Giveback")]
    rows = merge_plan_rows(ROSTER, [_doc("https://x/f1.pdf", "H1111", "001")],
                           site_plans=cards)
    by = {(r["contract_id"], r["plan_id"]): r for r in rows}
    assert by[("H2222", "010")]["formulary_url"] == ""
    assert "listed on the payer's site" in by[("H2222", "010")]["extract_status"]


def test_government_and_site_rows_for_one_plan_collapse_to_the_answered_one():
    gov = _roster("S3333", "001", "Anchor Rx Basic (PDP)", drug_record_count=812,
                  url_method="cms_part_d")
    rows = merge_plan_rows(ROSTER + [gov], [])
    pdp = [r for r in rows if r["contract_id"] == "S3333"]
    assert len(pdp) == 1 and pdp[0]["drug_record_count"] == 812
    assert coverage_summary(rows) == {"plans": 4, "with_document": 0,
                                      "with_drug_rows": 1, "without_answer": 3}


def test_unmatched_documents_go_to_their_own_list_not_the_plan_rows():
    extras = []
    rows = merge_plan_rows(ROSTER, [_doc("https://x/other-state.pdf", "H9999", "001")],
                           extras_out=extras)
    assert len(rows) == 4 and len(extras) == 1
    assert "does not list" in extras[0]["extract_status"]


def test_a_per_plan_guard_can_refuse_a_shared_document():
    def accept(plan_row, doc_row):
        return "PDP formulary on an MA plan" if "PDP" not in plan_row["plan_name"] else None
    rows = merge_plan_rows(ROSTER, [_doc("https://x/pdp.pdf", "S3333", "001")],
                           also_for={"https://x/pdp.pdf": ["H1111-001"]}, accept=accept)
    by = {(r["contract_id"], r["plan_id"]): r for r in rows}
    assert by[("S3333", "001")]["formulary_url"] == "https://x/pdp.pdf"
    assert by[("H1111", "001")]["formulary_url"] == ""
    assert "refused" in by[("H1111", "001")]["extract_status"]
