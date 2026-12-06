"""Geography: ZIP <-> county FIPS <-> SSA county code.

The single most common silent bug in Medicare data work is joining CMS's
`COUNTY_CODE` (an SSA state/county code) to a FIPS code. Both are 5 digits, so
a wrong join produces plausible-looking garbage. Everything here is explicit
about which code system it is handling.
"""
from __future__ import annotations

import csv
import gzip
import io
import re
import unicodedata
import zipfile
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .config import get_settings

STATE_FIPS = {
    "01": "AL", "02": "AK", "04": "AZ", "05": "AR", "06": "CA", "08": "CO",
    "09": "CT", "10": "DE", "11": "DC", "12": "FL", "13": "GA", "15": "HI",
    "16": "ID", "17": "IL", "18": "IN", "19": "IA", "20": "KS", "21": "KY",
    "22": "LA", "23": "ME", "24": "MD", "25": "MA", "26": "MI", "27": "MN",
    "28": "MS", "29": "MO", "30": "MT", "31": "NE", "32": "NV", "33": "NH",
    "34": "NJ", "35": "NM", "36": "NY", "37": "NC", "38": "ND", "39": "OH",
    "40": "OK", "41": "OR", "42": "PA", "44": "RI", "45": "SC", "46": "SD",
    "47": "TN", "48": "TX", "49": "UT", "50": "VT", "51": "VA", "53": "WA",
    "54": "WV", "55": "WI", "56": "WY", "60": "AS", "66": "GU", "69": "MP",
    "72": "PR", "78": "VI",
}
STATE_NAME_TO_CODE = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "district of columbia": "DC", "florida": "FL", "georgia": "GA", "hawaii": "HI",
    "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI",
    "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX",
    "utah": "UT", "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
    "puerto rico": "PR", "guam": "GU", "virgin islands": "VI",
    "american samoa": "AS", "northern mariana islands": "MP",
}


STATE_CODE_TO_NAME = {code: name.title().replace(" Of ", " of ")
                      for name, code in STATE_NAME_TO_CODE.items()}

#: Crosswalks bundled with the package (built by scripts/build_geo_crosswalk.py
#: from public-domain Census/USPS facts). Loaded after data/geo/, so a real HUD
#: crosswalk dropped into data/geo/ always wins, and fills in whatever it lacks.
BUNDLED_GEO_DIR = Path(__file__).resolve().parent / "geodata"

_COUNTY_SUFFIX_RE = re.compile(
    r"\b(county|parish|borough|census area|city and borough|municipality|"
    r"municipio|planning region)\b")


