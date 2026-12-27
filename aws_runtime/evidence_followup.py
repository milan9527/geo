"""Expand collected article links within the public source registry."""
from html.parser import HTMLParser
import re
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.robotparser import RobotFileParser


class SameDocumentOnly(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ArticleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.excluded = []
        self.region = []
        self.parts = {"article": [], "main": [], "body": []}
        self.paragraph = False

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "nav", "header", "footer", "aside", "noscript", "template"}:
            self.excluded.append(tag)
        if tag in self.parts:
            self.region.append(tag)
        if tag == "p":
            self.paragraph = True

    def handle_endtag(self, tag):
        if self.excluded and self.excluded[-1] == tag:
            self.excluded.pop()
        if self.region and self.region[-1] == tag:
            self.region.pop()
        if tag == "p":
            self.paragraph = False

    def handle_data(self, data):
        if self.excluded or not self.region:
            return
        region = self.region[-1]
        if region != "body" or self.paragraph:
            self.parts[region].append(data)

    def text(self):
        for tag in ("article", "main", "body"):
            result = re.sub(r"\s+", " ", " ".join(self.parts[tag])).strip()
            if len(result) >= 450:
                return result
        return ""


def https_host(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.netloc.lower() == parsed.hostname:
            return parsed.hostname
    except (TypeError, ValueError, AttributeError):
        pass
    return None


def _read(opener, url, agent, deadline, *, max_bytes, allowed_types):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Evidence fetch deadline reached")
    request = Request(url, headers={"User-Agent": agent, "Accept": ", ".join(allowed_types)})
    with opener.open(request, timeout=min(7, remaining)) as response:
        if response.headers.get_content_type() not in allowed_types:
            return ""
        data = bytearray()
        while len(data) < max_bytes and time.monotonic() < deadline:
            chunk = response.read1(min(65_536, max_bytes - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        return data.decode(response.headers.get_content_charset() or "utf-8", errors="replace")


def expand_evidence(evidence, sources, preferred_ids, user_agent):
    """Fetch a bounded set of known public links, preserving evidence indices."""
    registered = {
        (source["publisher"], https_host(source["url"])): source
        for source in sources if source.get("accessModel") == "open"
    }
    preferred = {n - 1 for n in preferred_ids if type(n) is int and 1 <= n <= len(evidence)}
    ordered = sorted(range(len(evidence)), key=lambda i: (i not in preferred, i))
    expanded = list(evidence)
    attempted = 0
    robots = {}
    opener = build_opener(SameDocumentOnly())
    deadline = time.monotonic() + 55
    for i in ordered:
        if attempted == 6 or time.monotonic() >= deadline:
            break
        if preferred and i not in preferred:
            continue
        item = evidence[i]
        url = item["url"]
        host = https_host(url)
        source = registered.get((item["publisher"], host))
        data = item.get("data") or {}
        if (not host or not source or data.get("paid") or data.get("fullTextFetched")
                or data.get("observations") or data.get("seriesId")
                or source.get("ingestionMethod") == "timeseries" or len(item["excerpt"]) >= 5000):
            continue
        attempted += 1
        policy = (source.get("config") or {}).get("requestPolicy") or {}
        agent = policy.get("userAgent") or user_agent
        try:
            delay = 0
            if source.get("respectRobots", True):
                key = (host, agent)
                if key not in robots:
                    parser = RobotFileParser()
                    robots[key] = None
                    try:
                        rules = _read(opener, f"https://{host}/robots.txt", agent, deadline,
                                      max_bytes=512_000, allowed_types=("text/plain",))
                        if not rules:
                            continue
                    except HTTPError as error:
                        error.close()
                        if error.code not in {404, 410}:
                            continue
                        rules = ""
                    parser.parse(rules.splitlines())
                    robots[key] = parser
                parser = robots[key]
                if parser is None or not parser.can_fetch(agent, url):
                    continue
                delay = parser.crawl_delay(agent) or 0
                if delay > 1:
                    continue
            # Space follow-up requests and leave collection policies in control.
            request_interval = 1 / max(0.1, min(float(policy.get("requestsPerSecond", 2)), 10))
            time.sleep(min(max(request_interval, delay), max(0, deadline - time.monotonic())))
            page = _read(opener, url, agent, deadline, max_bytes=1_200_000,
                         allowed_types=("text/html", "application/xhtml+xml"))
            parser = ArticleText()
            parser.feed(page)
            excerpt = parser.text()[:12_000]
        except HTTPError as error:
            error.close()
            continue
        except (OSError, ValueError, LookupError):
            continue
        if len(excerpt) >= len(item["excerpt"]) + 250:
            expanded[i] = {**item, "excerpt": excerpt,
                           "data": {**data, "fullTextFetched": True, "originalExcerpt": item["excerpt"][:2500]}}
    return expanded, {"attempted": attempted, "expanded": sum(a is not b for a, b in zip(evidence, expanded))}
