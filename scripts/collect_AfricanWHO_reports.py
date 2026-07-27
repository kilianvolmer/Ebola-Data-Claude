#!/usr/bin/env python3
"""
Download the WHO "Ebola Bundibugyo Virus Disease Outbreak" Weekly External
Situation Report PDFs.

Discovery is done by scraping the WHO AFRO publications listing filtered to the
Ebola-Bundibugyo bulletin topic:
    https://www.afro.who.int/publications?doc_type=Bulletin&topic=534
The listing is server-rendered, newest first, and paginated with ?page=N
(0-indexed). Each entry's title carries the report number and the "Data as of"
date, e.g. "... Weekly External Situation Report 10, Data as of 19 July 2026".

For every report of the current Bundibugyo series that we do not already have,
the script opens the report's detail page and reads the linked WHO IRIS
bitstream. The link shown on the page (iris.who.int/bitstreams/<uuid>/download)
is a DSpace single-page-app shell, NOT the PDF; the actual bytes come from the
DSpace REST API, so the UUID is rewritten to:
    https://iris.who.int/server/api/core/bitstreams/<uuid>/content

Files are saved as:
     <date>_afro_who_reports.pdf     e.g.  2026-07-19_afro_who_reports.pdf
where <date> is the report's "Data as of" date. Using the date as the file
identifier means the same report served under two different IRIS bitstream URLs
is stored only once.

The publication date is resolved, in order, from:
  a) the listing/detail title ("... Data as of 19 July 2026"),
  b) the download's Content-Disposition filename (e.g. ...19072026.pdf),
  c) the first page of the PDF itself (needs the optional `pypdf` package).

Only the 2026 Bundibugyo series is downloaded; unrelated older Ebola sitreps
that share the same listing topic are ignored.

Dependencies:  requests   (required)
               pypdf      (optional but recommended: enables date detection
                           from the PDF text as a fallback)
    pip install requests pypdf

Usage:
    python collect_AfricanWHO_reports.py                 # normal run
    python collect_AfricanWHO_reports.py --out ./who     # choose output folder
    python collect_AfricanWHO_reports.py --dry-run       # show actions, download nothing
    python collect_AfricanWHO_reports.py --all           # re-check every listing entry
"""

import argparse
import html
import json
import re
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import requests

# ---------------------------------------------------------------------------
# Report discovery: the WHO AFRO publications listing, filtered to the
# Ebola-Bundibugyo bulletin topic. Server-rendered, newest first, paginated
# with ?page=N (0-indexed). doc_type/topic are broken out so they are easy to
# update if WHO changes them.
# ---------------------------------------------------------------------------
AFRO_BASE = "https://www.afro.who.int"
LISTING_DOC_TYPE = "Bulletin"
LISTING_TOPIC = "534"
LISTING_URL = f"{AFRO_BASE}/publications?doc_type={LISTING_DOC_TYPE}&topic={LISTING_TOPIC}"
MAX_LISTING_PAGES = 25  # safety cap for the pagination loop

# The DSpace REST endpoint that actually serves PDF bytes (the on-page
# /bitstreams/<uuid>/download link only returns a single-page-app HTML shell).
IRIS_CONTENT_URL = "https://iris.who.int/server/api/core/bitstreams/{uuid}/content"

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

# Listing-page parsing (regex-on-HTML, matching the sibling collectors).
ARTICLE_RE = re.compile(
    r'<article class="pub-list-item">(.*?)</article>', re.IGNORECASE | re.DOTALL)
