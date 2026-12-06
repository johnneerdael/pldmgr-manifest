#!/usr/bin/env python3
"""Resolve the repository lists curated by ps5-payloads-atlas into ELF catalog entries.

The Atlas publishes a generated ``payloads.json`` every six hours. Its ``sources/``
tree holds the inputs behind that file: ``manual/additional.json`` (repos nobody
else lists), ``manual/manual.toml`` (asset corrections, skips and prerelease
policy) and ``mirror/*.json`` (snapshots of other public repository lists).

Reading those inputs directly lets the manifest follow each upstream release on
its own schedule, so a newly published payload appears here without waiting for
the next Atlas build. Every entry still points at the publisher's own pinned
release asset and carries that release's SHA-256 digest.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
import tomllib
from urllib.error import URLError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen


SHA256 = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)
ASSET_SUFFIX = ".elf"
# A PS5 catalog must never install a PS4 build: Orbis is the PS4 platform codename.
WRONG_PLATFORM_MARKERS = ("ps4", "orbis")
UTC_PLUS_8 = timezone(timedelta(hours=8))
WORKERS = 8

CATEGORY_LOADERS = "Loaders"
CATEGORY_SYSTEM = "System & Jailbreak"
CATEGORY_NETWORK = "Networking & Servers"
CATEGORY_DEFAULT = "Utilities & Tools"
CATEGORY_NAME_RULES = [
    (r"elfldr|loader|autoload", CATEGORY_LOADERS),
    (r"kernel|kstuff|jailbreak|\bjb\b|\b(?:onion|eta)?hen\b|exploit|fself|npdrm|lapy", CATEGORY_SYSTEM),
]
CATEGORY_TEXT_RULES = [
    (r"\bftps?\b|ftpsrv|zftpd|\bhttps?\b|telnet|\bdns\b|klog|\bshell\b|websrv|upload|tailscale|\bgdb\b",
     CATEGORY_NETWORK),
]


def repo_identity(url):
    """``https://host/owner/repo`` → ``(host, owner, repo)``, or ``None``."""
    if not isinstance(url, str):
        return None
    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"http", "https"}:
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2:
        return None
    host = parsed.netloc.casefold()
    owner, repo = parts[0], parts[1]
    if repo.casefold().endswith(".git"):
        repo = repo[:-4]
    if not host or not owner or not repo:
        return None
    return host, owner, repo


def repo_key(url):
    """The case-insensitive identity key shared with ``build_catalog.project_key``."""
    identity = repo_identity(url)
    return f"https://{identity[0]}/{identity[1]}/{identity[2]}".casefold() if identity else None


def load_layers(root):
    """Read an Atlas ``sources/`` checkout: ``(additional, manual, mirrors)``.

    ``manual`` is keyed by repository URL; ``mirrors`` is a list of
    ``(name, urls)`` pairs so the caller can merge them in filename order.
    Unreadable or malformed input raises, leaving the previous manifest intact.
    """
    root = Path(root)
    manual_dir = root / "manual"
    additional = json.loads((manual_dir / "additional.json").read_text(encoding="utf-8"))
    corrections = {}
    manual_path = manual_dir / "manual.toml"
    if manual_path.exists():
        corrections = tomllib.loads(manual_path.read_text(encoding="utf-8"))
    mirrors = []
    for path in sorted((root / "mirror").glob("*.json"), key=lambda item: item.name.casefold()):
        mirrors.append((path.stem, json.loads(path.read_text(encoding="utf-8"))))
    if not isinstance(additional, list) or not isinstance(corrections, dict):
        raise ValueError("Atlas sources have an unexpected shape")
    for name, urls in mirrors:
        if not isinstance(urls, list):
            raise ValueError(f"Atlas mirror {name} is not a URL list")
    return additional, corrections, mirrors


