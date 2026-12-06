import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import atlas_sources
from scripts import build_catalog


CHECKSUM = "a" * 64
OTHER = "b" * 64


def release(tag, names=("Example.elf",), *, prerelease=False, digest=True,
            published="2026-12-05T12:00:00Z"):
    return {
        "tag_name": tag, "published_at": published, "prerelease": prerelease,
        "draft": False,
        "assets": [{
            "name": name, "state": "uploaded",
            "browser_download_url": f"https://github.com/example/tool/releases/download/{tag}/{name}",
            "digest": "sha256:" + CHECKSUM if digest else None,
        } for name in names],
    }


def feed_record(**changes):
    return {
        "id": "other-tool", "name": "Other", "filename": "other.elf",
        "source": "https://github.com/example/other",
        "url": "https://github.com/example/other/releases/download/v1/other.elf",
        "description": "Copy games", "category": "Utilities & Tools",
        "version": "v1", "checksum": OTHER, "last_update": "2026-12-05",
        **changes,
    }


class SourceSlotTests(unittest.TestCase):
    def test_layers_merge_in_order_and_apply_corrections(self):
        additional = ["https://github.com/example/tool"]
        mirrors = [("mirror", ["https://github.com/Example/Tool", "https://github.com/example/other"])]
        corrections = {
            "https://github.com/example/tool": {"asset_pattern": r"^tool\.elf$"},
            "https://github.com/example/orphan": {"skip": True},
            "https://github.com/example/other": {"skip": True},
        }
        slots = atlas_sources.source_slots(
            additional, corrections, mirrors, catalog_source="https://atlas/sources"
        )
        self.assertEqual(len(slots), 2)
        tool = slots["https://github.com/example/tool"]
        self.assertEqual(tool["sources"], ["additional", "mirror"])
        self.assertEqual(tool["asset_pattern"], r"^tool\.elf$")
        self.assertEqual(tool["catalog_source"], "https://atlas/sources")
        self.assertTrue(slots["https://github.com/example/other"]["skip"])

    def test_untrackable_or_short_urls_are_ignored(self):
        slots = atlas_sources.source_slots(
            ["not a url", "https://github.com/someone", None], {}, []
        )
        self.assertEqual(slots, {})

    def test_load_layers_reads_an_atlas_sources_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "manual").mkdir()
            (root / "mirror").mkdir()
            (root / "manual/additional.json").write_text(
                json.dumps(["https://github.com/example/tool"]), encoding="utf-8")
            (root / "manual/manual.toml").write_text(
                '["https://github.com/example/tool"]\nskip = true\n', encoding="utf-8")
            (root / "mirror/mirror.json").write_text(
                json.dumps(["https://github.com/example/other"]), encoding="utf-8")
            additional, corrections, mirrors = atlas_sources.load_layers(root)
        self.assertEqual(additional, ["https://github.com/example/tool"])
        self.assertEqual(corrections["https://github.com/example/tool"], {"skip": True})
        self.assertEqual(mirrors, [("mirror", ["https://github.com/example/other"])])


class ReleaseTests(unittest.TestCase):
    def test_prereleases_need_an_explicit_opt_in(self):
        releases = [release("v2-beta", prerelease=True), release("v1")]
        self.assertEqual(atlas_sources.newest_release(releases, False)["tag_name"], "v1")
        self.assertEqual(atlas_sources.newest_release(releases, True)["tag_name"], "v2-beta")

    def test_drafts_never_ship(self):
        draft = release("v2")
        draft["draft"] = True
        self.assertEqual(atlas_sources.newest_release([draft, release("v1")], True)["tag_name"], "v1")

    def test_asset_pattern_wins_and_ps4_builds_are_last(self):
        assets = release("v1", ("ftpsrv-ps4.elf", "ftpsrv-ps5.elf", "extra.elf"))["assets"]
        self.assertEqual(atlas_sources.pick_asset(assets)["name"], "extra.elf")
        self.assertEqual(
            atlas_sources.pick_asset(assets, r"^ftpsrv-ps5\.elf$")["name"], "ftpsrv-ps5.elf")
        self.assertEqual(atlas_sources.pick_asset(assets, r"^missing\.elf$")["name"], "extra.elf")

    def test_only_uploaded_elf_assets_are_candidates(self):
        assets = release("v1", ("tool.zip",))["assets"]
        self.assertIsNone(atlas_sources.pick_asset(assets))

    def test_publication_time_decides_not_forgejo_list_order(self):
        older = release("v1.0.0", published="2026-11-11T02:30:00Z")
        newer = release("v1.0.1", published="2026-12-01T02:30:00Z")
        self.assertEqual(atlas_sources.newest_release([older, newer], False)["tag_name"], "v1.0.1")

    def test_checksum_is_copied_from_an_attached_sums_file(self):
        assets = release("v1")["assets"] + [{
            "name": "SHA256SUMS",
            "browser_download_url": "https://theghostonline.dev/example/tool/releases/download/v1/SHA256SUMS",
        }]
        with patch.object(atlas_sources, "http_get_text",
                          return_value=f"{CHECKSUM}  Example.elf\n") as fetch:
            self.assertEqual(
                atlas_sources.checksum_from_files(assets, "Example.elf", "theghostonline.dev"),
                CHECKSUM)
        fetch.assert_called_once()


