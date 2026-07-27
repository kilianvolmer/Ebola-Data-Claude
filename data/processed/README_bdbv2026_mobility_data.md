# BDBV2026 mobility data — forecasting review

Review of the mobility-data mirror downloaded from
`https://github.com/INRB-UMIE/BDBV2026-Data/tree/main`.

- Local mirror: `data/raw/bdbv2026_mobility_data/`
- Manifest: `data/raw/bdbv2026_mobility_data/manifest.json`
- Upstream ref: `main`; snapshot hash
  `62c051187b7f51f291aa821ace9cc9a5ed87759094294f28b5bb44d9443c9e84`
  (68 files, 80,910,064 bytes)
- Downloader `checked_at` / `downloaded_at`: **2026-07-27T00:18:32Z**
  (every file has `downloaded_this_run: true`)
- Review date: 2026-07-27

Five dataset folders are present under
`data/raw/bdbv2026_mobility_data/data/`: `osrm/`, `cross-border-movements/`,
`IDP/`, `flowminder/`, and `flowminder_short_trips/`. All five match the folders
declared in the manifest. Retrieved-on dates below come from each folder's
`metadata.yaml`; the mirror snapshot itself was refreshed 2026-07-27.

---

## Dataset inventory

| Dataset folder | Data kind | Main files inspected | Variables / matrix values | Spatial resolution | Period covered | Source retrieved-on |
|---|---|---|---|---|---|---|
| `osrm/` | Road travel-time matrix + road-distance matrix (modelled, OSRM/OSM, car profile) | `processed/osrm__travel_time__static.matrix.csv`, `processed/osrm__road_distance__static.matrix.csv`, `README.md`, `metadata.yaml` | Cell = directed OD value; travel time in **minutes**, road distance in **km**; diagonal 0 | DRC health zones, 519 × 519 OD, national; row/col key = shapefile `Nom` (first col header `nom`) | Static single routing run; `period: 2026-03`, run `retrieved_on 2026-03-17` | 2026-03-17 |
| `cross-border-movements/` | Point-of-entry passenger estimates (Uganda–DRC PoEs) | `processed/cross_border__poe_passengers__static.csv`, `raw/cross-border.csv`, `poe_coordinates.csv`, `README.md`, `metadata.yaml` | `nom`, `n_poes`, `mean_daily_passengers`, `mean_weekly_passengers`, `poe_names`; passengers **entering Uganda** (counts) | 7 DRC health zones (1 PoE each) by nearest-zone assignment; key = `nom` | Static means over sitreps in Imperial 18 May 2026 report | 2026-05-18 |
| `IDP/` | Displacement (internal relocation) flow matrices, IOM DTM | `processed/idp__individuals__static.matrix.csv`, `..__weekly.matrix.csv`, `..__monthly.matrix.csv`, `README.md`, `metadata.yaml` | Cell = **count of individuals** relocated origin→destination; time files add `date` col | 44 × 44 health zones (Ituri + adjacent), directed; key = `nom` | Static all-time; weekly 2016-02-15..2025-12-22, monthly 2016-02-01..2025-12-01 (per README/QA) | 2026-01-31 |
| `flowminder/` | Mobile-phone (CDR) relocation OD matrices — two generations | `processed/flowminder__{inflow,outflow}__static.matrix.csv` (March PDF), `processed/flowminder__{inflow,outflow}_202604__static.matrix.csv` (April HDX), `README.md`, `metadata.yaml`, `raw/...variable-list.csv` | Cell = estimated relocations (persons); April uses `est_flows_2026_04` point estimate only | DRC health zones, square OD, key = `nom`; March = 4 provinces, April = national | `period: 2026-03/2026-04` (March PDF + March→April HDX flows) | 2026-07-14 |
| `flowminder_short_trips/` | Short-trip outflow proportions + mobile-subscriber presence-day snapshots | `processed/flowminder_short_trips__outflow_2026MMDD__static.{csv,matrix.csv}` (5 dates), `..__{ituri,nk}_subscriber_days_{prior,followup}_*__static.{csv,matrix.csv}` (4), `README.md`, `metadata.yaml` | Long: `nom` (destination) + metric; matrix: origin rows × destination cols; values = annex **proportion (%)** or **avg subscriber presence-days** | Ituri + Nord-Kivu cohorts; origins Bunia/Mongbwalu/Rwampara(/Nyankunde) and Beni/Butembo/Katwa; destinations = canonical `nom` | `period: 2026-04-30..2026-06-08` (D+7..D+31 annex; 21-day prior/followup cohorts) | 2026-06-08 |

---

## Variables and coverage

### osrm/ — road travel-time and road-distance matrices
- **Files inspected:** `processed/osrm__travel_time__static.matrix.csv`
  (1,764,222 B), `processed/osrm__road_distance__static.matrix.csv`
  (2,306,042 B). Note filenames end `.matrix.csv`; the README refers to them as
  `*__static.csv`.
