#!/usr/bin/env python3
"""
Download the WHO "Ebola Bundibugyo Virus Disease Outbreak" Weekly External
Situation Report PDFs.

There are two sources:
  1. A fixed set of seed links on WHO IRIS (the reports published so far).
     These are opaque bitstream UUIDs with no date in the URL.
  2. The WHO AFRO publication page, which shows the *latest* report and is
     refreshed roughly weekly:
       https://www.afro.who.int/countries/democratic-republic-of-congo/publication/ebola-bundibugyo-virus-disease-outbreak-1

What this script does (per the requirements):
  1. Stores all known report links in a metadata file (metadata.json).
  2. Downloads each report's PDF if it hasn't been downloaded already.
  3. Checks the AFRO page for a newly-published report and adds/downloads it.

Files are saved as:
     <date>_afro_who_reports.pdf     e.g.  2026-07-05_afro_who_reports.pdf
where <date> is the report's "Data as of" date. That date is the only
per-report identifier available for every report (the seed URLs carry no
date), and using it also means the same report served under two different
IRIS bitstream URLs is stored only once.

The publication date is resolved, in order, from:
  a) the AFRO page title ("... Data as of 05 July 2026"), when discovered there,
  b) the download's Content-Disposition filename (e.g. ...05072026.pdf),
  c) the first page of the PDF itself (needs the optional `pypdf` package).

Dependencies:  requests   (required)
               pypdf      (optional but recommended: enables date detection
                           from the PDF text for the seed links)
    pip install requests pypdf

Usage:
    python collect_AfricanWHO_reports.py                 # normal run
    python collect_AfricanWHO_reports.py --out ./who     # choose output folder
    python collect_AfricanWHO_reports.py --dry-run       # show actions, download nothing
    python collect_AfricanWHO_reports.py --no-afro-check # only handle the seed links
"""

import argparse
import json
import re
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import requests

# ---------------------------------------------------------------------------
# Seed links supplied for reports published so far (stored into metadata).
# ---------------------------------------------------------------------------
SEED_BITSTREAMS = [
    "https://iris.who.int/server/api/core/bitstreams/b6e1e783-91c3-43c8-ab90-16ceaa9948f0/content",
    "https://iris.who.int/server/api/core/bitstreams/13af547b-f757-48d8-bd73-ed3060774eff/content",
    "https://iris.who.int/server/api/core/bitstreams/2f969fbf-de50-4154-880b-ccf471b21356/content",
    "https://iris.who.int/server/api/core/bitstreams/a296c3f1-0338-4a05-9ee8-6cf93ad7c292/content",
    "https://iris.who.int/server/api/core/bitstreams/360b6ad5-1fff-4054-a41d-f6744919a2d9/content",
    "https://iris.who.int/server/api/core/bitstreams/9f709b11-f8ab-4d3b-aba9-9fe7fa743395/content",
    "https://iris.who.int/server/api/core/bitstreams/6eda0efa-73d3-42dd-900b-b75f92b6b301/content",
    "https://iris.who.int/server/api/core/bitstreams/1a349e89-23a3-49ed-adc8-bec235dd3f56/content",
]

AFRO_PAGE = ("https://www.afro.who.int/countries/democratic-republic-of-congo/"
             "publication/ebola-bundibugyo-virus-disease-outbreak-1")

# A browser-like UA: WHO IRIS rejects obvious bots.
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")
REQUEST_TIMEOUT = 120
POLITE_DELAY = 1.0
MAX_RETRIES = 3

UUID_RE = re.compile(r"bitstreams/([0-9a-fA-F-]{36})", re.IGNORECASE)
IRIS_LINK_RE = re.compile(
    r"https://iris\.who\.int/[^\s\"')]*bitstreams/[0-9a-fA-F-]{36}/(?:download|content)",
    re.IGNORECASE)
CD_FILENAME_RE = re.compile(
    r"filename\*?=(?:UTF-8''|\")?([^\";]+)", re.IGNORECASE)

