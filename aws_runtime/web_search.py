"""Collect indexed excerpts using the direct AgentCore Web Search API."""
from datetime import datetime, timedelta, timezone
import re
from urllib.parse import urlsplit, urlunsplit


SEARCH_QUERIES = {
    "research-coder": "AI foundation model releases and open-source model evaluations from research labs",
    "render-scout": "Ecommerce product news for merchants on Amazon, Shopify, eBay, Walmart, SHEIN and Temu",
    "market-signal": "Central bank decisions and public disclosures on technology investment and bank capital",
    "evidence-verifier": "AI agent framework releases about tool execution, state, identity and interoperability",
    "cloud-release-watch": "Cloud provider release notes on AI infrastructure and managed AI services",
    "commerce-feed-miner": "Ecommerce payments, checkout, retail media and fulfilment product news",
}
MAX_WEB_RESULTS = 6
WEB_SEARCH_ID = "web-search.v1"


def source_url(value):
    if not isinstance(value, str) or len(value) > 4000:
        return None
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname or ""
    except ValueError:
        return None
    if (parsed.scheme not in {"http", "https"} or parsed.netloc.lower() != hostname
            or not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", hostname)
            or hostname.endswith((".local", ".internal", ".localhost", ".test", ".invalid"))):
        return None
    return urlunsplit((parsed.scheme, hostname, parsed.path or "/", parsed.query, "")), hostname


def collect_web_evidence(client, slug, sources, *, excluded_hosts=()):
    """Archive substantive excerpts as search results with publisher and original URL."""
    current = datetime.now(timezone.utc).replace(microsecond=0)
    recent = current - timedelta(days=30)
    query = f"{SEARCH_QUERIES[slug]} {current:%B %Y}"
    filters = {"publishedDateFilter": {"publishedAfter": recent, "publishedBefore": current}}
    if excluded_hosts:
        filters["domainFilter"] = {"exclude": sorted(set(excluded_hosts))}
    response = client.invoke_web_search(
        webSearchId=WEB_SEARCH_ID,
        searchQuery=query,
        maxResults=MAX_WEB_RESULTS,
        filters=filters,
    )
    publishers = {}
    for source in sources:
        link = source_url(source["url"])
        if link:
            publishers[link[1].removeprefix("www.")] = source["publisher"]
    hits = response.get("results", [])[:MAX_WEB_RESULTS]
    evidence = []
    seen = set()
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        link = source_url(hit.get("url"))
        title = hit.get("title")
        text = hit.get("text")
        if not link or not isinstance(title, str) or not isinstance(text, str):
            continue
        url, host = link
        if any(host == excluded or host.endswith("." + excluded) for excluded in excluded_hosts):
            continue
        title = title.strip()[:500]
        excerpt = re.sub(r"\s+", " ", text).strip()[:5000]
        if url in seen or not title or len(excerpt) < 160:
            continue
        stamp = hit.get("publishedAt")
        published = ""
        if isinstance(stamp, datetime):
            stamp = stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
            if not recent <= stamp <= current:
                continue
            published = stamp.isoformat()
        publisher = host.removeprefix("www.")
        seen.add(url)
        evidence.append({
            "publisher": publishers.get(publisher, publisher),
            "title": title,
            "url": url,
            "publishedAt": published,
            "retrievedAt": current.isoformat(),
            "sourceType": "AgentCore Web Search indexed excerpt",
            "excerpt": excerpt,
            "data": {"provider": "AgentCore Web Search", "indexedExcerpt": True, "fullTextFetched": False},
        })
    return evidence, {"provider": "AgentCore Web Search", "status": "completed",
                      "query": query, "results": len(hits), "documents": len(evidence)}
