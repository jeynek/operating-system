#!/usr/bin/env python3
"""Reconcile version/{stable,beta,dev}.json with upstream stable releases.

For every component:
  1. Query the latest stable (non-prerelease, non-draft) upstream release.
  2. Check that our public GHCR image tag for that version exists.
  3. If both succeed and the upstream version is newer than the value in a
     version JSON file, plan/update the corresponding field.

Never downgrades a version and never touches hassos.rpi3 (OS versions are
handled by the OS release pipeline).
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Iterable

from packaging.version import InvalidVersion, Version

VERSION_DIR = Path("version")
CHANNELS = ("stable", "beta", "dev")

# (component name, upstream repo, GHCR repository, JSON field paths)
COMPONENTS = [
    (
        "core",
        "home-assistant/core",
        "jeynek/ha-armv7",
        [("homeassistant", "default"), ("homeassistant", "raspberrypi3")],
    ),
    (
        "supervisor",
        "home-assistant/supervisor",
        "jeynek/armv7-hassio-supervisor",
        [("supervisor",)],
    ),
    ("cli", "home-assistant/plugin-cli", "jeynek/armv7-hassio-cli", [("cli",)]),
    ("dns", "home-assistant/plugin-dns", "jeynek/armv7-hassio-dns", [("dns",)]),
    (
        "multicast",
        "home-assistant/plugin-multicast",
        "jeynek/armv7-hassio-multicast",
        [("multicast",)],
    ),
    (
        "observer",
        "home-assistant/plugin-observer",
        "jeynek/armv7-hassio-observer",
        [("observer",)],
    ),
    ("audio", "home-assistant/plugin-audio", "jeynek/armv7-hassio-audio", [("audio",)]),
]

HTTP_TIMEOUT = 30


def log(message: str) -> None:
    print(message, flush=True)


def http_json(url: str, headers: dict[str, str]) -> dict:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return json.load(resp)


def github_get(path: str, token: str) -> dict:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "operating-system-reconcile-versions",
    }
    return http_json(f"https://api.github.com{path}", headers)


def latest_upstream_stable(repo: str, token: str) -> str:
    """Return the tag of the latest non-prerelease, non-draft release."""
    release = github_get(f"/repos/{repo}/releases/latest", token)
    if not release.get("prerelease") and not release.get("draft"):
        tag = release.get("tag_name")
        if tag:
            return str(tag).strip()

    # Defensive fallback if /releases/latest ever returns an unexpected entry.
    releases = github_get(f"/repos/{repo}/releases?per_page=30", token)
    for rel in releases:
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = rel.get("tag_name")
        if tag:
            return str(tag).strip()
    raise RuntimeError(f"No stable release found for {repo}")


def ghcr_tag_exists(repo: str, tag: str) -> bool:
    """Check a public GHCR tag via the OCI distribution registry API."""
    encoded_repo = urllib.parse.quote(repo, safe="/")
    encoded_tag = urllib.parse.quote(tag, safe="")
    token_url = (
        "https://ghcr.io/token?service=ghcr.io&scope="
        + urllib.parse.quote(f"repository:{repo}:pull", safe=":")
    )
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            token_resp = http_json(token_url, {"User-Agent": "operating-system-reconcile-versions"})
            token = token_resp["token"]
            req = urllib.request.Request(
                f"https://ghcr.io/v2/{encoded_repo}/manifests/{encoded_tag}",
                method="HEAD",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": (
                        "application/vnd.oci.image.index.v1+json, "
                        "application/vnd.docker.distribution.manifest.list.v2+json, "
                        "application/vnd.oci.image.manifest.v1+json, "
                        "application/vnd.docker.distribution.manifest.v2+json"
                    ),
                    "User-Agent": "operating-system-reconcile-versions",
                },
            )
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                return resp.status == 200
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return False
            if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                last_error = exc
                time.sleep(2 * (attempt + 1))
                continue
            raise RuntimeError(f"GHCR check failed for {repo}:{tag}: HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, KeyError) as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise RuntimeError(f"GHCR check failed for {repo}:{tag}: {exc}") from exc
    raise RuntimeError(f"GHCR check failed for {repo}:{tag}: {last_error}")


def parse_version(value: str) -> Version | None:
    try:
        return Version(str(value).strip().lstrip("v"))
    except InvalidVersion:
        return None


def is_newer(candidate: str, current: str) -> bool:
    cand = parse_version(candidate)
    cur = parse_version(current)
    if cand is None or cur is None:
        return False
    return cand > cur


def get_field(data: dict, path: tuple[str, ...]) -> str | None:
    node = data
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node if isinstance(node, str) else None


def set_field(data: dict, path: tuple[str, ...], value: str) -> None:
    node = data
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value


def format_path(path: tuple[str, ...]) -> str:
    return ".".join(path)


def main() -> int:
    apply = os.environ.get("APPLY", "false").strip().lower() == "true"
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not token:
        log("ERROR: GH_TOKEN or GITHUB_TOKEN is required for GitHub API access")
        return 1

    mode = "APPLY" if apply else "DRY-RUN"
    log(f"Running version JSON reconciliation in {mode} mode")

    # Read all channel files first, preserving key order.
    files: dict[str, dict] = {}
    file_order = []
    for channel in CHANNELS:
        path = VERSION_DIR / f"{channel}.json"
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        files[channel] = data
        file_order.append((channel, path))

    planned: list[tuple[str, Path, dict, list[str]]] = []
    changed_any = False

    for name, upstream_repo, image_repo, fields in COMPONENTS:
        try:
            upstream_version = latest_upstream_stable(upstream_repo, token)
        except Exception as exc:  # noqa: BLE001
            log(f"ERROR: failed to query latest stable release for {upstream_repo}: {exc}")
            return 1

        try:
            image_exists = ghcr_tag_exists(image_repo, upstream_version)
        except Exception as exc:  # noqa: BLE001
            log(f"ERROR: failed to check image {image_repo}:{upstream_version}: {exc}")
            return 1

        log(
            f"{name}: upstream={upstream_version} image={image_repo}:{upstream_version} "
            f"exists={'yes' if image_exists else 'no'}"
        )

        for channel, path in file_order:
            data = files[channel]
            updates_for_file: list[str] = []
            for field_path in fields:
                current = get_field(data, field_path)
                field_name = format_path(field_path)
                if current is None:
                    log(
                        f"  {path}: {field_name} missing or not a string; skipping"
                    )
                    continue
                if parse_version(current) is None:
                    log(
                        f"  {path}: {field_name}={current} is not comparable; skipping"
                    )
                    continue
                if not is_newer(upstream_version, current):
                    log(
                        f"  {path}: {field_name}={current} -> up to date/not newer "
                        f"(upstream {upstream_version})"
                    )
                    continue
                if not image_exists:
                    log(
                        f"  {path}: {field_name}={current} -> would update to "
                        f"{upstream_version}, but image is not published yet; skipping"
                    )
                    continue

                msg = f"{path}: {field_name}: {current} -> {upstream_version}"
                if apply:
                    set_field(data, field_path, upstream_version)
                    log(f"  UPDATED {msg}")
                else:
                    log(f"  PLANNED {msg}")
                updates_for_file.append(field_name)

            if updates_for_file:
                planned.append((channel, path, data, updates_for_file))

    if apply:
        for channel, path in file_order:
            data = files[channel]
            new_text = json.dumps(data, indent=2) + "\n"
            old_text = path.read_text(encoding="utf-8")
            if new_text != old_text:
                path.write_text(new_text, encoding="utf-8")
                changed_any = True

        output_path = os.environ.get("GITHUB_OUTPUT")
        if output_path:
            with open(output_path, "a", encoding="utf-8") as fh:
                fh.write(f"changed={'true' if changed_any else 'false'}\n")

        if changed_any:
            log("Version JSON files updated.")
            return 0
        log("No version updates needed (apply no-op).")
        return 0

    if planned:
        log("Dry-run complete: planned updates listed above; no files modified.")
    else:
        log("Dry-run complete: no version updates planned (dry-run no-op).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