MONTHS = {m.lower(): i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"], start=1)}
MONTHS.update({m[:3].lower(): i for m, i in list(MONTHS.items())})

DATA_AS_OF_RE = re.compile(
    r"data\s+as\s+of\s+(\d{1,2})\s+([A-Za-z]+)\s+(\d{4})", re.IGNORECASE)
REPORT_NO_RE = re.compile(
    r"situation\s+report\s*#?\s*0*(\d+)", re.IGNORECASE)


def make_session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/pdf,*/*",
    })
    return s


def get(session, url, stream=False):
    last_err = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.get(url, timeout=REQUEST_TIMEOUT, stream=stream)
            resp.raise_for_status()
            return resp
        except requests.RequestException as e:
            last_err = e
            wait = attempt * 2
            print(f"    ! request failed ({e}); retry {attempt}/{MAX_RETRIES} in {wait}s")
            time.sleep(wait)
    raise last_err


def uuid_of(url):
    m = UUID_RE.search(url)
    return m.group(1).lower() if m else None


def iso_from_dmy(day, month_num, year):
    try:
        return datetime(int(year), int(month_num), int(day)).strftime("%Y-%m-%d")
    except ValueError:
        return None


def date_from_text(text):
    """Find 'Data as of DD Month YYYY' anywhere in text -> 'YYYY-MM-DD'."""
    if not text:
        return None
    m = DATA_AS_OF_RE.search(text)
    if not m:
        return None
    day, month_word, year = m.group(1), m.group(2).lower(), m.group(3)
    if month_word not in MONTHS:
        return None
    return iso_from_dmy(day, MONTHS[month_word], year)


def report_no_from_text(text):
    if not text:
        return None
    m = REPORT_NO_RE.search(text)
    return m.group(1).zfill(2) if m else None


def date_from_filename(filename):
    """Parse a date from a stored filename like 'Wk_Ext_SitRep_0805072026.pdf'.

    Handles a trailing DDMMYYYY, optionally preceded by a 2-digit report number
    (NNDDMMYYYY). Returns 'YYYY-MM-DD' or None.
    """
    if not filename:
        return None
    digits_runs = re.findall(r"\d{8,10}", filename)
    for run in digits_runs:
        tail = run[-8:]  # DDMMYYYY
        d, mo, y = tail[0:2], tail[2:4], tail[4:8]
        iso = iso_from_dmy(d, mo, y)
        if iso:
            return iso
    return None


def content_disposition_filename(resp):
    cd = resp.headers.get("Content-Disposition", "")
    m = CD_FILENAME_RE.search(cd)
    if not m:
        return None
    name = m.group(1).strip().strip('"')
    return urllib.parse.unquote(name)


def date_from_pdf_bytes(data):
    """Extract 'Data as of ...' date from the first pages of a PDF (needs pypdf)."""
    try:
        from pypdf import PdfReader
    except Exception:
        return None, None
    import io
    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception:
        return None, None
    text = ""
    for page in reader.pages[:2]:
        try:
            text += "\n" + (page.extract_text() or "")
        except Exception:
            continue
    return date_from_text(text), report_no_from_text(text)


def load_metadata(path):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            print(f"! metadata {path} was corrupt; starting fresh")
    return {"reports": {}}  # uuid -> {url, source, report_date, report_number, filename, downloaded_at}


def save_metadata(path, meta):
    path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")


def filename_for(date_iso, uuid):
    if date_iso:
        return f"{date_iso}_afro_who_reports.pdf"
    return f"unknown-date_{uuid[:8]}_afro_who_reports.pdf"


def already_have_date(meta, date_iso):
    if not date_iso:
        return False
    return any(r.get("report_date") == date_iso and r.get("downloaded")
               for r in meta["reports"].values())


def process_report(session, meta, out_dir, url, source, dry_run, hint_date=None, hint_no=None):
    """Ensure the report at `url` is recorded and downloaded. Returns True if newly downloaded."""
    uuid = uuid_of(url) or url
    entry = meta["reports"].get(uuid, {})
    # Always keep the link recorded in metadata (requirement 1).
    entry.setdefault("url", url)
    entry["source"] = entry.get("source") or source
    if hint_date:
        entry["report_date"] = hint_date
    if hint_no:
        entry.setdefault("report_number", hint_no)
    meta["reports"][uuid] = entry

    # Skip if this exact bitstream is already downloaded.
    if entry.get("downloaded") and (out_dir / entry.get("filename", "")).exists():
        return False

    # If we already know the date (e.g. from the AFRO title) and have that
    # report from another URL, don't download a duplicate.
    if hint_date and already_have_date(meta, hint_date):
        entry["report_date"] = hint_date
        entry["duplicate_of_date"] = hint_date
        print(f"  = report dated {hint_date} already archived; recording link only")
        return False

    if dry_run:
        label = entry.get("report_date") or "date-TBD-at-download"
        print(f"  + WOULD download {uuid[:8]}… -> {filename_for(entry.get('report_date'), uuid)} ({label})")
        return True

    # Download.
    try:
        resp = get(session, url, stream=True)
        data = resp.content
    except requests.RequestException as e:
        print(f"  ! failed to download {url}: {e}")
        return False
    time.sleep(POLITE_DELAY)

    ctype = resp.headers.get("Content-Type", "")
    if "pdf" not in ctype.lower() and not data[:5] == b"%PDF-":
        print(f"  ! {uuid[:8]}… did not return a PDF (Content-Type: {ctype}); skipping")
        return False

    # Resolve the date: hint -> Content-Disposition filename -> PDF text.
    date_iso = entry.get("report_date")
    report_no = entry.get("report_number")
    if not date_iso:
        cd_name = content_disposition_filename(resp)
        date_iso = date_from_filename(cd_name)
    if not date_iso:
        d2, n2 = date_from_pdf_bytes(data)
        date_iso = date_iso or d2
        report_no = report_no or n2

    # Avoid duplicate file if this resolves to a date we already saved.
    if date_iso and already_have_date(meta, date_iso):
        entry.update({"report_date": date_iso, "report_number": report_no,
                      "duplicate_of_date": date_iso})
        print(f"  = report dated {date_iso} already archived under another link; not re-saving")
        return False

    filename = filename_for(date_iso, uuid)
    dest = out_dir / filename
    dest.write_bytes(data)

    entry.update({
        "report_date": date_iso,
        "report_number": report_no,
        "filename": filename,
        "downloaded": True,
        "downloaded_at": datetime.now(timezone.utc).isoformat(),
    })
    meta["reports"][uuid] = entry
    if date_iso:
        print(f"  + downloaded {filename} ({len(data):,} bytes)")
    else:
        print(f"  + downloaded {filename} ({len(data):,} bytes) "
              f"[date not detected — install pypdf for automatic naming]")
    return True


def check_afro_page(session, meta):
    """Return list of (url, date_iso, report_no) for report links on the AFRO page."""
    try:
        resp = get(session, AFRO_PAGE)
    except requests.RequestException as e:
        print(f"! could not fetch AFRO page: {e}")
        return []
    html = resp.text
    page_date = date_from_text(html)
    page_no = report_no_from_text(html)
    links = []
    seen = set()
    for m in IRIS_LINK_RE.finditer(html):
        url = m.group(0)
        u = uuid_of(url)
        if u in seen:
            continue
        seen.add(u)
        links.append((url, page_date, page_no))
    return links


def main():
    ap = argparse.ArgumentParser(description="Download WHO Bundibugyo weekly SitRep PDFs.")
    ap.add_argument("--out", default="data/raw/who_reports", help="Output folder (default: data/raw/who_reports)")
    ap.add_argument("--metadata", default=None, help="Metadata JSON path (default: <out>/metadata.json)")
    ap.add_argument("--dry-run", action="store_true", help="Show actions, download nothing.")
    ap.add_argument("--no-afro-check", action="store_true",
                    help="Do not check the AFRO page for a new report.")
    args = ap.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    meta_path = Path(args.metadata) if args.metadata else out_dir / "metadata.json"
    meta = load_metadata(meta_path)

    session = make_session()
    downloaded = 0

    # ---- 1 & 2: record seed links + download any not yet downloaded --------
    print(f"Processing {len(SEED_BITSTREAMS)} seed report link(s)")
    for url in SEED_BITSTREAMS:
        if process_report(session, meta, out_dir, url, source="seed", dry_run=args.dry_run):
            downloaded += 1
        if not args.dry_run:
            save_metadata(meta_path, meta)

    # ---- 3: check the AFRO page for a newly published report ---------------
    if not args.no_afro_check:
        print(f"\nChecking AFRO page for a new report:\n  {AFRO_PAGE}")
        for url, date_iso, report_no in check_afro_page(session, meta):
            u = uuid_of(url)
            known = u in meta["reports"] and meta["reports"][u].get("downloaded")
            tag = "known" if known else "NEW"
            print(f"  - AFRO links report {report_no or '?'} "
                  f"({date_iso or 'date?'}) [{tag}] {u[:8]}…")
            if process_report(session, meta, out_dir, url, source="afro-page",
                              dry_run=args.dry_run, hint_date=date_iso, hint_no=report_no):
                downloaded += 1
            if not args.dry_run:
                save_metadata(meta_path, meta)

    if not args.dry_run:
        save_metadata(meta_path, meta)

    n_reports = sum(1 for r in meta["reports"].values() if r.get("downloaded"))
    print()
    if args.dry_run:
        print(f"Dry run complete. {downloaded} file(s) would be downloaded.")
    else:
        print(f"Done. {downloaded} new file(s) downloaded. "
              f"{n_reports} report(s) archived in {out_dir}/ (metadata: {meta_path.name})")
    return 0


if __name__ == "__main__":
    sys.exit(main())