#!/usr/bin/env python3
"""
Update a national daily INSP indicator table from INRB-UMIE GitHub CSVs.

Workflow:
  1. Discover only national daily processed CSVs from GitHub:
       insp_sitrep__national_*__daily.csv
  2. Cache each national CSV when its GitHub SHA has changed, or when it is missing.
  3. Merge those national CSVs into one wide table with one column per CSV.
  4. Check the newest INSP SitRep. If its report date is newer than one or
     more national CSVs, extract only matching CSV-backed indicators from the
     report and add them to the wide table.

No province, zone, or other non-national CSVs are used. Report-derived columns
are never invented; a report value can only be written for an indicator column
that already exists in a national GitHub CSV.

Usage:
    python3 scripts/collect_numerical_data_DRC.py
    python3 scripts/collect_numerical_data_DRC.py --dry-run
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterable

import requests

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import collect_INSP_reports as insp  # noqa: E402


GITHUB_PROCESSED_API_URL = (
    "https://api.github.com/repos/INRB-UMIE/BDBV2026-Data/contents/"
    "data/insp_sitrep/processed?ref=main"
)
GITHUB_PROCESSED_RAW_BASE_URL = (
    "https://raw.githubusercontent.com/INRB-UMIE/BDBV2026-Data/main/"
    "data/insp_sitrep/processed/"
)
DEFAULT_GITHUB_OUT_DIR = "data/raw/DRC_numerical_data_github_csvs"
DEFAULT_COMBINED_OUT = "data/processed/DRC_numerical_data_daily.csv"
DEFAULT_METADATA = "data/processed/DRC_numerical_data_daily_metadata.json"
ID_COLUMNS = ["nom", "date"]
NATIONAL_CSV_RE = re.compile(r"^insp_sitrep__national_.+__daily\.csv$")
MISSING_VALUE_MARKERS = {"", "NA", "N/A", "ND", "NULL"}
USER_AGENT = "Mozilla/5.0 (compatible; INSPNationalIndicatorUpdater/1.0; data archival)"
REQUEST_TIMEOUT = 60
POLITE_DELAY = 1.0
STRICT_CUMULATIVE_COLUMNS = {
    "national_cumulative_confirmed_cases",
    "national_cumulative_confirmed_deaths",
    "national_cumulative_recovered_cases",
}
PARSER_PREFERRED_DATES = {
    # Same-date GitHub rows were found to disagree with cached INSP SitReps.
    # GitHub remains authoritative for all other dates unless added here.
    "2026-08-08",
    "2026-08-25",
}


@dataclass
class NationalCsvSource:
    filename: str
    raw_url: str | None
    out_path: Path
    sha: str | None = None


@dataclass
class CsvState:
    source: NationalCsvSource
    rows: list[dict[str, str]]
    column: str
    latest_row: dict[str, str]
    downloaded: bool
    used_local_cache: bool


@dataclass
class InspReport:
    post_url: str
    pdf_url: str
    filename: str | None
    local_path: Path | None
    report_date: date | None
    report_number: str | None
    title: str | None = None
    downloaded: bool = False
    temporary_path: bool = False


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github+json,text/csv,text/html,*/*",
        }
    )
    return session


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Could not parse {path}: {exc}") from exc


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)
    tmp_path.replace(path)


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def save_json(path: Path, data: dict) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def request_json(session: requests.Session, url: str) -> list | dict:
    response = session.get(url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return response.json()


def request_bytes(session: requests.Session, url: str) -> bytes:
    response = session.get(url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return response.content


def raw_url_for_filename(raw_base_url: str, filename: str) -> str:
    return f"{raw_base_url.rstrip('/')}/{filename}"


def normalise_single_line_csv(text: str) -> str:
    """Make parsing tolerant if a CSV is served as one whitespace-separated line."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if "\n" not in text:
        text = re.sub(r"\s+(?=[^,\s]+,\d{4}-\d{2}-\d{2},)", "\n", text)
    return text + "\n"


def parse_int(value: str) -> int:
    compact = re.sub(r"[^\d-]", "", value)
    if compact in {"", "-"}:
        raise ValueError(f"Not an integer: {value!r}")
    return int(compact)


def is_missing_value(value: str) -> bool:
    return value.strip().upper() in MISSING_VALUE_MARKERS


def numeric_or_raw(value: str) -> int | None:
    if is_missing_value(value):
        return None
    return parse_int(value)


def parse_iso_date(value: str) -> date:
    return datetime.strptime(value.strip(), "%Y-%m-%d").date()


def parse_indicator_csv(raw_bytes: bytes, filename: str) -> tuple[list[dict[str, str]], str]:
    text = raw_bytes.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(normalise_single_line_csv(text)))
    if reader.fieldnames is None:
        raise ValueError(f"{filename} has no header")

    fieldnames = [name.strip() for name in reader.fieldnames]
    missing = [name for name in ID_COLUMNS if name not in fieldnames]
    if missing:
        raise ValueError(f"{filename} is missing expected column(s): {', '.join(missing)}")

    value_columns = [name for name in fieldnames if name not in ID_COLUMNS]
    if len(value_columns) != 1:
        raise ValueError(
            f"{filename} must contain exactly one national value column; "
            f"found {value_columns}"
        )
    column = value_columns[0]
    if not column.startswith("national_"):
        raise ValueError(f"{filename} value column is not national: {column}")

    rows: list[dict[str, str]] = []
    for line_no, row in enumerate(reader, start=2):
        clean = {key.strip(): (value or "").strip() for key, value in row.items() if key}
        if not any(clean.values()):
            continue
        try:
            parse_iso_date(clean["date"])
            value = "" if is_missing_value(clean[column]) else clean[column]
            if value:
                parse_int(value)
        except (KeyError, ValueError) as exc:
            raise ValueError(f"Bad CSV row in {filename} at line {line_no}: {clean}") from exc
        rows.append({"nom": clean["nom"], "date": clean["date"], column: value})

    if not rows:
        raise ValueError(f"{filename} contained no data rows")
    return rows, column


def latest_csv_row(rows: Iterable[dict[str, str]]) -> dict[str, str]:
    return max(rows, key=lambda row: parse_iso_date(row["date"]))


def cached_national_sources(out_dir: Path) -> list[NationalCsvSource]:
    """Every national daily CSV already sitting in the local cache directory."""
    return [
        NationalCsvSource(filename=path.name, raw_url=None, out_path=path, sha=None)
        for path in sorted(out_dir.glob("insp_sitrep__national_*__daily.csv"))
        if NATIONAL_CSV_RE.match(path.name)
    ]


