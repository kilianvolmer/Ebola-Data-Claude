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
import csv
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
# DD-MM-YYYY (and variants with _ or . as separator) as in post slugs / PDF filenames.
DATE_RE = re.compile(r'(\d{1,2})[-_.](\d{1,2})[-_.](20\d{2})')
# 8-digit DDMMYYYY with no separator (e.g. 26052026 in PDF filenames).
DATE_RE_8 = re.compile(r'(?<!\d)(\d{2})(\d{2})(20\d{2})(?!\d)')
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
    """Return the report date as 'YYYY-MM-DD' from the first source that contains
    a recognisable date. Tries (in order):
      - DD-MM-YYYY, DD_MM_YYYY, DD.MM.YYYY  (separator can be -, _, or .)
      - 8-digit DDMMYYYY with no separator  (e.g. 26052026)
    Sources are typically the post URL and then the PDF URL / filename.
    """
    for src in sources:
        if not src:
            continue
        text = urllib.parse.unquote(src)
        m = DATE_RE.search(text)
        if m:
            day, month, year = m.group(1), m.group(2), m.group(3)
            try:
                return datetime(int(year), int(month), int(day)).strftime("%Y-%m-%d")
            except ValueError:
                pass
        m = DATE_RE_8.search(text)
        if m:
            day, month, year = m.group(1), m.group(2), m.group(3)
            try:
                return datetime(int(year), int(month), int(day)).strftime("%Y-%m-%d")
            except ValueError:
                pass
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


def build_filename(date, post_url, pdf_url, used_names):
    """Compose '<date>_INSP_report.pdf', disambiguating collisions.

    `date` is the authoritative YYYY-MM-DD string (from PDF text or URL parsing),
    or None to fall back to the raw PDF filename.
    `used_names` is a set of names already taken (from the manifest and disk);
    the chosen name is added to it before returning.
    """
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


MONTHS_FR = {
    "janvier": 1, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5,
    "juin": 6, "juillet": 7, "aout": 8, "septembre": 9,
    "octobre": 10, "novembre": 11, "decembre": 12,
}


def _date_from_pdf_text(pdf_path):
    """Extract 'date de rapportage' from a PDF using pypdf. Returns YYYY-MM-DD or None."""
    import unicodedata
    try:
        from pypdf import PdfReader
        reader = PdfReader(str(pdf_path))
        text = "\n".join(page.extract_text() or "" for page in reader.pages[:3])
    except Exception:
        return None
    if not text.strip():
        return None
    normal = "".join(
        c for c in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(c)
    ).lower()
    for pattern in [
        r"date\s+de\s+rapportage\s*:?\s*(\d{1,2})\s+([a-z]+)\s+(20\s*\d{2})",
        r"cumul\s+au\s*:?\s*(\d{1,2})\s+([a-z]+)\s+(20\s*\d{2})",
    ]:
        m = re.search(pattern, normal)
        if not m:
            continue
        day = int(m.group(1))
        month = MONTHS_FR.get(m.group(2))
        year = int(m.group(3).replace(" ", ""))
        if month:
            try:
                return datetime(year, month, day).strftime("%Y-%m-%d")
            except ValueError:
                continue
    return None