TITLE_LINK_RE = re.compile(
    r'<h3 class="pub-list-title">\s*<a\s+href="([^"]+)"[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL)
PUB_DATE_RE = re.compile(
    r'<small class="pub-card-date">\s*(.*?)\s*</small>', re.IGNORECASE | re.DOTALL)
TAG_RE = re.compile(r"<[^>]+>")


def clean_text(s):
    """Strip HTML tags and unescape entities from a snippet of markup."""
    return html.unescape(TAG_RE.sub("", s)).strip()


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


def parse_listing_page(html_text):
    """Parse one AFRO listing page into a list of entry dicts (newest first)."""
    entries = []
    for block in ARTICLE_RE.findall(html_text):
        m = TITLE_LINK_RE.search(block)
        if not m:
            continue
        href = html.unescape(m.group(1).strip())
        title = clean_text(m.group(2))
        dm = PUB_DATE_RE.search(block)
        entries.append({
            "detail_url": href if href.startswith("http") else AFRO_BASE + href,
            "title": title,
            "pub_card_date": clean_text(dm.group(1)) if dm else None,
            "report_date": date_from_text(title),
            "report_number": report_no_from_text(title),
        })
    return entries


def is_current_series(entry):
    """True for the 2026 Bundibugyo Weekly External Situation Report series.

    Older Ebola sitreps that share the listing topic lack the "BUNDIBUGYO"
    marker and/or a parseable "Data as of" date + report number, so they are
    excluded.
    """
    return ("bundibugyo" in entry["title"].lower()
            and entry["report_date"] is not None
            and entry["report_number"] is not None)


def iter_listing(session):
    """Scrape every page of the AFRO listing; return de-duplicated entries."""
    all_entries = []
    seen = set()
    for page in range(MAX_LISTING_PAGES):
        url = f"{LISTING_URL}&page={page}"
        try:
            resp = get(session, url)
        except requests.RequestException as e:
            print(f"! could not fetch listing page {page}: {e}", file=sys.stderr)
            break
        # A page beyond the last one repeats the final page, so stop once a
        # page contributes no new detail URLs (also covers an empty page).
        new = [e for e in parse_listing_page(resp.text)
               if e["detail_url"] not in seen]
        if not new:
            break
        seen.update(e["detail_url"] for e in new)
        all_entries.extend(new)
        time.sleep(POLITE_DELAY)
    return all_entries


def detail_pdf_url(session, detail_url):
    """Open a report's detail page and return its IRIS REST content URL."""
    try:
        resp = get(session, detail_url)
    except requests.RequestException as e:
        print(f"  ! could not fetch detail page {detail_url}: {e}", file=sys.stderr)
        return None
    time.sleep(POLITE_DELAY)
    m = IRIS_LINK_RE.search(resp.text)
    if not m:
        print(f"  ! no IRIS bitstream link found on {detail_url}", file=sys.stderr)
        return None
    uuid = uuid_of(m.group(0))
    if not uuid:
        return None
    return IRIS_CONTENT_URL.format(uuid=uuid)


def main():
    ap = argparse.ArgumentParser(description="Download WHO Bundibugyo weekly SitRep PDFs.")
    ap.add_argument("--out", default="data/raw/who_reports", help="Output folder (default: data/raw/who_reports)")
    ap.add_argument("--metadata", default=None, help="Metadata JSON path (default: <out>/metadata.json)")
    ap.add_argument("--dry-run", action="store_true", help="Show actions, download nothing.")
    ap.add_argument("--all", action="store_true",
                    help="Re-check every listing entry (open detail pages even for "
                         "reports already stored).")
    args = ap.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    meta_path = Path(args.metadata) if args.metadata else out_dir / "metadata.json"
    meta = load_metadata(meta_path)

    session = make_session()
    downloaded = 0

    # ---- Discover reports from the AFRO listing ----------------------------
    print(f"Scraping listing: {LISTING_URL}")
    entries = [e for e in iter_listing(session) if is_current_series(e)]
    if not entries:
        print("! no Bundibugyo situation reports found on the AFRO listing — the "
              "site layout or topic filter may have changed.", file=sys.stderr)
        return 0
    newest = entries[0]
    print(f"Found {len(entries)} Bundibugyo report(s) listed "
          f"(newest: {newest['report_date']}, report {newest['report_number']}).")

    # ---- Download any we do not already have -------------------------------
    for e in entries:
        date_iso = e["report_date"]
        report_no = e["report_number"]
        have = ((date_iso and (out_dir / filename_for(date_iso, "")).exists())
                or already_have_date(meta, date_iso))
        if have and not args.all:
            print(f"  = report {report_no or '?'} ({date_iso}) already archived; skipping")
            continue

        tag = "recheck" if have else "NEW"
        print(f"  - report {report_no or '?'} ({date_iso}) [{tag}] {e['detail_url']}")

        pdf_url = detail_pdf_url(session, e["detail_url"])
        if not pdf_url:
            continue
        if process_report(session, meta, out_dir, pdf_url, source="afro-listing",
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