"""HTTP 200 + %PDF- is not "verified": the wrong documents from the 2026-09-25 sweep.

Every URL below was reported as a "verified live formulary URL" for a
Medicare plan in that sweep. The guard must refuse the wrong ones and keep
the right ones -- the right ones are also real URLs from the same report.
"""
from __future__ import annotations

import pytest

from formularyone.discovery.registry import get_registry
from formularyone.doc_guard import judge

REG = get_registry()


def _v(url, payer_id, state, lob="medicare_advantage", label=None, text=None):
    return judge(url, label, lob=lob, state=state, year=2026,
                 payer=REG.get(payer_id), registry=REG, text=text)


@pytest.mark.parametrize("url,payer_id,state,lob,why", [
    ("https://www.uhcprovider.com/content/dam/provider/docs/public/resources/pharmacy/"
     "commercial-pdl-jan-2026.pdf", "unitedhealthcare", "NY", "medicare_advantage",
     "commercial"),
    ("https://fm.formularynavigator.com/FBO/143/2026_Select_4_Tier_VA_IND.pdf",
     "elevance", "NY", "medicare_advantage", "ACA"),
    ("https://fm.formularynavigator.com/FBO/143/2026_Select_4_Tier_MD_IND.pdf",
     "wellpoint", "AZ", "medicare_advantage", "ACA"),
    ("https://www.amerihealth.com/pdfs/tpa/aha-formulary-updates-01-2026-prior-auth.pdf",
     "ibx", "PA", "medicare_advantage", "change notice"),
    ("https://www.cdphp.com/-/media/files/pharmacy/formulary-3-2026.pdf",
     "excellus", "NY", "medicare_advantage", "different payer"),
    ("https://fm.formularynavigator.com/FBO/67/2_6T_Enhanced_PDP_Comp_Form_26195.pdf",
     "centene", "NY", "medicare_advantage", "PDP formulary attached to a Medicare Advantage"),
    ("https://www.cigna.com/static/www-cigna-com/docs/ifp/performance-4tier-spec.pdf",
     "cigna", "NY", "medicare_advantage", "ACA"),
    ("https://www.example-payer.com/docs/2025-medicare-formulary.pdf",
     "humana", "NY", "medicare_advantage", "2025"),
])
def test_wrong_documents_from_the_sweep_are_refused(url, payer_id, state, lob, why):
    verdict = _v(url, payer_id, state, lob)
    assert verdict.rejected, verdict.reasons
    assert why.lower() in verdict.summary().lower()


@pytest.mark.parametrize("url,payer_id,state,lob", [
    ("https://assets.humana.com/is/content/humana/20260007PDG2640826Cpdf", "humana", "NY",
     "medicare_advantage"),
    ("https://healthy.kaiserpermanente.org/content/dam/kporg/final/documents/formularies/"
     "medicare/2026/comprehensive-formulary.pdf", "kaiser", "CA", "medicare_advantage"),
    ("https://www.emblemhealth.com/content/dam/emblemhealth/pdfs/plans/medicare/"
     "plan-documents/2026/formularies/medicare-formulary-2026-emblemhealth.pdf",
     "emblem", "NY", "medicare_advantage"),
    ("https://fm.formularynavigator.com/FBO/67/2_6T_Enhanced_PDP_Comp_Form_26195.pdf",
     "centene", "NY", "medicare_pdp"),                   # right document for a PDP
    ("https://fm.formularynavigator.com/FBO/77/2026_Highmark_Wholecare_Medicare_Formulary_PDF.pdf",
     "highmark", "PA", "medicare_advantage"),
    ("https://www.hopkinsmedicare.com/wp-content/uploads/2026-formulary-ppo_508.pdf",
     "hopkins", "MD", "medicare_advantage"),
    ("https://shared.portals.lumeris.io/2026/EHI/2026-EHI-Formulary6THMO.pdf",
     "essence", "MO", "medicare_advantage"),
])
def test_real_medicare_formularies_are_kept(url, payer_id, state, lob):
    payer = REG.get(payer_id) or REG.find(payer_id)
    verdict = judge(url, None, lob=lob, state=state, year=2026, payer=payer, registry=REG)
    assert not verdict.rejected, verdict.reasons


def test_the_documents_own_first_page_can_overrule_its_url():
    text = ("2026 Individual and Family Plans Drug List. This marketplace formulary "
            "applies to plans purchased on the exchange.")
    verdict = _v("https://www.anthem.com/docs/drug-list-2026.pdf", "elevance", "NY",
                 text=text)
    assert verdict.rejected and "marketplace" in verdict.summary()
    good = _v("https://www.anthem.com/docs/drug-list-2026.pdf", "elevance", "NY",
              text="2026 Formulary (List of Covered Drugs) for Anthem Medicare Advantage")
    assert not good.rejected
