# FormularyOne — a universal US payer formulary pipeline

Replaces the single-payer `formulary_langgraph` agent (Humana/UHC/Aetna/Cigna
browser scraping) with a platform that covers **every US health plan line of
business**: Medicare Advantage, Medicare Part D (PDP), ACA/Marketplace
individual plans, and state Medicaid — plus a fallback path (generic crawl +
optional LLM/browser agent) for any payer not covered by a structured feed.

Deliverable for the sample row in the brief:

```
HealthPartners | Medicare Advantage | HealthPartners Journey Pace-H4882-009-001-PPO
| Minnesota | Ramsey | 55101 | .../medicare-2026-formulary-shelf.pdf
```

`python scripts/demo_healthpartners.py` runs that exact plan through every
stage — URL verification, PDF fetch, drug-table extraction, RxNorm
normalization, CSV export, coverage report — end to end. It stands in a
synthetic PDF for the live URL because this sandbox has no outbound internet
access to `healthpartners.com`; every other line is real pipeline code, not a
mock. Point it at the internet (unset `FORMULARYONE_OFFLINE`) and it fetches
the real document.

## Why not "one scraper per payer"?

There are >180 Medicare Advantage/PDP parent organizations, >700 ACA issuers,
and 50 states each running their own Medicaid PDL. A bespoke scraper per payer
(the old approach) does not scale and breaks every time a payer redesigns
their site. Instead:

1. **Use the government's own structured data wherever it exists.** CMS
   publishes the *actual drug-level formulary content* for ~100% of
   individual-market Medicare plans, free, monthly, no auth — you don't need
   to scrape a PDF to know a drug is covered, you need it to know what the
   *payer says about it* (their tier language, their PA process). Same for
   ACA: issuers are legally required (45 CFR 156.122(d)) to publish
   machine-readable `drugs.json` + a `FormularyURL` per plan.
2. **Only fall back to scraping/crawling/LLM inference where no structured
   feed exists** — Medicaid PDLs (per-state PDF/CSV) and the "what's the
   payer's own PDF link" question that CMS/ACA data doesn't answer for every
   plan.
3. **Make the PDF parser payer-agnostic** by inferring a per-document layout
   *template* once (column positions, legend, tier domain) and applying it
   deterministically — not by hand-coding column offsets per payer.

## Architecture

```
                      ┌─────────────────────────────────────────────┐
                      │              config/*.yaml                   │
                      │  payers.yaml · sources.yaml · medicaid_states │
                      └───────────────┬───────────────────────────────┘
                                      │
   ┌──────────────────────────────────┼──────────────────────────────────┐
   │  formularyone/sources/            │   formularyone/discovery/         │
   │  ─────────────────────            │   ───────────────────────         │
   │  cms_part_d.py     (MA/PDP,       │   registry.py   payer recipes     │
   │    drug-level formulary content,  │   sitemap.py    the payer's own   │
   │    plan×county grain)             │     index of its own site         │
   │  cms_landscape.py  (parent org,   │   crawler.py    scored BFS crawl  │
   │    premium, star rating)          │   seedstore.py  self-healing seeds│
   │  marketplace.py    (ACA issuer    │   search.py     pluggable search  │
   │    drugs.json/plans.json/PUFs,    │   verify.py     proves a match    │
   │    incl. real FormularyURL field) │   browser.py    Playwright, opt.  │
   │  medicaid.py       (50-state PDL  │   resolver.py   6-tier orchestr.  │
   │    registry, static/dated/page)   │     structured→adapter→sitemap→   │
   │                                   │     crawl→search→browser, +       │
   │                                   │     sibling reuse across plans    │
   └──────────────────┬─────────────────┴──────────────────┬───────────────┘
                       │        both write Plan +           │
                       │        FormularyDocument rows       │
                       ▼                                     ▼
              ┌────────────────────┐              ┌─────────────────────┐
              │  formularyone/db.py │◄────────────►│ formularyone/ingest/ │
              │  SQLite/Postgres,   │  documents,  │ classify → fingerprint│
              │  content-addressed, │  plan_docs,  │ → layout template     │
              │  SKIP LOCKED job    │  drug_records│ (cached per layout    │
              │  queue              │              │ family) → PyMuPDF     │
              └──────────┬──────────┘              │ header-anchored parse │
                         │                          │ → QA gate → persist   │
                         │                          └──────────┬────────────┘
                         │                                     │
                         ▼                                     ▼
              ┌────────────────────────────────────────────────────────┐
              │  formularyone/normalize/                                 │
              │  drug_strings.py  dialect normalization (TAB→Oral Tablet)│
              │  rxnorm.py        ingredient-blocked local index +       │
              │                   rate-limited RxNav fallback            │
              │  tiers.py         tier ordinal + requirement codes       │
              └──────────────────────────────┬───────────────────────────┘
                                              ▼
              ┌────────────────────────────────────────────────────────┐
              │  formularyone/pipeline/                                  │
              │  stages.py  resumable job-queue stages (plan_sync →      │
              │             discover → fetch → extract → normalize)      │
              │  export.py  plans.csv / drugs.csv / parquet / coverage   │
              │  cli.py     `python -m formularyone.pipeline.cli ...`    │
              └────────────────────────────────────────────────────────┘
```

