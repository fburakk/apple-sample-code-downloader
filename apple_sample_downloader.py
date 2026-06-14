#!/usr/bin/env python3
"""Apple Sample Code Downloader.

Mirror Apple's entire Sample Code Library to your machine by talking to the same
(undocumented) DocC JSON API that powers https://developer.apple.com/documentation/SampleCode

It does NOT redistribute any code: every archive is fetched straight from Apple's
own servers (docs-assets.developer.apple.com) and verified against the SHA-512
checksum Apple publishes for it.

Commands
--------
  build-manifest   Crawl Apple's API and write manifest.json (the list of samples).
  list             Print frameworks and sample counts from the manifest.
  index            Write a human-readable INDEX.md catalog.
  download         Download (and extract) samples. Resumable.

Examples
--------
  python apple_sample_downloader.py list
  python apple_sample_downloader.py download                       # everything (~30 GB)
  python apple_sample_downloader.py download --framework Metal SwiftUI
  python apple_sample_downloader.py download --out ./samples --workers 8 --keep-zip

Requires only the Python 3.8+ standard library.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import shutil
import sys
import threading
import time
import urllib.request
import zipfile
from collections import defaultdict
from pathlib import Path

API_ROOT = "https://developer.apple.com/tutorials/data/"
USER_AGENT = "Mozilla/5.0 (apple-sample-downloader)"

# The Sample Code Library page plus the per-year "what's new" pages. The library
# already spans every year; the year pages are included only to catch stragglers.
SOURCE_PAGES = ["documentation/samplecode.json"] + [
    f"documentation/updates/wwdc{year}.json" for year in range(2020, 2027)
]

HERE = Path(__file__).resolve().parent
DEFAULT_MANIFEST = HERE / "manifest.json"
DEFAULT_INDEX = HERE / "INDEX.md"


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #
def fetch_json(url: str, timeout: int = 60) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def download_file(url: str, dest: Path, timeout: int = 180) -> int:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as fh:
        shutil.copyfileobj(resp, fh, length=1 << 20)
    return dest.stat().st_size


def sha512_of(path: Path) -> str:
    digest = hashlib.sha512()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --------------------------------------------------------------------------- #
# Manifest
# --------------------------------------------------------------------------- #
def build_manifest(manifest_path: Path, workers: int = 16) -> list[dict]:
    """Crawl Apple's API and resolve every sample's downloadable .zip URL."""
    pages: dict[str, str] = {}  # doc path -> title
    for page in SOURCE_PAGES:
        try:
            data = fetch_json(API_ROOT + page)
        except Exception as exc:  # noqa: BLE001 - a missing year page is fine
            print(f"  skip {page}: {exc}", file=sys.stderr)
            continue
        for ref in data.get("references", {}).values():
            if ref.get("role") == "sampleCode" and ref.get("url"):
                pages[ref["url"]] = ref.get("title", "")
    print(f"Collected {len(pages)} sample pages. Resolving download URLs…", file=sys.stderr)

    def resolve(item: tuple[str, str]) -> dict:
        path, title = item
        parts = [p for p in path.split("/") if p]
        framework = parts[1] if len(parts) > 1 else "misc"
        slug = parts[-1] if parts else "sample"
        record = {"path": path, "title": title, "framework": framework, "slug": slug, "zip": None}
        try:
            doc = fetch_json(API_ROOT + path.lstrip("/") + ".json")
        except Exception as exc:  # noqa: BLE001
            record["error"] = str(exc)
            return record
        for ref in doc.get("references", {}).values():
            if ref.get("type") == "download" and str(ref.get("url", "")).endswith(".zip"):
                record["zip"] = ref["url"]
                record["checksum"] = ref.get("checksum", "")
                break
        return record

    results: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for i, rec in enumerate(pool.map(resolve, pages.items()), 1):
            results.append(rec)
            if i % 100 == 0:
                print(f"  …{i}/{len(pages)}", file=sys.stderr)

    results.sort(key=lambda r: (r["framework"].lower(), r["slug"]))
    manifest_path.write_text(json.dumps(results, indent=2))
    with_zip = sum(1 for r in results if r.get("zip"))
    print(f"Wrote {manifest_path} — {with_zip}/{len(results)} samples with a downloadable zip.")
    return results


def load_manifest(manifest_path: Path, allow_build: bool = True) -> list[dict]:
    if manifest_path.exists():
        return json.loads(manifest_path.read_text())
    if not allow_build:
        sys.exit(f"Manifest not found: {manifest_path} (run `build-manifest` first).")
    print("No manifest found — building one from Apple's API…", file=sys.stderr)
    return build_manifest(manifest_path)


def filter_manifest(manifest: list[dict], frameworks: list[str] | None) -> list[dict]:
    items = [r for r in manifest if r.get("zip")]
    if frameworks:
        wanted = {f.lower() for f in frameworks}
        items = [r for r in items if r.get("framework", "").lower() in wanted]
    return items


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_list(args) -> None:
    manifest = load_manifest(Path(args.manifest))
    counts: dict[str, int] = defaultdict(int)
    for rec in manifest:
        if rec.get("zip"):
            counts[rec["framework"]] += 1
    total = sum(counts.values())
    for fw, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower())):
        print(f"{n:>4}  {fw}")
    print(f"\n{total} samples across {len(counts)} frameworks.")


def cmd_index(args) -> None:
    manifest = load_manifest(Path(args.manifest))
    by_fw: dict[str, list[dict]] = defaultdict(list)
    for rec in manifest:
        if rec.get("zip"):
            by_fw[rec["framework"]].append(rec)
    total = sum(len(v) for v in by_fw.values())
    lines = [
        "# Apple Sample Code Library — Catalog",
        "",
        f"**{total} samples** across **{len(by_fw)} frameworks**. "
        "Source: <https://developer.apple.com/documentation/SampleCode>",
        "",
        "Each sample extracts to `samples/<Framework>/<slug>/`.",
        "",
    ]
    for fw in sorted(by_fw, key=lambda k: -len(by_fw[k])):
        items = sorted(by_fw[fw], key=lambda r: r["title"].lower())
        lines.append(f"## {fw} ({len(items)})")
        lines += [f"- **{r['title']}** — `{fw}/{r['slug']}/`" for r in items]
        lines.append("")
    out = Path(args.out)
    out.write_text("\n".join(lines))
    print(f"Wrote {out} — {total} samples, {len(by_fw)} frameworks.")


def cmd_build_manifest(args) -> None:
    build_manifest(Path(args.manifest), workers=args.workers)


def cmd_download(args) -> None:
    manifest = load_manifest(Path(args.manifest))
    items = filter_manifest(manifest, args.framework)
    if not items:
        sys.exit("Nothing to download (check --framework names against `list`).")

    out_root = Path(args.out)
    tmp_dir = out_root / ".tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    total = len(items)
    counters = {"done": 0, "skip": 0, "fail": 0, "bytes": 0}
    lock = threading.Lock()
    failures_path = out_root / "failures.log"

    def worker(item: dict) -> str:
        fw, slug = item["framework"], item["slug"]
        dest = out_root / fw / slug
        marker = dest / ".complete"
        if marker.exists():
            with lock:
                counters["skip"] += 1
            return "skip"

        tmp_zip = tmp_dir / f"{fw}__{slug}.zip"
        last_err = None
        for attempt in range(1, args.retries + 1):
            try:
                size = download_file(item["zip"], tmp_zip)
                checksum = item.get("checksum", "")
                if checksum and not args.no_verify:
                    if sha512_of(tmp_zip) != checksum:
                        last_err = f"checksum mismatch (attempt {attempt})"
                        time.sleep(2 * attempt)
                        continue
                if args.no_extract:
                    target = out_root / fw / f"{slug}.zip"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(tmp_zip), target)
                else:
                    if dest.exists():
                        shutil.rmtree(dest)
                    dest.mkdir(parents=True, exist_ok=True)
                    with zipfile.ZipFile(tmp_zip) as zf:
                        zf.extractall(dest)
                    macosx = dest / "__MACOSX"
                    if macosx.is_dir():
                        shutil.rmtree(macosx, ignore_errors=True)
                    if args.keep_zip:
                        shutil.move(str(tmp_zip), dest / f"{slug}.zip")
                    else:
                        tmp_zip.unlink(missing_ok=True)
                    marker.write_text(item["zip"])
                with lock:
                    counters["done"] += 1
                    counters["bytes"] += size
                    n = counters["done"] + counters["skip"] + counters["fail"]
                print(f"[{n}/{total}] OK   {fw}/{slug} ({size / 1e6:.1f} MB)", flush=True)
                return "done"
            except Exception as exc:  # noqa: BLE001
                last_err = f"{type(exc).__name__}: {exc}"
                tmp_zip.unlink(missing_ok=True)
                time.sleep(2 * attempt)

        with lock:
            counters["fail"] += 1
            n = counters["done"] + counters["skip"] + counters["fail"]
        print(f"[{n}/{total}] FAIL {fw}/{slug} :: {last_err}", flush=True)
        with open(failures_path, "a") as fh:
            fh.write(f"{item['path']}\t{item['zip']}\t{last_err}\n")
        return "fail"

    label = ", ".join(args.framework) if args.framework else "all frameworks"
    print(f"Downloading {total} samples ({label}) into {out_root}/ "
          f"with {args.workers} workers…", flush=True)
    start = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(worker, items))
    shutil.rmtree(tmp_dir, ignore_errors=True)

    mins = (time.time() - start) / 60
    print(f"\nDone in {mins:.1f} min  |  ok={counters['done']} "
          f"skip={counters['skip']} fail={counters['fail']}  |  "
          f"{counters['bytes'] / 1e9:.2f} GB")
    if counters["fail"]:
        print(f"Failures logged to {failures_path}. Re-run to retry only those "
              "(completed samples are skipped).")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="apple_sample_downloader.py",
        description="Download Apple's Sample Code Library from developer.apple.com.",
    )
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST),
                        help="Path to manifest.json (default: alongside this script).")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("build-manifest", help="Crawl Apple's API and write manifest.json.")
    p.add_argument("--workers", type=int, default=16)
    p.set_defaults(func=cmd_build_manifest)

    p = sub.add_parser("list", help="List frameworks and sample counts.")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("index", help="Write a human-readable INDEX.md catalog.")
    p.add_argument("--out", default=str(DEFAULT_INDEX))
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("download", help="Download (and extract) samples. Resumable.")
    p.add_argument("--out", default="samples", help="Output directory (default: ./samples).")
    p.add_argument("--framework", nargs="+", metavar="NAME",
                   help="Only these frameworks (e.g. --framework Metal SwiftUI).")
    p.add_argument("--workers", type=int, default=8, help="Parallel downloads (default: 8).")
    p.add_argument("--retries", type=int, default=4, help="Retries per sample (default: 4).")
    p.add_argument("--keep-zip", action="store_true", help="Keep the .zip after extracting.")
    p.add_argument("--no-extract", action="store_true", help="Save .zip files without extracting.")
    p.add_argument("--no-verify", action="store_true", help="Skip SHA-512 checksum verification.")
    p.set_defaults(func=cmd_download)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nInterrupted. Re-run the same command to resume.")
