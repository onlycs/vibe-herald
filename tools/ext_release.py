#!/usr/bin/env python3
"""Release helper for the canvas-bridge extension (browser/canvas-bridge/).

The extension is signed by Mozilla as an *unlisted* add-on (never listed or
published on addons.mozilla.org) and distributed from this repository's GitHub
releases, which it updates itself from. CI (.github/workflows/canvas-bridge.yml)
uses this to

  version  the version for one CI run
  stage    copy the source (without tests) and stamp the version into its
           manifest
  updates  write updates.json, Firefox's update manifest, for one release

AMO signs each version once and only a version above the previous ones, so
every submission needs a new, higher version, re-runs included. The version is
1.<commits on main>.<workflow run number>, plus .<attempt> for a re-run: the
commit count never falls (main is merged and fast-forwarded, never rewritten)
and the run number rises with every run, so each run's version is above every
earlier run's. The gecko id in manifest.json must never change: Firefox
matches updates on it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import shutil
import sys

REPO = "onlycs/vibe-herald"
GECKO_ID = "canvas-bridge@vibe-herald.onlycs"
UPDATE_URL = f"https://github.com/{REPO}/releases/latest/download/updates.json"
STABLE_NAME = "canvas-bridge.xpi"


def version_for(commit_count: int, run_number: int, attempt: int = 1) -> str:
    if commit_count < 1 or run_number < 1 or attempt < 1:
        raise ValueError("commit count, run number and attempt must be positive")
    return f"1.{commit_count}.{run_number}" + (f".{attempt}" if attempt > 1 else "")


def unsigned_tag_for(version: str) -> str:
    return f"canvas-bridge-v{version}-unsigned"


def unsigned_name(version: str) -> str:
    return f"canvas-bridge-{version}-unsigned.xpi"


def tag_for(version: str) -> str:
    return f"canvas-bridge-v{version}"


def xpi_name(version: str) -> str:
    return f"canvas-bridge-{version}.xpi"


def release_url(version: str, asset: str) -> str:
    return f"https://github.com/{REPO}/releases/download/{tag_for(version)}/{asset}"


def stage(src: pathlib.Path, dest: pathlib.Path, version: str) -> dict:
    """Copy the extension to `dest` without its tests, with `version` in the
    manifest. Refuses a manifest whose id or update_url drifted."""
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src, dest, ignore=shutil.ignore_patterns("test", "*.md", ".*"))
    path = dest / "manifest.json"
    manifest = json.loads(path.read_text())
    gecko = manifest["browser_specific_settings"]["gecko"]
    if gecko.get("id") != GECKO_ID:
        raise SystemExit(f"gecko id is {gecko.get('id')!r}; it must stay {GECKO_ID!r} forever")
    if gecko.get("update_url") != UPDATE_URL:
        raise SystemExit(f"update_url is {gecko.get('update_url')!r}; expected {UPDATE_URL!r}")
    manifest["version"] = version
    path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    return manifest


def updates(version: str, xpi: pathlib.Path, min_version: str) -> dict:
    """Firefox's update manifest: one entry, this release's versioned .xpi."""
    digest = hashlib.sha256(xpi.read_bytes()).hexdigest()
    return {"addons": {GECKO_ID: {"updates": [{
        "version": version,
        "update_link": release_url(version, xpi_name(version)),
        "update_hash": f"sha256:{digest}",
        "applications": {"gecko": {"strict_min_version": min_version}},
    }]}}}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("version", help="print the version for a CI run")
    v.add_argument("commits", type=int, help="commits on main (git rev-list --count HEAD)")
    v.add_argument("run_number", type=int, help="GITHUB_RUN_NUMBER")
    v.add_argument("attempt", type=int, nargs="?", default=1, help="GITHUB_RUN_ATTEMPT")
    s = sub.add_parser("stage", help="copy the source with the version stamped in")
    s.add_argument("src", type=pathlib.Path)
    s.add_argument("dest", type=pathlib.Path)
    s.add_argument("version")
    u = sub.add_parser("updates", help="write updates.json for a built .xpi")
    u.add_argument("version")
    u.add_argument("xpi", type=pathlib.Path)
    u.add_argument("manifest", type=pathlib.Path, help="the staged manifest.json (for strict_min_version)")
    u.add_argument("out", type=pathlib.Path)
    args = ap.parse_args(argv)
    if args.cmd == "version":
        print(version_for(args.commits, args.run_number, args.attempt))
    elif args.cmd == "stage":
        stage(args.src, args.dest, args.version)
        print(args.dest)
    else:
        manifest = json.loads(args.manifest.read_text())
        if manifest.get("version") != args.version:
            raise SystemExit(f"the staged manifest says {manifest.get('version')}, not {args.version}")
        floor = manifest["browser_specific_settings"]["gecko"].get("strict_min_version", "140.0")
        args.out.write_text(json.dumps(updates(args.version, args.xpi, floor), indent=2) + "\n")
        print(args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
