#!/usr/bin/env python3
"""
Africa CDC Knowledge Hub — Bundibugyo situational-report collector (URL-GUESS version).

The hub buries its listing and attachments behind JavaScript, which makes
crawling unreliable. But the resource URLs are just the report's DATE turned
into a slug, so we can GENERATE the candidate URLs for every day in the
outbreak and check which exist -- no crawling, no JavaScript needed.

Observed slug shapes (all under /records/resource/):
    ...situational-report-july-7-2026     (standard: month-day-year)
    ...situational-report-may-252026      (typo: day+year run together)
    ...situation-report-june-27-2026      (no "al")
So for each date we try {situational|situation} x {day-year | dayyear}.

IMPORTANT about this hub's behaviour:
  * A slug that does NOT exist returns HTTP 500 (not 404). We therefore treat
    ANY non-200 response as "this URL isn't a report" and quietly move on.
    Each URL is fetched once (NET_RETRIES = 1, i.e. no retries); a transient
    gateway hiccup simply means that date is skipped and re-probed on the next
    daily run. Nothing aborts the run.

Getting the PDF: some record pages inject the PDF link with JavaScript, so we
scan the whole raw HTML (including inline JSON / scripts, un-escaping \\/),
for /storage/uploads/publications/<hash>.pdf, with a <url>/download fallback.

Files are saved as  <date>_bundibugyo_sitrep.pdf  and recorded in metadata.json;
a coverage report lists which dates were found / missing.

Dependency:  requests   ->   pip install requests

Usage:
    python collect_africacdc_by_date.py                       # May 25 -> today
    python collect_africacdc_by_date.py --start 2026-05-25 --end 2026-07-14
    python collect_africacdc_by_date.py --dry-run
"""

import argparse
import json
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

BASE = "https://khub.africacdc.org"
RESOURCE = BASE + "/records/resource/"
PREFIXES = [
    "bundibugyo-virus-disease-outbreak-situational-report",
    "bundibugyo-virus-disease-outbreak-situation-report",
]
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/125.0 Safari/537.36")
REQUEST_TIMEOUT = 60
POLITE_DELAY = 0.8
NET_RETRIES = 1                      # attempts per URL; 1 = no retries (raise to retry transient errors)
TRANSIENT_STATUS = {502, 503, 504}   # gateway/unavailable -> retried only when NET_RETRIES > 1

MONTHS = ["january", "february", "march", "april", "may", "june", "july",
          "august", "september", "october", "november", "december"]

PDF_ANY_RE = re.compile(
    r'(?:https?:)?[\\/]*(?:khub\.africacdc\.org)?[\\/]+storage[\\/]+uploads[\\/]+'
    r'publications[\\/]+[A-Za-z0-9]+\.pdf', re.IGNORECASE)