def discover_national_sources(
    session: requests.Session,
    github_api_url: str,
    raw_base_url: str,
    out_dir: Path,
) -> tuple[list[NationalCsvSource], bool]:
    """List the national CSVs to merge, from GitHub or from the local cache.

    Returns (sources, used_directory_cache). GitHub is treated as unusable -- and
    the local cache is used instead -- for every failure mode, not just a dropped
    connection: a refused/timed-out request, an HTTP error (404, 5xx, a 403 rate
    limit), a body that is not valid JSON (a captive portal or proxy error page),
    a JSON payload that is not a file list (a GitHub error object), and a listing
    that contains no national daily CSV at all (a moved or restructured repo).
    Only a failure with no local cache to fall back on is fatal.
    """
    reason: str | None = None
    try:
        data = request_json(session, github_api_url)
    except Exception as exc:  # noqa: BLE001 - any failure falls back to the cache
        # Deliberately broad: requests can surface connection/HTTP/SSL/JSON errors,
        # and an unexpected exception type must not be more fatal than a timeout.
        data = None
        reason = f"request failed: {exc or exc.__class__.__name__}"

    sources: list[NationalCsvSource] = []
    if reason is None:
        if not isinstance(data, list):
            reason = f"response was not a file list: {data!r}"
        else:
            for item in sorted(
                (entry for entry in data if isinstance(entry, dict)),
                key=lambda entry: entry.get("name", ""),
            ):
                filename = item.get("name", "")
                if item.get("type") != "file" or not NATIONAL_CSV_RE.match(filename):
                    continue
                sources.append(
                    NationalCsvSource(
                        filename=filename,
                        raw_url=(
                            item.get("download_url")
                            or raw_url_for_filename(raw_base_url, filename)
                        ),
                        out_path=out_dir / filename,
                        sha=item.get("sha"),
                    )
                )
            if not sources:
                reason = "listing contained no national daily CSV files"

    if reason is None:
        return sources, False

    # GitHub could not be reached usefully. Never block the run: log it and carry
    # on from the local CSV cache so the INSP SitRep fallback still happens.
    print(
        f"GitHub processed directory unusable ({github_api_url}) - {reason}; "
        "falling back to the local national CSV cache",
        file=sys.stderr,
    )
    cached = cached_national_sources(out_dir)
    if not cached:
        raise RuntimeError(
            f"GitHub processed directory unusable ({reason}) and no local national "
            f"CSV cache exists in {out_dir}"
        )
    return cached, True


def fetch_national_csv(
    session: requests.Session,
    source: NationalCsvSource,
    metadata: dict,
    force: bool,
    dry_run: bool,
    used_directory_cache: bool,
) -> CsvState:
    previous = metadata.get("github", {}).get("files", {}).get(source.filename, {})
    needs_download = force or (
        not used_directory_cache
        and (not source.out_path.exists() or source.sha != previous.get("sha"))
    )

    if used_directory_cache:
        if not source.out_path.exists():
            raise RuntimeError(f"Local national CSV cache is missing: {source.out_path}")
        raw_bytes = source.out_path.read_bytes()
        downloaded = False
    elif needs_download:
        if not source.raw_url:
            raise RuntimeError(f"No raw URL available for {source.filename}")
        try:
            raw_bytes = request_bytes(session, source.raw_url)
        except requests.RequestException as exc:
            if not source.out_path.exists():
                raise
            print(
                f"GitHub download of {source.filename} failed: {exc}; "
                "falling back to the local cached copy",
                file=sys.stderr,
            )
            # Record the sha the cached bytes actually have, so metadata stays
            # honest and the next run downloads the file again.
            source.sha = previous.get("sha")
            raw_bytes = source.out_path.read_bytes()
            rows, column = parse_indicator_csv(raw_bytes, source.filename)
            return CsvState(
                source=source,
                rows=rows,
                column=column,
                latest_row=latest_csv_row(rows),
                downloaded=False,
                used_local_cache=True,
            )
        rows, column = parse_indicator_csv(raw_bytes, source.filename)
        if not dry_run:
            atomic_write_bytes(source.out_path, raw_bytes)
        return CsvState(
            source=source,
            rows=rows,
            column=column,
            latest_row=latest_csv_row(rows),
            downloaded=True,
            used_local_cache=False,
        )
    else:
        raw_bytes = source.out_path.read_bytes()
        downloaded = False

    rows, column = parse_indicator_csv(raw_bytes, source.filename)
    return CsvState(
        source=source,
        rows=rows,
        column=column,
        latest_row=latest_csv_row(rows),
        downloaded=downloaded,
        used_local_cache=used_directory_cache,
    )


def fetch_national_csvs(
    session: requests.Session,
    github_api_url: str,
    raw_base_url: str,
    out_dir: Path,
    metadata: dict,
    force: bool,
    dry_run: bool,
) -> list[CsvState]:
    out_dir.mkdir(parents=True, exist_ok=True)
    sources, used_directory_cache = discover_national_sources(
        session=session,
        github_api_url=github_api_url,
        raw_base_url=raw_base_url,
        out_dir=out_dir,
        )
    return [
        fetch_national_csv(
            session=session,
            source=source,
            metadata=metadata,
            force=force,
            dry_run=dry_run,
            used_directory_cache=used_directory_cache,
        )
        for source in sources
    ]


def strip_accents(value: str) -> str:
    return "".join(
        char
        for char in unicodedata.normalize("NFKD", value)
        if not unicodedata.combining(char)
    )


MONTHS_FR = {
    "janvier": 1,
    "fevrier": 2,
    "mars": 3,
    "avril": 4,
    "mai": 5,
    "juin": 6,
    "juillet": 7,
    "aout": 8,
    "septembre": 9,
    "octobre": 10,
    "novembre": 11,
    "decembre": 12,
}


def parse_date_from_sources(*sources: str | None) -> date | None:
    patterns = [
        re.compile(r"(?<!\d)(\d{1,2})[-_./](\d{1,2})[-_./](20\d{2})(?!\d)"),
        re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)"),
    ]
    for source in sources:
        if not source:
            continue
        source = source.replace("%20", " ")
        for pattern in patterns:
            match = pattern.search(source)
            if not match:
                continue
            parts = match.groups()
            try:
                if len(parts[0]) == 4:
                    return date(int(parts[0]), int(parts[1]), int(parts[2]))
                return date(int(parts[2]), int(parts[1]), int(parts[0]))
            except ValueError:
                continue
    return None


def extract_report_date_from_text(text: str) -> date | None:
    normal = strip_accents(text).lower()
    match = re.search(
        r"date\s+de\s+rapportage\s+(\d{1,2})\s+([a-z]+)\s+(20\s*\d{2})",
        normal,
    )
    if not match:
        match = re.search(
            r"cumul\s+au\s+(\d{1,2})\s+([a-z]+)\s+(20\s*\d{2})",
            normal,
        )
    if not match:
        return None
    day = int(match.group(1))
    month = MONTHS_FR.get(match.group(2))
    year = int(match.group(3).replace(" ", ""))
    if not month:
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def extract_pdf_text(pdf_path: Path, layout: bool = True) -> str:
    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        command = [pdftotext]
        if layout:
            command.append("-layout")
        command += [str(pdf_path), "-"]
        result = subprocess.run(
            command,
            text=True,
            capture_output=True,
            check=False,
        )
        if result.stdout.strip():
            return result.stdout
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "pdftotext failed")
        print(
            "pdftotext succeeded but produced no text; falling back to Python readers",
            file=sys.stderr,
        )

    for module_name in ("pypdf", "PyPDF2"):
        try:
            module = __import__(module_name)
        except ImportError:
            continue
        reader = module.PdfReader(str(pdf_path))
        return "\n".join(page.extract_text() or "" for page in reader.pages)

    raise RuntimeError(
        "Could not extract PDF text. Install pdftotext or the pypdf Python package."
    )