def fix_names(out_dir, manifest_path, dry_run, processed_dir=None):
    """Rename PDFs stored under non-standard filenames to YYYY-MM-DD_INSP_report.pdf.

    For entries that have report_date in the manifest, that date is used directly.
    For entries missing report_date, the date is extracted from the PDF text via
    pypdf and written back to the manifest so future runs are fast.
    Entries for which no date can be determined at all are skipped.
    """
    manifest = load_manifest(manifest_path)
    known_posts = manifest["posts"]

    # Collect all names currently claimed so we can avoid collisions.
    used_names = {info["filename"] for info in known_posts.values() if info.get("filename")}

    renamed = 0
    skipped_no_date = 0
    manifest_updated = False
    for post_url, info in known_posts.items():
        report_date = info.get("report_date")
        old_filename = info.get("filename")
        if not old_filename:
            continue

        # Try to derive a date for entries that are still undated.
        if not report_date:
            old_path = out_dir / old_filename
            if old_path.exists():
                report_date = _date_from_pdf_text(old_path)
            if not report_date:
                skipped_no_date += 1
                continue
            print(f"  extracted date from PDF: {old_filename}  →  {report_date}")
            if not dry_run:
                info["report_date"] = report_date
                manifest_updated = True

        # Already follows the convention: starts with YYYY-MM-DD.
        # Still cross-check the prefix date against the PDF's own 'date de rapportage'
        # — filenames derived from post URLs can encode the publication date instead.
        if re.match(r'\d{4}-\d{2}-\d{2}', old_filename):
            old_path = out_dir / old_filename
            if old_path.exists():
                pdf_date = _date_from_pdf_text(old_path)
                if pdf_date and pdf_date != report_date:
                    print(f"  date mismatch: {old_filename}  "
                          f"(manifest={report_date}, pdf={pdf_date})  → correcting")
                    report_date = pdf_date
                    if not dry_run:
                        info["report_date"] = report_date
                        manifest_updated = True
                    # Fall through to rename with the correct date.
                else:
                    continue  # Date is correct; nothing to do.
            else:
                continue  # File not on disk; leave it alone.

        # Build a new canonical name from the date.
        used_names.discard(old_filename)
        candidate = f"{report_date}_INSP_report.pdf"
        if candidate in used_names:
            report_number = info.get("report_number")
            candidate = (
                f"{report_date}_n{report_number}_INSP_report.pdf"
                if report_number
                else f"{report_date}_INSP_report.pdf"
            )
        base = candidate[:-4]
        i = 2
        while candidate in used_names:
            candidate = f"{base}_{i}.pdf"
            i += 1
        used_names.add(candidate)

        old_path = out_dir / old_filename
        print(f"  {'would rename' if dry_run else 'renaming'}: {old_filename}  →  {candidate}")
        if not dry_run:
            if old_path.exists():
                old_path.rename(out_dir / candidate)
            else:
                print(f"    ! file not on disk; manifest updated anyway")
            info["filename"] = candidate
            manifest_updated = True
        renamed += 1

    if not dry_run and manifest_updated:
        save_manifest(manifest_path, manifest)

    print(f"\n{'Would rename' if dry_run else 'Renamed'} {renamed} file(s).", end="")
    if skipped_no_date:
        print(
            f"  {skipped_no_date} entry/entries skipped (date could not be determined).",
            end="",
        )
    print()
    print("\nChecking for duplicate report dates...")
    dedup_reports(out_dir, manifest_path, dry_run, processed_dir=processed_dir)


def _report_sort_key(post_url, info):
    """Comparison key for ranking reports for the same date — higher = keep.

    Prefers the highest report number. Falls back to a sequence number extracted
    from the post URL slug (handles both sitrep-n058 and sitrep-mve-n-005 styles),
    then to the download timestamp as a last resort.
    """
    num = info.get("report_number")
    if num:
        try:
            return (2, int(num), "")
        except (TypeError, ValueError):
            pass
    m = re.search(r"/sitrep(?:-\w+)*-n[°o]?-?0*(\d+)", post_url, re.IGNORECASE)
    if m:
        return (1, int(m.group(1)), "")
    return (0, 0, info.get("downloaded_at", ""))


_OUTDATED_LOG_FIELDS = [
    "moved_at", "filename", "report_date", "report_number",
    "post_url", "superseded_by_filename",
]


def _append_outdated_log(processed_dir, filename, post_url, info, keep_info):
    """Append one row to data/processed/outdated_INSP_reports.csv."""
    processed_dir.mkdir(parents=True, exist_ok=True)
    log_path = processed_dir / "outdated_INSP_reports.csv"
    write_header = not log_path.exists() or log_path.stat().st_size == 0
    with log_path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=_OUTDATED_LOG_FIELDS)
        if write_header:
            writer.writeheader()
        writer.writerow({
            "moved_at": datetime.now(timezone.utc).isoformat(),
            "filename": filename,
            "report_date": info.get("report_date", ""),
            "report_number": info.get("report_number", ""),
            "post_url": post_url,
            "superseded_by_filename": keep_info.get("filename", ""),
        })