class ForgejoTests(unittest.TestCase):
    def test_forgejo_release_is_resolved_with_a_sums_checksum(self):
        def asset(name):
            return {"name": name, "state": "uploaded", "size": 42,
                    "browser_download_url":
                        f"https://theghostonline.dev/example/tool/releases/download/v1/{name}"}

        forgejo = {
            "tag_name": "v1", "published_at": "2026-12-05T12:00:00Z",
            "prerelease": False, "draft": False,
            "html_url": "https://theghostonline.dev/example/tool/releases/tag/v1",
            "assets": [asset("tool.elf"), asset("tool.zip"), asset("SHA256SUMS")],
        }
        slot = atlas_sources.extra_slots([{
            "url": "https://theghostonline.dev/example/tool",
            "id": "tool", "name": "Tool", "description": "Copy games",
            "category": "Utilities & Tools", "asset_pattern": r"^tool\.elf$",
        }])["https://theghostonline.dev/example/tool"]
        with patch.object(atlas_sources, "forgejo_releases", return_value=[forgejo]), \
                patch.object(atlas_sources, "http_get_text",
                             return_value=f"{CHECKSUM}  tool.elf\n"):
            entry = atlas_sources.build_entries({slot["url"]: slot}, Mock())[0]
        self.assertEqual((entry["id"], entry["checksum"], entry["version"]),
                         ("tool", CHECKSUM, "v1"))
        self.assertEqual(entry["url"],
                         "https://theghostonline.dev/example/tool/releases/download/v1/tool.elf")
        self.assertEqual(entry["catalog_source"], "https://theghostonline.dev/example/tool")

    def test_extra_sources_keep_curated_metadata(self):
        slots = atlas_sources.extra_slots([{
            "url": "https://theghostonline.dev/theghostonline/Ghost-VR",
            "id": "ghost-vr", "name": "Ghost VR", "category": "Utilities & Tools",
            "asset_pattern": r"^tgovr\.elf$", "evidence": "https://example/announcement",
        }])
        slot = slots["https://theghostonline.dev/theghostonline/ghost-vr"]
        self.assertEqual((slot["id"], slot["name"], slot["asset_pattern"],
                          slot["catalog_source"]),
                         ("ghost-vr", "Ghost VR", r"^tgovr\.elf$",
                          "https://example/announcement"))


