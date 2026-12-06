"""Bot-wall detection: catch the walls, and don't cry wolf on real pages.

The false-positive tests matter more than the true-positive ones. A missed
wall costs one payer's budget; a false positive makes the run abandon a site
that was about to hand over the formulary, and it does so silently.
"""
from __future__ import annotations

import pytest

from formularyone.botwall import detect, detect_snapshot, is_wall
from formularyone.http import Response

CF_CHALLENGE = b"""<!DOCTYPE html><html><head><title>Just a moment...</title></head>
<body><div class="cf-browser-verification"></div>
<script src="/cdn-cgi/challenge-platform/h/b/orchestrate/jsch/v1"></script>
</body></html>"""

AKAMAI_DENY = b"""<HTML><HEAD><TITLE>Access Denied</TITLE></HEAD><BODY>
<H1>Access Denied</H1>You don't have permission to access "http://payer.com/formulary" on this server.<P>
Reference #18.5d2c1234.1730000000.1a2b3c4d</BODY></HTML>"""

DATADOME = b"""<html><head><title>payer</title></head><body>
<script src="https://js.captcha-delivery.com/interstitial.js"></script></body></html>"""

INCAPSULA = b"""<html><body>Request unsuccessful. Incapsula incident ID:
123-456789012345678-0</body></html>"""

PERIMETERX = b"""<html><body><div id="px-captcha"></div>
<p>Please verify you are a human</p></body></html>"""

F5 = b"<html><body>The requested URL was rejected. Please consult with your administrator.</body></html>"


class TestKnownVendors:
    @pytest.mark.parametrize("body,vendor", [
        (CF_CHALLENGE, "Cloudflare"),
        (AKAMAI_DENY, "Akamai"),
        (DATADOME, "DataDome"),
        (INCAPSULA, "Imperva"),
        (PERIMETERX, "PerimeterX"),
        (F5, "F5"),
    ])
    def test_vendor_is_named(self, body, vendor):
        wall = detect(status=200, body=body)
        assert wall is not None, f"{vendor} challenge went undetected"
        assert wall.vendor == vendor
        assert wall.solid

    def test_challenge_served_as_200_is_still_a_block(self):
        """The expensive case: nothing upstream flags it, so nothing bails."""
        assert is_wall(status=200, body=CF_CHALLENGE)

    def test_vendor_header_alone_is_conclusive(self):
        wall = detect(status=200, headers={"cf-mitigated": "challenge"}, body=b"")
        assert wall and wall.vendor == "Cloudflare" and wall.solid

    def test_datadome_header(self):
        wall = detect(status=403, headers={"x-datadome": "protected"}, body=b"nope")
        assert wall and wall.vendor == "DataDome"

    def test_headers_are_case_insensitive(self):
        wall = detect(status=200, headers={"CF-Mitigated": "challenge"}, body=b"")
        assert wall is not None


class TestNoFalsePositives:
    def test_a_real_formulary_page_is_not_a_wall(self):
        body = (b"<html><head><title>2026 Comprehensive Formulary</title></head>"
                b"<body><table>" + b"<tr><td>ATORVASTATIN 10MG</td><td>1</td></tr>" * 4000
                + b"</table></body></html>")
        assert detect(status=200, body=body) is None

    def test_akamai_server_header_on_a_healthy_page_is_not_a_block(self):
        """Half of healthcare is behind Akamai and serves fine."""
        body = b"<html><body>" + b"drug list tier quantity limit " * 5000 + b"</body></html>"
        assert detect(status=200, headers={"server": "AkamaiGHost"},
                      body=body) is None

    def test_the_words_access_denied_inside_a_long_document(self):
        """An appeals section that says 'access denied' is not a challenge."""
        body = (b"<html><body>" + b"formulary drug tier " * 6000
                + b"<p>If access is denied you may appeal.</p>"
                + b"drug " * 3000 + b"</body></html>")
        assert detect(status=200, body=body) is None

    def test_plain_404_is_not_a_wall(self):
        assert detect(status=404, body=b"<html><body>Not Found</body></html>") is None

    def test_empty_input_is_not_a_wall(self):
        assert detect() is None
        assert detect(status=200, body=b"") is None


class TestStatusOnly:
    def test_403_with_an_empty_body_is_a_wall(self):
        wall = detect(status=403, body=b"")
        assert wall is not None and wall.solid

    def test_429_is_a_wall(self):
        assert detect(status=429, body=b"") is not None

    def test_500_is_not_a_wall(self):
        """A broken origin is a bug to report, not a door to walk away from."""
        assert detect(status=500, body=b"") is None


class TestSnapshot:
    def test_rendered_challenge_is_caught(self):
        class Snap:
            url = "https://payer.com/plans"
            title = "Just a moment..."
            text = "Checking your browser before accessing payer.com"
        assert detect_snapshot(Snap()) is not None

    def test_redirect_to_a_captcha_host(self):
        class Snap:
            url = "https://geo.captcha-delivery.com/captcha/?initialCid=abc"
            title = ""
            text = ""
        wall = detect_snapshot(Snap())
        assert wall is not None and wall.solid

    def test_a_real_plan_page_snapshot_is_clean(self):
        class Snap:
            url = "https://payer.com/medicare/plans"
            title = "Find a Medicare plan"
            text = "Compare plans " + "H1234-001 PPO monthly premium " * 200
        assert detect_snapshot(Snap()) is None


class TestResponseIntegration:
    def test_response_blocked_sees_a_200_challenge(self):
        resp = Response("u", "u", 200, CF_CHALLENGE, {"server": "cloudflare"})
        assert resp.blocked
        assert resp.challenged
        assert resp.botwall.vendor == "Cloudflare"

    def test_response_on_a_normal_page_is_not_blocked(self):
        body = b"<html><body>" + b"drug tier " * 9000 + b"</body></html>"
        resp = Response("u", "u", 200, body, {})
        assert not resp.blocked
        assert not resp.challenged
