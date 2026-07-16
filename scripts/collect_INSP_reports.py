#!/usr/bin/env python3
"""
Download SitRep PDF reports from https://insp.cd/category/sitrep/

Designed to be run on a schedule (e.g. daily via cron / Task Scheduler).
It keeps a small JSON manifest of what has already been downloaded, so on
each run it only fetches reports that are new.

How the site works (discovered by inspecting the pages):
  - The category page lists blog posts, one per SitRep, e.g.
        https://insp.cd/sitrep-n058-mvb_11-07-2026/
    and is paginated at .../category/sitrep/page/2/ , /page/3/ , ...
    The report date (DD-MM-YYYY) is part of the post URL.
  - Each post page embeds the PDF with the "PDF Embedder" WordPress plugin.
    The link looks like:
        https://insp.cd/?pdfemb-data=<base64-encoded-json>
    The base64 decodes to JSON like:
        {"pdfID":25141,"url":"https://insp.cd/wp-content/uploads/.../file.pdf",
         "title":"...","index":1}
    The "url" field is the real PDF. (As a fallback the script also picks up
    any plain .pdf links found on the post page.)

Files are saved as:
    <date>_INSP_report.pdf        e.g.  2026-07-11_INSP_report.pdf
where <date> is the report's own date (parsed from the post URL, with the PDF
filename as a fallback). If two reports share a date (it happens, e.g. N°049
and N°050 are both dated 02-07-2026), the SitRep number is added to keep them
distinct: 2026-07-02_n049_INSP_report.pdf. If no date can be found, the script
falls back to the PDF's original filename so nothing is ever lost.

Usage:
    python collect_INSP_reports.py                 # incremental run (for weekly cron)
    python collect_INSP_reports.py --all           # crawl every listing page
    python collect_INSP_reports.py --out ./reports # choose output folder
    python collect_INSP_reports.py --dry-run       # show what would download, fetch nothing

Only dependency: requests  ->  pip install requests
"""

import argparse
import base64
import json
import re
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

import requests

CATEGORY_URL = "https://insp.cd/category/sitrep/"
BASE = "https://insp.cd"
USER_AGENT = "Mozilla/5.0 (compatible; SitRepDownloader/1.0; +weekly-archival)"
REQUEST_TIMEOUT = 60          # seconds
POLITE_DELAY = 1.0            # seconds between requests, to be a good citizen
MAX_RETRIES = 3

# Matches links to individual SitRep posts, e.g. https://insp.cd/sitrep-n058-mvb_11-07-2026/
POST_LINK_RE = re.compile(r'href="(https://insp\.cd/sitrep-[^"#?]+?/)"', re.IGNORECASE)
# Matches the PDF Embedder data blob: ?pdfemb-data=<blob>
PDFEMB_RE = re.compile(r'pdfemb-data=([A-Za-z0-9_\-+/%=]+)')
# Matches any direct .pdf link (fallback)
DIRECT_PDF_RE = re.compile(r'href="(https://insp\.cd/[^"]+?\.pdf)"', re.IGNORECASE)
# A DD-MM-YYYY date as it appears in the post slug / PDF filename.
DATE_RE = re.compile(r'(\d{1,2})-(\d{1,2})-(\d{4})')
# The SitRep number in the post slug, e.g. .../sitrep-n058-...
REPORT_NO_RE = re.compile(r'/sitrep-n[°o]?0*(\d+)', re.IGNORECASE)


def make_session():
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT})
    return s