class ResolveTests(unittest.TestCase):
    def test_resolves_newest_release_into_a_catalog_entry(self):
        client = Mock()
        client.request.return_value = [release("tool-v1.2", ("tool.elf",))]
        metadata = {"https://github.com/example/tool": {
            "id": "tool", "name": "Tool", "description": "Copy games",
            "category": "Utilities & Tools",
        }}
        slots = atlas_sources.source_slots(
            ["https://github.com/example/tool"], {}, [], "https://atlas/sources")
        entry = atlas_sources.build_entries(slots, client, metadata)[0]
        self.assertEqual(entry["id"], "tool")
        self.assertEqual(entry["version"], "v1.2")
        self.assertEqual(entry["checksum"], CHECKSUM)
        self.assertEqual(entry["filename"], "tool.elf")
        self.assertEqual(entry["catalog_source"], "https://atlas/sources")
        self.assertEqual(
            entry["url"],
            "https://github.com/example/tool/releases/download/tool-v1.2/tool.elf")

    def test_skipped_repo_is_not_requested(self):
        client = Mock()
        slots = atlas_sources.source_slots(
            ["https://github.com/example/tool"], {"https://github.com/example/tool": {"skip": True}}, [])
        self.assertEqual(atlas_sources.build_entries(slots, client), [])
        client.request.assert_not_called()

    def test_digestless_release_waits_for_the_published_feed(self):
        client = Mock()
        client.request.return_value = [release("v1", digest=False)]
        slots = atlas_sources.source_slots(["https://github.com/example/tool"], {}, [])
        self.assertEqual(atlas_sources.build_entries(slots, client), [])

    def test_failed_repository_does_not_sink_the_batch(self):
        client = Mock()
        client.request.side_effect = OSError("offline")
        slots = atlas_sources.source_slots(["https://github.com/example/tool"], {}, [])
        self.assertEqual(atlas_sources.build_entries(slots, client), [])

    def test_moving_latest_tag_falls_back_to_a_pinned_release(self):
        latest = release("latest", published="2026-12-01T12:00:00Z")
        stable = release("v1", published="2026-11-01T12:00:00Z")
        client = Mock()
        client.request.return_value = [latest, stable]
        slots = atlas_sources.source_slots(["https://github.com/example/tool"], {}, [])
        entry = atlas_sources.build_entries(slots, client)[0]
        self.assertEqual(entry["version"], "v1")
        self.assertNotIn("/latest/", entry["url"])
        self.assertTrue(atlas_sources.pinned_asset_url(entry["url"], entry["filename"]))
        self.assertFalse(atlas_sources.pinned_asset_url(
            "https://github.com/example/tool/releases/download/latest/tool.elf", "tool.elf"))


class LoadingTests(unittest.TestCase):
    def test_missing_checkout_falls_back_to_the_published_feed(self):
        self.assertEqual(
            build_catalog.load_atlas_entries(
                {"atlas_sources": {"path": "/nonexistent/atlas/sources"}},
                Mock(), [feed_record()], {},
            ),
            [],
        )


class BuildIntegrationTests(unittest.TestCase):
    def source_entry(self, **changes):
        return {
            "id": "tool", "name": "Tool", "filename": "Tool.elf",
            "source": "https://github.com/example/tool",
            "url": "https://github.com/example/tool/releases/download/v2/Tool.elf",
            "source_direct": "https://github.com/example/tool/releases/download/v2/Tool.elf",
            "description": "Copy games", "version": "v2",
            "category": "Utilities & Tools", "checksum": CHECKSUM,
            "last_update": "2026-12-06T00:00:00+08:00",
            "catalog_source": "https://atlas/sources", **changes,
        }

    def test_source_entry_beats_the_stale_published_feed(self):
        stale = feed_record(
            id="tool", name="Tool", source="https://github.com/example/tool",
            url="https://github.com/example/tool/releases/download/v1/Tool.elf",
            filename="Tool.elf", checksum="c" * 64,
        )
        result = build_catalog.build_catalog(
            {"payloads": []}, [stale, feed_record()], [], [], {}, Mock(), "atlas",
            atlas_source_items=[self.source_entry()],
        )
        by_id = {entry["id"]: entry for entry in result["payloads"]}
        self.assertEqual(by_id["tool"]["version"], "v2")
        self.assertEqual(by_id["tool"]["catalog_source"], "https://atlas/sources")
        self.assertIn("other-tool", by_id)

    def test_kernel_and_loader_entries_stay_out_of_the_tool_catalog(self):
        result = build_catalog.build_catalog(
            {"payloads": []}, [feed_record()], [], [], {}, Mock(), "atlas",
            atlas_source_items=[
                self.source_entry(id="kernel", name="Kernel", category="System & Jailbreak"),
                self.source_entry(id="loader", name="Loader", category="Loaders"),
            ],
        )
        self.assertEqual([entry["id"] for entry in result["payloads"]], ["other-tool"])

    def test_duplicate_filenames_are_disambiguated(self):
        result = build_catalog.build_catalog(
            {"payloads": []}, [feed_record()], [], [], {}, Mock(), "atlas",
            atlas_source_items=[
                self.source_entry(),
                self.source_entry(id="tool-2", name="Tool Two",
                                  source="https://github.com/example/tool-two",
                                  url="https://github.com/example/tool-two/releases/download/v2/Tool.elf",
                                  source_direct="https://github.com/example/tool-two/releases/download/v2/Tool.elf",
                                  checksum="d" * 64),
            ],
        )
        filenames = [entry["filename"] for entry in result["payloads"]]
        self.assertEqual(len(filenames), len({name.casefold() for name in filenames}))
        self.assertIn("Tool.elf", filenames)


if __name__ == "__main__":
    unittest.main()
