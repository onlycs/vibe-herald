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
  collect  publish signed releases for versions AMO approved after the
           pushing run stopped waiting (run every 30 minutes by CI)

AMO may take longer to approve an unlisted version than a CI job waits (a new
add-on's first versions can wait for a human). The pushing run then publishes
the unsigned build as a pre-release ("awaiting Mozilla's approval"), and
`collect` later asks AMO about it (GET .../versions/v<version>/: file.status
unreviewed | public | disabled), downloads the signed file once it is public,
publishes it as the latest release, and deletes the superseded unsigned ones.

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
import base64
import hashlib
import hmac
import json
import os
import pathlib
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

REPO = "onlycs/vibe-herald"
GECKO_ID = "canvas-bridge@vibe-herald.onlycs"
UPDATE_URL = f"https://github.com/{REPO}/releases/latest/download/updates.json"
STABLE_NAME = "canvas-bridge.xpi"
AMO_API = "https://addons.mozilla.org/api/v5/"
TAG_PREFIX = "canvas-bridge-v"
UNSIGNED_SUFFIX = "-unsigned"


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


def version_key(version: str) -> tuple[int, ...]:
    """Firefox's ordering for plain dotted versions (missing parts are 0)."""
    parts = [int(p) for p in version.split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def xpi_manifest(xpi: pathlib.Path) -> dict:
    with zipfile.ZipFile(xpi) as z:
        return json.loads(z.read("manifest.json"))


def is_mozilla_signed(xpi: pathlib.Path) -> bool:
    with zipfile.ZipFile(xpi) as z:
        return "META-INF/mozilla.rsa" in z.namelist()


def check_signed(xpi: pathlib.Path, version: str) -> None:
    """The file AMO handed back is this add-on, this version, and signed."""
    manifest = xpi_manifest(xpi)
    if not is_mozilla_signed(xpi):
        raise SystemExit(f"{xpi.name} carries no Mozilla signature (META-INF/mozilla.rsa)")
    if manifest.get("version") != version:
        raise SystemExit(f"{xpi.name} is version {manifest.get('version')}, not {version}")
    gecko = manifest.get("browser_specific_settings", {}).get("gecko", {})
    if gecko.get("id") != GECKO_ID or gecko.get("update_url") != UPDATE_URL:
        raise SystemExit(f"{xpi.name} has id {gecko.get('id')!r} and update_url {gecko.get('update_url')!r}")


# -- AMO (the signing API; unlisted, never listed) ---------------------------

def amo_jwt(key: str, secret: str, now: float | None = None) -> str:
    """The HS256 token AMO's API expects (what web-ext's JwtApiAuth makes)."""
    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()
    iat = int(now if now is not None else time.time())
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64(json.dumps({"iss": key, "jti": secrets.token_hex(16), "iat": iat, "exp": iat + 300},
                          separators=(",", ":")).encode())
    sig = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{b64(sig)}"


def _amo_request(url: str, key: str, secret: str) -> urllib.request.Request:
    return urllib.request.Request(url, headers={"Authorization": f"JWT {amo_jwt(key, secret)}",
                                                "User-Agent": "canvas-bridge-ci",
                                                "Accept": "application/json"})


def amo_version(version: str, key: str, secret: str, opener=urllib.request.urlopen) -> dict | None:
    """AMO's record of one version of this add-on, or None if it has none."""
    url = f"{AMO_API}addons/addon/{GECKO_ID}/versions/v{version}/"
    try:
        with opener(_amo_request(url, key, secret), timeout=60) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def amo_download(url: str, dest: pathlib.Path, key: str, secret: str, opener=urllib.request.urlopen) -> None:
    with opener(_amo_request(url, key, secret), timeout=300) as resp:
        dest.write_bytes(resp.read())


# -- GitHub releases (through the gh CLI) ------------------------------------

def _gh(*args: str, capture: bool = False) -> str:
    out = subprocess.run(["gh", *args], check=True, text=True,
                         stdout=subprocess.PIPE if capture else None)
    return out.stdout if capture else ""


def releases(gh=_gh) -> list[dict]:
    rows = json.loads(gh("release", "list", "--limit", "200", "--json",
                         "tagName,isPrerelease,isLatest,name", capture=True) or "[]")
    out = []
    for r in rows:
        tag = r["tagName"]
        if not tag.startswith(TAG_PREFIX):
            continue
        rest = tag[len(TAG_PREFIX):]
        unsigned = rest.endswith(UNSIGNED_SUFFIX)
        version = rest[: -len(UNSIGNED_SUFFIX)] if unsigned else rest
        try:
            version_key(version)
        except ValueError:
            continue
        # 1.0.N: the first scheme, published unsigned before signing existed.
        legacy = version.startswith("1.0.")
        out.append(dict(r, version=version, signed=not unsigned and not legacy and not r["isPrerelease"]))
    return out


def publish_signed(version: str, xpi: pathlib.Path, out: pathlib.Path, *, sha: str | None = None, gh=_gh) -> None:
    """Release canvas-bridge-v<version>, latest: the versioned file, the
    stable-name copy and updates.json. Checks the file first."""
    check_signed(xpi, version)
    out.mkdir(parents=True, exist_ok=True)
    versioned = out / xpi_name(version)
    if versioned.resolve() != xpi.resolve():
        shutil.copyfile(xpi, versioned)
    shutil.copyfile(xpi, out / STABLE_NAME)
    floor = (xpi_manifest(xpi)["browser_specific_settings"]["gecko"].get("strict_min_version") or "140.0")
    (out / "updates.json").write_text(json.dumps(updates(version, versioned, floor), indent=2) + "\n")
    gh("release", "create", tag_for(version), str(versioned), str(out / STABLE_NAME), str(out / "updates.json"),
       *(["--target", sha] if sha else []), "--latest", "--title", f"Canvas Bridge {version}",
       "--notes", "Signed by Mozilla (unlisted: not listed on addons.mozilla.org). Install: open "
                  "canvas-bridge.xpi in Firefox, Zen or LibreWolf; no about:config change needed. "
                  "Installed copies update themselves from updates.json.")


def collect(key: str, secret: str, workdir: pathlib.Path, *, gh=_gh, amo=amo_version,
            download=amo_download) -> list[str]:
    """Publish the newest AMO-approved version that has no signed release yet,
    then delete the unsigned releases it supersedes. Returns what it did."""
    did: list[str] = []
    rels = releases(gh)
    newest_signed = max((version_key(r["version"]) for r in rels if r["signed"]), default=(0,))
    pending = sorted((r for r in rels if r["tagName"].endswith(UNSIGNED_SUFFIX)
                      and version_key(r["version"]) > newest_signed),
                     key=lambda r: version_key(r["version"]), reverse=True)
    for r in pending:
        version = r["version"]
        record = amo(version, key, secret)
        status = ((record or {}).get("file") or {}).get("status")
        if status == "public":
            xpi = workdir / xpi_name(version)
            download(record["file"]["url"], xpi, key, secret)
            publish_signed(version, xpi, workdir / "out", gh=gh)
            newest_signed = version_key(version)
            did.append(f"published signed {version}")
            break
        if status == "disabled" and "rejected" not in (r.get("name") or ""):
            gh("release", "edit", r["tagName"], "--title",
               f"Canvas Bridge {version} (UNSIGNED: rejected by Mozilla)")
            did.append(f"{version} was rejected by Mozilla")
        elif status is None:
            did.append(f"{version}: AMO has no such version")
        else:
            did.append(f"{version}: {status}")
    for r in rels:
        superseded = not r["signed"] and version_key(r["version"]) <= newest_signed
        if superseded:
            gh("release", "delete", r["tagName"], "--yes", "--cleanup-tag")
            did.append(f"deleted superseded unsigned release {r['tagName']}")
    # Self-healing: whatever raced, "latest" ends at the highest signed release.
    signed = [r for r in releases(gh) if r["signed"]]
    if signed:
        top = max(signed, key=lambda r: version_key(r["version"]))
        if not top.get("isLatest"):
            gh("release", "edit", top["tagName"], "--latest")
            did.append(f"marked {top['tagName']} latest")
    return did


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
    pb = sub.add_parser("publish", help="publish a signed .xpi as the latest release")
    pb.add_argument("version")
    pb.add_argument("xpi", type=pathlib.Path)
    pb.add_argument("out", type=pathlib.Path)
    pb.add_argument("--sha", default=os.environ.get("GITHUB_SHA"))
    c = sub.add_parser("collect", help="publish versions AMO approved since (WEB_EXT_API_KEY/SECRET)")
    c.add_argument("workdir", type=pathlib.Path)
    args = ap.parse_args(argv)
    if args.cmd == "publish":
        publish_signed(args.version, args.xpi, args.out, sha=args.sha)
        return 0
    if args.cmd == "collect":
        key, secret = os.environ.get("WEB_EXT_API_KEY"), os.environ.get("WEB_EXT_API_SECRET")
        if not key or not secret:
            print("no AMO credentials (AMO_JWT_ISSUER / AMO_JWT_SECRET); nothing to collect")
            return 0
        args.workdir.mkdir(parents=True, exist_ok=True)
        gha = bool(os.environ.get("GITHUB_ACTIONS"))
        try:
            did = collect(key, secret, args.workdir) or ["nothing pending"]
        except urllib.error.HTTPError as exc:
            body = exc.read()[:300].decode("utf-8", "replace").replace("\n", " ")
            print(f"{'::error title=AMO::' if gha else ''}AMO answered {exc.code}: {body}")
            return 1
        for line in did:
            # annotations are readable without access to the job log
            print(f"{'::notice title=canvas-bridge collect::' if gha else ''}{line}")
        return 0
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