CANONICAL_RE = re.compile(r'<link[^>]+rel="canonical"[^>]+href="([^"]+)"', re.IGNORECASE)
OG_URL_RE = re.compile(r'<meta[^>]+property="og:url"[^>]+content="([^"]+)"', re.IGNORECASE)
OG_TITLE_RE = re.compile(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', re.IGNORECASE)
SITREP_NO_RE = re.compile(r'sitrep\s*0*(\d+)', re.IGNORECASE)


def make_session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/pdf,*/*",
        "Accept-Language": "en-US,en;q=0.9",
    })
    return s


def request(session, url):
    """GET that never raises on HTTP status. Makes NET_RETRIES attempts per URL
    (default 1, i.e. no retries); transient network or gateway (502/503/504)
    errors are retried only when NET_RETRIES > 1. Returns a Response, or None if
    the network genuinely could not be reached."""
    for attempt in range(1, NET_RETRIES + 1):
        try:
            resp = session.get(url, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        except requests.RequestException as e:
            if attempt == NET_RETRIES:
                print(f"    ! network error for {url}: {e}")
                return None
            time.sleep(attempt * 2)
            continue
        if resp.status_code in TRANSIENT_STATUS and attempt < NET_RETRIES:
            time.sleep(attempt * 2)
            continue
        return resp
    return None


def candidate_slugs(d):
    """All slug variants for a date, grouped by prefix (both date forms each)."""
    mon = MONTHS[d.month - 1]
    dateforms = [f"{mon}-{d.day}-{d.year}", f"{mon}-{d.day}{d.year}"]  # standard, typo
    return [f"{prefix}-{df}" for prefix in PREFIXES for df in dateforms]


def looks_like_real_resource(html, slug):
    """True if the page really is the requested resource (guards against soft-404s)."""
    for rx in (CANONICAL_RE, OG_URL_RE):
        m = rx.search(html)
        if m and slug in m.group(1):
            return True
    m = OG_TITLE_RE.search(html)
    return bool(m and re.search(r'situation(?:al)?\s+report', m.group(1), re.IGNORECASE))


def normalise_pdf_url(raw):
    u = raw.replace("\\/", "/").replace("\\", "")
    i = u.lower().find("/storage/")
    return BASE + (u[i:] if i != -1 else u)


def find_pdf_url(html):
    m = PDF_ANY_RE.search(html)
    return normalise_pdf_url(m.group(0)) if m else None


def sitrep_number(*texts):
    for t in texts:
        if t:
            m = SITREP_NO_RE.search(t)
            if m:
                return int(m.group(1))
    return None


def daterange(start, end):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def load_metadata(path):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            print(f"! metadata {path} was corrupt; starting fresh")
    return {"reports": {}}


def save_metadata(path, meta):
    path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")


def download_pdf(session, url):
    """Return PDF bytes if `url` yields a real PDF, else None. Never raises."""
    resp = request(session, url)
    if resp is None or resp.status_code != 200:
        return None
    data = resp.content
    return data if data[:5] == b"%PDF-" else None


def coverage_report(meta, start, end):
    reps = {r["report_date"]: r for r in meta["reports"].values() if r.get("report_date")}
    print("\nCoverage (probed by date):")
    present = 0
    for d in daterange(start, end):
        iso = d.isoformat()
        r = reps.get(iso)
        if r and r.get("found"):
            present += 1
            no = f"Sitrep {r['sitrep_no']}" if r.get("sitrep_no") else "Sitrep ??"
            state = r.get("filename") or ("PDF link JS-only" if not r.get("pdf_url") else "not downloaded")
            print(f"  {iso}  FOUND  {no:<12} {state}")
        else:
            print(f"  {iso}  -")
    total = (end - start).days + 1
    print(f"\n  {present} report(s) found across {total} day(s) probed ({start} .. {end}).")


def process_date(session, d, meta, out_dir, dry_run):
    """Probe one date; return 'found', 'downloaded', or None. Never raises out."""
    known = meta["reports"]
    iso = d.isoformat()

    hit_url = hit_html = None
    for slug in candidate_slugs(d):
        resp = request(session, RESOURCE + slug)
        time.sleep(POLITE_DELAY)
        if resp is None:
            continue                       # network gave up; try next variant
        if resp.status_code != 200:
            continue                       # 404/500/etc -> not this URL, quietly
        if looks_like_real_resource(resp.text, slug):
            hit_url, hit_html = RESOURCE + slug, resp.text
            break

    if not hit_url:
        return None

    title_m = OG_TITLE_RE.search(hit_html)
    title = title_m.group(1) if title_m else ""
    pdf_url = find_pdf_url(hit_html)
    s_no = sitrep_number(title, hit_html[:6000])

    entry = known.get(hit_url, {})
    entry.update({"url": hit_url, "report_date": iso, "title": title,
                  "sitrep_no": s_no, "found": True, "pdf_url": pdf_url})
    known[hit_url] = entry

    if not pdf_url:                          # last resort: a download route
        for suffix in ("/download", "?download=1"):
            if download_pdf(session, hit_url + suffix) is not None:
                pdf_url = hit_url + suffix
                entry["pdf_url"] = pdf_url
                break
            time.sleep(POLITE_DELAY)

    if not pdf_url:
        print(f"  {iso}  found, but PDF link is JS-only (not in HTML): {hit_url}")
        return "found"

    filename = f"{iso}_bundibugyo_sitrep.pdf"
    if dry_run:
        print(f"  {iso}  FOUND  -> {filename}  (Sitrep {s_no if s_no else '?'})")
        return "downloaded"

    data = download_pdf(session, pdf_url)
    time.sleep(POLITE_DELAY)
    if data is None:
        print(f"  {iso}  found, but PDF download failed: {pdf_url}")
        return "found"

    (out_dir / filename).write_bytes(data)
    entry.update({"filename": filename, "downloaded": True,
                  "downloaded_at": datetime.now(timezone.utc).isoformat()})
    known[hit_url] = entry
    print(f"  {iso}  + downloaded {filename} ({len(data):,} bytes)  (Sitrep {s_no if s_no else '?'})")
    return "downloaded"


def main():
    ap = argparse.ArgumentParser(
        description="Collect Bundibugyo SitRep PDFs by generating dated resource URLs.")
    ap.add_argument("--out", default="data/raw/africacdc_reports", help="Output folder")
    ap.add_argument("--start", default="2026-05-25", help="First date to probe (YYYY-MM-DD)")
    ap.add_argument("--end", default=None, help="Last date to probe (default: today)")
    ap.add_argument("--dry-run", action="store_true", help="Probe + find PDFs, download nothing.")
    ap.add_argument("--all", action="store_true", help="Re-probe dates already downloaded.")
    args = ap.parse_args()

    try:
        start = datetime.strptime(args.start, "%Y-%m-%d").date()
    except ValueError:
        print(f"! bad --start date '{args.start}' (want YYYY-MM-DD)"); return 2
    end = date.today()
    if args.end:
        try:
            end = datetime.strptime(args.end, "%Y-%m-%d").date()
        except ValueError:
            print(f"! bad --end date '{args.end}' (want YYYY-MM-DD)"); return 2
    if end < start:
        print("! --end is before --start"); return 2

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    meta_path = out_dir / "metadata.json"
    meta = load_metadata(meta_path)
    by_date = {r.get("report_date"): r for r in meta["reports"].values()}

    session = make_session()
    found = downloaded = 0

    print(f"Probing dated resource URLs {start} .. {end}")
    print("(missing dates return HTTP 500 on this hub; treated as 'not present')")
    for d in daterange(start, end):
        iso = d.isoformat()
        prior = by_date.get(iso)
        if prior and prior.get("downloaded") \
                and (out_dir / prior.get("filename", "")).exists() and not args.all:
            found += 1
            continue

        try:
            result = process_date(session, d, meta, out_dir, args.dry_run)
        except Exception as e:                       # never let one date kill the run
            print(f"  {iso}  ! unexpected error, skipping: {e}")
            result = None

        if result in ("found", "downloaded"):
            found += 1
        if result == "downloaded":
            downloaded += 1
        if not args.dry_run:
            save_metadata(meta_path, meta)           # checkpoint after each date

    n = sum(1 for r in meta["reports"].values() if r.get("downloaded"))
    print()
    if args.dry_run:
        print(f"Dry run complete. {found} report(s) found; {downloaded} have a downloadable PDF.")
    else:
        print(f"Done. {downloaded} PDF(s) downloaded this run. {n} archived in {out_dir}/")
    coverage_report(meta, start, end)
    return 0


if __name__ == "__main__":
    sys.exit(main())