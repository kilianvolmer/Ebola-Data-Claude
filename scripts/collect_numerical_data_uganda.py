#!/usr/bin/env python3
"""
Collect Uganda Ministry of Health Ebola dashboard data.

Target site:
    https://evd-daily.health.go.ug/

Default outputs:
  - Renderable homepage cache:
      data/raw/numerical_data_uganda/homepage_renderable.html
  - Raw case API cache:
      data/raw/numerical_data_uganda/api_stats.json
  - Dashboard metrics as a wide time series:
      data/processed/numerical_data_uganda_snapshot.csv
  - Daily case time series from /api/stats:
      data/processed/numerical_data_uganda_cases.csv
  - Compact run metadata:
      data/processed/numerical_data_uganda_metadata.json
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

BASE_URL = "https://evd-daily.health.go.ug/"
STATS_URL = "https://evd-daily.health.go.ug/api/stats"
DEFAULT_RAW_DIR = Path("data/raw/numerical_data_uganda")
DEFAULT_SNAPSHOT_CSV = Path("data/processed/uganda/numerical_data_uganda_numerical_values.csv")
DEFAULT_CASES_CSV = Path("data/processed/uganda/numerical_data_uganda_cases.csv")
DEFAULT_METADATA = Path("data/processed/uganda/numerical_data_uganda_metadata.json")
REQUEST_TIMEOUT = 60
MAX_RETRIES = 3
USER_AGENT = "Mozilla/5.0 (compatible; UgandaEvdDailyCollector/1.0; data-archival)"

SNAPSHOT_COLUMNS = [
    "date",
    "active_contacts_under_follow_up",
    "alerts_verified",
    "contacts_completed_21_day_follow_up",
    "contacts_listed_all_time",
    "cumulative_confirmed_cases",
    "cumulative_deaths",
    "current_admissions",
    "imported_cases",
    "inbound_travellers",
    "local_cases",
    "outbound_travellers",
    "recoveries",
    "total_alerts",
    "total_persons_tested",
    "travellers_screened",
]
CASE_COLUMNS = ["date", "new_confirmed_cases", "cumulative_confirmed_cases"]

METRIC_LABEL_TO_NAME = {
    "cumulative confirmed cases": "cumulative_confirmed_cases",
    "current admissions": "current_admissions",
    "recoveries": "recoveries",
    "cumulative deaths": "cumulative_deaths",
    "total persons tested": "total_persons_tested",
    "all-time contacts listed": "contacts_listed_all_time",
    "active contacts (under follow-up)": "active_contacts_under_follow_up",
    "completed 21-day follow-up": "contacts_completed_21_day_follow_up",
    "total alerts": "total_alerts",
    "alerts verified": "alerts_verified",
    "travellers screened": "travellers_screened",
    "inbound travellers": "inbound_travellers",
    "outbound travellers": "outbound_travellers",
}

AS_OF_RE = re.compile(
    r'<p\s+class="asof">\s*As of\s+([^<]+?)\s*'
    r'(?:<span\s+class="asof-rel">([^<]*)</span>)?\s*</p>',
    re.IGNORECASE | re.DOTALL,
)
METRIC_RE = re.compile(
    r'<span\s+class="metric-num">([^<]+)</span>\s*'
    r'<span\s+class="metric-label">([^<]+)</span>',
    re.IGNORECASE | re.DOTALL,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect the Uganda MoH Ebola dashboard metrics and case series."
    )
    parser.add_argument("--raw-dir", default=str(DEFAULT_RAW_DIR), help="Raw cache directory.")
    parser.add_argument(
        "--snapshot-csv",
        default=str(DEFAULT_SNAPSHOT_CSV),
        help="Wide dashboard metric time-series CSV path.",
    )
    parser.add_argument(
        "--cases-csv",
        default=str(DEFAULT_CASES_CSV),
        help="Daily case series CSV path.",
    )
    parser.add_argument(
        "--metadata",
        default=str(DEFAULT_METADATA),
        help="Run metadata JSON path.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Fetch and parse, but write nothing.")
    return parser.parse_args()


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/json,*/*",
        }
    )
    return session


def request_text(session: requests.Session, url: str) -> str:
    last_error: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = session.get(url, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            return response.text
        except requests.RequestException as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                time.sleep(attempt * 2)
    raise RuntimeError(f"Could not fetch {url}: {last_error}") from last_error


def clean_int(value: str | int | None) -> str:
    if value is None:
        return ""
    text = html.unescape(str(value)).strip()
    if text in {"", "-", "--", "ND"}:
        return ""
    return re.sub(r"[^\d-]", "", text)


def compact_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", html.unescape(value)).strip()


def parse_dashboard_date(as_of_text: str) -> str:
    for fmt in ("%A, %d %B %Y", "%d %B %Y"):
        try:
            return datetime.strptime(as_of_text.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return ""


def parse_snapshot(html_text: str) -> tuple[dict[str, str], dict[str, str]]:
    fields: dict[str, str] = {}
    meta: dict[str, str] = {}

    as_of = AS_OF_RE.search(html_text)
    if as_of:
        meta["as_of_text"] = compact_text(as_of.group(1))
        meta["updated_relative"] = compact_text(as_of.group(2))
        meta["as_of_date"] = parse_dashboard_date(meta["as_of_text"])

    for value, label in METRIC_RE.findall(html_text):
        metric = METRIC_LABEL_TO_NAME.get(compact_text(label).lower())
        if metric:
            fields[metric] = clean_int(value)

    imported = re.search(r"(\d[\d,]*)\s+Imported Cases", html_text, re.IGNORECASE)
    local = re.search(r"(\d[\d,]*)\s+Local cases", html_text, re.IGNORECASE)
    if imported:
        fields["imported_cases"] = clean_int(imported.group(1))
    if local:
        fields["local_cases"] = clean_int(local.group(1))

    missing = [
        name
        for name in (
            "cumulative_confirmed_cases",
            "total_persons_tested",
            "contacts_listed_all_time",
        )
        if not fields.get(name)
    ]
    if not meta.get("as_of_date"):
        missing.append("as_of_date")
    if missing:
        raise RuntimeError(f"Dashboard parse missed required field(s): {', '.join(missing)}")

    return fields, meta


def snapshot_to_wide_row(fields: dict[str, str], as_of_date: str) -> dict[str, str]:
    row = {column: "" for column in SNAPSHOT_COLUMNS}
    row["date"] = as_of_date
    for metric, value in fields.items():
        if metric in row:
            row[metric] = value
    return row


def parse_case_series(stats_text: str) -> list[dict[str, str]]:
    try:
        payload = json.loads(stats_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError("/api/stats did not return valid JSON") from exc
    if not isinstance(payload, list):
        raise RuntimeError("/api/stats returned JSON, but not a list")

    rows: list[dict[str, str]] = []
    cumulative = 0
    for item in sorted(payload, key=lambda entry: entry.get("date", "")):
        if not isinstance(item, dict):
            continue
        day = str(item.get("date", "")).strip()
        cases = clean_int(item.get("cases"))
        if not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", day):
            raise RuntimeError(f"/api/stats row has an invalid date: {item!r}")
        if cases == "":
            raise RuntimeError(f"/api/stats row has missing cases: {item!r}")
        cumulative += int(cases)
        rows.append(
            {
                "date": day,
                "new_confirmed_cases": cases,
                "cumulative_confirmed_cases": str(cumulative),
            }
        )

    if not rows:
        raise RuntimeError("/api/stats returned no case rows")
    return rows


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def write_csv(path: Path, columns: list[str], rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(path)


def read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def upsert_wide_snapshot(path: Path, row: dict[str, str]) -> list[dict[str, str]]:
    as_of_date = row["date"]
    existing = [
        old
        for old in read_csv(path)
        if old.get("date") and "metric" not in old and old.get("date") != as_of_date
    ]
    existing.append(row)
    existing.sort(key=lambda item: item.get("date", ""))
    write_csv(path, SNAPSHOT_COLUMNS, existing)
    return existing


def make_renderable_homepage(html_text: str, fetched_at: str) -> str:
    base = f'<base href="{html.escape(BASE_URL)}">'
    fetched_date = html.escape(fetched_at.split("T", 1)[0])
    fetched_meta = f'<meta name="data-fetched-at" content="{html.escape(fetched_at)}">'
    fetched_notice = (
        '\n    <p class="collector-fetch-date">'
        f"Data fetched by collector on {fetched_date} (UTC)."
        "</p>"
    )

    if "<head>" in html_text:
        html_text = html_text.replace("<head>", f"<head>\n  {base}\n  {fetched_meta}", 1)
    else:
        html_text = base + "\n" + fetched_meta + "\n" + html_text

    if '<main class="container">' in html_text:
        return html_text.replace('<main class="container">', f'<main class="container">{fetched_notice}', 1)
    if "<body>" in html_text:
        return html_text.replace("<body>", f"<body>{fetched_notice}", 1)
    return fetched_notice + "\n" + html_text


def write_metadata(
    path: Path,
    snapshot_csv: Path,
    cases_csv: Path,
    raw_dir: Path,
    snapshot_meta: dict[str, str],
    snapshot_fields: dict[str, str],
    case_rows: list[dict[str, str]],
) -> None:
    payload = {
        "dashboard_as_of_date": snapshot_meta.get("as_of_date"),
        "dashboard_as_of_text": snapshot_meta.get("as_of_text"),
        "dashboard_updated_relative": snapshot_meta.get("updated_relative"),
        "raw_dir": str(raw_dir),
        "renderable_homepage": str(raw_dir / "homepage_renderable.html"),
        "api_stats_cache": str(raw_dir / "api_stats.json"),
        "snapshot_csv": str(snapshot_csv),
        "cases_csv": str(cases_csv),
        "case_series_start": case_rows[0]["date"],
        "case_series_end": case_rows[-1]["date"],
        "case_series_rows": len(case_rows),
        "latest_cumulative_confirmed_cases": snapshot_fields.get("cumulative_confirmed_cases"),
        "latest_total_persons_tested": snapshot_fields.get("total_persons_tested"),
    }
    atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False))


def has_usable_existing_outputs(
    snapshot_csv: Path,
    cases_csv: Path,
    metadata_path: Path,
) -> bool:
    if not snapshot_csv.is_file() or not cases_csv.is_file() or not metadata_path.is_file():
        return False
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return bool(
        read_csv(snapshot_csv)
        and read_csv(cases_csv)
        and isinstance(metadata, dict)
        and metadata.get("dashboard_as_of_date")
    )


def cache_raw(raw_dir: Path, html_text: str, stats_text: str, fetched_at: str) -> tuple[Path, Path]:
    renderable_html_path = raw_dir / "homepage_renderable.html"
    stats_path = raw_dir / "api_stats.json"
    atomic_write_text(renderable_html_path, make_renderable_homepage(html_text, fetched_at))
    atomic_write_text(stats_path, stats_text)
    return renderable_html_path, stats_path


def main() -> int:
    args = parse_args()
    raw_dir = Path(args.raw_dir)
    snapshot_csv = Path(args.snapshot_csv)
    cases_csv = Path(args.cases_csv)
    metadata_path = Path(args.metadata)
    checked_at = datetime.now(timezone.utc).isoformat()

    session = make_session()
    try:
        html_text = request_text(session, BASE_URL)
        stats_text = request_text(session, STATS_URL)
    except RuntimeError as exc:
        if has_usable_existing_outputs(snapshot_csv, cases_csv, metadata_path):
            print(
                "Uganda dashboard fetch failed; keeping existing archived "
                f"Uganda outputs: {exc}",
                file=sys.stderr,
            )
            return 0
        raise
    snapshot_fields, snapshot_meta = parse_snapshot(html_text)
    case_rows = parse_case_series(stats_text)
    snapshot_row = snapshot_to_wide_row(snapshot_fields, snapshot_meta["as_of_date"])

    if args.dry_run:
        print(
            "Snapshot {date}: cases={cases}, tests={tests}, contacts={contacts}".format(
                date=snapshot_meta["as_of_date"],
                cases=snapshot_fields["cumulative_confirmed_cases"],
                tests=snapshot_fields["total_persons_tested"],
                contacts=snapshot_fields["contacts_listed_all_time"],
            )
        )
        print(f"Dashboard snapshot columns: {sum(1 for value in snapshot_row.values() if value)} populated")
        print(f"Case series: {len(case_rows)} row(s), {case_rows[0]['date']} .. {case_rows[-1]['date']}")
        return 0

    renderable_html_path, stats_path = cache_raw(raw_dir, html_text, stats_text, checked_at)
    all_snapshot_rows = upsert_wide_snapshot(
        snapshot_csv,
        snapshot_row,
    )
    write_csv(cases_csv, CASE_COLUMNS, case_rows)
    write_metadata(
        metadata_path,
        snapshot_csv,
        cases_csv,
        raw_dir,
        snapshot_meta,
        snapshot_fields,
        case_rows,
    )

    print(f"Wrote {len(all_snapshot_rows)} dashboard snapshot row(s) to {snapshot_csv}")
    print(f"Wrote {len(case_rows)} daily case row(s) to {cases_csv}")
    print(f"Cached raw sources: {renderable_html_path}, {stats_path}")
    print(f"Wrote run metadata to {metadata_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())