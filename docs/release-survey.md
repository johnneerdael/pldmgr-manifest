# Approved personal ELF catalog

Approved 2026-12-03, with subsequent instructions to remove ProsperoStore
and include only repositories providing ELF payloads. Publish when ready
to https://github.com/johnneerdael/pldmgr-manifest.

| Source | Include GitHub prereleases | Observed release | ELF selection |
| --- | --- | --- | --- |
| [PS5-Cleanup](https://github.com/xXBneutzerNameXx/PS5-Cleanup/releases) | No | v1.4 | `ps5cleanup_*.elf` |
| [kstuff-ng](https://github.com/EchoStretch/kstuff-ng/releases) | Yes | v1.03 | `kstuff.elf` |
| [RecompStore](https://github.com/elripalda/RecompStore/releases) | No | v3.0.0 | `RecompStore-Installer.elf` |

Observed versions are examples, not pins. Use GitHub's prerelease flag,
exclude drafts, and choose the most recently published eligible release.
A release without exactly one matching ELF fails the update visibly;
never substitute a ZIP, checksum sidecar, source archive, or older release.
Only ELF files belong in this catalog.

Use editable `repos.json`, a Python standard-library updater, and GitHub
Actions every four hours (`17 */4 * * *` UTC), on manual dispatch, and on
updater/configuration changes. Generate `manifest.json` in the user's
example format with `name`, `icons_url`, and `payloads`. Entries include
identity, version, date, category, description, original release/download
URLs, mirror URL, filename, and a SHA-256 calculated from downloaded bytes.
Static icons may be supplied through `icons.json`.

Mirror the verified ELF files in a `payloads-mirror` release. Use filenames
including version and checksum so replacing an upstream asset never
overwrites a file referenced by a previously published manifest. Upload
all needed assets before writing the new manifest. On a download,
selection, verification, or upload error, leave the prior manifest intact.
Serialize publishing runs; commit generated JSON only when it changes.

Local preview mode must work without GitHub write credentials and use
real upstream URLs. Publishing runs use GitHub Actions' own `GITHUB_TOKEN`
with `contents: write`; no personal access token is required. Add a read-only
test workflow for pull requests and pushes. Do not execute downloaded ELFs.

Verify release policy, pagination, ELF selection, SHA-256, failure behavior,
idempotence, mirror uploads, and the live first GitHub Actions run. Fetch
the published manifest and verify its three downloads against their hashes.

The schedule must be on the remote default branch. GitHub may delay runs
and disables schedules in public repos after 60 days without repository
activity. See [GitHub schedule documentation](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).