def source_slots(additional, corrections, mirrors, catalog_source=""):
    """Union every Atlas layer into ``{repo key: slot}``, applying corrections.

    Layers merge in the same order as the Atlas: ``additional.json`` first, then
    ``manual.toml`` corrections, then mirror snapshots alphabetically. A
    correction for a repository no other layer lists is ignored, exactly like an
    orphan correction upstream.
    """
    slots = {}
    layers = [("additional", additional)]
    layers.extend((name, urls) for name, urls in mirrors)

    for name, urls in layers:
        for url in urls:
            identity = repo_identity(url)
            key = repo_key(url)
            if not identity or not key:
                continue
            slot = slots.setdefault(key, {
                "url": key,
                "host": identity[0],
                "owner": identity[1],
                "repo": identity[2],
                "sources": [],
                "catalog_source": catalog_source,
            })
            if name not in slot["sources"]:
                slot["sources"].append(name)

    for url, body in corrections.items():
        key = repo_key(url)
        if not key or key not in slots or not isinstance(body, dict):
            continue
        for field in ("asset_pattern", "skip", "skip_prerelease", "track_prerelease"):
            if field in body:
                slots[key][field] = body[field]
    return slots


def release_repo_url(release):
    """``…/releases/tag/v1`` → the repository root, so a renamed repo folds onto its new name."""
    match = re.match(r"^(.*?)/releases/tag/", release.get("html_url") or "")
    return match.group(1).casefold().rstrip("/") if match else ""


def http_get_text(url, *, host="", timeout=30, limit=1024 * 1024):
    """Fetch a small HTTPS text file, optionally pinned to the repository's host."""
    parsed = urlsplit(url or "")
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("Payload metadata must use an HTTPS URL")
    if host and parsed.netloc.casefold() != host.casefold():
        raise ValueError("Payload metadata host does not match the repository host")
    request = Request(url, headers={"User-Agent": "pldmgr-manifest"})
    with urlopen(request, timeout=timeout) as response:
        return response.read(limit).decode("utf-8", "replace")


def forgejo_releases(slot):
    """Read a Forgejo/Gitea release list (Codeberg and theghostonline.dev included)."""
    url = (f"https://{slot['host']}/api/v1/repos/"
           f"{slot['owner']}/{slot['repo']}/releases?limit=10")
    return json.loads(http_get_text(url, host=slot["host"]))


def published_at(release):
    """Publication timestamp for ordering, with a deterministic fallback."""
    try:
        moment = datetime.fromisoformat(
            (release.get("published_at") or "").replace("Z", "+00:00"))
        return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return datetime.min.replace(tzinfo=timezone.utc)


def eligible_releases(releases, track_prereleases):
    """Newest first; drafts never ship and pre-releases only on request.

    Forgejo lists releases by creation id, which a back-filled tag can invert, so
    publication time decides rather than list order.
    """
    if not isinstance(releases, list):
        return []
    eligible = [release for release in releases
                if isinstance(release, dict) and not release.get("draft")
                and (track_prereleases or not release.get("prerelease"))]
    return sorted(eligible, key=published_at, reverse=True)


def newest_release(releases, track_prereleases):
    """The newest eligible release, or ``None``."""
    candidates = eligible_releases(releases, track_prereleases)
    return candidates[0] if candidates else None


def pinned_asset_url(url, filename):
    """A release URL must name its tag; a moving ``latest`` link cannot be pinned."""
    parsed = urlsplit(url or "")
    parts = parsed.path.strip("/").split("/")
    return (
        parsed.scheme == "https" and len(parts) == 6
        and parts[2:4] == ["releases", "download"]
        and parts[4].casefold() not in {"", "latest", ".", ".."}
        and unquote(parts[-1]).casefold() == (filename or "").casefold()
        and not parsed.query and not parsed.fragment
    )