def normalise_label(line: str) -> str:
    """Accent-stripped, upper-cased, whitespace-collapsed form for label matching."""
    return re.sub(r"\s+", " ", strip_accents(line)).upper().strip()


def compact_label(line: str) -> str:
    """Like normalise_label, but with all whitespace removed for OCR-spaced text."""
    return re.sub(r"\s+", "", normalise_label(line))


def is_indicators_key_heading(line: str) -> bool:
    return "INDICATEURSCLES" in compact_label(line)


# Labels of the first-page "INDICATEURS CLES" summary grid, each mapped to the
# CSV-backed national column it feeds and any token that must NOT appear (so
# "CAS CONFIRMES" never matches the "DECES CONFIRMES" box). Every value in this
# grid is a single headline integer printed on its own line shortly after its
# label. "SUIVI DES CONTACTS" is handled separately: its value is the numerator
# of a "<seen> / <total> vus" fraction, not a standalone integer.
GRID_LABELS: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = [
    ("national_cumulative_confirmed_cases", ("CAS CONFIRMES",), ("DECES",)),
    ("national_cumulative_confirmed_deaths", ("DECES CONFIRMES",), ()),
    ("national_cumulative_suspected_cases", ("CAS SUSPECTS",), ()),
    ("national_suspected_cases_in_isolation", ("EN ISOLEMENT",), ()),
    ("national_cumulative_recovered_cases", ("GUERIS",), ()),
]
# A line whose first non-space character begins an integer. French numbers use a
# space (or non-breaking space) as the thousands separator, e.g. "2 124".
LEADING_INTEGER_RE = re.compile(r"^\d[\d\s.,]*")
# "<seen> / <total> vus" — the national contact-tracing fraction. Digit groups
# may be joined only by a single (thousands) space, so wide column gaps never
# merge two separate numbers into one.
CONTACTS_SEEN_RE = re.compile(
    r"(\d[\d., ]*(?: \d[\d., ]*)*)\s*/\s*"
    r"\d[\d., ]*(?: \d[\d., ]*)*\s+vus",
    re.IGNORECASE,
)
# Guards against a mis-parse concatenating separate numbers into an absurd value.
MAX_PLAUSIBLE_VALUE = 5_000_000


def grid_label_for(normal: str) -> str | None:
    for column, required, forbidden in GRID_LABELS:
        if all(token in normal for token in required) and not any(
            token in normal for token in forbidden
        ):
            return column
    return None


def grid_block_lines(text: str) -> list[str]:
    """Return the lines of the first-page 'INDICATEURS CLES' summary grid.

    Older INSP reports have a reading-order-friendly "INDICATEURS CLES" block.
    Newer reports use a multi-column "CUMUL DES ..." grid, which must be parsed
    from layout-preserving text instead. Restricting this helper to the first
    page and the explicit older heading prevents narrative/province tables from
    contributing stray number matches.
    """
    first_page = text.split("\f", 1)[0]
    lines = first_page.splitlines()
    start = None
    for index, line in enumerate(lines):
        normal = normalise_label(line)
        if is_indicators_key_heading(line):
            start = index
            break
    if start is None:
        return []
    end = min(start + 80, len(lines))
    for index in range(start + 1, end):
        normal = normalise_label(lines[index])
        if (
            lines[index].lstrip().startswith("*")
            or "NOTE DE RECONCILIATION" in normal
            or "FAITS SAILLANTS" in normal
            or "CUMUL NATIONAL AU" in normal
            or normal.startswith("1 FAITS SAILLANTS")
        ):
            end = index
            break
    return lines[start:end]


PERCENT_RE = re.compile(r"\(?\d+(?:[,.]\d+)?\s*%\)?\d*")
INTEGER_TOKEN_RE = re.compile(
    r"(?<![\d,./])(?:\d{1,3}(?:[  ]\d{3})+|\d+)(?![\d,./])"
)


def integer_tokens(line: str) -> list[int]:
    """Return integer-looking tokens after removing percentages."""
    without_percents = PERCENT_RE.sub(" ", line)
    values: list[int] = []
    for match in INTEGER_TOKEN_RE.finditer(without_percents):
        try:
            values.append(parse_int(match.group(0)))
        except ValueError:
            continue
    return values


def layout_grid_block(text: str) -> list[str]:
    """Return the first-page headline grid from layout-preserving PDF text."""
    first_page = text.split("\f", 1)[0]
    lines = first_page.splitlines()
    start = None
    for index, line in enumerate(lines):
        normal = normalise_label(line)
        if normal.startswith("1. FAITS SAILLANTS") or normal.startswith("1 FAITS SAILLANTS"):
            break
        lookahead = " ".join(normalise_label(item) for item in lines[index:index + 6])
        if is_indicators_key_heading(line) or (
            "CUMUL DES" in normal
            and "CAS" in lookahead
            and "DECES" in lookahead
        ):
            start = index
            break
    if start is None:
        return []

    end = min(start + 35, len(lines))
    for index in range(start + 1, end):
        normal = normalise_label(lines[index])
        if "PROVINCES TOUCHEES" in normal or normal.startswith("1 FAITS SAILLANTS"):
            end = index
            break
    return lines[start:end]


def extract_value_row_grid_indicators(text: str) -> dict[str, int]:
    """Extract early layouts where values are printed above their labels."""
    first_page = text.split("\f", 1)[0]
    lines = first_page.splitlines()
    for index, line in enumerate(lines):
        normal = normalise_label(line)
        if normal.startswith("1. FAITS SAILLANTS") or normal.startswith("1 FAITS SAILLANTS"):
            break
        ints = integer_tokens(line)
        if len(ints) < 4:
            continue
        label_text = " ".join(normalise_label(item) for item in lines[index + 1:index + 6])
        if (
            "CUMUL CAS CONFIRMES" in label_text
            and "CUMUL DECES" in label_text
            and "PATIENTS EN" in label_text
            and "GUERIS" in label_text
        ):
            return {
                "national_cumulative_confirmed_cases": ints[0],
                "national_cumulative_confirmed_deaths": ints[1],
                "national_suspected_cases_in_isolation": ints[2],
                "national_cumulative_recovered_cases": ints[3],
            }
    return {}