def dedup_reports(out_dir, manifest_path, dry_run, processed_dir=None):
    """Move superseded reports for the same date to outdated_reports/.

    When the manifest holds multiple entries with the same report_date, the one
    with the highest report number is kept in 'posts'; the rest are moved to
    <out_dir>/outdated_reports/ and recorded under 'outdated_posts' in the
    manifest so history is preserved but the gap-filling pipeline ignores them.
    If processed_dir is given, appends each moved report to
    processed_dir/outdated_INSP_reports.csv.
    """
    from collections import defaultdict

    manifest = load_manifest(manifest_path)
    known_posts = manifest["posts"]

    by_date = defaultdict(list)
    for url, info in known_posts.items():
        if info.get("report_date"):
            by_date[info["report_date"]].append((url, info))

    duplicates = {d: e for d, e in by_date.items() if len(e) > 1}
    if not duplicates:
        print("  No duplicate report dates found.")
        return

    outdated_dir = out_dir / "outdated_reports"
    to_remove = []
    manifest_changed = False

    for date in sorted(duplicates):
        entries = sorted(duplicates[date], key=lambda e: _report_sort_key(*e), reverse=True)
        keep_url, keep_info = entries[0]
        keep_num = keep_info.get("report_number") or "?"
        print(f"\n  {date}: keeping N{keep_num} ({keep_info.get('filename', '?')})")

        for url, info in entries[1:]:
            filename = info.get("filename", "")
            dest_name = Path(filename).name if filename else ""
            print(f"    {'would move' if dry_run else 'moving'}: {filename}  →  outdated_reports/{dest_name}")
            if not dry_run:
                if not outdated_dir.exists():
                    outdated_dir.mkdir(parents=True)
                if filename:
                    src = out_dir / filename
                    dst = outdated_dir / dest_name
                    if src.exists():
                        src.rename(dst)
                info["filename"] = str(Path("outdated_reports") / dest_name) if dest_name else filename
                manifest.setdefault("outdated_posts", {})[url] = info
                to_remove.append(url)
                manifest_changed = True
                if processed_dir is not None:
                    _append_outdated_log(processed_dir, dest_name, url, info, keep_info)

    for url in to_remove:
        del known_posts[url]

    if not dry_run and manifest_changed:
        save_manifest(manifest_path, manifest)

    would_move = sum(len(e) - 1 for e in duplicates.values())
    moved = len(to_remove)
    count = would_move if dry_run else moved
    print(
        f"\n{'Would move' if dry_run else 'Moved'} {count} outdated report(s)"
        + (f" to {outdated_dir}." if not dry_run else ".")
    )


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
    ap.add_argument("--fix-names", action="store_true",
                    help="Rename PDFs stored under non-standard filenames to "
                         "YYYY-MM-DD_INSP_report.pdf using dates from the manifest, "
                         "then exit (does not download anything).")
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
    processed_dir = out_dir.parent.parent / "processed"

    if args.fix_names:
        fix_names(out_dir, manifest_path, args.dry_run, processed_dir=processed_dir)
        return 0

    manifest = load_manifest(manifest_path)
    known_posts = manifest["posts"]
    outdated_posts = manifest.get("outdated_posts", {})

    # Names already in use, so date-based names never clobber each other.
    used_names = {p.name for p in out_dir.glob("*.pdf")}
    used_names.update(v.get("filename") for v in known_posts.values() if v.get("filename"))

    session = make_session()
    new_count = 0
    checked_posts = 0
    undated_new = []  # (post_url, filename) for any new download with no parseable date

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
            if post_url in known_posts or post_url in outdated_posts:
                continue  # already downloaded in a previous run (possibly superseded)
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

            report_number = parse_report_number(post_url)

            if args.dry_run:
                # Can't read the PDF without downloading; best-effort from URL/filename.
                dry_date = parse_report_date(post_url, pdf_url)
                dry_filename = build_filename(dry_date, post_url, pdf_url, used_names)
                print(f"    + NEW  {dry_filename}  <-  {pdf_url}")
                new_count += 1
                continue

            # Download to the raw PDF name first; we'll rename once we know the date.
            raw_name = safe_filename(pdf_url)
            tmp_dest = out_dir / raw_name
            # Avoid clobbering a file that belongs to a different manifest entry.
            if raw_name in used_names:
                tmp_dest = out_dir / f"_tmp_{raw_name}"

            try:
                pdf_resp = get(session, pdf_url)
            except requests.RequestException as e:
                print(f"    ! failed to download {pdf_url}: {e}")
                continue
            time.sleep(POLITE_DELAY)

            tmp_dest.write_bytes(pdf_resp.content)

            # Authoritative date: PDF text first, URL/filename as fallback.
            report_date = _date_from_pdf_text(tmp_dest) or parse_report_date(post_url, pdf_url)

            filename = build_filename(report_date, post_url, pdf_url, used_names)
            dest = out_dir / filename
            if tmp_dest != dest:
                tmp_dest.rename(dest)

            print(f"    + downloaded {filename} ({len(pdf_resp.content):,} bytes)")

            if not report_date:
                print(f"    ! WARNING: no date found for {post_url} — stored as {filename}",
                      file=sys.stderr)
                undated_new.append((post_url, filename))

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

    print("\nChecking for duplicate report dates...")
    dedup_reports(out_dir, manifest_path, args.dry_run, processed_dir=processed_dir)

    if undated_new:
        print("\nERROR: the following newly-downloaded report(s) have no parseable date.",
              file=sys.stderr)
        print("Run `python scripts/collect_INSP_reports.py --fix-names` to repair them.",
              file=sys.stderr)
        for url, fname in undated_new:
            print(f"  {fname}  ({url})", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())