#!/usr/bin/env python3
"""Build a broader PLD MGR catalog from the personal manifest, Atlas and approved discoveries."""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
from tempfile import NamedTemporaryFile
from urllib.error import URLError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

from scripts.update_manifest import GitHub, select_asset, select_release, valid_repository, validate_config


SHA256 = re.compile(r"[0-9a-f]{64}", re.IGNORECASE)
DIRECT_HOSTS = {"github.com", "codeberg.org", "theghostonline.dev"}
TOOL_CATEGORIES = {"Utilities & Tools", "Networking & Servers"}
LOW_LEVEL_TOOLS = re.compile(
    r"\b(?:exploit|jailbreak|hypervisor|kernel patch|kernel read|kernel writ)[a-z]*\b",
    re.IGNORECASE,
)
MAX_CATALOG_BYTES = 2 * 1024 * 1024


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == data:
        return
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(data)
            handle.close()
            temporary.chmod(0o644)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def fetch_atlas(url):
    request = Request(url, headers={"User-Agent": "pldmgr-manifest"})
    with urlopen(request, timeout=30) as response:
        data = response.read(MAX_CATALOG_BYTES + 1)
    if len(data) > MAX_CATALOG_BYTES:
        raise ValueError("Atlas manifest exceeds the catalog size limit")
    catalog = json.loads(data)
    if not isinstance(catalog.get("payloads"), list) or not catalog["payloads"]:
        raise ValueError("Atlas returned an empty or invalid manifest")
    return catalog["payloads"]


def project_key(url):
    if not isinstance(url, str):
        return None
    parsed = urlsplit(url)
    parts = parsed.path.strip("/").split("/")
    repository = "/".join(parts[:2])
    if (parsed.scheme == "https" and parsed.netloc in DIRECT_HOSTS
            and valid_repository(repository)):
        return parsed.netloc, repository.casefold()
    return None


def github_repo(url):
    key = project_key(url)
    return "/".join(urlsplit(url).path.strip("/").split("/")[:2]) if key and key[0] == "github.com" else None


def pinned_asset(url, filename):
    key = project_key(url)
    if not key:
        return False
    parsed = urlsplit(url)
    parts = parsed.path.strip("/").split("/")
    return (
        len(parts) == 6 and parts[2:4] == ["releases", "download"]
        and parts[4].casefold() not in {"", "latest", ".", ".."}
        and unquote(parts[-1]) == filename and not parsed.query and not parsed.fragment
        and re.fullmatch(r"[^/\\\x00]+\.elf", filename, re.IGNORECASE)
    )


def is_homebrew_tool(name, description, category):
    # The automatic catalog covers applications and utilities for existing homebrew setups.
    # Authors commonly describe these tools as "for jailbroken PS5s".
    return category in TOOL_CATEGORIES and not LOW_LEVEL_TOOLS.search(f"{name} {description}")


def feed_entry(entry, feed_url):
    fields = ("id", "name", "source", "category",
              "version", "checksum", "last_update")
    if not all(isinstance(entry.get(field), str) and entry[field] for field in fields):
        return None
    description = entry.get("description") or ""
    if not is_homebrew_tool(entry["name"], description, entry["category"]):
        return None
    url = entry.get("source_direct") or entry.get("url")
    name = unquote(urlsplit(url).path.rsplit("/", 1)[-1]) if isinstance(url, str) else ""
    if (not name.lower().endswith(".elf") or not SHA256.fullmatch(entry["checksum"])
            or not pinned_asset(url, name) or project_key(entry["source"]) != project_key(url)):
        return None
    result = {field: entry[field] for field in fields}
    result.update(
        filename=name, url=url, source_direct=url, description=description, catalog_source=feed_url,
    )
    if entry.get("prerelease") is True:
        result["prerelease"] = True
    return result


