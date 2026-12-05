#!/usr/bin/env python3
"""Discover PS5 ELF releases through Brewology and resolve them to publisher assets."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import URLError
from urllib.parse import unquote, urljoin, urlsplit
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from scripts.build_catalog import github_repo, is_homebrew_tool, release_entry, write_json
from scripts.update_manifest import GitHub, select_release


STORE = "https://store.brewology.com"
INDEX = STORE + "/ps5/new/"
OUTPUT = Path("brewology-payloads.json")
INDEX_SLUGS = {"apps", "emulators", "games", "guides", "new", "payloads", "tools"}
MAX_PAGE_BYTES = 4 * 1024 * 1024


class Page(HTMLParser):
    def __init__(self, content):
        super().__init__()
        self.links = []
        self.source_links = []
        self.anchor = None
        self.anchor_text = ""
        self.description = ""
        self.title = ""
        self.in_title = False
        self.feed(content)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and attrs.get("href"):
            self.anchor = attrs["href"]
            self.anchor_text = ""
            self.links.append(self.anchor)
        if tag == "meta" and attrs.get("name", "").lower() == "description":
            self.description = attrs.get("content", "")
        if tag == "h1":
            self.in_title = True

    def handle_endtag(self, tag):
        if tag == "a":
            if self.anchor and "source code" in self.anchor_text.casefold():
                self.source_links.append(self.anchor)
            self.anchor = None
        if tag == "h1":
            self.in_title = False

    def handle_data(self, data):
        if self.anchor:
            self.anchor_text += data
        if self.in_title:
            self.title += data


class Brewology:
    def __init__(self):
        self.resolver = os.getenv("BREWOLOGY_FLARESOLVERR_URL")
        proxy = os.getenv("BREWOLOGY_PROXY_URL")
        self.open = build_opener(ProxyHandler({"https": proxy})).open if proxy else urlopen

    def page(self, url):
        if not url.startswith(STORE + "/ps5/"):
            raise ValueError("Expected a Brewology PS5 page URL")
        if self.resolver:
            request = Request(self.resolver, method="POST",
                              headers={"Content-Type": "application/json"},
                              data=json.dumps({"cmd": "request.get", "url": url,
                                               "maxTimeout": 45000}).encode())
            with urlopen(request, timeout=60) as response:
                data = json.loads(response.read(MAX_PAGE_BYTES))
            if data.get("status") != "ok" or data["solution"].get("status") != 200:
                raise ValueError("Resolver did not return Brewology HTML")
            return Page(data["solution"]["response"])
        request = Request(url, headers={"User-Agent": "pldmgr-manifest"})
        with self.open(request, timeout=30) as response:
            return Page(response.read(MAX_PAGE_BYTES).decode("utf-8", errors="replace"))


def app_links(index, page):
    for href in page.links:
        url = urljoin(index, href)
        parsed = urlsplit(url)
        match = re.fullmatch(r"/ps5/([a-z0-9-]+)/", parsed.path)
        if match and parsed.netloc == "store.brewology.com" and match[1] not in INDEX_SLUGS:
            yield STORE + parsed.path


def payload_from_page(url, page, client):
    filenames = set()
    repositories = {}
    for href in page.links:
        parsed = urlsplit(urljoin(url, href))
        filename = unquote(parsed.path.rsplit("/", 1)[-1])
        if filename.lower().endswith(".elf") and (
                (parsed.netloc == "store.brewology.com" and parsed.path.startswith("/dl/"))
                or (parsed.netloc == "github.com" and "/releases/download/" in parsed.path)):
            filenames.add(filename.casefold())
    for href in page.source_links or page.links:
        if (repo := github_repo(href)) and len(urlsplit(href).path.strip("/").split("/")) == 2:
            repositories[repo.casefold()] = repo
    if not filenames or len(repositories) != 1:
        return None
    repository = next(iter(repositories.values()))
    releases = client.request("GET", f"/repos/{repository}/releases?per_page=20")
    matching = [
        release for release in releases if not release.get("draft")
        and any(asset["name"].casefold() in filenames for asset in release["assets"])
    ]
    if not matching:
        return None
    version_in_title = [
        release for release in matching
        if re.search(r"\s" + re.escape(release["tag_name"]) + r"(?:\s|$)", page.title, re.IGNORECASE)
    ]
    release = select_release(version_in_title or matching, include_prereleases=True)
    matches = [asset["name"] for asset in release["assets"] if asset["name"].casefold() in filenames]
    if len(matches) != 1 or any(char in matches[0] for char in "/\\*?[]"):
        return None
    version = release["tag_name"]
    title = re.split(r"\s+" + re.escape(version) + r"(?:\s|$)", page.title.strip(), maxsplit=1,
                     flags=re.IGNORECASE)[0]
    name = title or repository.split("/")[1]
    description = page.description or name
    category = "Utilities & Tools"
    if not is_homebrew_tool(name, description, category):
        return None
    entry = {
        "id": "brewology-" + url.rstrip("/").rsplit("/", 1)[-1],
        "name": name, "description": description, "category": category,
        "repository": repository, "evidence": url, "asset_pattern": matches[0],
        "include_prereleases": bool(release.get("prerelease")),
    }
    # The store and upstream must agree on the exact ELF in this release.
    return release_entry(client, entry, release=release)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", action="append", help="Brewology listing to scan, repeatable")
    parser.add_argument("--limit", type=int, default=120, help="Maximum app pages per run")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    brewology = Brewology()
    client = GitHub(os.getenv("GITHUB_TOKEN", ""))
    pages = dict.fromkeys(url for index in args.index or [INDEX]
                          for url in app_links(index, brewology.page(index)))
    if not pages:
        raise ValueError("No Brewology app pages found; leaving the previous index intact")
    entries = {}
    if args.output.exists():
        entries = {item["id"]: item for item in json.loads(
            args.output.read_text(encoding="utf-8"))["payloads"]}

    def resolve(url):
        try:
            return payload_from_page(url, brewology.page(url), client)
        except (ValueError, KeyError, OSError, URLError) as error:
            print(f"Skipping {url}: {error}", file=sys.stderr)
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        for item in pool.map(resolve, list(pages)[:args.limit]):
            if item:
                entries[item["id"]] = item
    if not entries:
        raise ValueError("No Brewology listings matched upstream ELF assets")
    write_json(args.output, {"payloads": [entries[key] for key in sorted(entries)]})
    print(f"Wrote {len(entries)} Brewology entries to {args.output}")


if __name__ == "__main__":
    main()