def extract_layout_grid_indicators(text: str) -> dict[str, int]:
    """Extract headline indicators from the layout-preserving summary grid."""
    row_values = extract_value_row_grid_indicators(text)
    if row_values:
        return row_values

    block = layout_grid_block(text)
    if not block:
        return {}

    values: dict[str, int] = {}
    normals = [normalise_label(line) for line in block]

    first_count_line = None
    for index, line in enumerate(block[1:], start=1):
        ints = integer_tokens(line)
        if len(ints) >= 2 and max(ints[:2]) >= 100:
            first_count_line = index
            values["national_cumulative_confirmed_cases"] = ints[0]
            values["national_cumulative_confirmed_deaths"] = ints[1]
            break

    if first_count_line is not None:
        for line in block[first_count_line:first_count_line + 3]:
            if "%" not in line:
                continue
            ints = integer_tokens(line)
            if len(ints) >= 2:
                values["national_suspected_cases_in_isolation"] = ints[-2]
                values["national_cumulative_recovered_cases"] = ints[-1]
                break
            if len(ints) == 1 and "GUERIS" in " ".join(normals):
                values["national_cumulative_recovered_cases"] = ints[0]

    for index, normal in enumerate(normals):
        if "CAS SUSPECTS" not in normal:
            continue
        for line in block[index:index + 4]:
            ints = integer_tokens(line)
            if ints:
                values["national_cumulative_suspected_cases"] = ints[0]
                break
        break

    contacts_text = "\n".join(block)
    match = CONTACTS_SEEN_RE.search(strip_accents(contacts_text))
    if match:
        try:
            values["national_suspected_cases_under_investigation"] = parse_int(match.group(1))
        except ValueError:
            pass

    return {
        column: value
        for column, value in values.items()
        if 0 <= value <= MAX_PLAUSIBLE_VALUE
    }


def extract_narrative_cumulative_counts(text: str) -> dict[str, int]:
    """Extract the page-1 prose statement of national cumulative cases/deaths."""
    first_page = text.split("\f", 1)[0]
    normal = re.sub(r"\s+", " ", strip_accents(first_page).lower())
    matches = re.finditer(
        r"(\d[\d  ]*)\s+cas confirmes?\s+dont\s+(\d[\d  ]*)\s+deces",
        normal,
    )
    pairs: list[tuple[int, int]] = []
    for match in matches:
        try:
            cases = parse_int(match.group(1))
            deaths = parse_int(match.group(2))
        except ValueError:
            continue
        if cases >= deaths and cases <= MAX_PLAUSIBLE_VALUE:
            pairs.append((cases, deaths))
    if not pairs:
        return {}
    cases, deaths = max(pairs, key=lambda item: item[0])
    return {
        "national_cumulative_confirmed_cases": cases,
        "national_cumulative_confirmed_deaths": deaths,
    }


def extract_plain_modern_grid_indicators(text: str) -> dict[str, int]:
    """Extract values that are clearer in reading-order text for modern grids."""
    first_page = text.split("\f", 1)[0]
    lines = first_page.splitlines()
    start = None
    for index, line in enumerate(lines):
        normal = normalise_label(line)
        lookahead = " ".join(normalise_label(item) for item in lines[index:index + 6])
        if "CUMUL" in normal and "DES CAS" in lookahead:
            start = index
            break
    if start is None:
        return {}

    end = min(start + 40, len(lines))
    for index in range(start + 1, end):
        normal = normalise_label(lines[index])
        if "PROVINCES TOUCHEES" in normal or normal.startswith("1 FAITS SAILLANTS"):
            end = index
            break
    block = lines[start:end]
    normals = [normalise_label(line) for line in block]

    def next_value(index: int, stop_tokens: tuple[str, ...] = ()) -> int | None:
        for line, normal in zip(block[index + 1:], normals[index + 1:]):
            if stop_tokens and any(token in normal for token in stop_tokens):
                return None
            if "%" in line:
                continue
            match = LEADING_INTEGER_RE.match(line.strip())
            if not match:
                continue
            try:
                return parse_int(match.group(0))
            except ValueError:
                continue
        return None

    values: dict[str, int] = {}
    for index, normal in enumerate(normals):
        if "DES CAS" in normal or (normal == "CAS" and index and "CUMUL" in normals[index - 1]):
            value = next_value(index, ("DECES", "LETALITE", "GUERIS", "ISOLEMENT"))
            if value is not None:
                values["national_cumulative_confirmed_cases"] = value
            break

    for index, normal in enumerate(normals):
        if "DECES" in normal:
            value = next_value(index, ("PATIENT", "GUERIS", "TAUX DE SUIVI"))
            if value is not None:
                values["national_cumulative_confirmed_deaths"] = value
            break

    for index, normal in enumerate(normals):
        if "ISOLEMENT" in normal:
            value = next_value(index, ("TAUX DE SUIVI",))
            if value is not None:
                values["national_suspected_cases_in_isolation"] = value
            break

    for index, normal in enumerate(normals):
        if "GUERIS" in normal:
            value = next_value(index, ("TAUX DE SUIVI",))
            if value is not None:
                values["national_cumulative_recovered_cases"] = value
            break

    return {
        column: value
        for column, value in values.items()
        if 0 <= value <= MAX_PLAUSIBLE_VALUE
    }


def extract_grid_indicators(text: str) -> dict[str, int]:
    """Extract national headline indicators from the first-page summary grid.

    `text` must be reading-order (non -layout) PDF text so each label and its
    value sit on separate lines. Both labels of a two-up grid row can appear
    before either of their values, so pending labels are matched to the value
    lines that follow in first-in-first-out order.
    """
    block = grid_block_lines(text)
    values: dict[str, int] = {}
    pending: list[str] = []
    for line in block:
        stripped = line.strip()
        is_value = LEADING_INTEGER_RE.match(stripped)
        label = grid_label_for(normalise_label(line))
        if label and not is_value:
            if label not in values and label not in pending:
                pending.append(label)
            continue
        if is_value and pending:
            if stripped[is_value.end():is_value.end() + 1] == "%":
                continue  # a percentage line, not a headline count
            if CONTACTS_SEEN_RE.search(strip_accents(line)):
                continue  # the "<seen> / <total> vus" fraction, handled below
            try:
                value = parse_int(is_value.group(0))
            except ValueError:
                continue
            if 0 <= value <= MAX_PLAUSIBLE_VALUE:
                values[pending.pop(0)] = value

    for line in block:
        match = CONTACTS_SEEN_RE.search(strip_accents(line))
        if not match:
            continue
        try:
            seen = parse_int(match.group(1))
        except ValueError:
            continue
        if 0 <= seen <= MAX_PLAUSIBLE_VALUE:
            values["national_suspected_cases_under_investigation"] = seen
        break
    return values


def extract_report_indicators(text: str, columns: set[str]) -> dict[str, int]:
    """Return the CSV-backed national indicators found in the report summary grid.

    Only indicators actually printed in the grid are returned. Columns the report
    does not show (e.g. suspected deaths in the current layout) are simply absent
    from the result — never guessed — so the fallback can never write a value the
    report does not contain.
    """
    extracted = extract_grid_indicators(text)
    return {column: value for column, value in extracted.items() if column in columns}


