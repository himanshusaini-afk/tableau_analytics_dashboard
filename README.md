# Tableau Analytics — cohort bounce, T vs T+1

A local web dashboard over the Tableau worksheets `Cohortwise POS T` and
`Cohortwise POS T+`. It answers three questions:

1. **Which cohorts bounce unusually for their loan age?** A vintage scan over
   the T matrix, with anomalies ringed.
2. **Does that bounce resolve?** The same matrix at T+1, plus an overlay of the
   two — the share of first-presentation bounce that clears on
   re-presentation.
3. **Who owns the problem?** A shape test on the flagged cells, a
   numerator-versus-base decomposition, and a per-cohort verdict.

```bash
cd dashboard
python run.py                 # http://127.0.0.1:8787
```

## Running it

```bash
python run.py                       # live Tableau, falling back to cache
python run.py --offline             # cached extract only, no network
python run.py --port 9000 --host 0.0.0.0
python run.py --measure POS         # measure family to open with
python run.py --warm                # pre-build the zone slices at startup
python run.py --probe-filters       # record which filter values hold data
python run.py --export payload.json # build the payload and exit
```

Run `--probe-filters` once after setup. It tests each filter value with a
single request and caches the row count, so the dropdowns can label the values
with no cohort history instead of letting most selections land on "no data".
It takes a few minutes and the result is reused by every later run.

Python 3.11 or newer. **No third-party packages**, no build step, no CDN. The
front end is hand-written HTML, CSS and SVG, so the page works on a machine
with no outbound internet access. See `requirements.txt` for why.

Credentials come from the environment first, then from a `.env` file:

```bash
export TABLEAU_PAT_NAME=your-token-name
export TABLEAU_PAT_VALUE=your-token-secret
```

Copy `.env.example` to `.env` for the file route. Every other setting is an
environment variable too; `.env.example` lists them all. A Tableau Cloud PAT
expires after 15 consecutive unused days, and creating a new token with the
same name silently invalidates the old one.

## Dimension filters

The dashboard's filter shelf carries 21 filters. Only some are wired to the
cohort matrix worksheets; the rest are accepted by the server and silently
dropped. Every one was tested by giving it a value that cannot match: if the
filter is live the matrix comes back empty, if it is dropped the full 210 rows
come back untouched.

**Live and offered** (6):

| Filter | Members | Effect |
|---|---|---|
| `Zone` | East, North, South, West — all 4 have history | re-rates the full 19x20 grid |
| `Partner Name` | 87, of which 80 have history | narrows to that partner |
| `DPD Bucket` | 8 buckets, 6 with history | narrows to accounts in that bucket |
| `MOB Band` | 1-3, 4-6, 7-12 | narrows which MOB columns populate; reaches MOB 1-12 only |
| `Bureau Score Band` | `NTC` only — domain not enumerable | NTC bounces materially worse than the book |
| `DP Band` | 0%, 0-10%, 10-20%, 20-25%, 25-50%, >50% | the 0% band bounces *better* than average |

Measured amounts and rates are deliberately absent from this repository; they
are the book's size and its partner exposure. They are kept locally in
`NOTES-portfolio-figures.md`, which is gitignored.

**Live but not offered** (6). Tableau will not list a filter's domain over
REST without VizQL Data Service, which this token is denied, and probing
plausible member names found nothing. A filter whose values cannot be named is
not usable, so these are left out rather than shipped broken. Read the members
off the dashboard's filter shelf in a browser and add them as `fixed_values`
in `bounce/filters.py`:

`CPV Flag`, `Record Type`, `Program Type`, `Sourcing Program`,
`Bureau Profile`, `Customer Segment`

**Dropped by the workbook** (12). These change nothing on this matrix
whatever value is passed, so offering them would be a lie:

`Select View`, `Cohort`, `Product Type`, `State`, `Loan Tenor`,
`Loan Category`, `NACH Status`, `Restructure Flag`, `Employment Type`, and
`Bounce Flag`, `MOB`, `Region` which are not on the shelf at all.

`Select View` being dropped is worth noting: it is the POS / Sanction Amount /
Count radio, so the Count and SA measure families cannot be populated this
way. All four spellings were tried.

Filters combine, and the anomaly scan re-runs per slice, which is the point of
having them: the rule flags 17 cells unfiltered, 12 for East, 16 for North, 18
for West, 20 for South, and 19 for NTC. The deterioration is not evenly
spread.

Anything the server will not honour is dropped rather than echoed back as
applied, so `?Cohort=01-2026` returns the unfiltered matrix with
`meta.filters` empty instead of pretending. Slices with no cohort history
return HTTP 404 saying so.

Partner membership and cohort history are different things.
`--probe-filters` tests each value once and caches the row count in
`cache/filter_viability.json`; the dropdown then labels and disables the empty
ones. Filters whose member list is known to be incomplete are marked with an
asterisk in the UI.

