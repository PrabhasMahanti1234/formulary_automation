"""Documents that carry no file extension at all.

Two payers in the registry publish every one of their formularies without a
suffix, and both were fetched on 2026-09-10 and confirmed to render as
ordinary tiered PDFs:

* Molina, through a Sitecore media handler --
  `.../-/media/Molina/.../MI001-2026-SNP-FORMULARY-EN-508`
* UnitedHealthcare, through an opaque document service --
  `.../medicare/alphadog/PDEX26PD0348627_001`

A crawler that decides "is this a document?" from the extension drops every
document these two publish, however correct its seeds are. That is why
repairing the seed list alone was not sufficient.
"""
from __future__ import annotations

from formularyone.discovery.crawler import doc_kind_for_url, is_document_url

MOLINA = ("https://www.molinahealthcare.com/members/mi/mem/medicare/drug/"
          "-/media/Molina/PublicWebsite/PDF/members/common/en-us/Medicare/"
          "2026%20Documents/Comprehensive%20Formulary/"
          "MI001-2026-SNP-FORMULARY-EN-508")
UHC = "https://www.uhc.com/medicare/alphadog/PDEX26PD0348627_001"


class TestExtensionlessDocumentsAreRecognised:
    def test_molina_media_handler_url(self):
        assert is_document_url(MOLINA)

    def test_uhc_alphadog_url(self):
        assert is_document_url(UHC)

    def test_the_tilde_spelling_of_the_media_handler(self):
        """Landing-page HTML emits `~/media/`; the resolved URL uses `-/media/`."""
        assert is_document_url("https://www.molinahealthcare.com/~/media/x/"
                              "OH007-2026-SNP-FORMULARY-EN-508")

    def test_kind_is_unknown_so_the_content_type_gets_sniffed(self):
        """Not "html" -- that would send it to the link extractor as a page."""
        assert doc_kind_for_url(MOLINA) == "unknown"
        assert doc_kind_for_url(UHC) == "unknown"


class TestAssetsOnTheSamePathsAreStillIgnored:
    """The media handler serves a site's images and CSS too, and fetching
    each one to find out what it is would cost a request apiece."""

    def test_images_are_not_documents(self):
        for ext in ("jpg", "jpeg", "png", "gif", "svg", "webp", "ico"):
            url = f"https://www.molinahealthcare.com/-/media/Molina/hero.{ext}"
            assert not is_document_url(url), ext

    def test_stylesheets_scripts_and_fonts_are_not_documents(self):
        for ext in ("css", "js", "woff", "woff2", "ttf", "mp4", "zip"):
            url = f"https://www.molinahealthcare.com/-/media/Molina/a.{ext}"
            assert not is_document_url(url), ext

    def test_a_query_string_after_the_asset_extension_still_excludes_it(self):
        assert not is_document_url(
            "https://www.molinahealthcare.com/-/media/x/logo.png?v=3")


class TestOrdinaryBehaviourIsUnchanged:
    def test_a_real_pdf_on_a_media_path_is_still_a_pdf(self):
        """MVP and CDPHP use the same handler but do keep the suffix."""
        url = "https://www.cdphp.com/-/media/files/pharmacy/formulary-3-2026.pdf"
        assert is_document_url(url)
        assert doc_kind_for_url(url) == "pdf"

    def test_a_plain_web_page_is_not_a_document(self):
        url = "https://www.emblemhealth.com/resources/pharmacy/medicare-drugs-covered"
        assert not is_document_url(url)
        assert doc_kind_for_url(url) == "html"

    def test_an_ordinary_pdf_is_unaffected(self):
        url = "https://www.aetna.com/medicare/documents/2026/FORM_2026_EN.pdf"
        assert is_document_url(url)
        assert doc_kind_for_url(url) == "pdf"

    def test_spreadsheets_and_csvs_still_map_correctly(self):
        assert doc_kind_for_url("https://x.example/list.xlsx") == "xlsx"
        assert doc_kind_for_url("https://x.example/list.csv") == "csv"


class TestDocumentStorePathsBeyondTheMediaHandler:
    """Round 4b: two more payers whose documents carry no extension at all."""

    VIVA = ("https://www.vivahealth.com/files/general/2026-viva-medicare-plus-"
            "premier-classic-infirmary-health-advantage-plans-formulary-"
            "list-of-covered-drugs")
    MARTINS_POINT = ("https://martinspoint.org/-/media/Files/ga/2026/"
                     "formularies/prime.ashx")

    def test_viva_files_path(self):
        assert is_document_url(self.VIVA)
        assert doc_kind_for_url(self.VIVA) == "unknown"

    def test_martins_point_ashx_handler(self):
        """`.ashx` is a handler, not a page -- it serves a real PDF here."""
        assert is_document_url(self.MARTINS_POINT)

    def test_every_document_store_segment(self):
        for seg in ("files", "documents", "docs", "media", "assets",
                    "download", "downloads"):
            assert is_document_url(f"https://x.example/{seg}/2026-formulary"), seg

    def test_aem_content_dam_tree(self):
        assert is_document_url("https://x.example/content/dam/x/2026-drug-list")


class TestTheKeywordFalsePositiveIsAvoided:
    """Why the rule keys on the path, not on the word 'formulary'.

    Clover's drug-list *page* lives at /members/formulary. A keyword rule
    would call it a document and spend a fetch proving it is a web page --
    and worse, could verify a candidate off it.
    """

    def test_a_formulary_landing_page_is_not_a_document(self):
        assert not is_document_url("https://www.cloverhealth.com/members/formulary")

    def test_a_drugs_covered_landing_page_is_not_a_document(self):
        assert not is_document_url(
            "https://www.emblemhealth.com/resources/pharmacy/medicare-drugs-covered")

    def test_page_extensions_are_excluded_even_on_a_document_path(self):
        for ext in ("html", "htm", "aspx", "php", "jsp", "cfm"):
            assert not is_document_url(f"https://x.example/documents/a.{ext}"), ext

    def test_molina_drug_aspx_is_a_page_not_a_document(self):
        assert not is_document_url(
            "https://www.molinahealthcare.com/members/il/mem/medicare/drug/drug.aspx")
