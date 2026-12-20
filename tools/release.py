#!/usr/bin/env python3
"""Cut a release: bump the integration and addon versions, commit, tag, push,
create the GitHub release.

Usage (from the repo root, clean working tree):

    python3 tools/release.py 1.1.0
    python3 tools/release.py patch        # 1.0.1 -> 1.0.2
    python3 tools/release.py minor        # 1.0.1 -> 1.1.0
    python3 tools/release.py 1.1.0 --dry-run
    python3 tools/release.py 1.1.0 --notes "Extra sensors and fixes"

The GitHub release is created with the API token already stored by Git
Credential Manager (`git credential fill`); it is never printed or written to
disk. Pass --no-release to skip the GitHub API call (commit/tag/push only).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "custom_components" / "smartthings_app" / "manifest.json"
ADDON_CONFIG = ROOT / "addon" / "smartthings_bridge" / "config.yaml"
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


def run(cmd: list[str], *, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=ROOT, check=check, text=True, capture_output=capture)


def read_manifest_version() -> str:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))["version"]


def read_addon_version() -> str:
    match = re.search(r'^version:\s*"([^"]+)"', ADDON_CONFIG.read_text(encoding="utf-8"), re.M)
    if not match:
        sys.exit(f"version not found in {ADDON_CONFIG}")
    return match.group(1)


def bump(current: str, spec: str) -> str:
    if VERSION_RE.match(spec):
        return spec
    major, minor, patch = (int(x) for x in current.split("."))
    if spec == "major":
        return f"{major + 1}.0.0"
    if spec == "minor":
        return f"{major}.{minor + 1}.0"
    if spec == "patch":
        return f"{major}.{minor}.{patch + 1}"
    sys.exit(f"invalid version or bump '{spec}' (use X.Y.Z, major, minor, patch)")


def set_manifest_version(version: str) -> None:
    text = MANIFEST.read_text(encoding="utf-8")
    new, count = re.subn(r'("version":\s*)"[^"]+"', rf'\g<1>"{version}"', text, count=1)
    if count != 1:
        sys.exit("could not update manifest.json version")
    MANIFEST.write_text(new, encoding="utf-8")


def set_addon_version(version: str) -> None:
    text = ADDON_CONFIG.read_text(encoding="utf-8")
    new, count = re.subn(r'^(version:\s*)"[^"]+"', rf'\g<1>"{version}"', text, count=1, flags=re.M)
    if count != 1:
        sys.exit("could not update addon config.yaml version")
    ADDON_CONFIG.write_text(new, encoding="utf-8")


def git(*args: str, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    return run(["git", *args], check=check, capture=capture)


def clean_tree() -> None:
    status = git("status", "--porcelain", capture=True).stdout.strip()
    if status:
        sys.exit("working tree is not clean:\n" + status)


def push_and_tag(version: str, message: str, *, dry_run: bool) -> None:
    tag = f"v{version}"
    if dry_run:
        print(f"[dry-run] git add {MANIFEST.relative_to(ROOT)} {ADDON_CONFIG.relative_to(ROOT)}")
        print(f"[dry-run] git commit -m {message!r}")
        print(f"[dry-run] git tag -a {tag} -m {tag}")
        print("[dry-run] git push origin main")
        print(f"[dry-run] git push origin {tag}")
        return
    git("add", str(MANIFEST.relative_to(ROOT)), str(ADDON_CONFIG.relative_to(ROOT)))
    git("commit", "-m", message)
    if git("rev-parse", "-q", "--verify", f"refs/tags/{tag}", check=False).returncode == 0:
        sys.exit(f"tag {tag} already exists")
    git("tag", "-a", tag, "-m", tag)
    git("push", "origin", "main")
    git("push", "origin", tag)


def github_token() -> str:
    payload = "protocol=https\nhost=github.com\n\n"
    proc = subprocess.run(
        ["git", "credential", "fill"], input=payload, text=True, capture_output=True, check=True
    )
    fields = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
    token = fields.get("password")
    if not token:
        sys.exit("no GitHub token from git credential fill (run git push once to sign in)")
    return token


def remote_slug() -> str:
    url = git("remote", "get-url", "origin", capture=True).stdout.strip()
    match = re.search(r"github\.com[:/]([^/]+/[^/.]+)", url)
    if not match:
        sys.exit(f"not a GitHub remote: {url}")
    return match.group(1)


def create_release(version: str, notes: str) -> str:
    repo = remote_slug()
    body = json.dumps(
        {
            "tag_name": f"v{version}",
            "name": f"v{version}",
            "body": notes or f"Release v{version}",
            "draft": False,
            "prerelease": False,
        }
    ).encode()
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/releases",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {github_token()}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "smartthings-familyhub-release",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.load(response)
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "replace")[:300]
        sys.exit(f"GitHub release failed (HTTP {err.code}): {detail}")
    return data.get("html_url", "")


def main() -> None:
    parser = argparse.ArgumentParser(description="Cut a release (bump, commit, tag, push, GitHub release)")
    parser.add_argument("version", help="X.Y.Z or major|minor|patch")
    parser.add_argument("--notes", default="", help="GitHub release notes / commit body")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-release", action="store_true", help="skip the GitHub release API call")
    args = parser.parse_args()

    clean_tree()
    current = read_manifest_version()
    addon = read_addon_version()
    if current != addon:
        sys.exit(f"integration ({current}) and addon ({addon}) versions differ; align first")
    version = bump(current, args.version)

    print(f"{current} -> {version}")
    if args.dry_run:
        push_and_tag(version, f"Release v{version}", dry_run=True)
        if not args.no_release:
            print("[dry-run] POST /repos/<origin>/releases tag v" + version)
        return

    set_manifest_version(version)
    set_addon_version(version)
    # validate the edited files before committing
    json.loads(MANIFEST.read_text(encoding="utf-8"))
    if read_manifest_version() != version or read_addon_version() != version:
        sys.exit("version bump did not apply")

    push_and_tag(version, f"Release v{version}", dry_run=False)
    print(f"pushed commit and tag v{version}")
    if not args.no_release:
        url = create_release(version, args.notes)
        print(f"GitHub release: {url}")


if __name__ == "__main__":
    main()
