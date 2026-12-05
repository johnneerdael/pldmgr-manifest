from datetime import date
import io
import json
import os
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

from scripts import build_catalog as catalog
from scripts import discover_payloads as discovery
from scripts import scrape_brewology as brewology


CHECKSUM = "b" * 64
SOURCE = "https://github.com/example/tool"
ASSET = SOURCE + "/releases/download/v1/Example.elf"
PAGE = "https://store.brewology.com/ps5/example-tool/"


def release():
    return {
        "tag_name": "v1", "published_at": "2026-12-05T12:00:00Z",
        "html_url": SOURCE + "/releases/tag/v1", "assets": [{
            "name": "Example.elf", "state": "uploaded",
            "browser_download_url": ASSET, "digest": "sha256:" + CHECKSUM,
        }],
    }


def feed_record(**changes):
    return {
        "id": "tool", "name": "Example", "filename": "renamed.elf", "source": SOURCE,
        "url": ASSET, "description": "Copy games", "category": "Utilities & Tools",
        "version": "v1", "checksum": CHECKSUM, "last_update": "2026-12-05",
        **changes,
    }


class CatalogTests(unittest.TestCase):
    def test_feed_uses_exact_filename_from_release_url(self):
        item = catalog.feed_entry(feed_record(), PAGE)
        self.assertEqual(item["filename"], "Example.elf")
        self.assertEqual(item["catalog_source"], PAGE)
        self.assertIsNone(catalog.feed_entry(feed_record(checksum="unknown"), PAGE))
        self.assertIsNone(catalog.feed_entry(feed_record(source="https://github.com/other/tool"), PAGE))

    def test_merges_sources_by_project_without_overriding_curated_entries(self):
        personal = feed_record(id="my-tool", checksum="a" * 64)
        direct = "https://github.com/example/other"
        atlas = feed_record(id="other", source=direct, url=ASSET.replace(SOURCE, direct))
        scraped = {**atlas, "id": "brewology-other", "catalog_source": PAGE, "checksum": "c" * 64}
        result = catalog.build_catalog(
            {"payloads": [personal]}, [feed_record(), atlas], [scraped], [], {}, Mock(), "atlas"
        )
        self.assertEqual([item["id"] for item in result["payloads"]], ["brewology-other", "my-tool"])

    def test_failed_release_lookup_keeps_previous_approved_entry(self):
        client = Mock()
        client.releases.side_effect = URLError("unavailable")
        previous = feed_record()
        approved = {
            "id": "tool", "repository": "example/tool", "name": "Example",
            "description": "Copy games", "category": "Utilities & Tools",
            "include_prereleases": False,
        }
        result = catalog.build_catalog({"payloads": []}, [feed_record()], [], [approved],
                                       {"tool": previous}, client, "atlas")
        self.assertEqual(result["payloads"], [previous])


class BrewologyTests(unittest.TestCase):
    def test_listing_discards_navigation_and_offsite_links(self):
        page = brewology.Page("""
          <a href="/ps5/tools/">Tools</a>
          <a href="//example.org/ps5/false/">False</a>
          <a href="/ps5/example-tool/">Example</a>
        """)
        self.assertEqual(list(brewology.app_links(brewology.INDEX, page)), [PAGE])

    def test_detail_matches_brewology_file_to_github_release(self):
        page = brewology.Page("""
          <h1>Example v1 by Example Author</h1>
          <meta name="description" content="Copy games">
          <a href="https://github.com/other/site">Other</a>
          <a href="https://github.com/example/tool"><span>Source code</span></a>
          <a href="/dl/42/example.elf">Download</a>
        """)
        client = Mock()
        client.request.return_value = [release()]
        item = brewology.payload_from_page(PAGE, page, client)
        self.assertEqual((item["name"], item["url"], item["checksum"]), ("Example", ASSET, CHECKSUM))
        client.request.assert_called_once_with("GET", "/repos/example/tool/releases?per_page=20")
        client.request.return_value[0]["assets"][0]["name"] = "different.elf"
        self.assertIsNone(brewology.payload_from_page(PAGE, page, client))