Each slice is a separate Tableau render of several seconds. The server caches
one extract and one payload per slice, and `--warm` pre-builds the four zones
at startup. Filtering needs a live connection: the cache holds only the
unfiltered portfolio, and serving it for a filtered request would present one
slice as the whole book.

## Measure families

The view publishes one worksheet pair per measure family, and the dashboard
builds its **Measure** selector from whatever the response actually contains
rather than from a hardcoded list:

| Family | Worksheets | Today |
|---|---|---|
| `POS` | `Cohortwise POS T` / `Cohortwise POS T+` | 210 rows each |
| `Count` | `Cohortwise Count T` / `Cohortwise Count T+` | published, empty |
| `SA` | `Cohortwise SA T` / `Cohortwise SA T+` | published, empty |

Empty families are listed and disabled rather than hidden, so it is clear they
exist and are simply not populated yet. They light up on their own, with no
code change, once Tableau starts filling them. Requesting one anyway returns
HTTP 400 naming the worksheets it looked in and their row counts.

A single `/allData` call returns every worksheet, so switching family is a
reparse of bytes already held and costs no network round trip. The server
caches the extract once and one payload per family.

If a future view names its worksheets differently, override
`BOUNCE_SHEET_TEMPLATE`, or pin `BOUNCE_SHEET_T` and `BOUNCE_SHEET_T_PLUS`
exactly.

## The three tabs

**Heatmaps.** T, T+1, and an overlay of the two. T and T+1 share one colour
domain by default, because on independent scales they look alike while
describing different magnitudes; the toggle turns that off. The overlay metric
switches between:

| Metric | Meaning |
|---|---|
| `resolved %` | `(T − T+1) / T` — the share of T bounce that cleared |
| `T+1 / T` | the ratio of the two matrices: the share still bouncing |
| `T − T+1` | absolute percentage points that cleared |

Every cell carries a tooltip with both readings, all three derived metrics, the
bounced and base amounts, ROI and tenor, and — where the cell is ringed — the
vintage median, the deviation, the modified z and the history length.

**Trends & gaps.** T against T+1 across cohorts at a selected loan age with the
gap shaded; the resolution rate with its median; ageing curves with flagged
cohorts picked out; and the median gap across every loan age.

Every cohort is labelled, not just the notable ones. Because the chart compares
two points per cohort, the default labels the **comparison** once in the middle
of the band rather than putting a number on each line, which would double the
ink and still leave the reader subtracting. The **Labels** control switches
between the gap in percentage points, the resolved share, both lines labelled
separately, and off. Labels thin out automatically when a loan age has more
than 24 cohorts.

**Explanation.** A generated summary: the headline, per-cohort verdicts, the
shape test, the driver split, the resolution trend, every flagged cell, the
coverage table, and provenance.

## How a cell gets flagged

Each candidate is compared with **earlier cohorts at the same loan age**, never
later ones, so the scan is walk-forward and a verdict never changes because of
something that happened after it. Two detectors run on every cell:

- **LEVEL** — against all earlier cohorts. Is this cohort unusual for this loan
  age historically? Flags everything once the whole book shifts.
- **LOCAL** — against the trailing 6 cohorts. Did it jump relative to its
  immediate neighbours? Misses a slow drift.

Agreement between the two is the useful signal, and the verdict ladder keys on
it. Both use median and median absolute deviation rather than mean and standard
deviation: with as few as five observations one outlier drags the mean and
inflates the standard deviation, which then hides the next outlier. A cell is
flagged only when the modified z reaches 3.5 **and** the deviation reaches
2.0pp, so statistically odd but commercially trivial moves stay quiet.

> **Thresholds are not risk-approved.** They are defaults chosen to be
> defensible, not signed off by anyone. Tune them with the credit risk team via
> `BOUNCE_Z_THRESHOLD`, `BOUNCE_MATERIALITY_PP`, `BOUNCE_MIN_HISTORY` and
> `BOUNCE_LOCAL_WINDOW`.

## Things that will mislead you if you don't know them

These were established by testing against the live server; the research folder
`../cohort_bounce_T_POS/` holds the evidence.

- **Blank and 0.00% are different, and cells move between them.** A blank cell
  was never reported. A `0.00%` cell means the billing cycle had just opened.
  one late cohort's MOB 2 cell was blank on 1 December, read `0.00%` on
  2 December and carried a double-digit rate by 8 December, all within a
  week. Never coerce blank to zero. The two states render
  differently and neither enters the statistics.
- **All timestamps are UTC.** The dashboard's "Last Update" label tracked the
  Tableau datasource `updatedAt` within 8 seconds on two consecutive days.
  Reading it as IST is a 5.5 hour error.