- **Shape:** 519 × 519 (README/metadata state 519 DRC health zones; header first
  cell is `nom`, then 519 destination zone names). ~2.7M OD pairs per matrix.
- **Values / units:** travel time in **minutes**, distance in **km**; diagonal
  `0`; matrices are **directed** (not guaranteed symmetric).
- **Missing values:** `NA`. Observed `NA` cells in the first data row (`Aketi`).
  README documents **Idjwi** (Lake Kivu island) with ~518 missing values in the
  time matrix (island not connected in OSRM car graph); most other zones have a
  single `NA`. Value ranges (per README): ~0–4,342 min and ~0–4,118 km.
- **Join caveat:** duplicate zone names **Bili** and **Lubunga** appear twice
  each with different values; README advises joining on `ZSCode`, not name.
- **Forecasting use:** static connectivity layer — gravity-model deterrence
  term, accessibility index, or spatial-coupling kernel between health zones.

### cross-border-movements/ — PoE passenger estimates
- **Processed file:** `cross_border__poe_passengers__static.csv`, 7 data rows
  (`Ariwara, Aru, Binza, Boga, Kamango, Mahagi, Mutwanga`).
- **Columns:** `nom`, `n_poes` (all 1), `mean_daily_passengers`,
  `mean_weekly_passengers`, `poe_names`. Values are integer passenger counts of
  travellers **entering Uganda** (not DRC exits).
- **Raw:** `raw/cross-border.csv` — 7 PoEs, columns include province, `Number of
  sitreps with an observation` (1–4), mean weekly, mean daily.
  `poe_coordinates.csv` — hand-curated Uganda-side WGS84 coords per PoE (flagged
  approximate).
- **Coverage / caveats:** only 7 of 519 zones; zones without a PoE are omitted
  (sparse). Nearest-zone heuristic, not official pairing. Means not weighted by
  sitrep count. Static snapshot, not a time series.
- **Forecasting use:** static importation-pressure covariate for a handful of
  eastern-DRC border health zones.

### IDP/ — IOM DTM internal relocation matrices
- **Static:** `idp__individuals__static.matrix.csv` — 44 × 44; first col `nom`
  (origin), 44 destination columns (Bunia … Rutshuru). Cell = all-time relocated
  individuals (non-negative integers; empty treated as 0). First data rows
  observed populated (e.g. `Bunia→Nyankunde = 1110`).
- **Weekly:** `idp__individuals__weekly.matrix.csv` — columns `date`, `nom`, then
  44 destination zones. `date` = `week_start`. Earliest week 2016-02-15 observed
  (row all zeros). README: through 2025-12-22.
- **Monthly:** `idp__individuals__monthly.matrix.csv` — columns `date`, `nom`, +
  44 destinations; `date` normalised to `YYYY-MM-01`. Earliest 2016-02-01. README:
  through 2025-12-01.
- **Coverage / caveats:** 44/519 zones only (Ituri-focused Round 14). Directed,
  not symmetric. Duplicate Bunia ZSCodes summed upstream. Long historical span
  (2016→2025) with many early all-zero rows — sparse in early periods.
- **Forecasting use:** reported-relocation OD signal for Ituri; time-series
  version could feed a dynamic coupling term, but coverage is regional only.

### flowminder/ — CDR relocation OD matrices (two generations)
- **March 2026 (PDF provincial extracts):**
  `flowminder__inflow__static.matrix.csv` and
  `flowminder__outflow__static.matrix.csv`. First col `nom`; large square OD over
  DRC health zones (header spans `Aba`…`Zongo`; exact dimension not counted — see
  follow-up). Covers Ituri / Nord-Kivu / Haut-Uele / western Tshopo (flows >100
  persons; ≤~20 rows per source table). **Data-quality flag:** in the manifest
  these two processed files share an identical SHA
  (`78d33784d2272746b81a6df63ed6c55e55182fff`), i.e. the inflow and outflow
  static matrices are byte-identical; the two raw source files
  `raw/mobilite_od_matrix_{inflow,outflow}_mar2026_flowminder.csv` are also
  identical (`7a8c0b7c...`). Verify before treating them as distinct
  directions.
- **April 2026 (national HDX long table):**
  `flowminder__outflow_202604__static.matrix.csv` (departures row→col) and
  `flowminder__inflow_202604__static.matrix.csv` (transpose). Built from
  `est_flows_2026_04` point estimate only (March→April 2026); `_LB`/`_UB` bounds
  dropped. Cells Flowminder marks `redacted (count <15)` are **left empty**
  (observed many blank cells in first data row). These two files have distinct
  SHAs (a genuine transpose pair).
