"""Retrieve public snippets for a human's explicit Desk Ask query."""

from __future__ import annotations

import http.client
import json
import re
from urllib.parse import urlsplit

MAX_QUERY = 360
MAX_RESPONSE = 128 * 1024
MAX_RESULTS = 3
QUERY = re.compile(
    r"^\s*(?:web[ \t]*:[ \t]*|(?:please[ \t]+)?(?:search|check|look up)[ \t]+"
    r"(?:the[ \t]+)?(?:public[ \t]+)?(?:web|internet)[ \t]+for[ \t]+)([^\r\n]+)",
    re.IGNORECASE | re.MULTILINE,
)


def public_query(question):
    match = QUERY.search(question)
    query = match[1].strip() if match else ""
    return query if 0 < len(query) <= MAX_QUERY else None


def _results(raw):
    text = raw.decode("utf-8")
    if text.lstrip().startswith("{"):
        events = [json.loads(text)]
    else:
        events = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: {")]
    results = {}
    for event in events:
        result = event.get("result") if isinstance(event, dict) and event.get("id") == 1 else None
        if not isinstance(result, dict) or result.get("isError"):
            continue
        content = result.get("content")
        if not isinstance(content, list):
            continue
        for item in content:
            if (
                not isinstance(item, dict)
                or item.get("type") != "text"
                or not isinstance(item.get("text"), str)
            ):
                continue
            for block in item["text"].split("\n\n---\n\n"):
                url = re.search(r"^URL:[ \t]*(\S+)", block, re.MULTILINE)
                excerpt = re.search(
                    r"^(?:Highlights|Text):\s*(.+)", block, re.MULTILINE | re.DOTALL
                )
                if not url or not excerpt:
                    continue
                url = url[1]
                try:
                    parsed = urlsplit(url)
                    if (
                        parsed.scheme not in {"https", "http"}
                        or not parsed.hostname
                        or parsed.username is not None
                        or len(url) > 2048
                        or url in results
                    ):
                        continue
                except ValueError:
                    continue
                title = re.search(r"^Title:[ \t]*(.+)$", block, re.MULTILINE)
                results[url] = {
                    "id": f"web{len(results) + 1}",
                    "title": title[1].strip()[:200] if title else parsed.hostname,
                    "url": url,
                    "text": excerpt[1].strip()[:2500],
                }
                if len(results) >= MAX_RESULTS:
                    return list(results.values())
    return list(results.values())


def search(query):
    if not query or len(query) > MAX_QUERY or "\n" in query or "\r" in query:
        raise ValueError("Use a short public web query on one line")
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "web_search_exa",
            "arguments": {"query": query, "numResults": MAX_RESULTS},
        },
    }
    connection = http.client.HTTPSConnection("mcp.exa.ai", timeout=8)
    try:
        connection.request(
            "POST",
            "/mcp",
            json.dumps(request),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
        with connection.getresponse() as response:
            if response.status != 200:
                raise RuntimeError(f"Public web search returned HTTP {response.status}")
            raw = response.read(MAX_RESPONSE + 1)
    finally:
        connection.close()
    if len(raw) > MAX_RESPONSE:
        raise ValueError("Public web search exceeded the response limit")
    return _results(raw)
