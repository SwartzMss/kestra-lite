"""Git and MediaWiki integrations reused from the documentation prototype."""

import json
import os
import subprocess
from html import unescape
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], encoding="utf-8", timeout=60
    ).strip()


def wiki_sources(endpoint, query, limit):
    url = urlsplit(endpoint)
    if url.scheme != "https" or not url.hostname or url.query or url.fragment:
        raise ValueError("请提供 HTTPS MediaWiki API 地址，例如 https://wiki.example/api.php。")
    parameters = urlencode({
        "action": "query", "generator": "search", "gsrsearch": query,
        "gsrlimit": limit, "gsrnamespace": 0, "prop": "info|extracts",
        "inprop": "url", "exintro": 1, "explaintext": 1, "exchars": 2400,
        "exlimit": limit, "format": "json", "formatversion": 2,
    })
    headers = {"User-Agent": "DocFlow/0.1 (repository documentation)"}
    token = os.environ.get("DOCFLOW_WIKI_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(f"{endpoint}?{parameters}", headers=headers)
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, request, fp, code, msg, headers, newurl):
            return None

    with build_opener(NoRedirect).open(request, timeout=30) as response:
        payload = json.load(response)
    if "error" in payload:
        raise ValueError(f"Wiki 请求失败：{payload['error'].get('code', 'unknown')}")
    pages = sorted(payload.get("query", {}).get("pages", []), key=lambda p: p.get("index", 0))
    return [
        {"title": page["title"], "url": page["fullurl"], "excerpt": unescape(page["extract"])}
        for page in pages
        if page.get("extract") and urlsplit(page.get("fullurl", "")).scheme in {"https", "http"}
    ]
