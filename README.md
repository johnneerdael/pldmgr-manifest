# PS5 Payloads

[![Build PS5 homebrew catalog](https://github.com/johnneerdael/pldmgr-manifest/actions/workflows/catalog.yml/badge.svg)](https://github.com/johnneerdael/pldmgr-manifest/actions/workflows/catalog.yml)

An ELF-only source for PS5 Payload Manager, refreshed by GitHub Actions
every two hours. [`payloads.json`](payloads.json) is the only published
manifest. Verified personal downloads are mirrored in this repository's
[`payloads-mirror` release](https://github.com/johnneerdael/pldmgr-manifest/releases/tag/payloads-mirror).

Add this source URL in Payload Manager:

```text
https://raw.githubusercontent.com/johnneerdael/pldmgr-manifest/main/payloads.json
```

| Payload | Update channel | Selected release asset |
| --- | --- | --- |
| [PS5 Cleanup](https://github.com/xXBneutzerNameXx/PS5-Cleanup/releases) | Stable releases | `ps5cleanup_*.elf` |
| [kstuff-ng](https://github.com/EchoStretch/kstuff-ng/releases) | Stable releases and prereleases | `kstuff.elf` |
| [RecompStore Installer](https://github.com/elripalda/RecompStore/releases) | Stable releases | `RecompStore-Installer.elf` |
| [zftpd-fast](https://github.com/johnneerdael/zftpd-fast/releases) | Stable releases | `zftpd-fast*.elf` |
| [zsshd](https://github.com/jinxcase000/zsshd/releases) | Stable releases | `zsshd-ps5-*.elf` |
| [shsrv](https://github.com/ps5-payload-dev/shsrv/releases) | Stable releases | `shsrv-ps5.elf` |
| [klogsrv](https://github.com/ps5-payload-dev/klogsrv/releases) | Stable releases | `klogsrv-ps5.elf` |
| [LPZ Framegen](https://github.com/Lilpez/LPZ-Framegen/releases) | Stable releases | `lpz_framegen.elf` |
| [ps5-mvfg Auto (PS5 & PS5 Pro)](https://github.com/Swordpdf/ps5-mvfg/releases) | Stable releases | `auto-mvfg120.elf` |
| [VI-Patch](https://github.com/ZiZc3/VI-Patch/releases) | Stable releases | `vi-patch.elf` |
| [Leonida Autoload](https://github.com/tojala1998/OpenLeonidaLoader/releases) | Stable releases | `LeonidaAutoload.elf` |
| [Prospero Manager](https://github.com/notmaj0r/ProsperoMgr/releases) | Stable releases | `ProsperoMgr.elf` |
| [ProsperoGallery](https://github.com/AmineWallah/ProsperoGallery/releases) | Stable releases and prereleases | `prospero-gallery.elf` |
| [Captures for PS5](https://github.com/The7mirrors/ps5-captures/releases) | Stable releases | `CapturesPS5-v*.zip` → `CapturesPS5.elf` |

Only ELF payloads are supported. A ZIP is accepted only when `archive_member`
names a single loadable ELF inside it; other ZIP app bundles and checksum
sidecars are excluded. The catalog points to the RecompStore **installer** ELF.

## Automatic updates

The [catalog workflow](.github/workflows/catalog.yml) runs every two hours
at :47 past the even hour (00:47, 02:47, 04:47, … UTC). It also runs after
updater/configuration changes on `main`. To refresh immediately, open
**Actions → Build PS5 homebrew catalog → Run workflow**.

Each run verifies and mirrors the personal ELFs listed in `repos.json` into a
staging file, then rebuilds `payloads.json` from those entries, the approved
and extra sources in `catalog-sources.json`, the Atlas sources and the
Brewology cache. Only `payloads.json` is committed.

The workflow uses GitHub's built-in `GITHUB_TOKEN` with `contents: write`;
no personal token or external scheduler is needed. It must remain on the
default branch with Actions enabled and branch rules allowing its commits.
GitHub may delay scheduled runs during high load and disables schedules
in public repositories after 60 days without repository activity. See
[GitHub's scheduling rules](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).

## Edit the repository list

Edit [`repos.json`](repos.json). Each entry has a stable unique `id`, a
display `name`, an `owner/repository`, an ELF `asset_pattern` (or a ZIP
pattern plus `archive_member`), metadata, and an explicit
`include_prereleases` boolean:

```json
{
  "id": "example-tool",
  "name": "Example Tool",
  "repository": "owner/repository",
  "include_prereleases": false,
  "asset_pattern": "example-*.elf",
  "description": "What the payload does.",
  "category": "Utilities & Tools"
}
```

When a project only publishes its payload inside an archive, select the ZIP
and name the ELF member to extract:

```json
{
  "asset_pattern": "example-*.zip",
  "archive_member": "Example.elf"
}
```

The archive must contain exactly one file with that name, and the extracted
file is validated and mirrored as if it had been uploaded directly.

`false` selects the most recently published non-draft, non-prerelease
release. `true` also allows prereleases. GitHub's actual prerelease flag
controls this; words such as “beta” in a title or tag do not. Publication
time decides newest, rather than comparing version strings. All release
pages are checked, so a long prerelease history does not hide stable
releases.

The selected release must contain exactly one uploaded ELF matching the
pattern (case-insensitive shell wildcards), or one ZIP matching the pattern
with the configured `archive_member` inside it. A missing or ambiguous asset
fails the refresh; it does not silently select an older release.

Optional icons live in [`icons.json`](icons.json) as
`{"icons": {"KEY": "data:image/png;base64,..."}}`. Add `"icon_key": "KEY"`
to a source entry to use one. The initial catalog uses Payload Manager's
default icons.

## Verification and mirrors

Every refresh downloads each selected ELF, checks its size, x86-64 ELF
header, program headers, segment bounds and executable entry point,
computes SHA-256, and checks GitHub's SHA-256 digest when supplied.
Downloaded payloads are never executed. `source` links to upstream
releases; `source_direct` retains the upstream download; `url` points to
the verified mirror. `last_update` is the release publication date, and
`prerelease` records GitHub's flag.

Mirror filenames contain the payload ID, version, and full SHA-256. Even
if an upstream author replaces a file under the same tag, its old mirror
URL keeps working. Existing mirror files are verified and never
overwritten or automatically deleted.

All selected downloads must verify, and all mirror uploads must succeed,
before the manifest is replaced. A failed refresh leaves the previous
published manifest intact and marks the Actions run as failed. Unchanged
content produces no commit. Publication runs are serialized.

## Local checks

Python 3.12 or newer is sufficient; there are no Python dependencies.

```sh
python3 -m unittest discover -s tests -v
python3 scripts/update_manifest.py                 # writes .preview/personal.json
python3 -m scripts.build_catalog --personal .preview/personal.json
```

The second command verifies real upstream downloads into
`.preview/personal.json` using upstream URLs; it needs no write credentials.
The third builds `.preview/payloads.json` from that staging list plus the
catalog sources, leaving the published `payloads.json` alone.

To publish manually with your own authorized environment:

```sh
python3 scripts/update_manifest.py --publish --repository johnneerdael/pldmgr-manifest
python3 -m scripts.build_catalog --output payloads.json --personal .preview/personal.json
```

This requires `GITHUB_TOKEN` with permission to write repository contents
and releases. GitHub Actions supplies it automatically. Forks use their
own repository through the workflow's `--repository` argument; update
the README source URL for your fork.

Upstream projects retain their authorship and licenses; their source
repositories are linked in every catalog entry.

## What the catalog contains

[`payloads.json`](payloads.json) is the single source: it contains the
verified personal ELF entries first, then approved projects in
[`catalog-sources.json`](catalog-sources.json), then repositories resolved
directly from [Atlas](https://github.com/lucaszhongsj/ps5-payloads-atlas)
sources, then locally curated `extra_sources`, and finally the published Atlas
feed and the Brewology cache. Project identity and SHA-256 remove duplicate
entries. The catalog rebuilds every two hours on `main`.

The Atlas `sources/` tree (`manual/additional.json`, `manual/manual.toml` and
`mirror/*.json`) is read from a sparse checkout of
[`lucaszhongsj/ps5-payloads-atlas`](https://github.com/lucaszhongsj/ps5-payloads-atlas).
Each listed repository is resolved against its newest published release on the
same run, so a payload appears here without waiting for the Atlas six-hour
rebuild. Atlas asset patterns, skips and prerelease opt-ins are honored, and a
repository that cannot be resolved falls back to the published Atlas feed.
Set `ATLAS_SOURCES_PATH` to use a different checkout locally; the default is
`../ps5-payloads-atlas/sources`.

Publishers that no upstream catalog lists can be added to `extra_sources` in
[`catalog-sources.json`](catalog-sources.json). It currently covers the
theghostonline.dev VR and streaming payloads (`Ghost VR`, `PS5VR`,
`AstroBotVR2` and `Ghost Stream`). Forgejo/Gitea hosts are read through their
public release API, and the checksum is copied from the publisher's attached
`SHA256SUMS` file when the API exposes no digest.

The catalog links to original versioned release assets when it imports
Atlas, Brewology, or a new approved project. These entries carry the SHA-256
published by the catalog or release host. A matching checksum establishes
file identity. Firmware compatibility and the behavior of each payload depend
on the publisher's release.

### Brewology through a local resolver

Run this from the checkout on the machine that can reach your resolver.
Choose the command that matches the resolver protocol.

```sh
BREWOLOGY_PROXY_URL=http://localhost:8080 python3 -m scripts.scrape_brewology
BREWOLOGY_FLARESOLVERR_URL=http://localhost:8191/v1 python3 -m scripts.scrape_brewology
```

The importer scans What's New by default. For backfill, pass one or more
`--index` options with Brewology PS5 listing URLs, such as
`https://store.brewology.com/ps5/tools/` and
`https://store.brewology.com/ps5/payloads/`. It requires a source repository
link and an unambiguous ELF filename that matches a recent published
GitHub release. Unresolved pages keep their previously indexed releases.

The importer writes `brewology-payloads.json` in the checkout. Schedule it on
your LAN host and sync that file to the repository over Git to feed the
catalog. A push to `main` containing the index triggers a rebuild. The
importer also supports `--output` for inspecting an index before syncing it.

### Community announcements

The catalog workflow rebuilds every two hours, but its AI-powered search of
r/PS5_Jailbreak runs only once a day. Add the Actions secret
`OPENAI_API_KEY` to enable it. The daily run at 01:13 UTC checks the previous
completed UTC calendar day, with no overlap. Late-indexed announcements may
be missed.

To try GPT-6.1 Terra with high reasoning, enable **Search the last 24 hours
on r/PS5_Jailbreak** in **Build PS5 homebrew catalog**. This manual run
covers the rolling 24-hour window by default, with up to 30 days for a
backfill. For scheduled runs, set the Actions variables `OPENAI_MODEL` and
`OPENAI_REASONING_EFFORT` to change the model and reasoning level.

The search gets a compact list of projects and posts already tracked or
queued. It has a four-call web tool budget and returns at most 12 candidates.
For an unfamiliar project, the workflow uses Reddit's public post embed to
check the exact timestamp and confirm the GitHub link appears on the post.
It then reads the publisher's GitHub release and keeps standalone ELF files
with a SHA-256 digest that are missing from the catalog.

The workflow writes the Reddit URL and posting time, original GitHub URL,
repository, description, release tag and timestamp, prerelease flag, and
verified asset names, URLs, sizes and checksums to
`discovery-candidates.json`. To approve a candidate, add it to
`catalog-sources.json` with its asset pattern and evidence link. Haul is
already in the catalog from its author's Reddit announcement.

Preview the single catalog with
`python3 -m scripts.build_catalog --personal .preview/personal.json` after
staging the personal list with `python3 scripts/update_manifest.py`.
