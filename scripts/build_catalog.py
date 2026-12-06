#!/usr/bin/env python3
"""Build a broader PLD MGR catalog from the personal manifest, Atlas sources and approved discoveries."""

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

from scripts import atlas_sources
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


def ensure_unique_filenames(payloads):
    """Keep one install name per record; the first project in output order wins."""
    seen = set()
    for entry in payloads:
        filename = entry.get("filename") or ""
        if not filename:
            continue
        if filename.casefold() not in seen:
            seen.add(filename.casefold())
            continue
        # The loser installs under its stable id, matching the Atlas convention.
        _, dot, extension = filename.rpartition(".")
        extension = f".{extension}" if dot else ""
        base = f"{entry['id']}{extension}"
        candidate = base
        suffix = 2
        while candidate.casefold() in seen:
            candidate = f"{entry['id']}-{suffix}{extension}"
            suffix += 1
        entry["filename"] = candidate
        seen.add(candidate.casefold())


def catalog_metadata(feed, previous):
    """Project → display fields, from the published feed and the last manifest.

    Reusing the Atlas entry's name, description, category and id keeps a
    source-resolved entry indistinguishable from the published one apart from a
    fresher version, and preserves users' favourites across a refresh.
    """
    metadata = {}
    for entry in [*feed, *previous.values()]:
        key = atlas_sources.repo_key(entry.get("source"))
        if not key:
            continue
        fields = {field: entry[field] for field in
                  ("id", "name", "description", "category", "filename")
                  if isinstance(entry.get(field), str) and entry[field]}
        metadata.setdefault(key, {}).update(fields)
        checksum = entry.get("checksum", "").casefold()
        if checksum:
            metadata.setdefault(checksum, {}).update(fields)
    return metadata


def build_catalog(personal, atlas, brewology, approved, previous, client, atlas_url,
                  atlas_source_items=()):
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
        # Both the release page and the pinned asset identify the project. The asset
        # URL survives a repository rename, which the release page URL may not.
        for url in (entry.get("source"), entry.get("url")):
            key = project_key(url)
            if key:
                preferred_projects.add(key)

    def is_preferred(entry):
        return any(key in preferred_projects
                   for url in (entry.get("source"), entry.get("url"))
                   if (key := project_key(url)))

    for entry in personal["payloads"]:
        if entry["category"] != "System & Jailbreak":
            add(entry)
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

    # Live Atlas sources beat the six-hour-old published feed: they are resolved from
    # each repository's newest release on this run, with the Atlas curation applied.
    for item in atlas_source_items:
        if is_preferred(item) or not is_homebrew_tool(
                item["name"], item["description"], item["category"]):
            continue
        add(item)

    atlas_items = [item for entry in atlas if (item := feed_entry(entry, atlas_url))]
    if not atlas_items:
        raise ValueError("Atlas contained no eligible ELF entries; leaving the previous catalog intact")
    brewology_items = [item for entry in brewology
                       if (item := feed_entry(entry, entry["catalog_source"]))]
    for item in sorted(brewology_items + atlas_items,
                       key=lambda entry: entry["last_update"], reverse=True):
        if not is_preferred(item):
            add(item)
    result["payloads"] = sorted(by_id.values(), key=lambda entry: (entry["name"].casefold(), entry["id"]))
    ensure_unique_filenames(result["payloads"])
    return result


def atlas_sources_path(config, override=None):
    """Where the Atlas ``sources/`` tree lives: CLI, then env, then config."""
    setting = config.get("atlas_sources", {})
    if isinstance(setting, str):
        setting = {"path": setting}
    return Path(override or os.getenv("ATLAS_SOURCES_PATH") or setting.get("path", ""))


def atlas_sources_url(config):
    """Provenance link stored on every entry resolved from the Atlas sources."""
    setting = config.get("atlas_sources", {})
    setting = {"path": setting} if isinstance(setting, str) else setting
    repository = setting.get("repository")
    if not valid_repository(repository):
        return "https://github.com/lucaszhongsj/ps5-payloads-atlas/tree/main/sources"
    ref = setting.get("ref") or "main"
    return f"https://github.com/{repository}/tree/{ref}/sources"


def load_atlas_entries(config, client, feed, previous, override=None, used_ids=()):
    """Resolve the Atlas repository lists plus locally curated extra sources.

    The Atlas checkout is optional: a run without it still resolves
    ``extra_sources`` and publishes the personal, approved and feed entries. An
    existing-but-broken tree raises, so a malformed source file fails the run
    instead of silently shrinking the catalog.
    """
    extras = config.get("extra_sources") or []
    if not isinstance(extras, list):
        raise ValueError("catalog-sources.json: extra_sources must be a list")
    slots = atlas_sources.extra_slots(extras)

    root = atlas_sources_path(config, override)
    if not root or str(root) in {"", "."} or not root.exists():
        print(f"Warning: Atlas sources not found at {root or '(unset)'}; "
              "using extra_sources and the published feed", file=sys.stderr)
    else:
        additional, corrections, mirrors = atlas_sources.load_layers(root)
        for key, slot in atlas_sources.source_slots(
                additional, corrections, mirrors, catalog_source=atlas_sources_url(config)
        ).items():
            slots.setdefault(key, slot)  # an explicit extra source wins
    if not slots:
        return []
    return atlas_sources.build_entries(
        slots, client, catalog_metadata(feed, previous), set(used_ids)
    )


def read_personal(path):
    """The personal, verified ELF list staged by ``update_manifest.py``.

    It is an intermediate input, never a published file: every output goes to
    ``payloads.json``. A missing staging file is not fatal in a local preview.
    """
    path = Path(path)
    if not path.exists():
        print(f"Warning: personal manifest not found at {path}; "
              "building without the verified personal entries", file=sys.stderr)
        return {"payloads": []}
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document.get("payloads"), list):
        raise ValueError(f"{path}: payloads must be a list")
    return document


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path(".preview/payloads.json"))
    parser.add_argument("--personal", type=Path,
                        default=Path(os.getenv("PERSONAL_MANIFEST", ".preview/personal.json")),
                        help="Staged personal ELF list from update_manifest.py")
    parser.add_argument("--atlas-sources", type=Path,
                        help="Path to a ps5-payloads-atlas sources/ checkout")
    args = parser.parse_args()
    personal = read_personal(args.personal)
    config = json.loads(Path("catalog-sources.json").read_text(encoding="utf-8"))
    approved = validate_config({**config, "name": "Discovery sources", "mirror_repository": "local/catalog"})
    previous = {}
    if args.output.exists():
        previous = {e["id"]: e for e in json.loads(args.output.read_text(encoding="utf-8"))["payloads"]}
    brewology = Path("brewology-payloads.json")
    scraped = json.loads(brewology.read_text(encoding="utf-8"))["payloads"] if brewology.exists() else []
    client = GitHub(os.getenv("GITHUB_TOKEN", ""))
    feed = fetch_atlas(config["atlas"])
    # Feed and previous ids are reused by the source entries on purpose; only ids
    # already claimed by the personal and approved catalogs must not be taken.
    used_ids = {entry["id"] for entry in personal["payloads"]}
    used_ids.update(entry["id"] for entry in approved)
    source_items = load_atlas_entries(
        config, client, feed, previous, args.atlas_sources, used_ids
    )
    catalog = build_catalog(
        personal, feed, scraped, approved, previous, client, config["atlas"],
        atlas_source_items=source_items,
    )
    write_json(args.output, catalog)
    print(f"Wrote {len(catalog['payloads'])} entries to {args.output} "
          f"({len(source_items)} resolved from Atlas sources)")


if __name__ == "__main__":
    main()
