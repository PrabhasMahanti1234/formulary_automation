"""Any payer name -> the right organisation, and "not sold here" is said, not guessed."""
from __future__ import annotations

from formularyone.discovery.registry import get_registry


def test_registry_fuzzy_match_no_longer_confuses_different_companies():
    reg = get_registry()
    # Florida's Capital Health Plan is not CDPHP (New York).
    assert reg.find("Capital Health Plan") is None
    # BCBS of Minnesota is not Blue Shield of California.
    found = reg.find("Blue Cross and Blue Shield of Minnesota")
    assert found is None or found.payer_id != "blueshieldca"
    # ...while real variants of known names still resolve.
    assert reg.find("Humana Inc.").payer_id == "humana"
    assert reg.find("HealthSpring").payer_id == "cigna"
    assert reg.find("Allina Health Aetna Medicare").payer_id == "aetna"


def test_cms_organisation_match(tmp_path):
    from formularyone.db import Store
    from formularyone.roster import match_cms_organization
    store = Store(f"sqlite:///{tmp_path}/f1.db")
    store.executemany(
        "INSERT INTO plans (plan_uid, lob, plan_year, contract_id, plan_id, segment_id, "
        "payer_id, payer_name, parent_org, plan_name, source, updated_at) VALUES "
        "(?, 'medicare_advantage', 2026, ?, '001', '000', ?, ?, ?, 'p', 'cms_landscape', '')",
        [("u1", "H1", "zing-health-consolidator-inc", "Zing Health", "Zing Health Consolidator, Inc"),
         ("u2", "H2", "aetna", "Aetna Medicare", "CVS Health Corporation"),
         ("u3", "H3", "aetna", "Allina Health Aetna Medicare",
          "Allina Health and Aetna Insurance Holding Company")])
    assert match_cms_organization(store, "Zing Health", 2026).payer_name == "Zing Health"
    assert match_cms_organization(store, "Allina Health Aetna", 2026).payer_name == \
        "Allina Health Aetna Medicare"
    assert match_cms_organization(store, "Delta Dental", 2026) is None