def has_modern_cumul_grid(text: str) -> bool:
    block = layout_grid_block(text)
    if not block:
        return False
    normal = " ".join(normalise_label(line) for line in block)
    return not any(is_indicators_key_heading(line) for line in block) and "CUMUL DES" in normal


def extract_report_indicators_from_pdf(pdf_path: Path, columns: set[str]) -> dict[str, int]:
    """Extract CSV-backed report indicators using the parser for the PDF layout."""
    layout_text = extract_pdf_text(pdf_path, layout=True)
    layout_values = extract_layout_grid_indicators(layout_text)
    if has_modern_cumul_grid(layout_text):
        plain_text = extract_pdf_text(pdf_path, layout=False)
        plain_values = extract_plain_modern_grid_indicators(plain_text)
        narrative_values = extract_narrative_cumulative_counts(plain_text)
        layout_values.update(narrative_values)
        for column, value in plain_values.items():
            if column not in layout_values:
                layout_values[column] = value
        cases = layout_values.get("national_cumulative_confirmed_cases")
        isolation = layout_values.get("national_suspected_cases_in_isolation")
        if (
            cases is not None
            and isolation is not None
            and isolation >= cases
            and "national_suspected_cases_in_isolation" in plain_values
        ):
            layout_values["national_suspected_cases_in_isolation"] = plain_values[
                "national_suspected_cases_in_isolation"
            ]
        return {
            column: value
            for column, value in layout_values.items()
            if column in columns
        }

    plain_values = extract_report_indicators(
        extract_pdf_text(pdf_path, layout=False),
        columns,
    )
    merged = dict(layout_values)
    merged.update(plain_values)
    return {column: value for column, value in merged.items() if column in columns}


def load_insp_manifest(path: Path) -> dict:
    return insp.load_manifest(path)


def save_insp_manifest(path: Path, manifest: dict) -> None:
    insp.save_manifest(path, manifest)


def find_latest_insp_post(session: requests.Session) -> tuple[str, str]:
    response = insp.get(session, insp.CATEGORY_URL)
    post_urls = insp.find_post_links(response.text)
    if not post_urls:
        raise RuntimeError(f"No INSP SitRep posts found on {insp.CATEGORY_URL}")
    return post_urls[0], response.text


def find_title(html: str) -> str | None:
    match = re.search(r"<title[^>]*>(.*?)</title>", html, flags=re.IGNORECASE | re.DOTALL)
    if not match:
        return None
    return re.sub(r"\s+", " ", match.group(1)).strip()


def resolve_latest_insp_report(
    session: requests.Session,
    out_dir: Path,
    manifest_path: Path,
    dry_run: bool,
) -> InspReport:
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = load_insp_manifest(manifest_path)
    known_posts = manifest["posts"]
    post_url, _listing_html = find_latest_insp_post(session)

    known = known_posts.get(post_url)
    if known and known.get("filename"):
        filename = known["filename"]
        local_path = out_dir / filename
        report_date_str = known.get("report_date")
        if report_date_str:
            try:
                report_date = parse_iso_date(report_date_str)
            except ValueError:
                report_date = parse_date_from_sources(post_url, known.get("pdf_url"), filename)
        else:
            report_date = parse_date_from_sources(post_url, known.get("pdf_url"), filename)
        return InspReport(
            post_url=post_url,
            pdf_url=known.get("pdf_url", ""),
            filename=filename,
            local_path=local_path if local_path.exists() else None,
            report_date=report_date,
            report_number=known.get("report_number"),
            downloaded=False,
        )

    post_response = insp.get(session, post_url)
    time.sleep(POLITE_DELAY)
    pdf_url = insp.find_pdf_url(post_response.text)
    if not pdf_url:
        raise RuntimeError(f"No PDF URL found on latest INSP post: {post_url}")

    report_date = parse_date_from_sources(post_url, pdf_url)
    report_number = insp.parse_report_number(post_url)
    used_names = {path.name for path in out_dir.glob("*.pdf")}
    used_names.update(
        value.get("filename")
        for value in known_posts.values()
        if value.get("filename")
    )
    filename = insp.build_filename(
        report_date.isoformat() if report_date else None, post_url, pdf_url, used_names
    )
    local_path = out_dir / filename

    pdf_bytes = request_bytes(session, pdf_url)
    time.sleep(POLITE_DELAY)

    if dry_run:
        tmp = tempfile.NamedTemporaryFile(prefix="insp_latest_", suffix=".pdf", delete=False)
        tmp.write(pdf_bytes)
        tmp.close()
        local_path = Path(tmp.name)
        temporary_path = True
    else:
        atomic_write_bytes(local_path, pdf_bytes)
        known_posts[post_url] = {
            "pdf_url": pdf_url,
            "filename": filename,
            "report_date": report_date.isoformat() if report_date else None,
            "report_number": report_number,
            "downloaded_at": utc_now(),
        }
        save_insp_manifest(manifest_path, manifest)
        temporary_path = False

    return InspReport(
        post_url=post_url,
        pdf_url=pdf_url,
        filename=filename,
        local_path=local_path,
        report_date=report_date,
        report_number=report_number,
        title=find_title(post_response.text),
        downloaded=True,
        temporary_path=temporary_path,
    )


def ensure_insp_pdf(
    report: InspReport,
    session: requests.Session,
    out_dir: Path,
    manifest_path: Path,
    dry_run: bool,
) -> InspReport:
    if report.local_path and report.local_path.exists():
        return report
    if not report.pdf_url:
        post_response = insp.get(session, report.post_url)
        time.sleep(POLITE_DELAY)
        report.pdf_url = insp.find_pdf_url(post_response.text) or ""
    if not report.pdf_url:
        raise RuntimeError(f"No PDF URL found for INSP post: {report.post_url}")

    filename = report.filename or insp.safe_filename(report.pdf_url)
    pdf_bytes = request_bytes(session, report.pdf_url)
    time.sleep(POLITE_DELAY)

    if dry_run:
        tmp = tempfile.NamedTemporaryFile(prefix="insp_latest_", suffix=".pdf", delete=False)
        tmp.write(pdf_bytes)
        tmp.close()
        report.local_path = Path(tmp.name)
        report.temporary_path = True
    else:
        report.local_path = out_dir / filename
        atomic_write_bytes(report.local_path, pdf_bytes)
        manifest = load_insp_manifest(manifest_path)
        manifest["posts"][report.post_url] = {
            "pdf_url": report.pdf_url,
            "filename": filename,
            "report_date": report.report_date.isoformat() if report.report_date else None,
            "report_number": report.report_number,
            "downloaded_at": utc_now(),
        }
        save_insp_manifest(manifest_path, manifest)
        report.temporary_path = False
    report.filename = filename
    report.downloaded = True
    return report