- **Only some `vf_` filters reach this matrix, and testing for it is harder
  than it looks.** `Zone` and `Partner Name` are honoured. `Cohort`, `MOB`,
  `Bounce Flag`, `Select View`, `NACH Status`, `State` and `Region` are
  accepted and then silently dropped. An unknown field name returns HTTP 200,
  not 400, so the server cannot be asked which fields exist.

  Two traps make this easy to get wrong, and an earlier round of this work got
  it wrong in both ways at once:

  1. **Testing with a value the saved view already has.** The saved state is
     Partner = Samsung Mobility, so `vf_Partner Name=Samsung Mobility` is a
     no-op. "Nothing changed" is not "the filter was ignored".
  2. **Comparing row counts.** A Zone filter changes the values in a
     cohort x MOB grid and leaves its shape alone, so 210 rows before and
     after proves nothing.

  The test that works is a value that cannot match: if the filter is live, the
  matrix comes back empty. `vf_Zone=ZZZ` returns 0 rows, `vf_Cohort=ZZZ-9999`
  returns all 210. Also note **`All` is not a valid value** -- passing it
  empties the matrix; omit the parameter to mean "unrestricted".
- **VizQL Data Service is not available.** A Viewer PAT gets `403800` on every
  datasource on the site; site role caps that capability and no per-datasource
  grant lifts it. Arbitrary slicing needs a Creator PAT.
- **Only about half the cells are assessable.** The rest are blank, just-opened,
  or lack five earlier cohorts. An all-clear describes the assessed subset
  only, which is why the coverage table is on the Explanation tab rather than
  hidden.
- **n shrinks as loan age grows.** MOB 1 has 19 cohorts; MOB 19 has one. A
  high-MOB column is a statement about old vintages only.
- **The T+1 worksheet has no POS base of its own.** Its numerator is
  `Bounce T+ (POS)` and its denominator is the base carried on the T worksheet.
  That reproduces the displayed T+1 percentage on every paired cell.

## Layout

```
dashboard/
├── run.py                CLI entry point
├── bounce/
│   ├── config.py         every setting, all env-overridable
│   ├── tableau.py        auth, /allData fetch, multipart split, parsing
│   ├── detect.py         median+MAD LEVEL and LOCAL detectors
│   ├── analysis.py       grids, metrics, series, shape test, payload
│   ├── narrative.py      per-cohort verdicts and generated explanation
│   └── server.py         stdlib HTTP server and JSON API
├── web/                  index.html, app.css, app.js
└── cache/                saved extracts (gitignored — real portfolio data)
```

### API

| Route | Returns |
|---|---|
| `GET /api/dashboard` | the whole payload; cached for 15 minutes |
| `GET /api/dashboard?measure=POS` | the payload for one measure family |
| `GET /api/dashboard?Zone=North&Partner+Name=Vivo` | a filtered slice |
| `GET /api/filters` | selectable values per filter |
| `POST /api/refresh` | forces a live re-fetch, then the payload |
| `GET /api/health` | origin, payload age, slices and families cached, last error |

One payload holds everything, so the front end never orchestrates partial
state and the whole dashboard is reproducible from a single saved file:

```bash
python run.py --export payload.json
```

## Data flow

`/views/{id}/allData` returns multipart form-data with one tidy CSV per inner
worksheet, one row per `(Cohort, MOB)`, and delivers both T and T+ in a single
call. `/views/{id}/data` returns a single newline byte for a dashboard and is
useless here.

Each live fetch writes the raw body to `cache/`, so a later run can work
offline. `--offline` and the automatic fallback both read the newest cached
extract and the UI shows a staleness banner rather than presenting cached
numbers as current. On a fresh clone `cache/` is empty — it is gitignored
because it holds real customer figures — so the first run needs network access
to Tableau.

## Relationship to the research folder

`../cohort_bounce_T_POS/` is the exploratory work: six notebooks, a 27-method
detector bake-off, and the filter and access probes whose docstrings are the
record of what does not work. It is not deployable and depends on
scikit-learn, ruptures and matplotlib.

This folder is the deployable subset. `tableau.py` and `detect.py` are ports of
`tpos.py` and `anomaly.py` with three corrections:

1. The T+ denominator fix described above. The research parser looked for the T
   column names in both worksheets, so every T+ amount came back `None`.
2. Cache selection sorted filenames lexicographically. With mixed tag prefixes
   (`nb_`, `plot_`, `trendplot_`) that is not chronological, so it returned a
   2 December extract while a 4 December one sat beside it. Now sorted on the
   timestamp embedded in the name.
3. Paths, credentials, thresholds and timeouts are injected rather than module
   constants, and the 240-second HTTP timeout — which would hang a web worker —
   is configurable and defaults to 90.

The verdict ladder is a reduced version of the notebook's. That one weighed how
many of 27 methods flagged a cohort and how stable each was under
leave-one-out resampling; those need a notebook run and are not reproducible
inside a web request. This one weighs detector agreement, persistence across
loan ages, and the numerator-versus-base split. Less evidence, so `ACT` means
"escalate for review", not "proven" — and the UI says exactly that.