## What each layer actually solves

**Plan universe & geography** (`sources/`, `geo.py`) — CMS's `COUNTY_CODE` is
an *SSA* county code, not FIPS; conflating them silently mis-joins every ZIP
lookup (both are 5 digits). `geo.py` keeps the two explicit and cross-walks
between them. Medicare formulary content is keyed by `FORMULARY_ID` alone
(many plans share one formulary) — drug rows are stored once per formulary,
never duplicated per plan.

**URL discovery** (`discovery/`) — six tiers, cheapest first, each one a
`Candidate`, all funneled through one `verify_document()` that actually opens
the PDF and checks for the contract/plan token, plan year, and a real
drug-table structure before calling anything "verified." A `sibling_document`
tier reuses a verified URL across a payer's other plans so you don't re-crawl
per plan.

**Discovery does not depend on hand-curated seed URLs.** A 55-payer live check
at ZIP 10001 returned 36 BROKEN, and every one of them was a seed that 404'd,
403'd or timed out — seeds are guesses, and payer sites restructure annually.
Four things replace that curation:

* **`sitemap.py`** reads the payer's own `robots.txt` → `Sitemap:` lines (then
  the conventional `/sitemap.xml` locations), follows one level of
  `<sitemapindex>` children, and scores what it finds with the *same*
  `crawler.score_link` the crawl uses. It needs a domain, not a URL, so it
  keeps working when every configured seed is dead. Handles gzip, namespaces,
  and malformed XML; never raises.
* **`seedstore.py`** closes the loop. The page a verified document was found
  on is remembered in `config/learned_seeds.json` and tried *first* next run;
  a seed that 404s three times is retired. Seeds repair themselves instead of
  decaying. The final fallback is always `https://{domain}/` — a homepage
  essentially never 404s and is the reliable way into a site's own navigation.
* **Search is a real channel now.** `search.py` gained a keyless DuckDuckGo
  backend and is on by default, because search engines have already crawled
  what blocks us: one query
  (`UnitedHealthcare 2026 Medicare Part D formulary drug list PDF site:uhc.com`)
  returned 8 genuine formulary URLs for the payer whose site answers our
  crawler with 403s. Set `FORMULARYONE_SEARCH=none` (or `search_enabled: false`
  in `config/settings.yaml`) to stop all outbound search traffic.
* **A 403/406/429 is a bot-block, not a missing document** (`Response.blocked`).
  The resolver retries that one URL through a real browser context, where the
  CDN sees browser headers and cookies. Playwright missing is not an error —
  the block is just recorded, with a reason the CLI prints.

**"Not offered here" is not "broken."** 22 of those 36 payers were regional
plans with no New York product at all. `PayerRecipe.states` records a service
area (omit it for national payers — an empty list never excludes anyone) and
`formulary_scraper.py` exits on a distinct path with a distinct exit code
(`3`), saying *"Blue Cross Blue Shield of Michigan does not sell plans in
NY"*, instead of reporting a discovery failure. `--ignore-service-area`
overrides it.