def norm_county(name: Optional[str], keep_city: bool = True) -> str:
    """A county label reduced to a joinable token.

    ``"Doña Ana County"`` -> ``dona ana``; ``"St. Louis city"`` -> ``saint louis
    city``. The trailing ``city`` is kept by default because Virginia (and
    Missouri, Maryland) have an independent city and a county of the same
    name with different FIPS codes -- Richmond city 51760 vs Richmond County
    51159. ``keep_city=False`` is the fallback key for sources that drop it.
    """
    text = unicodedata.normalize("NFKD", name or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = re.sub(r"\bst\.?(?=\s)", "saint", text)
    text = re.sub(r"\bste\.?(?=\s)", "sainte", text)
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    text = _COUNTY_SUFFIX_RE.sub(" ", text)
    if not keep_city:
        text = re.sub(r"\bcity\b", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def state_code_from_any(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    raw = str(value).strip()
    if len(raw) == 2 and raw.isalpha():
        return raw.upper()
    if raw.isdigit() and len(raw) <= 2:
        return STATE_FIPS.get(raw.zfill(2))
    return STATE_NAME_TO_CODE.get(raw.lower())


class GeoIndex:
    """In-memory crosswalks, loaded from CSVs under data/geo/.

    Expected files (all optional; the index degrades gracefully):
      data/geo/zip_county.csv   zip,county_fips[,state,city,res_ratio]
      data/geo/ssa_fips.csv     ssa_code,fipscounty[,state,countyname]
    """

    def __init__(self, geo_dir: Optional[Path] = None):
        settings = get_settings()
        self.geo_dir = Path(geo_dir or (settings.data_dir / "geo"))
        self.zip_to_counties: Dict[str, List[Dict[str, str]]] = {}
        self.fips_to_ssa: Dict[str, str] = {}
        self.ssa_to_fips: Dict[str, str] = {}
        self.fips_to_name: Dict[str, str] = {}
        # (state, norm_county(name)) -> FIPS, for sources that name a county
        # without coding it (the CMS Landscape file, payer ZIP widgets).
        self.county_index: Dict[tuple, str] = {}
        self.load()

    # -- loading -------------------------------------------------------------
    def load(self, bundled: bool = True) -> None:
        ssa_file = self.geo_dir / "ssa_fips.csv"
        if ssa_file.exists():
            self.load_ssa_fips(ssa_file.read_text(encoding="utf-8-sig"))
        zip_file = self.geo_dir / "zip_county.csv"
        if zip_file.exists():
            self.load_zip_county(zip_file.read_text(encoding="utf-8-sig"))
        if bundled:
            self.load_bundled()

    def load_bundled(self, geo_dir: Optional[Path] = None) -> None:
        """Fill gaps from the package's own crosswalks. Never overrides."""
        base = Path(geo_dir or BUNDLED_GEO_DIR)
        county_file = base / "county_fips.csv"
        if county_file.exists():
            self.load_county_names(county_file.read_text(encoding="utf-8-sig"))
        zip_gz = base / "zip_county.csv.gz"
        if zip_gz.exists():
            try:
                with gzip.open(zip_gz, "rt", encoding="utf-8-sig") as fh:
                    self.load_zip_county(fh.read(), only_missing=True)
            except OSError:
                pass

    def load_county_names(self, text: str) -> int:
        """``county_fips,state,county_name`` rows -> name <-> FIPS indexes."""
        n = 0
        for row in csv.DictReader(io.StringIO(text)):
            fips = (row.get("county_fips") or "").strip().zfill(5)[:5]
            name = (row.get("county_name") or "").strip()
            state = (row.get("state") or "").strip().upper() or STATE_FIPS.get(fips[:2])
            if not fips.isdigit() or not name or not state:
                continue
            self.fips_to_name.setdefault(fips, name)
            self._index_county(state, name, fips)
            n += 1
        return n

    def _index_county(self, state: str, name: str, fips: str) -> None:
        self.county_index.setdefault((state, norm_county(name)), fips)
        self.county_index.setdefault((state, norm_county(name, keep_city=False)), fips)
        # "La Porte" (CMS) vs "LaPorte" (Census), "De Baca" vs "DeBaca".
        self.county_index.setdefault(
            (state, "~" + norm_county(name).replace(" ", "")), fips)

    def load_zip_county(self, text: str, only_missing: bool = False) -> int:
        reader = csv.DictReader(io.StringIO(text))
        n = 0
        preexisting = set(self.zip_to_counties) if only_missing else set()
        for row in reader:
            low = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
            zip5 = (low.get("zip") or low.get("zip5") or low.get("zip_code") or "").zfill(5)[:5]
            fips = (low.get("county_fips") or low.get("county") or low.get("fips") or "").zfill(5)[:5]
            if not zip5.isdigit() or not fips.isdigit():
                continue
            if zip5 in preexisting:
                continue
            entry = {
                "county_fips": fips,
                "state_code": state_code_from_any(low.get("state") or low.get("usps_zip_pref_state"))
                              or STATE_FIPS.get(fips[:2]),
                "city": low.get("city") or low.get("usps_zip_pref_city") or "",
                "county_name": low.get("county_name") or self.fips_to_name.get(fips, ""),
                "res_ratio": low.get("res_ratio") or "1",
            }
            self.zip_to_counties.setdefault(zip5, []).append(entry)
            n += 1
        return n

    def load_ssa_fips(self, text: str) -> int:
        reader = csv.DictReader(io.StringIO(text))
        n = 0
        for row in reader:
            low = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
            ssa = (low.get("ssa_code") or low.get("ssacounty") or low.get("ssa") or "")
            fips = (low.get("fipscounty") or low.get("county_fips") or low.get("fips") or "")
            if not ssa or not fips:
                continue
            ssa, fips = ssa.zfill(5)[:5], fips.zfill(5)[:5]
            self.fips_to_ssa[fips] = ssa
            self.ssa_to_fips[ssa] = fips
            name = low.get("countyname_fips") or low.get("county_name") or low.get("countyname")
            if name:
                self.fips_to_name[fips] = name
                state = state_code_from_any(low.get("state")) or STATE_FIPS.get(fips[:2])
                if state:
                    self._index_county(state, name, fips)
            n += 1
        return n

    # -- lookups -------------------------------------------------------------
    def counties_for_zip(self, zip5: str) -> List[Dict[str, str]]:
        return self.zip_to_counties.get(str(zip5).zfill(5)[:5], [])

    def fips_for_zip(self, zip5: str) -> List[str]:
        return [c["county_fips"] for c in self.counties_for_zip(zip5)]

    def ssa_for_fips(self, fips: str) -> Optional[str]:
        return self.fips_to_ssa.get(str(fips).zfill(5)[:5])

    def fips_for_ssa(self, ssa: str) -> Optional[str]:
        return self.ssa_to_fips.get(str(ssa).zfill(5)[:5])

    def county_name(self, fips: str) -> Optional[str]:
        return self.fips_to_name.get(str(fips).zfill(5)[:5])

    def fips_for_county(self, state: Optional[str], name: Optional[str]) -> Optional[str]:
        """``("AL", "Winston")`` -> ``"01133"``; None when unknown, never a guess."""
        state = state_code_from_any(state) if state else None
        if not state or not name:
            return None
        return (self.county_index.get((state, norm_county(name)))
                or self.county_index.get((state, norm_county(name, keep_city=False)))
                or self.county_index.get((state, "~" + norm_county(name).replace(" ", ""))))

    def state_for_fips(self, fips: str) -> Optional[str]:
        return STATE_FIPS.get(str(fips).zfill(5)[:2])

    @property
    def loaded(self) -> bool:
        return bool(self.zip_to_counties or self.ssa_to_fips)


def load_zip_county_from_hud_zip(path: Path) -> str:
    """Extract the first CSV/XLSX-exported CSV out of a HUD crosswalk zip."""
    with zipfile.ZipFile(path) as zf:
        for name in zf.namelist():
            if name.lower().endswith(".csv"):
                return zf.read(name).decode("utf-8-sig", "replace")
    raise ValueError(f"no CSV inside {path}")


_INDEX: Optional[GeoIndex] = None


def get_geo(refresh: bool = False) -> GeoIndex:
    global _INDEX
    if _INDEX is None or refresh:
        _INDEX = GeoIndex()
    return _INDEX