def maybe_extract_insp_fallback(
    session: requests.Session,
    latest_dates_by_column: dict[str, date],
    out_dir: Path,
    manifest_path: Path,
    dry_run: bool,
) -> dict:
    report = resolve_latest_insp_report(session, out_dir, manifest_path, dry_run)

    columns = set(latest_dates_by_column)
    if report.report_date:
        needed_columns = [
            column
            for column, latest_date in latest_dates_by_column.items()
            if report.report_date > latest_date
        ]
        if not needed_columns:
            return {
                "needed": False,
                "reason": "latest INSP report is not newer than any national GitHub CSV",
                "report_date": report.report_date.isoformat(),
                "post_url": report.post_url,
                "values": {},
                "missing_columns": [],
            }
    else:
        needed_columns = sorted(columns)

    report = ensure_insp_pdf(report, session, out_dir, manifest_path, dry_run)
    if not report.local_path:
        raise RuntimeError("Latest INSP report has no local PDF path")

    try:
        if not report.report_date:
            # Rare fallback: -layout text keeps the "date de rapportage" header
            # line intact for the date parser (the URL usually supplies the date).
            report.report_date = extract_report_date_from_text(
                extract_pdf_text(report.local_path, layout=True)
            )
        if not report.report_date:
            report.report_date = parse_date_from_sources(report.filename, report.pdf_url)
        if not report.report_date:
            raise RuntimeError("Could not determine latest INSP report date")

        needed_columns = [
            column
            for column, latest_date in latest_dates_by_column.items()
            if report.report_date > latest_date
        ]
        if not needed_columns:
            return {
                "needed": False,
                "reason": "latest INSP report is not newer than any national GitHub CSV",
                "report_date": report.report_date.isoformat(),
                "post_url": report.post_url,
                "values": {},
                "missing_columns": [],
            }

        extracted = extract_report_indicators_from_pdf(report.local_path, columns)
        values = {
            column: str(extracted[column])
            for column in needed_columns
            if column in extracted
        }
        missing_columns = [
            column
            for column in needed_columns
            if column not in values
        ]
    finally:
        if report.temporary_path and report.local_path:
            report.local_path.unlink(missing_ok=True)

    if not extracted:
        # The grid parser read nothing at all: the report layout has probably
        # changed. Surface it loudly, but never block the authoritative CSV
        # output — the caller keeps the fallback best-effort.
        print(
            "INSP fallback: no indicators could be read from the summary grid of "
            f"{report.filename or report.post_url}; the report layout may have changed",
            file=sys.stderr,
        )
    if missing_columns:
        # A needed indicator is simply not printed in this report (e.g. suspected
        # deaths in the current layout); leave its cell blank rather than guess.
        print(
            "INSP fallback did not find report values for: "
            + ", ".join(missing_columns),
            file=sys.stderr,
        )

    return {
        "needed": True,
        "nom": "DRC",
        "date": report.report_date.isoformat(),
        "values": values,
        "missing_columns": missing_columns,
        "grid_indicators_found": sorted(extracted),
        "post_url": report.post_url,
        "pdf_url": report.pdf_url,
        "filename": report.filename,
        "report_number": report.report_number,
        "downloaded_report": report.downloaded,
    }


def extract_gap_fallbacks_from_manifest(
    manifest_path: Path,
    existing_dates: set[str],
    columns: set[str],
    out_dir: Path,
) -> list[dict]:
    """Extract indicators from cached INSP reports for dates absent from the combined table.

    Scans every post in the INSP manifest. For any post whose report_date is not
    already present in existing_dates (i.e. a gap the GitHub CSVs skipped), text
    is extracted from the local PDF and matching grid indicators are returned as a
    fallback dict suitable for apply_fallback_to_wide_rows. Posts whose PDFs are
    not present locally are logged and skipped — run collect_INSP_reports.py to
    download missing PDFs first.
    """
    manifest = load_insp_manifest(manifest_path)
    fallbacks: list[dict] = []
    for post_url, info in manifest.get("posts", {}).items():
        report_date_str = info.get("report_date")
        if not report_date_str or report_date_str in existing_dates:
            continue
        try:
            parse_iso_date(report_date_str)
        except ValueError:
            continue
        filename = info.get("filename")
        if not filename:
            continue
        local_path = out_dir / filename
        if not local_path.exists():
            print(
                f"INSP gap {report_date_str}: local PDF not found ({filename});"
                " run collect_INSP_reports.py to download missing PDFs",
                file=sys.stderr,
            )
            continue
        try:
            extracted = extract_report_indicators_from_pdf(local_path, columns)
            if not extracted:
                print(
                    f"INSP gap {report_date_str}: no indicators found in {filename}",
                    file=sys.stderr,
                )
                continue
            values = {col: str(val) for col, val in extracted.items()}
            missing = [col for col in sorted(columns) if col not in values]
            fallbacks.append({
                "needed": True,
                "nom": "DRC",
                "date": report_date_str,
                "values": values,
                "missing_columns": missing,
                "grid_indicators_found": sorted(extracted),
                "post_url": post_url,
                "pdf_url": info.get("pdf_url", ""),
                "filename": filename,
                "report_number": info.get("report_number"),
                "downloaded_report": False,
            })
        except Exception as exc:  # noqa: BLE001
            print(
                f"INSP gap {report_date_str}: could not extract from {filename}: {exc}",
                file=sys.stderr,
            )
    return fallbacks


def extract_existing_date_insp_audit(
    manifest_path: Path,
    existing_rows: list[dict[str, str]],
    columns: set[str],
    out_dir: Path,
) -> tuple[list[dict], list[dict]]:
    """Compare same-date GitHub rows with cached INSP parser values.

    GitHub values remain the default. Dates in PARSER_PREFERRED_DATES are returned
    as override fallbacks; all disagreements are returned for metadata logging.
    """
    manifest = load_insp_manifest(manifest_path)
    rows_by_date = {
        row["date"]: row
        for row in existing_rows
        if row.get("nom") == "DRC" and row.get("date")
    }
    parser_preferred: list[dict] = []
    conflicts: list[dict] = []

    for post_url, info in manifest.get("posts", {}).items():
        report_date_str = info.get("report_date")
        if not report_date_str or report_date_str not in rows_by_date:
            continue
        try:
            parse_iso_date(report_date_str)
        except ValueError:
            continue
        filename = info.get("filename")
        if not filename:
            continue
        local_path = out_dir / filename
        if not local_path.exists():
            print(
                f"INSP audit {report_date_str}: local PDF not found ({filename});"
                " run collect_INSP_reports.py to download missing PDFs",
                file=sys.stderr,
            )
            continue

        try:
            extracted = extract_report_indicators_from_pdf(local_path, columns)
        except Exception as exc:  # noqa: BLE001
            print(
                f"INSP audit {report_date_str}: could not extract from {filename}: {exc}",
                file=sys.stderr,
            )
            continue
        if not extracted:
            continue

        row = rows_by_date[report_date_str]
        differences = []
        for column in sorted(extracted):
            github_value = row.get(column, "")
            if not github_value:
                continue
            try:
                github_int = parse_int(github_value)
            except ValueError:
                continue
            parser_int = extracted[column]
            if github_int == parser_int:
                continue
            differences.append(
                {
                    "column": column,
                    "github_value": str(github_int),
                    "parser_value": str(parser_int),
                    "resolution": (
                        "parser_preferred_override"
                        if report_date_str in PARSER_PREFERRED_DATES
                        else "github_retained"
                    ),
                }
            )

        if not differences:
            continue

        conflict = {
            "date": report_date_str,
            "preferred_source": (
                "parser" if report_date_str in PARSER_PREFERRED_DATES else "github"
            ),
            "differences": differences,
            "post_url": post_url,
            "pdf_url": info.get("pdf_url", ""),
            "filename": filename,
            "report_number": info.get("report_number"),
        }
        conflicts.append(conflict)

        if report_date_str in PARSER_PREFERRED_DATES:
            parser_preferred.append(
                {
                    "needed": True,
                    "nom": "DRC",
                    "date": report_date_str,
                    "values": {col: str(val) for col, val in extracted.items()},
                    "missing_columns": [col for col in sorted(columns) if col not in extracted],
                    "grid_indicators_found": sorted(extracted),
                    "post_url": post_url,
                    "pdf_url": info.get("pdf_url", ""),
                    "filename": filename,
                    "report_number": info.get("report_number"),
                    "downloaded_report": False,
                    "reason": "parser preferred for known GitHub/INSP same-date conflict",
                }
            )

    conflicts.sort(key=lambda item: (item["date"], item.get("report_number") or ""))
    parser_preferred.sort(key=lambda item: item["date"])
    return parser_preferred, conflicts