**Drug extraction** (`ingest/`) — the load-bearing engineering decision is
**header-anchored column-block detection**: formulary PDFs run two drug-table
blocks side by side per page, and naive whitespace-gutter detection breaks the
moment one cell's text overflows into the gutter (measured: 195/396 rows
recovered). Anchoring on each repeated `DRUG NAME` header instead recovers
100% of rows on the same fixture. A layout **template is inferred once per
document family and cached** (by a fingerprint of PDF producer + geometry +
header tokens), so an optional LLM call — the only place cost matters at
scale — happens per *layout*, not per page or per document.

**Normalization** (`normalize/`) — drug strings are deduplicated before
resolution (225M rows → tens of thousands of distinct strings) and matched to
RxNorm by blocking on the first ingredient token before fuzzy scoring, which
is what makes bulk matching tractable at all (a full-dictionary scan is
~2 orders of magnitude slower per the benchmarks in this repo's test suite).

**QA gate** (`ingest/qa.py`) — a hard-QA failure blocks persistence; nothing
half-extracted silently enters the dataset. Checks include index-count
reconciliation, alphabetical monotonicity, tier-domain membership, and an
optional cross-check against the CMS Part D formulary file's RXCUI set.

## Payer + ZIP -> every plan in that ZIP (the everyday command)

```powershell
python formulary_scraper.py --payer "Humana" --zip 11201 --yes
```

1. **ZIP -> county** is answered offline from the crosswalk bundled in
   `formularyone/geodata/` (41.8k ZIPs, 3.2k counties). A HUD file in
   `data/geo/zip_county.csv` overrides it.
2. **Roster** = every plan CMS's Landscape file lists for that payer in that
   county, plus its state-wide PDPs. The first run after an upgrade repairs an
   old database's county data from the cached Landscape zip (about 20 s).
3. **Documents**: the static tiers, the payer API adapters, then the browser
   agent, which is told exactly which plans to find.
4. **Output**: one row per plan, whether or not a document was found for it.
   A document is attached only when its plan id matches, its plan name is an
   unambiguous match, or the same document was found on that plan's own page.
   The summary line reads `plans in this ZIP : N (x with their own document, ...)`.

`--max-plans` defaults to 0, which means every plan.

### "Verified" means it is this plan's Medicare formulary, not just a PDF

An HTTP 200 PDF is not enough to count as verified. Every document, whether
it came from a seed, the crawl, the browser agent or a payer API, is checked
by `formularyone/doc_guard.py` against the plan it would be attached to. That
check looks at the URL, the file name, the link label and the document's own
first pages. A document is refused when it is:

- a commercial PDL, or an ACA individual/exchange or Medicaid drug list;
- a change notice, or prior-auth or step-therapy criteria;
- for another year, or labelled for another state (`..._VA_IND.pdf` for a
  New York plan);
- hosted by a different payer;
- a stand-alone PDP formulary attached to a Medicare Advantage plan.

A refused document leaves the plan unresolved, so the browser agent and the
CMS fallback still work on it, and the reason goes into `extract_status`.
Documents that match no plan in the ZIP (Humana publishes about 80 nationally)
go to `<payer>_<zip>_other_documents.csv` and are never counted as plans.

### Answers that are correct, not failures

- **The payer sells nothing in the ZIP's county.** Exit code 5,
  `NOT_IN_AREA`, with a count of the plans it sells elsewhere in the state.
  The run no longer silently falls back to a state-wide roster.
- **CMS lists no Medicare plan for the payer this year** (for example UCare
  in 2026). Exit code 11, `NOT_APPLICABLE`.
- **A name that isn't one of the 55 curated payers**, such as "Zing Health" or
  "Blue Cross and Blue Shield of Minnesota". It is matched to the organisation
  CMS files its plans under, and its roster comes straight from CMS.

### Drug lists for every plan, whatever its website does

CMS publishes every Medicare Part D plan's formulary. Load it once and plans
whose payer site blocks automation, or has no public PDF, still get their
drug rows:

```powershell
python -m formularyone.pipeline.cli sync-medicare --kind monthly --contract-year 2026
```

### Testing many payers

`python scripts/sweep_payers.py` runs payers one at a time by default. Each
payer is tested at a ZIP in the county where CMS lists the most plans for it.

### How the browser agent decides (read the transcript)

Each step is logged as `think[n]` before the action and `reflect[n]` after it:

```
think[3]: page looks like plan roster (3 plan id(s) such as H1111-001; more results behind 'Show more plans') | goal plan_roster: ...
  considered: load_more_results -> the list continues behind 'Show more plans' [86] ; switch_tab -> ... [72]
  decide (reasoning): load_more_results: ... -- expecting more plans / documents are listed
reflect[3]: expectation met (+3 plan id(s))
```

Strategies that stay on the current page score above ones that leave it:
dismiss an overlay with the least-permissive choice, complete the form, expand
a collapsed section, load more results, switch a plan-type tab, pick from a
custom dropdown. A strategy whose expectation was not met is trusted less for
the rest of the run.

A plan-name picker is swept once per plan. A plan the site doesn't list is
looked for at the site's own detail-URL pattern, and that page is kept only if
it names the plan. No LLM is involved unless `FORMULARYONE_LLM` is set, and
even then the model can only choose among the listed options.

## Running it

### Setup

```bash
cd formulary_platform

# with plain pip / venv:
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements.txt

# or, if you use uv (pyproject.toml + uv.lock are provided):
uv sync
# `python -m pip install -e .` will fail with "No module named pip" inside a
# uv-created venv -- uv venvs don't bundle pip on purpose. Use `uv sync` or
# `uv pip install -e .` instead.
```

### Pipeline (bash / macOS / Linux)

```bash
python -m formularyone.pipeline.cli init-db
python -m formularyone.pipeline.cli load-geo --zip-csv path/to/hud_zip_county.csv --ssa-csv path/to/nber_ssa_fips.csv
python -m formularyone.pipeline.cli sync-medicare --year 2026     # CMS Part D PUF
python -m formularyone.pipeline.cli sync-landscape --year 2026    # CMS landscape (parent org, premium, star)
python -m formularyone.pipeline.cli sync-aca --year 2026          # ACA Plan Attributes PUF + issuer drugs.json
python -m formularyone.pipeline.cli sync-medicaid --year 2026     # state PDL registry (config/medicaid_states.yaml)
python -m formularyone.pipeline.cli discover --limit 5000         # resolve formulary URLs for plans still missing one
python -m formularyone.pipeline.cli fetch --limit 5000
python -m formularyone.pipeline.cli extract --limit 5000
python -m formularyone.pipeline.cli normalize
python -m formularyone.pipeline.cli export --out data/exports
python -m formularyone.pipeline.cli coverage --year 2026          # "are we done?" report

# or all of the above in one resumable run:
python -m formularyone.pipeline.cli run --year 2026

# point lookups, exactly like the sample row in the brief:
python -m formularyone.pipeline.cli plan-lookup --zip 55101 --year 2026
python -m formularyone.pipeline.cli resolve-url --contract H4882 --plan 009 --segment 001

# the vertical-slice demo (works fully offline):
python scripts/demo_healthpartners.py
```

### Pipeline (PowerShell / Windows)

Same commands; PowerShell just needs real quoted paths instead of bash-style
`<placeholder>` angle brackets (`<` is a reserved redirection operator there):

```powershell
python -m formularyone.pipeline.cli init-db
python -m formularyone.pipeline.cli load-geo --zip-csv "C:\path\to\zip_county.csv" --ssa-csv "C:\path\to\ssa_fips.csv"
python -m formularyone.pipeline.cli sync-medicare --year 2026
python -m formularyone.pipeline.cli run --year 2026
```

### Getting the two geography crosswalk files

`load-geo` needs a ZIP→county-FIPS file and an SSA-county→FIPS file (see
`formularyone/geo.py` — column names are auto-detected, no reformatting
needed for either source below):

- **ZIP → county FIPS**: HUD's USPS ZIP-county crosswalk,
  <https://www.huduser.gov/portal/datasets/usps_crosswalk.html> (quarterly
  Excel download; free HUD API token if you want the API instead of the
  static file). Save/export it as CSV before passing it to `--zip-csv`.
