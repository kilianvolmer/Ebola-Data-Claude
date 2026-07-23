#!/usr/bin/env python3
"""
Download and refresh BDBV2026 mobility data from GitHub.

By default this mirrors the mobility folders listed in the upstream README:

  * data/osrm
  * data/cross-border-movements
  * data/IDP
  * data/flowminder
  * data/flowminder_short_trips

Files are cached under data/raw/bdbv2026_mobility_data/ while preserving their
upstream paths. A manifest records GitHub blob SHAs so unchanged files are not
downloaded again unless --force is supplied.

Usage:
    python3 scripts/collect_mobility_data.py download
    python3 scripts/collect_mobility_data.py check
    python3 scripts/collect_mobility_data.py check --dry-run
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests


DEFAULT_REPO = "INRB-UMIE/BDBV2026-Data"
DEFAULT_REF = "main"
DEFAULT_MOBILITY_FOLDERS = (
    "data/osrm",
    "data/cross-border-movements",
    "data/IDP",
    "data/flowminder",
    "data/flowminder_short_trips",
)
DEFAULT_OUT_DIR = Path("data/raw/bdbv2026_mobility_data")
DEFAULT_METADATA = DEFAULT_OUT_DIR / "manifest.json"
REQUEST_TIMEOUT = 90
USER_AGENT = "gather-Ebola-reports mobility data downloader/1.0"


@dataclass(frozen=True)
class GitHubFile:
    path: str
    sha: str
    size: int | None
    raw_url: str


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github+json,application/octet-stream,*/*",
        }
    )
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        session.headers["Authorization"] = f"Bearer {token}"
    return session


def load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Could not parse {path}: {exc}") from exc


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        handle.write(data)
        tmp_path = Path(handle.name)
    tmp_path.replace(path)


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def save_json(path: Path, data: dict) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def request_json(session: requests.Session, url: str) -> dict:
    response = session.get(url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return response.json()


def request_bytes(session: requests.Session, url: str) -> bytes:
    response = session.get(url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return response.content


def normalise_folder(folder: str) -> str:
    return folder.strip().strip("/")


def normalise_folders(folders: list[str] | None) -> list[str]:
    selected = folders or list(DEFAULT_MOBILITY_FOLDERS)
    return [normalise_folder(folder) for folder in selected if normalise_folder(folder)]


def path_is_under_folder(path: str, folder: str) -> bool:
    return path == folder or path.startswith(f"{folder}/")


def raw_url_for_path(repo: str, ref: str, path: str) -> str:
    return (
        f"https://raw.githubusercontent.com/{repo}/"
        f"{quote(ref, safe='')}/{quote(path, safe='/')}"
    )


def tree_api_url(repo: str, ref: str) -> str:
    return f"https://api.github.com/repos/{repo}/git/trees/{quote(ref, safe='')}?recursive=1"


def source_url(repo: str, ref: str) -> str:
    return f"https://github.com/{repo}/tree/{quote(ref, safe='')}"


def discover_files(
    session: requests.Session,
    repo: str,
    ref: str,
    folders: list[str],
) -> list[GitHubFile]:
    payload = request_json(session, tree_api_url(repo, ref))
    if payload.get("truncated"):
        raise RuntimeError(
            "GitHub returned a truncated repository tree; use narrower --folder "
            "values before downloading."
        )

    files: list[GitHubFile] = []
    for item in payload.get("tree", []):
        path = item.get("path", "")
        if item.get("type") != "blob":
            continue
        if not any(path_is_under_folder(path, folder) for folder in folders):
            continue
        files.append(
            GitHubFile(
                path=path,
                sha=item.get("sha", ""),
                size=item.get("size"),
                raw_url=raw_url_for_path(repo, ref, path),
            )
        )
    return sorted(files, key=lambda item: item.path)


def snapshot_for_files(files: list[GitHubFile]) -> dict:
    entries = [
        {"path": item.path, "sha": item.sha, "size": item.size}
        for item in sorted(files, key=lambda file_item: file_item.path)
    ]
    digest = hashlib.sha256(
        json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "hash": digest,
        "file_count": len(entries),
        "total_size": sum(item["size"] or 0 for item in entries),
    }


def local_path_for(out_dir: Path, source_path: str) -> Path:
    return out_dir / source_path


def should_download(
    source: GitHubFile,
    previous_files: dict,
    local_path: Path,
    force: bool,
) -> bool:
    previous = previous_files.get(source.path, {})
    return (
        force
        or not local_path.exists()
        or previous.get("sha") != source.sha
        or previous.get("size") != source.size
    )


def build_manifest(
    repo: str,
    ref: str,
    folders: list[str],
    out_dir: Path,
    files: list[GitHubFile],
    previous_files: dict,
    downloaded: set[str],
) -> dict:
    checked_at = utc_now()
    manifest_files = {}
    for source in files:
        previous = previous_files.get(source.path, {})
        downloaded_at = checked_at if source.path in downloaded else previous.get("downloaded_at")
        manifest_files[source.path] = {
            "sha": source.sha,
            "size": source.size,
            "raw_url": source.raw_url,
            "local_path": str(local_path_for(out_dir, source.path)),
            "downloaded_at": downloaded_at,
            "downloaded_this_run": source.path in downloaded,
        }

    return {
        "repo": repo,
        "ref": ref,
        "source_url": source_url(repo, ref),
        "folders": folders,
        "checked_at": checked_at,
        "out_dir": str(out_dir),
        "snapshot": snapshot_for_files(files),
        "files": manifest_files,
    }


def download_mobility_data(
    args: argparse.Namespace,
    session: requests.Session | None = None,
    files: list[GitHubFile] | None = None,
    folders: list[str] | None = None,
    previous_manifest: dict | None = None,
) -> int:
    out_dir = Path(args.out_dir)
    metadata_path = Path(args.metadata)
    selected_folders = folders or normalise_folders(args.folders)
    active_session = session or make_session()
    selected_files = files or discover_files(
        session=active_session,
        repo=args.repo,
        ref=args.ref,
        folders=selected_folders,
    )
    if not selected_files:
        raise RuntimeError(
            f"No files found under selected folders: {', '.join(selected_folders)}"
        )

    manifest = previous_manifest
    if manifest is None:
        manifest = load_json(metadata_path, default={})
    previous_files = manifest.get("files", {})
    to_download = [
        source
        for source in selected_files
        if should_download(
            source=source,
            previous_files=previous_files,
            local_path=local_path_for(out_dir, source.path),
            force=args.force,
        )
    ]

    print(f"Discovered {len(selected_files)} mobility file(s) in {args.repo}@{args.ref}.")
    if args.dry_run:
        print(f"Would download {len(to_download)} changed or missing file(s).")
        for source in to_download:
            print(f"  {source.path}")
        return 0

    downloaded: set[str] = set()
    for index, source in enumerate(to_download, start=1):
        destination = local_path_for(out_dir, source.path)
        print(f"[{index}/{len(to_download)}] downloading {source.path}")
        data = request_bytes(active_session, source.raw_url)
        atomic_write_bytes(destination, data)
        downloaded.add(source.path)

    updated_manifest = build_manifest(
        repo=args.repo,
        ref=args.ref,
        folders=selected_folders,
        out_dir=out_dir,
        files=selected_files,
        previous_files=previous_files,
        downloaded=downloaded,
    )
    save_json(metadata_path, updated_manifest)

    print(
        "Done: "
        f"{len(downloaded)} downloaded, {len(selected_files) - len(downloaded)} unchanged. "
        f"Manifest: {metadata_path}"
    )
    return 0


def missing_local_files(files: list[GitHubFile], out_dir: Path) -> list[str]:
    missing: list[str] = []
    for source in files:
        if not (out_dir / source.path).exists():
            missing.append(source.path)
    return missing


def check_mobility_updates(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    metadata_path = Path(args.metadata)
    folders = normalise_folders(args.folders)

    session = make_session()
    files = discover_files(
        session=session,
        repo=args.repo,
        ref=args.ref,
        folders=folders,
    )
    if not files:
        raise RuntimeError(f"No files found under selected folders: {', '.join(folders)}")

    current_snapshot = snapshot_for_files(files)
    previous_manifest = load_json(metadata_path, default={})
    previous_snapshot = previous_manifest.get("snapshot", {})
    missing_files = [] if args.skip_local_file_check else missing_local_files(files, out_dir)

    snapshot_changed = previous_snapshot.get("hash") != current_snapshot["hash"]
    needs_refresh = args.force or snapshot_changed or bool(missing_files)

    print(f"Checked {len(files)} mobility file(s) in {args.repo}@{args.ref}.")
    print(f"Current snapshot: {current_snapshot['hash']}")
    if previous_snapshot.get("hash"):
        print(f"Previous snapshot: {previous_snapshot['hash']}")
    else:
        print("Previous snapshot: none")

    if not needs_refresh:
        print("No upstream mobility data changes detected; local cache is complete.")
        return 0

    if args.force:
        reason = "forced refresh requested"
    elif snapshot_changed:
        reason = "upstream GitHub snapshot changed"
    else:
        reason = f"{len(missing_files)} local file(s) missing"
    print(f"Refresh needed: {reason}.")
    if missing_files:
        for path in missing_files[:20]:
            print(f"  missing: {path}")
        if len(missing_files) > 20:
            print(f"  ... and {len(missing_files) - 20} more")

    if args.dry_run:
        print("Dry run; would call internal download routine.")
        print("Equivalent command:")
        print("  python3 scripts/collect_mobility_data.py download")
        return 0

    return download_mobility_data(
        args=args,
        session=session,
        files=files,
        folders=folders,
        previous_manifest=previous_manifest,
    )


def add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", default=DEFAULT_REPO, help="GitHub owner/repo.")
    parser.add_argument(
        "--ref",
        default=DEFAULT_REF,
        help="Git ref, branch, or tag to read from the source repository.",
    )
    parser.add_argument(
        "--folder",
        action="append",
        dest="folders",
        help=(
            "Upstream folder to process. May be repeated. Defaults to the known "
            "mobility data folders."
        ),
    )
    parser.add_argument(
        "--out-dir",
        default=str(DEFAULT_OUT_DIR),
        help="Local directory where mirrored source files are stored.",
    )
    parser.add_argument(
        "--metadata",
        default=str(DEFAULT_METADATA),
        help="Manifest path recording upstream SHAs and local files.",
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download or refresh BDBV2026 mobility data from GitHub."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    download_parser = subparsers.add_parser(
        "download",
        help="Download changed or missing mobility files.",
    )
    add_common_args(download_parser)
    download_parser.add_argument(
        "--force",
        action="store_true",
        help="Download every selected file even when the manifest SHA is unchanged.",
    )
    download_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be downloaded without writing files.",
    )
    download_parser.set_defaults(func=download_mobility_data)

    check_parser = subparsers.add_parser(
        "check",
        help="Check GitHub and download only if the upstream snapshot changed.",
    )
    add_common_args(check_parser)
    check_parser.add_argument(
        "--force",
        action="store_true",
        help="Force a refresh even when the upstream snapshot is unchanged.",
    )
    check_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check and report whether a refresh would run without running it.",
    )
    check_parser.add_argument(
        "--skip-local-file-check",
        action="store_true",
        help="Only compare upstream SHAs; do not refresh for missing local files.",
    )
    check_parser.set_defaults(func=check_mobility_updates)

    return parser.parse_args()


def main() -> int:
    args = parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