def build_wide_rows(states: list[CsvState]) -> tuple[list[dict[str, str]], list[str]]:
    columns = ID_COLUMNS + [state.column for state in states]
    by_key: dict[tuple[str, str], dict[str, str]] = {}
    for state in states:
        for row in state.rows:
            key = (row["nom"], row["date"])
            record = by_key.setdefault(key, {"nom": row["nom"], "date": row["date"]})
            record[state.column] = row[state.column]

    rows = []
    for record in by_key.values():
        rows.append({column: record.get(column, "") for column in columns})
    rows.sort(key=lambda row: (row["date"], row["nom"]))
    return rows, columns


def apply_fallback_to_wide_rows(
    rows: list[dict[str, str]],
    columns: list[str],
    fallback: dict,
    overwrite: bool = False,
) -> bool:
    if not fallback.get("needed") or not fallback.get("values"):
        return False
    key = (fallback["nom"], fallback["date"])
    for row in rows:
        if (row["nom"], row["date"]) == key:
            target = row
            break
    else:
        target = {column: "" for column in columns}
        target["nom"] = fallback["nom"]
        target["date"] = fallback["date"]
        rows.append(target)

    changed = False
    for column, value in fallback["values"].items():
        if column in columns and (overwrite or not target.get(column)):
            if target.get(column) == value:
                continue
            if not fallback_value_is_plausible(rows, fallback, column, value):
                print(
                    "INSP fallback rejected implausible value: "
                    f"{fallback['date']} {column}={value}",
                    file=sys.stderr,
                )
                continue
            target[column] = value
            changed = True
    rows.sort(key=lambda row: (row["date"], row["nom"]))
    return changed


def fallback_value_is_plausible(
    rows: list[dict[str, str]],
    fallback: dict,
    column: str,
    value: str,
) -> bool:
    if column not in STRICT_CUMULATIVE_COLUMNS:
        return True
    try:
        target_date = parse_iso_date(fallback["date"])
        target_value = parse_int(value)
    except (KeyError, ValueError):
        return False

    prev_values: list[int] = []
    next_values: list[int] = []
    for row in rows:
        if row.get("nom") != fallback.get("nom") or not row.get(column):
            continue
        try:
            row_date = parse_iso_date(row["date"])
            row_value = parse_int(row[column])
        except (KeyError, ValueError):
            continue
        if row_date < target_date:
            prev_values.append(row_value)
        elif row_date > target_date:
            next_values.append(row_value)

    return (
        (not prev_values or target_value >= max(prev_values))
        and (not next_values or target_value <= min(next_values))
    )