- **SSA county code → FIPS**: NBER's crosswalk,
  ```powershell
  Invoke-WebRequest -Uri "https://data.nber.org/ssa-fips-state-county-crosswalk/2026/ssa_fips_state_county_2026.csv" -OutFile "ssa_fips_2026.csv"
  ```
  (bash/macOS: `curl -o ssa_fips_2026.csv https://data.nber.org/ssa-fips-state-county-crosswalk/2026/ssa_fips_state_county_2026.csv`)

Both files are optional to get *something* running — `discover`/`fetch`/
`extract`/`export` all work without them — but without the SSA→FIPS
crosswalk, CMS Part D plans' county geography stays unmapped
(`geo_unmapped` in `sync-medicare`'s stats), which breaks `plan-lookup --zip`.

### A bug this platform hit on its first live CMS download, and the fix

The first real run against `data.cms.gov` truncated the ~2.3GB CY2026
monthly Part D PUF at the old default 300MB download cap, and — because the
truncated response was still marked `ok`, per the original `Fetcher.get()` —
the corrupt 300MB fragment got cached and handed to `ingest_zip()` as if it
were the complete file, failing with `BadZipFile`. Fixed in three places:
`Response.ok` in `formularyone/http.py` is now `False` for a truncated
response (so it's never cached or trusted as complete); the default cap
(`Settings.max_download_mb`, `formularyone/config.py`) is raised from 300MB
to 8192MB to comfortably cover known multi-GB CMS/ACA releases; and
`CmsPartDSource.download()` (`formularyone/sources/cms_part_d.py`) now
validates a cached zip actually opens before reusing it, self-healing instead
of raising `BadZipFile` if an old corrupt download is sitting in the cache.
If you hit `BadZipFile` on an older copy of this repo, delete
`data/cache/cms_part_d/*.zip` and re-run `sync-medicare`.

By default everything is `FORMULARYONE_OFFLINE=0`, real network, and respects
`robots.txt` and per-host politeness limits (`config.py`). Set
`FORMULARYONE_LLM=bedrock` + `AWS_REGION` (or `FORMULARYONE_LLM=anthropic` +
`ANTHROPIC_API_KEY`) to let the layout inference and legend parsing use an LLM
where the heuristics are ambiguous; the pipeline is fully functional with
`FORMULARYONE_LLM=none` (the default), just slightly less accurate on unusual
layouts.

## Time budgets, bot walls, and what "failed" means

A 55-payer sweep once reported 4 working, 11 not working and 40 "timed out".
That table could not be acted on, and the reason is worth stating plainly:
**the runs were not slow, they were being killed** — and a killed run writes
nothing, so payers that had already found their formulary URL were counted as
failures alongside payers whose hostname never resolved.

Three changes make the sweep mean something.

### The run owns a clock

`--deadline SECONDS` (default 600, `FORMULARYONE_DEADLINE`) gives the whole
run one wall-clock budget. It is held by the `Fetcher`, which is the single
chokepoint every component already goes through, so the crawler, the sitemap
reader, the search backend and each payer adapter inherit it without knowing
it exists. A slice of the budget (`--deadline`'s reserve, 75s by default) is
withheld from discovery so that parsing and writing the CSV always happen:
finding the document and then dying before the output is written is the one
outcome worse than finding nothing.

Measured against a local server that never answers at all:

| budget | run finished in | verdict |
|-------:|----------------:|---------|
|    30s |           31.4s | `BUDGET_SPENT`, outputs written |
|    60s |           64.0s | `BUDGET_SPENT`, outputs written |

### Blocked is not the same as broken

`botwall.py` recognises Cloudflare, Akamai, DataDome, Imperva, PerimeterX, F5,
Kasada and friends from response headers, vendor markup and challenge
phrasing. The case that used to cost a whole run is a challenge served as
`200 OK`: nothing upstream flags it, the navigator explores the interstitial,
and the step budget is gone. Now the first challenge ends that channel and the
remaining budget goes to one that can still win — the payer API adapter, the
search tier, a sibling document.

False positives are the real risk here, so vendor detection needs vendor-
specific evidence; ordinary English ("access denied") only counts on a body
too small to be a real page. `tests/test_botwall.py` pins both directions.

### Candidates are probed in parallel, and a 403 still counts

Discovery starts from ~11 candidate URLs per payer, most of them guesses that
404. They used to be probed one at a time through the browser at 12s each.
`probe.py` now probes them concurrently over plain HTTP, which turns a sum
into a maximum, and treats **403 as reachable**: a CDN refusing a bare client
proves the path exists, and the browser often gets in where the client cannot.
Treating 403 as dead would discard exactly the payers that need the browser.

### The run says what happened

`outcome.py` replaces the pass/fail bit with a cause and a distinct exit code:

| status | exit | means | what to do |
|---|---:|---|---|
| `WORKING` | 0 | URL + drug rows | — |
| `URL_ONLY` | 0 | URL found, `--no-drugs` | — |
| `PARTIAL` | 0 | some plans resolved | — |
| `NOT_IN_AREA` | 5 | payer sells nothing in this ZIP | use an in-area ZIP |
| `BLOCKED` | 6 | bot mitigation refused us | add a payer API adapter |
| `NO_DOCUMENT` | 8 | site reached, no drug list | seeds are stale |
| `NO_DRUG_DATA` | 3 | document found, unparseable | parser bug |
| `QA_FAILED` | 4 | rows extracted, QA rejected them | check the QA notes |
| `BUDGET_SPENT` | 9 | genuinely out of time | raise `--deadline` |
| `NO_BROWSER` | 7 | Chromium missing | `--install-browser` |

Every run writes `run_status.json` next to its CSVs with the same verdict in
machine-readable form.

### Sweeping many payers

```bash
python scripts/sweep_payers.py                       # all known payers
python scripts/sweep_payers.py --payers Humana Aetna --drugs
python scripts/sweep_payers.py --deadline 300 --workers 4
```

Each regional payer is tested in its **home market** — the first state in its
`payers.yaml` entry, exposed as `PayerRecipe.home_state()`. 39 of the 55
configured payers are regional, and probing them all with a New York ZIP is
what produced most of the previous sweep's "failures": the software was right,
the question was wrong. HealthPartners is now tested at 55101, not 10001.

## Known gaps / next steps

- **OCR is stubbed, not implemented** (`ingest/parse_pdf.py::ocr_pdf` raises
  `NotImplementedError` with the recommended tesseract configuration in its
  docstring). ~90%+ of Medicare/ACA formularies are text PDFs; scanned
  Medicaid PDLs are the main population that needs this.
- **`config/payers.yaml`** ships ~35 payers with real seed URLs; growing
  coverage is pure YAML, no code changes, but it is not all ~180 MA parent
  organizations yet.
- **`config/medicaid_states.yaml`** covers 10 states as a proof of the
  pattern; the other 40 follow the same three source types (static / dated /
  page).
- **No production RxNorm dictionary is bundled** (it's a monthly ~100MB NLM
  download requiring a free UMLS account for the full release, or none for
  the Prescribable subset — see `config/sources.yaml`); `normalize/rxnorm.py`
  works against any CSV or the real RRF release.
- This environment had no outbound internet to payer sites or `cms.gov`
  during development, so every source/discovery/extraction module was proven
  against realistic synthetic fixtures generated in the test suite (545
  tests, `pytest -q`), not against live traffic. Before a production run,
  re-verify `config/sources.yaml`'s CMS/ACA download URLs (they move — see
  the CKAN-based `discover_releases()` fallback logic) and spot-check
  extraction against ~20 real payer PDFs across your actual layout families.

## Repo layout

```
formularyone/
  models.py, db.py, config.py, http.py, geo.py, llm.py   # shared contracts
  sources/      cms_part_d.py, cms_landscape.py, marketplace.py, medicaid.py
  discovery/    registry.py, sitemap.py, crawler.py, seedstore.py, search.py,
                verify.py, browser.py, resolver.py
  botwall.py, deadline.py, probe.py, outcome.py   # run control + honesty
  ingest/       fetch.py, classify.py, fingerprint.py, layout.py, parse_pdf.py,
                parse_web.py, qa.py, extract.py
  normalize/    drug_strings.py, rxnorm.py, tiers.py
  pipeline/     stages.py, export.py, cli.py
config/         payers.yaml, sources.yaml, medicaid_states.yaml, settings.yaml,
                learned_seeds.json (written by the system, not by hand)
tests/          545 tests (541 offline + 4 end-to-end against a local
                hostile server; `-m "not slow"` deselects those)
scripts/        sweep_payers.py, check_real_pdfs.py, demo_healthpartners.py
data/           geo/ (ZIP↔FIPS↔SSA crosswalks), demo/ (this run's output)
```
