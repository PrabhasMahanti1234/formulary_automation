"""A middle tier for Part D release discovery, because the CKAN API is gone.

`sources/cms_part_d.py` discovers monthly/quarterly PUF releases by calling
``catalog.data.gov/api/3/action/package_show``, and falls back to a short list
of hard-pinned URLs in ``config/sources.yaml`` only "when the machine-readable
index cannot be reached".

That API no longer exists. Verified live on 2026-09-10: ``package_show``,
``package_search`` and even ``site_read`` all return **404** under
``catalog.data.gov/api/3/action/`` (control test: an unrelated JSON endpoint
fetched fine in the same session, so this is not a client problem). The
dataset's own HTML page, meanwhile, serves perfectly and lists all 92
releases with their real ``data.cms.gov/sites/default/files/...`` URLs.

The failure mode this creates is quiet and slow: discovery silently drops to
the pinned URLs, which happen to still be current today, so nothing looks
broken -- and then the pins go stale at the next monthly refresh and the
platform starts ingesting a superseded formulary without saying so.

So this module adds the tier that should sit between them: scrape the dataset
landing page for release links. The parser is deliberately a pure function
over HTML text, with no fetching of its own, so it can be tested against
fixtures offline.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional, Sequence

__all__ = ["DATASET_PAGES", "ReleaseLink", "parse_release_links",
           "newest_release_link"]

#: The dataset landing pages, which do work, keyed the same way
#: ``sources.yaml``'s ``ckan_slugs`` are.
DATASET_PAGES = {
    "monthly": "https://catalog.data.gov/dataset/"
               "monthly-prescription-drug-plan-formulary-and-pharmacy-network-information",
    "quarterly": "https://catalog.data.gov/dataset/"
                 "quarterly-prescription-drug-plan-formulary-pharmacy-network-and-pricing-information",
}

#: A release zip on CMS's file host. The UUID path segment is unpredictable,
#: which is exactly why these cannot be templated and have to be discovered.
_ZIP_RE = re.compile(
    r"https://data\.cms\.gov/sites/default/files/"
    r"(?P<posted>\d{4}-\d{2})/"
    r"(?P<uuid>[0-9a-fA-F-]{36})/"
    r"(?P<name>[A-Za-z0-9_.-]+\.zip)",
    re.I,
)

#: `2026_20260819.zip` (monthly) and `SPUF_2026_20260701.zip` (quarterly).
_NAME_RE = re.compile(
    r"^(?:(?P<prefix>[A-Za-z]+)_)?(?P<year>20\d{2})_(?P<stamp>20\d{6})\.zip$",
    re.I,
)


@dataclass(frozen=True)
class ReleaseLink:
    """One discovered release, with enough to sort and to fetch it."""

    url: str
    name: str
    #: ``YYYY-MM`` of the directory CMS posted it under.
    posted: str
    #: Contract year the file covers, from its own name.
    contract_year: Optional[int]
    #: ``YYYYMMDD`` data-as-of stamp from its own name.
    stamp: Optional[str]
    kind: str = "monthly"

    @property
    def sort_key(self):
        # Sort on the file's own stamp first: the posting directory can lag or
        # lead the data date (the 2026-08 directory holds 2026_20260819.zip),
        # and it is the data date that decides which release is newer.
        return (self.stamp or "", self.posted, self.name)

    @property
    def quarterly(self) -> bool:
        return self.name.upper().startswith("SPUF")


def parse_release_links(html: str, kind: str = "monthly",
                        contract_year: Optional[int] = None
                        ) -> List[ReleaseLink]:
    """Every release zip linked from a dataset landing page, newest first.

    ``contract_year`` filters to files covering that year. ``kind`` filters
    monthly vs quarterly by the ``SPUF`` name prefix CMS uses, so a page that
    happens to link both still yields the right set.
    """
    found = {}
    for m in _ZIP_RE.finditer(html or ""):
        url = m.group(0)
        if url in found:
            continue
        name = m.group("name")
        parsed = _NAME_RE.match(name)
        year = int(parsed.group("year")) if parsed else None
        stamp = parsed.group("stamp") if parsed else None
        link = ReleaseLink(url=url, name=name, posted=m.group("posted"),
                           contract_year=year, stamp=stamp, kind=kind)
        if kind == "quarterly" and not link.quarterly:
            continue
        if kind == "monthly" and link.quarterly:
            continue
        if contract_year is not None and year is not None and year != contract_year:
            continue
        found[url] = link
    return sorted(found.values(), key=lambda r: r.sort_key, reverse=True)


def newest_release_link(html: str, kind: str = "monthly",
                        contract_year: Optional[int] = None
                        ) -> Optional[ReleaseLink]:
    links = parse_release_links(html, kind=kind, contract_year=contract_year)
    return links[0] if links else None


def pinned_is_current(html: str, pinned_url: str, kind: str = "monthly") -> bool:
    """Is the URL pinned in ``sources.yaml`` still the newest release?

    Meant for a cheap health check: a pin that has fallen behind is the thing
    that turns "discovery quietly stopped working" into "we ingested a
    superseded formulary and reported it as current".
    """
    newest = newest_release_link(html, kind=kind)
    return bool(newest) and newest.url == pinned_url


def urls(links: Sequence[ReleaseLink]) -> List[str]:
    return [l.url for l in links]