def release_entry(client, entry, *, release=None):
    repository = entry["repository"]
    if release is None:
        release = select_release(client.releases(repository), entry["include_prereleases"])
    asset = select_asset(release, entry["asset_pattern"])
    url = asset["browser_download_url"]
    checksum = (asset.get("digest") or "").removeprefix("sha256:")
    filename = asset["name"]
    source = f"https://github.com/{repository}/releases"
    if (not pinned_asset(url, filename) or project_key(url) != project_key(source)
            or not SHA256.fullmatch(checksum)):
        raise ValueError("GitHub release has no pinned ELF with a SHA-256 digest")
    result = {field: entry[field] for field in ("id", "name", "description", "category")}
    result.update(
        filename=filename, url=url, source=source, source_direct=url,
        version=release["tag_name"], checksum=checksum.lower(),
        last_update=datetime.fromisoformat(release["published_at"]).date().isoformat(),
        prerelease=bool(release.get("prerelease")), catalog_source=entry["evidence"],
    )
    return result


def build_catalog(personal, atlas, brewology, approved, previous, client, atlas_url):
    result = {"name": "PS5 Homebrew Catalog", "icons_url": "icons.json", "payloads": []}
    by_id = {}
    seen_assets = set()
    preferred_projects = set()

    def add(entry):
        checksum = entry.get("checksum", "").casefold()
        if entry["id"] in by_id or (checksum and checksum in seen_assets):
            return
        by_id[entry["id"]] = entry
        seen_assets.add(checksum)

    for entry in personal["payloads"]:
        if entry["category"] != "System & Jailbreak":
            add(entry)
            preferred_projects.add(project_key(entry["source"]))
    for entry in approved:
        key = ("github.com", entry["repository"].casefold())
        if key in preferred_projects or entry["id"] in by_id:
            continue
        if entry.get("archive_member") or not is_homebrew_tool(
                entry["name"], entry["description"], entry["category"]):
            raise ValueError(f"{entry['id']}: discovery entries must identify direct ELF tools")
        try:
            item = release_entry(client, entry)
        except (ValueError, KeyError, OSError, URLError) as error:
            print(f"Warning: {entry['id']}: {error}", file=sys.stderr)
            # Keep the last known release only when the configured project still matches.
            item = previous.get(entry["id"])
            if not item or project_key(item["source"]) != key:
                continue
        add(item)
        preferred_projects.add(key)

    atlas_items = [item for entry in atlas if (item := feed_entry(entry, atlas_url))]
    if not atlas_items:
        raise ValueError("Atlas contained no eligible ELF entries; leaving the previous catalog intact")
    brewology_items = [item for entry in brewology
                       if (item := feed_entry(entry, entry["catalog_source"]))]
    for item in sorted(brewology_items + atlas_items,
                       key=lambda entry: entry["last_update"], reverse=True):
        project = project_key(item["source"])
        if project not in preferred_projects:
            add(item)
            preferred_projects.add(project)
    result["payloads"] = sorted(by_id.values(), key=lambda entry: (entry["name"].casefold(), entry["id"]))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(".preview/payloads.json"))
    args = parser.parse_args()
    personal = json.loads(Path("manifest.json").read_text(encoding="utf-8"))
    config = json.loads(Path("catalog-sources.json").read_text(encoding="utf-8"))
    approved = validate_config({**config, "name": "Discovery sources", "mirror_repository": "local/catalog"})
    previous = {}
    if args.output.exists():
        previous = {e["id"]: e for e in json.loads(args.output.read_text(encoding="utf-8"))["payloads"]}
    brewology = Path("brewology-payloads.json")
    scraped = json.loads(brewology.read_text(encoding="utf-8"))["payloads"] if brewology.exists() else []
    catalog = build_catalog(
        personal, fetch_atlas(config["atlas"]), scraped, approved, previous,
        GitHub(os.getenv("GITHUB_TOKEN", "")), config["atlas"],
    )
    write_json(args.output, catalog)
    print(f"Wrote {len(catalog['payloads'])} entries to {args.output}")


if __name__ == "__main__":
    main()