- **Raw dictionary:** `raw/drc-estimated-relocations-2020_03-2026_04-v2.0-variable-list.csv`
  documents columns `from_hz_id`, `from_hz_id_cd`, `from_hz_name`,
  `from_province_name`, `to_*`, and monthly `est_flows_YYYY_MM` fields
  (2020-04 onward; each labelled "Estimated relocations MM to MM", value label
  `confidential`). The full raw long table
  `drc-estimated-relocations-2020_03-2026_04-v2.0-external.csv` is 66.9 MB and
  spans 2020-03..2026-04 — only the April slice is processed here.
- **Forecasting use:** phone-derived directed relocation flows; the April
  national matrix is the most usable OD coupling layer; the raw long table offers
  a 2020→2026 monthly history if reprocessed.

### flowminder_short_trips/ — short-trip outflow and subscriber-day snapshots
- **Annex A proportion snapshots** (5): `_outflow_20260430` (D+7),
  `_20260507` (D+14), `_20260514` (D+21), `_20260521` (D+28), `_20260524`
  (D+31). Long file `..__static.csv`: `nom` (destination) + `outflow_YYYYMMDD`
  (proportion **%**). Matrix file: 3 origin rows (**Bunia, Mongbwalu, Rwampara**)
  × ~130 destination columns, **each origin row carries the identical
  cohort-level destination profile** (verified in `_20260524`: all three rows
  equal). Values are proportion of Vodacom subscribers seen in origins during
  3–23 Apr later observed in each destination.
- **HDX cohort subscriber-day snapshots** (4):
  `ituri_subscriber_days_{prior_20260503,followup_20260608}` (origins Bunia,
  Mongbwalu, Nyankunde, Rwampara) and `nk_subscriber_days_{prior,followup}`
  (origins Beni, Butembo, Katwa). Long file: `nom` + metric = **average presence
  days per cohort member**. Prior = 21-day look-back (12 Apr–3 May 2026);
  followup = 21-day follow-up (18 May–8 Jun 2026). Per HDX metadata sidecar,
  origin zones flagged "Origin" and within/between-origin movement is **not
  captured**; insufficient-data zones excluded ("No data").
- **Supporting:** `zone_resolution_log.csv` (dropped/merged labels),
  `raw/short_trips_destination_rankings.csv` (extracted annex table),
  `raw/metadata-drc-bvd_*-cohort_*.csv` (HDX sidecars).
- **Forecasting use:** destination-risk weighting from Ebola-affected origins;
  useful as spatial spread priors, but proportions are cohort aggregates (same
  profile per origin) rather than true origin-specific OD.

---

## Files needing follow-up

- **flowminder March inflow == outflow (likely error).** Processed
  `flowminder__inflow__static.matrix.csv` and
  `flowminder__outflow__static.matrix.csv` share one SHA
  (`78d3378...`), and raw `mobilite_od_matrix_inflow_mar2026_flowminder.csv` ==
  `mobilite_od_matrix_outflow_mar2026_flowminder.csv` (`7a8c0b7c...`). Confirm
  whether inflow and outflow are genuinely identical or a build/mirroring
  mistake before using March directionality.
- **flowminder national matrix dimensions not counted.** The April/March square
  OD matrices are large (703 KB / 781 KB); exact row/column counts were not
  tallied by Read. Confirm they align to the 519-zone shapefile (and the
  fraction of non-empty vs redacted-blank cells) with a CSV reader.
- **IDP time-series date ranges taken from README, not fully scanned.** Weekly
  (2016-02-15..2025-12-22) and monthly (2016-02-01..2025-12-01) endpoints come
  from README/QA; the 1.3 MB weekly / 430 KB monthly files were only spot-read at
  the top. Confirm max dates and the share of non-zero rows programmatically.
- **Tiny/pointer-sized raw archives.** `IDP/raw/IOM_DRC_MT_BLA_Ituri_R14_Jan2026_vPub3.xlsx.zip`
  (132 B) and `flowminder_short_trips/raw/Population_movements_Ebola_28_May_2026_Flowminder_Final.pdf`
  (131 B) are far too small to be real content — almost certainly Git-LFS/pointer
  stubs, not the actual workbook/report. The processed CSVs do not depend on them,
  but the original sources cannot be re-derived from this mirror.
- **Binary/image and script files not inspected for data content:** flowminder
  `*.png` flow maps, `flowminder_short_trips/short_trips_outflow_maps.png`, and
  the `process.*` / `extract_pdf_annex.py` / `plot_*.py` scripts were catalogued
  from the manifest but not read for values (documentation/QA only).
- **OSRM exact `NA` inventory** beyond Idjwi (and duplicate-name rows Bili /
  Lubunga) should be quantified before name-based joins; prefer `ZSCode`.