class DiscoveryTests(unittest.TestCase):
    since = date(2026, 12, 5)
    now = date(2026, 12, 5)
    reddit = "https://www.reddit.com/r/ps5homebrew/comments/abc123/example/"

    def candidate(self, **changes):
        return {
            "name": "Example", "repository": "example/tool", "announced_on": "2026-12-05",
            "evidence": self.reddit, **changes,
        }

    def verify(self, candidate, sources, client, checksums=()):
        return discovery.verified_candidate(candidate, sources, client, self.since, self.now, checksums)

    def test_request_has_inventory_and_search_budget(self):
        empty = {"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": '{"candidates": []}'}]}
        ]}
        payload = io.BytesIO(json.dumps(empty).encode())
        with patch.object(discovery, "urlopen", return_value=payload) as fetch:
            discovery.search_candidates("test", "test-model", self.since, self.now,
                                        {"j7mbo/nasbridge-ps5"}, {"abc123"})
        request = json.loads(fetch.call_args.args[0].data)
        self.assertIn("j7mbo/nasbridge-ps5", request["input"])
        self.assertIn("abc123", request["input"])
        self.assertIn("after:2026-12-04 before:2026-12-06", request["input"])
        self.assertEqual(request["max_tool_calls"], 4)

    def test_queue_requires_real_evidence_and_matching_upstream_asset(self):
        client = Mock()
        client.request.return_value = [release()]
        source = "https://old.reddit.com/r/ps5homebrew/comments/abc123/alternate_slug"
        self.assertIsNone(self.verify(self.candidate(), set(), client))
        client.request.assert_not_called()
        result = self.verify(self.candidate(), {discovery.url_key(source)}, client)
        self.assertEqual(result["assets"], [{"filename": "Example.elf", "checksum": CHECKSUM}])
        self.assertEqual(result["release"], SOURCE + "/releases/tag/v1")

    def test_rejects_stale_announcement_before_github_lookup(self):
        client = Mock()
        sources = {discovery.url_key(self.reddit)}
        self.assertIsNone(self.verify(self.candidate(announced_on="2026-12-04"), sources, client))
        client.request.assert_not_called()

    def test_rejects_stale_release_and_duplicate_binary(self):
        client = Mock()
        sources = {discovery.url_key(self.reddit)}
        client.request.return_value = [{**release(), "published_at": "2026-12-04T23:59:59Z"}]
        self.assertIsNone(self.verify(self.candidate(), sources, client))
        client.request.return_value = [release()]
        self.assertIsNone(self.verify(self.candidate(), sources, client, {CHECKSUM}))

    def test_selects_recent_elf_release_when_latest_release_has_no_elf(self):
        client = Mock()
        with_elf = release()
        without_elf = {**release(), "published_at": "2026-12-05T13:00:00Z", "tag_name": "v2", "assets": []}
        client.request.return_value = [without_elf, with_elf]
        result = self.verify(self.candidate(), {discovery.url_key(self.reddit)}, client)
        self.assertEqual(result["tag"], "v1")


    def test_known_repo_is_passed_to_search_and_skipped_before_github(self):
        client = Mock()
        item = self.candidate(repository="EXAMPLE/TOOL")
        with (
            patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}),
            patch("sys.argv", ["discover_payloads"]),
            patch.object(discovery, "catalog_inventory", return_value=({"example/tool"}, set(), set())),
            patch.object(discovery, "search_candidates", return_value=([item], set())) as search,
            patch.object(discovery, "GitHub", return_value=client),
            patch.object(discovery, "write_json"),
        ):
            discovery.main()
        since, through = search.call_args.args[2:4]
        self.assertEqual(since, through)
        self.assertIn("example/tool", search.call_args.args[4])
        client.request.assert_not_called()
