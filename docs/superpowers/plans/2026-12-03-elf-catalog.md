# Personal ELF Catalog Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Publish the three approved ELF sources with per-repository prerelease policy and verified four-hour GitHub Actions updates.

**Architecture:** A standard-library Python updater reads `repos.json`, lists all GitHub releases, selects the newest eligible release and its unique ELF, downloads and hashes it, then publishes immutable mirror assets before replacing `manifest.json`. GitHub Actions commits the result only when changed.

**Tech Stack:** Python 3.12+, unittest, GitHub REST API, GitHub Actions.

**Spec:** `docs/release-survey.md`, approved by the user with later ELF-only scope correction.

## Global Constraints

- Exactly PS5-Cleanup (stable), kstuff-ng (stable and prerelease), RecompStore installer (stable).
- Only `.elf` payloads; exclude drafts and use GitHub's prerelease flag.
- Schedule `17 */4 * * *` UTC plus manual dispatch and configuration/updater pushes.
- Publish to `johnneerdael/pldmgr-manifest`; mirror release `payloads-mirror`.
- No dependencies or personal token required; never run downloaded files.
- Failed refreshes preserve the old manifest; never overwrite existing mirror bytes.

## Review Focus

- Stable release beyond the first API page must still be found.
- Newest eligible release lacking its ELF must fail without silently choosing an older release.
- An upstream asset replaced under the same tag must get a different mirror filename.
- Existing corrupt or incomplete mirror assets must fail without damaging the old manifest.
- A failure on the last repository or upload must leave the entire prior manifest unchanged.

### Task 1: Release and asset selection

**Files:** `scripts/update_manifest.py`, `tests/test_update_manifest.py`, `repos.json`, `icons.json`.
**Interfaces:** `validate_config(config: dict) -> list[dict]`; `select_release(releases: list[dict], include_prereleases: bool) -> dict`; `select_asset(release: dict, pattern: str) -> dict`.

- [ ] Write selection/configuration tests, including drafts, unsorted releases, beta titles, missing/ambiguous ELF assets, unsafe IDs, and duplicate IDs.
- [ ] Run `python3 -m unittest discover -s tests -v`; expected missing implementation failures.
- [ ] Implement selection and validation, plus the three requested source entries.
- [ ] Run the same command; expected all selection tests pass. Commit.

### Task 2: Download, verification, and publishing

**Files:** `scripts/update_manifest.py`, `tests/test_update_manifest.py`.
**Interfaces:** `GitHub.releases(repository: str) -> list[dict]`; `GitHub.download(url: str) -> bytes`; `GitHub.mirror(repository: str, tag: str, files: dict[str, bytes]) -> None`; `update(config: dict, client: GitHub, output: Path, publish: bool) -> dict`.

- [ ] Write behavioral tests for paginated release discovery, digest/ELF rejection, complete manifest output, stable preview output, immutable filenames on same-tag changes, all-or-nothing updates, and verified reuse of existing mirror assets.
- [ ] Run the suite; expected failures for missing updater behavior.
- [ ] Implement authenticated API calls, unauthenticated public downloads, mirror asset reuse/verification, and deterministic atomic manifest writes. Add CLI preview/publish modes.
- [ ] Run the suite; expected all tests pass. Commit.

### Task 3: Automation and documentation

**Files:** `.github/workflows/update.yml`, `.github/workflows/test.yml`, `README.md`, `.gitignore`, `manifest.json`.
**Interfaces:** workflow runs `python3 scripts/update_manifest.py --publish`; repository and token come from GitHub Actions environment. Local CLI without `--publish` uses upstream URLs.

- [ ] Add scheduled/manual/push update workflow with serialized writes, tests before publication, and changed-only commit/push; add read-only pull-request tests.
- [ ] Generate a preview from real sources and verify ELF headers and SHA-256 values; expected exactly three payloads with original URLs.
- [ ] Document source edits, prerelease policy, adding the raw manifest URL, local preview, mirror naming, failure behavior, and GitHub scheduling limitations. Commit.

### Task 4: Review, publish, and live verification

**Files:** all deliverables; target repository default branch.

- [ ] Run unit tests, Python compilation, workflow validation, and an independent branch review; resolve material findings.
- [ ] Publish verified files through the connected GitHub tools without overwriting existing remote work; inspect current branch state first.
- [ ] Observe the initial push-triggered workflow to terminal success; inspect jobs/logs on failure and fix the root cause.
- [ ] Fetch the published manifest and verify exactly the requested entries, release policies, mirror URLs, and SHA-256 of all three live downloads. Confirm the scheduled workflow is enabled. Record completion only after these checks pass.