def get(session, url):
    """GET with simple retry/backoff. Returns the Response or raises."""
    last_err = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.get(url, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            return resp
        except requests.RequestException as e:
            last_err = e
            wait = attempt * 2
            print(f"    ! request failed ({e}); retry {attempt}/{MAX_RETRIES} in {wait}s")
            time.sleep(wait)
    raise last_err


def decode_pdfemb(blob):
    """Decode a PDF Embedder base64 blob into the real PDF URL (or None)."""
    # The blob may be URL-encoded inside the href.
    blob = urllib.parse.unquote(blob)
    # Pad to a multiple of 4 for base64.
    blob += "=" * (-len(blob) % 4)
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            data = json.loads(decoder(blob))
            url = data.get("url")
            if url:
                return url
        except Exception:
            continue
    return None


def find_post_links(html):
    """Return an ordered, de-duplicated list of SitRep post URLs on a listing page."""
    seen, out = set(), []
    for m in POST_LINK_RE.finditer(html):
        url = m.group(1)
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def find_pdf_url(html):
    """Extract the PDF URL from a single post page."""
    m = PDFEMB_RE.search(html)
    if m:
        url = decode_pdfemb(m.group(1))
        if url:
            return url
    # Fallback: a plain .pdf link somewhere on the page.
    m = DIRECT_PDF_RE.search(html)
    if m:
        return m.group(1)
    return None


def parse_report_date(*sources):
    """Return the report date as 'YYYY-MM-DD' from the first source that has a
    DD-MM-YYYY match (e.g. the post URL, then the PDF URL). None if not found."""
    for src in sources:
        if not src:
            continue
        m = DATE_RE.search(urllib.parse.unquote(src))
        if not m:
            continue
        day, month, year = m.group(1), m.group(2), m.group(3)
        try:
            return datetime(int(year), int(month), int(day)).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def parse_report_number(post_url):
    """Return the SitRep number as a string (e.g. '058') or None."""
    m = REPORT_NO_RE.search(post_url)
    return m.group(1) if m else None


def safe_filename(pdf_url):
    """Turn a PDF URL into a safe local filename, preserving readability."""
    name = urllib.parse.unquote(pdf_url.rsplit("/", 1)[-1])
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    # Replace characters that are awkward on some filesystems.
    name = re.sub(r'[<>:"/\\|?*]', "_", name)
    return name


def build_filename(post_url, pdf_url, used_names):
    """Compose '<date>_INSP_report.pdf', disambiguating collisions.

    `used_names` is a set of names already taken (from the manifest and disk);
    the chosen name is added to it before returning.
    """
    date = parse_report_date(post_url, pdf_url)
    if not date:
        # No date available: fall back to the original PDF file name.
        candidate = safe_filename(pdf_url)
    else:
        candidate = f"{date}_INSP_report.pdf"
        if candidate in used_names:
            num = parse_report_number(post_url)
            candidate = (f"{date}_n{num}_INSP_report.pdf" if num
                         else f"{date}_INSP_report.pdf")

    # Guarantee uniqueness even in odd edge cases.
    base = candidate[:-4]
    i = 2
    while candidate in used_names:
        candidate = f"{base}_{i}.pdf"
        i += 1

    used_names.add(candidate)
    return candidate


def listing_pages(all_pages):
    """Yield listing page URLs. Page 1 first, then /page/2/, /page/3/, ...

    In incremental mode we still yield lazily; the caller stops early once it
    reaches a page whose posts are all already recorded.
    """
    yield CATEGORY_URL
    page = 2
    # A generous upper bound so we never loop forever if pagination misbehaves.
    while page <= 200:
        yield f"{CATEGORY_URL}page/{page}/"
        page += 1
        if not all_pages:
            # In incremental mode the caller breaks out early; this bound is a
            # safety net only.
            continue


def load_manifest(path):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            print(f"! manifest {path} was corrupt; starting fresh")
    return {"posts": {}}  # post_url -> {pdf_url, filename, report_date, report_number, downloaded_at}


def save_manifest(path, manifest):
    path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description="Download new INSP SitRep PDFs.")
    ap.add_argument("--out", default="data/raw/INSP_reports", help="Output folder for PDFs (default: data/raw/INSP_reports)")
    ap.add_argument("--manifest", default=None,
                    help="Path to the JSON manifest (default: <out>/manifest.json)")
    ap.add_argument("--all", action="store_true",
                    help="Crawl every listing page instead of stopping at the first fully-seen page.")
    ap.add_argument("--dry-run", action="store_true",
                    help="Report what is new but download nothing.")
    ap.add_argument("--start", default=None,
                    help="Ignore posts dated before this date (YYYY-MM-DD). "
                         "Stops crawling once an older post is reached.")
    args = ap.parse_args()

    cutoff = None
    if args.start:
        try:
            cutoff = datetime.strptime(args.start, "%Y-%m-%d").date()
        except ValueError:
            print(f"! bad --start date '{args.start}' (want YYYY-MM-DD)")
            return 2

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = Path(args.manifest) if args.manifest else out_dir / "manifest.json"

    manifest = load_manifest(manifest_path)
    known_posts = manifest["posts"]

    # Names already in use, so date-based names never clobber each other.
    used_names = {p.name for p in out_dir.glob("*.pdf")}
    used_names.update(v.get("filename") for v in known_posts.values() if v.get("filename"))

    session = make_session()
    new_count = 0
    checked_posts = 0

    print(f"Scanning {CATEGORY_URL}")
    for page_url in listing_pages(args.all):
        try:
            resp = get(session, page_url)
        except requests.RequestException as e:
            print(f"! could not fetch listing page {page_url}: {e}")
            break
        time.sleep(POLITE_DELAY)

        post_urls = find_post_links(resp.text)
        if not post_urls:
            # No posts on this page -> we've gone past the last page.
            print(f"  (no posts on {page_url}; stopping)")
            break

        print(f"  page: {page_url}  ({len(post_urls)} posts)")

        page_had_new = False
        past_cutoff = False
        for post_url in post_urls:
            if cutoff:
                post_date_str = parse_report_date(post_url)
                if post_date_str:
                    post_date = datetime.strptime(post_date_str, "%Y-%m-%d").date()
                    if post_date < cutoff:
                        print(f"  (reached post dated {post_date_str}, before --start {cutoff}; stopping)")
                        past_cutoff = True
                        break
            if post_url in known_posts:
                continue  # already downloaded in a previous run
            page_had_new = True
            checked_posts += 1

            try:
                post_resp = get(session, post_url)
            except requests.RequestException as e:
                print(f"    ! skipping {post_url}: {e}")
                continue
            time.sleep(POLITE_DELAY)

            pdf_url = find_pdf_url(post_resp.text)
            if not pdf_url:
                print(f"    ? no PDF found on {post_url}")
                continue

            report_date = parse_report_date(post_url, pdf_url)
            report_number = parse_report_number(post_url)
            filename = build_filename(post_url, pdf_url, used_names)
            dest = out_dir / filename

            if args.dry_run:
                print(f"    + NEW  {filename}  <-  {pdf_url}")
                new_count += 1
                continue

            try:
                pdf_resp = get(session, pdf_url)
            except requests.RequestException as e:
                print(f"    ! failed to download {pdf_url}: {e}")
                # This name won't be used after all; free it for reuse.
                used_names.discard(filename)
                continue
            time.sleep(POLITE_DELAY)

            dest.write_bytes(pdf_resp.content)
            print(f"    + downloaded {filename} ({len(pdf_resp.content):,} bytes)")

            known_posts[post_url] = {
                "pdf_url": pdf_url,
                "filename": filename,
                "report_date": report_date,
                "report_number": report_number,
                "downloaded_at": datetime.now(timezone.utc).isoformat(),
            }
            save_manifest(manifest_path, manifest)  # save after each success
            new_count += 1

        if past_cutoff:
            break
        # Incremental stop: once we reach a page with nothing new, later pages
        # (older reports) are already archived, so there's no need to continue.
        if not args.all and not page_had_new:
            print("  (page already fully archived; stopping incremental crawl)")
            break

    print()
    if args.dry_run:
        print(f"Done (dry run). {new_count} new report(s) would be downloaded.")
    else:
        print(f"Done. {new_count} new report(s) downloaded. "
              f"Archive now holds {len(known_posts)} report(s) in {out_dir}/")

    return 0


if __name__ == "__main__":
    sys.exit(main())