def render_csv(rows: list[dict[str, str]], columns: list[str]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({column: row.get(column, "") for column in columns})
    return buffer.getvalue()


def write_combined_csv(
    states: list[CsvState],
    fallback: dict,
    combined_path: Path,
    dry_run: bool,
    extra_fallbacks: list[dict] | None = None,
    parser_preferred_fallbacks: list[dict] | None = None,
) -> tuple[bool, list[str], list[dict[str, str]]]:
    rows, columns = build_wide_rows(states)
    fallback_changed = apply_fallback_to_wide_rows(rows, columns, fallback)
    for extra in extra_fallbacks or []:
        if apply_fallback_to_wide_rows(rows, columns, extra):
            fallback_changed = True
    for parser_preferred in parser_preferred_fallbacks or []:
        if apply_fallback_to_wide_rows(rows, columns, parser_preferred, overwrite=True):
            fallback_changed = True
    if not dry_run:
        atomic_write_text(combined_path, render_csv(rows, columns))
    return fallback_changed, columns, rows


def update_metadata(
    metadata_path: Path,
    metadata: dict,
    states: list[CsvState],
    github_api_url: str,
    raw_base_url: str,
    github_out_dir: Path,
    combined_out: Path,
    columns: list[str],
    fallback: dict,
    fallback_changed: bool,
    dry_run: bool,
    gap_fallbacks: list[dict] | None = None,
    parser_preferred_fallbacks: list[dict] | None = None,
    github_parser_conflicts: list[dict] | None = None,
) -> None:
    metadata["github"] = {
        "api_url": github_api_url,
        "raw_base_url": raw_base_url,
        "local_dir": str(github_out_dir),
        "files": {
            state.source.filename: {
                "sha": state.source.sha,
                "raw_url": state.source.raw_url,
                "local_path": str(state.source.out_path),
                "column": state.column,
                "downloaded_this_run": state.downloaded,
                "used_local_cache": state.used_local_cache,
                "latest_date": state.latest_row["date"],
                "latest_value": numeric_or_raw(state.latest_row[state.column]),
            }
            for state in states
        },
    }
    metadata["combined"] = {
        "local_path": str(combined_out),
        "columns": columns,
        "fallback_changed_output": fallback_changed,
    }
    metadata["insp_fallback"] = fallback
    metadata["insp_gap_fallbacks"] = gap_fallbacks or []
    metadata["parser_preferred_dates"] = sorted(PARSER_PREFERRED_DATES)
    metadata["insp_parser_preferred_overrides"] = parser_preferred_fallbacks or []
    metadata["github_parser_conflicts"] = github_parser_conflicts or []
    if not dry_run:
        save_json(metadata_path, metadata)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Update national INSP indicator CSVs with an INSP report fallback."
    )
    parser.add_argument("--github-api-url", default=GITHUB_PROCESSED_API_URL)
    parser.add_argument("--github-raw-base-url", default=GITHUB_PROCESSED_RAW_BASE_URL)
    parser.add_argument("--github-out-dir", default=DEFAULT_GITHUB_OUT_DIR)
    parser.add_argument("--combined-out", default=DEFAULT_COMBINED_OUT)
    parser.add_argument("--metadata", default=DEFAULT_METADATA)
    parser.add_argument("--insp-out", default="data/raw/INSP_reports")
    parser.add_argument("--insp-manifest", default=None)
    parser.add_argument("--force-github", action="store_true")
    parser.add_argument("--skip-insp", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def github_actions_escape(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def fail_for_github_actions(exc: BaseException) -> int:
    message = github_actions_escape(str(exc) or exc.__class__.__name__)
    print(
        "::error file=scripts/collect_numerical_data_DRC.py,"
        f"title=National indicator updater failed::{message}",
        file=sys.stderr,
    )
    traceback.print_exception(type(exc), exc, exc.__traceback__, file=sys.stderr)
    return 1


def main() -> int:
    args = build_arg_parser().parse_args()
    session = make_session()

    github_out_dir = Path(args.github_out_dir)
    combined_out = Path(args.combined_out)
    metadata_path = Path(args.metadata)
    insp_out = Path(args.insp_out)
    insp_manifest = Path(args.insp_manifest) if args.insp_manifest else insp_out / "manifest.json"

    metadata = load_json(metadata_path, {})
    states = fetch_national_csvs(
        session=session,
        github_api_url=args.github_api_url,
        raw_base_url=args.github_raw_base_url,
        out_dir=github_out_dir,
        metadata=metadata,
        force=args.force_github,
        dry_run=args.dry_run,
    )

    latest_dates_by_column = {
        state.column: parse_iso_date(state.latest_row["date"])
        for state in states
    }
    # Compute dates already covered by the GitHub CSVs to detect gap dates.
    prelim_rows, _ = build_wide_rows(states)
    existing_dates = {row["date"] for row in prelim_rows}

    fallback: dict = {"needed": False, "values": {}, "missing_columns": []}
    gap_fallbacks: list[dict] = []
    parser_preferred_fallbacks: list[dict] = []
    github_parser_conflicts: list[dict] = []
    if not args.skip_insp:
        try:
            fallback = maybe_extract_insp_fallback(
                session=session,
                latest_dates_by_column=latest_dates_by_column,
                out_dir=insp_out,
                manifest_path=insp_manifest,
                dry_run=args.dry_run,
            )
        except Exception as exc:  # noqa: BLE001 - fallback is best-effort
            # The INSP PDF fallback must never block the authoritative CSV merge.
            # Log the failure and continue so the combined table is still written.
            fallback = {
                "needed": False,
                "values": {},
                "missing_columns": [],
                "error": str(exc) or exc.__class__.__name__,
            }
            print(
                f"INSP fallback skipped due to error: {fallback['error']}",
                file=sys.stderr,
            )
            traceback.print_exception(type(exc), exc, exc.__traceback__, file=sys.stderr)

        try:
            gap_fallbacks = extract_gap_fallbacks_from_manifest(
                manifest_path=insp_manifest,
                existing_dates=existing_dates,
                columns=set(latest_dates_by_column),
                out_dir=insp_out,
            )
        except Exception as exc:  # noqa: BLE001
            print(
                f"INSP gap fallbacks skipped due to error: {exc}",
                file=sys.stderr,
            )
            traceback.print_exception(type(exc), exc, exc.__traceback__, file=sys.stderr)

        try:
            parser_preferred_fallbacks, github_parser_conflicts = (
                extract_existing_date_insp_audit(
                    manifest_path=insp_manifest,
                    existing_rows=prelim_rows,
                    columns=set(latest_dates_by_column),
                    out_dir=insp_out,
                )
            )
        except Exception as exc:  # noqa: BLE001
            print(
                f"INSP/GitHub same-date audit skipped due to error: {exc}",
                file=sys.stderr,
            )
            traceback.print_exception(type(exc), exc, exc.__traceback__, file=sys.stderr)

    fallback_changed, columns, rows = write_combined_csv(
        states,
        fallback,
        combined_out,
        args.dry_run,
        extra_fallbacks=gap_fallbacks,
        parser_preferred_fallbacks=parser_preferred_fallbacks,
    )
    update_metadata(
        metadata_path,
        metadata,
        states,
        args.github_api_url,
        args.github_raw_base_url,
        github_out_dir,
        combined_out,
        columns,
        fallback,
        fallback_changed,
        args.dry_run,
        gap_fallbacks=gap_fallbacks,
        parser_preferred_fallbacks=parser_preferred_fallbacks,
        github_parser_conflicts=github_parser_conflicts,
    )

    downloaded_count = sum(1 for state in states if state.downloaded)
    print("GitHub national CSVs:")
    print(f"  files: {len(states)}")
    print(f"  {'would download' if args.dry_run else 'downloaded'}: {downloaded_count}")
    for state in states:
        latest_value = numeric_or_raw(state.latest_row[state.column])
        print(f"  {state.column}: {state.latest_row['date']} -> {latest_value}")

    if args.skip_insp:
        print("INSP fallback: skipped")
    elif fallback.get("error"):
        print(f"INSP fallback: skipped due to error ({fallback['error']})")
    elif fallback.get("needed"):
        values = fallback.get("values", {})
        print(
            "INSP fallback:"
            f" {fallback['date']} from {fallback.get('filename') or fallback['post_url']};"
            f" {len(values)} value(s) added"
        )
        if fallback.get("missing_columns"):
            print("  missing in report: " + ", ".join(fallback["missing_columns"]))
    else:
        print(f"INSP fallback: not needed ({fallback.get('reason', 'no newer report values')})")

    if gap_fallbacks:
        print(f"INSP gap fallbacks: {len(gap_fallbacks)} gap date(s) filled")
        for gf in gap_fallbacks:
            gf_values = gf.get("values", {})
            print(
                f"  {gf['date']} from {gf.get('filename') or gf['post_url']};"
                f" {len(gf_values)} value(s) added"
            )
            if gf.get("missing_columns"):
                print("    missing in report: " + ", ".join(gf["missing_columns"]))
    elif not args.skip_insp:
        print("INSP gap fallbacks: none found")

    if args.skip_insp:
        print("INSP/GitHub same-date audit: skipped")
    elif github_parser_conflicts:
        print(f"INSP/GitHub same-date conflicts: {len(github_parser_conflicts)} date(s)")
        for conflict in github_parser_conflicts:
            print(
                f"  {conflict['date']} from "
                f"{conflict.get('filename') or conflict['post_url']}; "
                f"preferred={conflict['preferred_source']}; "
                f"{len(conflict['differences'])} differing field(s)"
            )
    else:
        print("INSP/GitHub same-date conflicts: none")

    print(
        f"Combined national CSV: {combined_out} "
        f"({len(rows)} row(s), {len(columns) - len(ID_COLUMNS)} indicator column(s))"
    )
    if args.dry_run:
        print("Dry run: no persistent files were written.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as exc:
        raise SystemExit(fail_for_github_actions(exc))