def pick_asset(assets, pattern=""):
    """Choose one uploaded ELF the way the Atlas does.

    A curated ``asset_pattern`` wins and is matched case-insensitively with
    ``re.search``. Without a pattern (or when a stale pattern matches nothing)
    the shortest name is preferred, PS4-family builds last. Checking the platform
    marker matters: upstream releases routinely ship ``ftpsrv-ps4.elf`` beside
    the PS5 payload.
    """
    candidates = [asset for asset in assets
                  if isinstance(asset, dict)
                  and asset.get("state", "uploaded") == "uploaded"
                  and (asset.get("name") or "").casefold().endswith(ASSET_SUFFIX)]
    if not candidates:
        return None

    def preferred(pool):
        return min(pool, key=lambda asset: (
            any(marker in asset["name"].casefold() for marker in WRONG_PLATFORM_MARKERS),
            len(asset["name"]),
            asset["name"].casefold(),
        ))

    if pattern:
        matched = [asset for asset in candidates
                   if re.search(pattern, asset["name"], re.IGNORECASE)]
        return preferred(matched or candidates)
    pool = [asset for asset in candidates
            if not any(marker in asset["name"].casefold() for marker in WRONG_PLATFORM_MARKERS)]
    return preferred(pool or candidates)


def checksum_of(asset):
    """The release asset's SHA-256 digest as 64 hex digits, else an empty string."""
    digest = asset.get("digest") or ""
    value = digest.split(":", 1)[1] if digest.startswith("sha256:") else ""
    return value.casefold() if SHA256.fullmatch(value) else ""


def checksum_from_files(assets, asset_name, host):
    """Copy a checksum from an attached ``SHA256SUMS`` / ``*.sha256`` file.

    Forgejo releases carry no API digest. Publishers attach the digest beside the
    build instead, so it is copied rather than computed; an unparseable file
    degrades to no checksum, never to a wrong one.
    """
    for attachment in assets:
        name = (attachment.get("name") or "").casefold()
        if name != "sha256sums" and not name.endswith(".sha256"):
            continue
        try:
            text = http_get_text(attachment.get("browser_download_url") or "", host=host)
        except (OSError, ValueError, URLError):
            continue
        pairs = []
        for line in text.splitlines():
            digest, _, target = line.strip().partition(" ")
            if not SHA256.fullmatch(digest):
                continue
            pairs.append((digest.casefold(),
                          target.lstrip("*").strip().rsplit("/", 1)[-1].casefold()))
        for digest, target in pairs:
            if target and target == asset_name.casefold():
                return digest
        if len(pairs) == 1 and not pairs[0][1]:
            return pairs[0][0]
    return ""


def extra_slots(entries):
    """Slots curated directly in ``catalog-sources.json``'s ``extra_sources``.

    These are repositories that no upstream catalog lists (for example a
    publisher on Forgejo). The entry's own metadata wins over anything derived
    from the repository, so a stable id and a precise asset pattern survive.
    """
    slots = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        identity = repo_identity(entry.get("url"))
        key = repo_key(entry.get("url"))
        if not identity or not key:
            continue
        slot = {
            "url": key,
            "host": identity[0],
            "owner": identity[1],
            "repo": identity[2],
            "sources": ["catalog-sources"],
            "catalog_source": entry.get("evidence") or key,
        }
        for field in ("id", "name", "description", "category",
                      "asset_pattern", "skip", "track_prerelease"):
            if entry.get(field) is not None:
                slot[field] = entry[field]
        slots[key] = slot
    return slots


def format_last_update(stamp):
    """Upstream UTC timestamp → ISO 8601 in UTC+8, matching the Atlas feed."""
    if not stamp:
        return ""
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        return moment.astimezone(UTC_PLUS_8).isoformat(timespec="seconds")
    except (ValueError, TypeError):
        return stamp


def version_of(tag):
    """Strip a project-name prefix when it is followed by ``v<digit>.``."""
    match = re.match(r"^[a-z][a-z0-9-]*-(?=v\d+\.)", tag or "", re.IGNORECASE)
    return tag[match.end():] if match else (tag or "")


def derive_category(name, description):
    """The Atlas category vocabulary, so both feeds never disagree on a project."""
    lowered = name.casefold()
    for pattern, category in CATEGORY_NAME_RULES:
        if re.search(pattern, lowered):
            return category
    text = f"{name} {description}".casefold()
    for pattern, category in CATEGORY_TEXT_RULES:
        if re.search(pattern, text):
            return category
    return CATEGORY_DEFAULT


def slugify(text):
    """The client/Atlas slot slug: lowercase, ``._`` kept, other runs become one dash."""
    out = []
    last_dash = True
    for char in text or "":
        if char.isalnum():
            out.append(char.lower())
            last_dash = False
        elif char in ("_", ".") and out and out[-1] != ".":
            out.append(char)
            last_dash = False
        elif not last_dash:
            out.append("-")
            last_dash = True
    return "".join(out).rstrip("-._") or "payload"


def unique_id(base, used):
    """A slug not yet present in ``used``; a later namesake gets a numeric suffix."""
    base = slugify(base)[:120] or "payload"
    candidate, suffix = base, 2
    while candidate in used:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def resolve_slot(slot, client, metadata):
    """Observe one source repo and shape its newest ELF into a catalog entry.

    GitHub is read through the API client; Forgejo/Gitea hosts (Codeberg and
    theghostonline.dev included) through their public API. Returns ``None`` when
    the repo is skipped, has no eligible release, no ELF asset, or no checksum.
    """
    if slot.get("skip"):
        return None
    repository = f"{slot['owner']}/{slot['repo']}"
    if slot["host"] == "github.com":
        releases = client.request(
            "GET", f"/repos/{repository}/releases?per_page=10"
        )
    else:
        releases = forgejo_releases(slot)
    chosen = None
    for release in eligible_releases(releases, bool(slot.get("track_prerelease"))):
        assets = release.get("assets") or []
        asset = pick_asset(assets, slot.get("asset_pattern") or "")
        if asset is None:
            continue
        url = asset.get("browser_download_url") or ""
        if not pinned_asset_url(url, asset["name"]):
            print(f"Warning: {slot['url']}: release {release.get('tag_name')!r} "
                  "has no pinnable asset URL", file=sys.stderr)
            continue
        checksum = (checksum_of(asset)
                    or checksum_from_files(assets, asset["name"], slot["host"]))
        if checksum:
            chosen = (release, asset, checksum)
            break
    if chosen is None:
        return None
    release, asset, checksum = chosen

    source = release_repo_url(release) or slot["url"]
    if not repo_identity(source):
        source = slot["url"]
    # A renamed repository keeps its catalog id: the last manifest and the feed are
    # also indexed by checksum, which the same release asset still carries.
    known = (metadata.get(repo_key(source)) or metadata.get(slot["url"])
             or metadata.get(checksum) or {})
    name = slot.get("name") or known.get("name") or slot["repo"]
    description = slot.get("description") or known.get("description") or ""
    category = (slot.get("category") or known.get("category")
                or derive_category(name, description))
    url = asset["browser_download_url"]
    filename = asset["name"].casefold()
    if known.get("filename", "").casefold() == filename:
        filename = known["filename"]  # keep the published install name stable
    # Field order matches the published feed, so a refresh only changes values.
    item = {
        "id": slot.get("id") or known.get("id") or slugify(name),
        "name": name,
        "source": source,
        "category": category,
        "version": version_of(release.get("tag_name") or ""),
        "checksum": checksum,
        "last_update": format_last_update(release.get("published_at") or ""),
        "filename": filename,
        "url": url,
        "source_direct": url,
        "description": description,
        "catalog_source": slot.get("catalog_source") or "",
    }
    if release.get("prerelease") is True:
        item["prerelease"] = True
    return item


def build_entries(slots, client, metadata=None, used_ids=()):
    """Resolve every slot concurrently and return installable catalog entries."""
    metadata = metadata or {}
    entries = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = {
            pool.submit(resolve_slot, slot, client, metadata): slot
            for slot in slots.values()
        }
        for future in as_completed(futures):
            slot = futures[future]
            try:
                item = future.result()
            except Exception as error:  # one unreachable repo must not sink the build
                print(f"Warning: Atlas source {slot['url']}: {error}", file=sys.stderr)
                continue
            if item:
                entries.append(item)

    entries.sort(key=lambda entry: (entry["name"].casefold(), entry["source"]))
    used = set(used_ids)
    for entry in entries:
        entry["id"] = unique_id(entry["id"], used)
        used.add(entry["id"])
    return entries
