#!/usr/bin/env python3
"""ai-search-check: can AI search crawlers reach and read your website?

Reads robots.txt, the sitemap and a capped sample of pages, then prints a plain
report. Python 3.9+, standard library only. MIT licence.
"""
import argparse
import gzip
import html
import io
import ipaddress
import itertools
import json
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timezone
from html.parser import HTMLParser

VERSION = "1.0.0"
AGENT = "ai-search-check"
USER_AGENT = f"{AGENT}/{VERSION} (+https://github.com/DVLevin/ai-search-check)"
MAX_BYTES = 3_000_000     # per page
MAX_SITEMAP_BYTES = 50 * 1024 * 1024   # the sitemap protocol's own limit
PAGE_LIMIT = 500          # hard ceiling, whatever --max-pages says
SITEMAP_LIMIT = 5         # sitemap files read per run
MIN_DELAY = 0.5           # seconds between requests; --delay cannot go lower
MAX_CRAWL_DELAY = 30      # stop instead of waiting longer than this per request
SHINGLE = 5               # words per chunk when comparing pages

# Purpose as described in each company's own documentation, read 22 December 2026.
CRAWLERS = [
    ("OAI-SearchBot", "search", "ChatGPT search results"),
    ("Claude-SearchBot", "search", "Claude search results"),
    ("PerplexityBot", "search", "Perplexity search results"),
    ("Googlebot", "search", "Google Search"),
    ("Bingbot", "search", "Bing search"),
    ("GPTBot", "training", "OpenAI model training"),
    ("ClaudeBot", "training", "Anthropic model training"),
    ("Google-Extended", "training", "a Google control token, not a separate crawler"),
]


# --- robots.txt (RFC 9309: longest match wins, Allow wins a tie) -------------

class Robots:
    def __init__(self, text=""):
        self.groups = defaultdict(list)
        self.delays = {}
        self.sitemaps = []
        agents, in_rules = [], False
        for raw in text.lstrip("\ufeff").splitlines():
            key, sep, value = raw.split("#", 1)[0].partition(":")
            if not sep:
                continue
            key, value = key.strip().lower(), value.strip()
            if key == "user-agent":
                if in_rules:
                    agents, in_rules = [], False
                agents.append(value.lower())
                self.groups[value.lower()]  # a group with no rules still counts
            elif key in ("allow", "disallow"):
                in_rules = True
                if value:
                    for agent in agents:
                        self.groups[agent].append((key == "allow", value))
            elif key == "crawl-delay":
                in_rules = True
                try:
                    for agent in agents:
                        self.delays[agent] = float(value)
                except ValueError:
                    pass
            elif key == "sitemap" and value:
                self.sitemaps.append(value)

    def group_for(self, agent):
        return agent.lower() if agent.lower() in self.groups else "*"

    def delay(self, agent):
        return self.delays.get(self.group_for(agent), 0)

    def allowed(self, agent, url):
        parts = urllib.parse.urlsplit(url)
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        if path == "/robots.txt":
            return True
        best = (-1, True)
        for allow, rule in self.groups.get(self.group_for(agent), []):
            if self._matches(rule, path):
                best = max(best, (len(rule), allow))
        return best[1]

    @staticmethod
    def _matches(rule, path):
        rule, path = urllib.parse.unquote(rule), urllib.parse.unquote(path)
        anchored = rule.endswith("$")
        pieces = (rule[:-1] if anchored else rule).split("*")
        if not path.startswith(pieces[0]):
            return False
        pos = len(pieces[0])
        for piece in pieces[1:-1]:
            found = path.find(piece, pos)
            if found < 0:
                return False
            pos = found + len(piece)
        if len(pieces) == 1:
            return not anchored or pos == len(path)
        if anchored:
            return len(path) - len(pieces[-1]) >= pos and path.endswith(pieces[-1])
        return path.find(pieces[-1], pos) >= 0


# --- fetching ----------------------------------------------------------------

class Blocked(Exception):
    """A request this tool refuses to make."""


def bare(host):
    host = (host or "").lower()
    return host[4:] if host.startswith("www.") else host


def same_site(a, b):
    return bare(urllib.parse.urlsplit(a).hostname) == bare(urllib.parse.urlsplit(b).hostname)


def assert_public(url):
    """Refuse anything that is not http(s) on a public internet address."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise Blocked("only http and https addresses are supported")
    if parts.username or parts.password:
        raise Blocked("addresses with a username or password are refused")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    for info in socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM):
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
            raise Blocked("private or internal addresses are refused")


class Response:
    def __init__(self, url, status, final=None, headers=None, body=b"", error=""):
        self.url, self.status, self.final = url, status, final or url
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.body, self.error, self.truncated = body, error, False

    @property
    def text(self):
        match = re.search(r"charset=[\"']?([\w-]+)", self.headers.get("content-type", ""))
        try:
            return self.body.decode(match.group(1) if match else "utf-8", "replace")
        except LookupError:
            return self.body.decode("utf-8", "replace")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Fetcher:
    """One request at a time, with a pause between requests."""

    def __init__(self, delay=1.0):
        self.delay, self.last, self.count = max(MIN_DELAY, delay), 0.0, 0
        self.opener = urllib.request.build_opener(_NoRedirect)

    def get(self, url, robots=None, limit=MAX_BYTES):
        current = url
        for _ in range(6):
            try:
                assert_public(current)
                if robots and not robots.allowed(AGENT, current):
                    return Response(url, 0, current, error="blocked by robots.txt for this tool")
                response = self._once(current, limit)
            except (Blocked, OSError, ValueError) as error:
                return Response(url, 0, current, error=str(error) or type(error).__name__)
            location = response.headers.get("location")
            if response.status not in (301, 302, 303, 307, 308) or not location:
                response.url = url
                return response
            target = urllib.parse.urljoin(current, location)
            if not same_site(url, target):
                return Response(url, response.status, target, error="redirects to another site")
            current = target
        return Response(url, 0, current, error="too many redirects")

    def _once(self, url, limit):
        time.sleep(max(0.0, self.last + self.delay - time.monotonic()))
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        self.count += 1
        try:
            with self.opener.open(request, timeout=20) as reply:
                body = reply.read(limit + 1)
                response = Response(url, reply.status, url, reply.headers, body[:limit])
                response.truncated = len(body) > limit
                return response
        except urllib.error.HTTPError as error:
            with error:
                return Response(url, error.code, url, error.headers)
        finally:
            self.last = time.monotonic()


# --- sitemap -----------------------------------------------------------------

def parse_sitemap(body):
    """Return (kind, [(address, lastmod)]). kind is 'urlset', 'sitemapindex' or ''."""
    if body[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(body)) as handle:
                body = handle.read(MAX_SITEMAP_BYTES)
        except (OSError, EOFError):
            return "", []
    if b"<!DOCTYPE" in body or b"<!ENTITY" in body:
        return "", []  # no sitemap needs these, and they can hide XML bombs
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return "", []
    kind = root.tag.rsplit("}", 1)[-1]
    rows = []
    for node in root:
        values = {child.tag.rsplit("}", 1)[-1]: (child.text or "").strip() for child in node}
        if values.get("loc"):
            rows.append((values["loc"], values.get("lastmod", "")))
    return (kind, rows) if kind in ("urlset", "sitemapindex") else ("", [])


def read_sitemaps(fetcher, robots, start):
    queue = robots.sitemaps[:] or [urllib.parse.urljoin(start, "/sitemap.xml")]
    seen, rows, notes = set(), [], []
    while queue and len(seen) < SITEMAP_LIMIT:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        if not same_site(url, start):
            notes.append(f"{url}: on another site, not read")
            continue
        reply = fetcher.get(url, robots, MAX_SITEMAP_BYTES)
        if reply.status == 404 and not robots.sitemaps:
            continue  # nobody promised a sitemap here; check() reports that none was found
        if reply.status != 200:
            notes.append(f"{url}: {reply.error or 'answered ' + str(reply.status)}")
            continue
        if reply.truncated:
            notes.append(f"{url}: larger than the 50 MB a sitemap may be, not read")
            continue
        kind, found = parse_sitemap(reply.body)
        if not kind:
            notes.append(f"{url}: not a readable XML sitemap")
        elif kind == "sitemapindex":
            queue += [address for address, _ in found]
        else:
            rows += found
    unread = len([url for url in queue if url not in seen])
    return rows, notes, len(seen), unread


# --- pages -------------------------------------------------------------------

class PageParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "template", "svg", "nav", "header", "footer"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.canonicals, self.robots = "", [], []
        self.words_main, self.words_all = [], []
        self._skip, self._main, self._title = [], 0, False
        self._title_done = False

    def handle_starttag(self, tag, attrs):
        attrs = {key: value or "" for key, value in attrs}
        if tag == "title" and not self._skip and not self._title_done:
            self._title = True
        elif tag == "main":
            self._main += 1
        elif tag == "meta" and attrs.get("name"):
            self.robots.append((attrs["name"].lower(), attrs.get("content", "").lower()))
        elif tag == "link" and "canonical" in attrs.get("rel", "").lower().split():
            self.canonicals.append(attrs.get("href", "").strip())
        if tag in self.SKIP:
            self._skip.append(tag)

    def handle_startendtag(self, tag, attrs):
        if tag not in self.SKIP and tag not in ("title", "main"):
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == "title" and self._title:
            self._title, self._title_done = False, True
        elif tag == "main":
            self._main = max(0, self._main - 1)
        if tag in self._skip:
            while self._skip.pop() != tag:
                pass

    def handle_data(self, data):
        if self._title:
            self.title += data
        elif not self._skip:
            words = re.findall(r"\w+", data.lower())
            self.words_all += words
            if self._main:
                self.words_main += words


def noindex_for(names, robots_header):
    """Which crawlers a page's noindex rules apply to ('robots' means all of them)."""
    known = {"robots"} | {name.lower() for name, _, _ in CRAWLERS}
    hit = {name for name, content in names if name in known
           and re.search(r"\b(noindex|none)\b", content)}
    agent = "robots"
    for part in robots_header.lower().split(","):
        name, sep, rest = part.partition(":")
        if sep and name.strip() in known:
            agent, part = name.strip(), rest
        if re.fullmatch(r"\s*(noindex|none)\s*", part):
            hit.add(agent)
    return sorted(hit)


def read_page(reply):
    parser = PageParser()
    parser.feed(reply.text)
    parser.close()
    words = parser.words_main or parser.words_all
    canonicals = [urllib.parse.urljoin(reply.final, href) for href in parser.canonicals if href]
    return {
        "url": reply.url,
        "final": reply.final,
        "title": re.sub(r"\s+", " ", html.unescape(parser.title)).strip(),
        "canonicals": list(dict.fromkeys(canonicals)),
        "noindex": noindex_for(parser.robots, reply.headers.get("x-robots-tag", "")),
        "words": len(words),
        "shingles": {tuple(words[i:i + SHINGLE]) for i in range(len(words) - SHINGLE + 1)},
    }


def overlap(a, b):
    """Share of the shorter page's 5-word chunks that also appear on the other page."""
    return len(a & b) / min(len(a), len(b)) if a and b else 0.0


def sample(urls, limit):
    """An evenly spread sample, so one large section does not crowd out the rest."""
    if len(urls) <= limit:
        return urls
    return [urls[i * len(urls) // limit] for i in range(limit)]


# --- the check ---------------------------------------------------------------

def normal(url):
    parts = urllib.parse.urlsplit(url)
    return (parts.scheme, (parts.hostname or "").lower(), parts.path or "/", parts.query)


def check(site, max_pages=25, delay=1.0, include="", threshold=0.6, fetcher=None, today=None):
    if "://" not in site:
        site = "https://" + site
    start = urllib.parse.urljoin(site, "/")
    fetcher = fetcher or Fetcher(delay)
    today = today or datetime.now(timezone.utc).date().isoformat()
    findings = []

    def add(level, area, text, urls=()):
        findings.append({"level": level, "area": area, "text": text, "urls": list(urls)})

    reply = fetcher.get(urllib.parse.urljoin(start, "/robots.txt"))
    if reply.status == 200:
        robots = Robots(reply.text)
    elif 400 <= reply.status < 500 and reply.status != 429:
        robots = Robots()
        add("note", "robots.txt", f"No robots.txt (answered {reply.status}). Crawlers treat that as "
            "'everything is allowed'.")
    else:
        why = reply.error or f"it answered {reply.status}"
        return {"site": start, "date": today, "error": f"Could not read robots.txt: {why}. "
                "Polite crawlers stop here, so this tool does too."}
    if robots.delay(AGENT) > MAX_CRAWL_DELAY:
        return {"site": start, "date": today, "error": f"robots.txt asks for {robots.delay(AGENT):g} "
                "seconds between requests. That is too slow for a useful run, so this tool stopped."}
    fetcher.delay = max(fetcher.delay, robots.delay(AGENT))

    rows, notes, files, unread = read_sitemaps(fetcher, robots, start)
    for note in notes:
        add("problem", "sitemap", note)
    if unread:
        add("note", "sitemap", f"{unread} more sitemap files were not read (limit {SITEMAP_LIMIT}).")
    urls = list(dict.fromkeys(url for url, _ in rows))
    if rows:
        if len(urls) < len(rows):
            add("check", "sitemap", f"{len(rows) - len(urls)} repeated addresses.")
        away = [url for url in urls if not same_site(url, start)]
        if away:
            add("problem", "sitemap", f"{len(away)} addresses on another site.", away)
        undated = sum(not date for _, date in rows)
        if undated:
            add("note", "sitemap", f"{undated} of {len(rows)} entries have no last-modified date.")
        future = [url for url, date in rows if date[:10] > today]
        if future:
            add("problem", "sitemap", f"{len(future)} last-modified dates are in the future.", future)
    elif not notes:
        add("check", "sitemap", "The sitemap lists no addresses." if robots.sitemaps else
            "No sitemap found: robots.txt names none and /sitemap.xml has none.")

    pool = [url for url in urls if same_site(url, start)
            and urllib.parse.urlsplit(url).path.startswith(include or "/")]
    if not include:
        pool = list(dict.fromkeys([start] + pool))
    chosen = sample(pool, min(max(1, max_pages), PAGE_LIMIT))

    crawlers = [{"name": name, "kind": kind, "purpose": purpose,
                 "home": robots.allowed(name, start),
                 "blocked": sum(not robots.allowed(name, url) for url in pool)}
                for name, kind, purpose in CRAWLERS]
    for crawler in crawlers:
        if crawler["kind"] == "search" and (crawler["blocked"] or not crawler["home"]):
            add("problem" if not crawler["home"] else "check", "robots.txt",
                f"{crawler['name']} may not read {crawler['blocked']} of {len(pool)} listed pages"
                + ("" if crawler["home"] else ", and the home page is blocked") + ".")

    pages, skipped = [], 0
    for url in chosen:
        reply = fetcher.get(url, robots)
        if "robots.txt" in reply.error:
            skipped += 1
        elif reply.status in (429, 503):
            add("note", "pages", f"Stopped early: the site answered {reply.status} (slow down).", [url])
            break
        elif reply.status != 200:
            add("problem", "pages", reply.error or f"Answered {reply.status}.", [url])
        elif "html" in reply.headers.get("content-type", "html"):
            pages.append(read_page(reply))
            if reply.truncated:
                add("note", "pages", "Only the first 3 MB of this page was read.", [url])
    if skipped:
        add("note", "pages", f"{skipped} sampled pages skipped: robots.txt does not allow this tool.")

    listed = set(urls)
    titles = defaultdict(list)
    for page in pages:
        titles[page["title"]].append(page["url"])

    def group(level, text, matching):
        matching = [page["url"] for page in matching]
        if matching:
            add(level, "pages", f"{len(matching)} {'page' if len(matching) == 1 else 'pages'}: {text}",
                matching)

    group("problem", "in the sitemap but marked noindex.",
          [p for p in pages if p["noindex"] and p["url"] in listed])
    group("check", "in the sitemap but redirecting.",
          [p for p in pages if normal(p["final"]) != normal(p["url"]) and p["url"] in listed])
    group("check", "no canonical link.", [p for p in pages if not p["canonicals"]])
    group("problem", "more than one canonical address.", [p for p in pages if len(p["canonicals"]) > 1])
    group("check", "canonical points to a different address.",
          [p for p in pages if len(p["canonicals"]) == 1
           and normal(p["canonicals"][0]) != normal(p["final"])])
    group("problem", "no title.", [p for p in pages if not p["title"]])
    group("note", "title over 60 characters, which search results may cut short.",
          [p for p in pages if len(p["title"]) > 60])
    group("check", "under 50 words in the HTML. The text may need JavaScript to appear.",
          [p for p in pages if p["words"] < 50])
    for title, where in titles.items():
        if title and len(where) > 1:
            add("check", "pages", f"{len(where)} pages share the title \"{title}\".", where)

    pairs = sorted(((overlap(a["shingles"], b["shingles"]), a["url"], b["url"])
                    for a, b in itertools.combinations(pages, 2)), reverse=True)
    close = [pair for pair in pairs if pair[0] >= threshold]
    if close:
        add("check", "overlap", f"{len(close)} of {len(pairs)} page pairs share at least "
            f"{threshold:.0%} of their wording.",
            [f"{share:.0%}  {a}  and  {b}" for share, a, b in close])
    return {
        "site": start, "date": today, "tool": f"{AGENT} {VERSION}", "error": "",
        "scope": {"requests": fetcher.count, "sitemap_files": files, "sitemap_urls": len(urls),
                  "eligible_pages": len(pool), "pages_read": len(pages), "include": include},
        "crawlers": crawlers, "findings": findings,
        "top_overlap": round(pairs[0][0], 3) if pairs else None,
    }


# --- output ------------------------------------------------------------------

def render(report, show=5):
    if report["error"]:
        return f"{report['site']}\n{report['error']}"
    scope = report["scope"]
    out = [f"AI search check: {report['site']}", f"{report['date']}, {report['tool']}", "",
           f"Read {scope['pages_read']} of {scope['eligible_pages']} listed pages"
           + (f" under {scope['include']}" if scope["include"] else "")
           + f" with {scope['requests']} requests. The sitemap lists {scope['sitemap_urls']}.",
           "", "WHAT ROBOTS.TXT SAYS"]
    for crawler in report["crawlers"]:
        blocked, total = crawler["blocked"], scope["eligible_pages"]
        state = "allowed" if not blocked and crawler["home"] else (
            "blocked" if blocked == total else f"blocked on {blocked} of {total}")
        out.append(f"  {crawler['name']:<17} {state:<19} {crawler['purpose']}")
    for level, heading in (("problem", "PROBLEMS"), ("check", "WORTH A LOOK"), ("note", "NOTES")):
        rows = [item for item in report["findings"] if item["level"] == level]
        out += ["", heading] + ([] if rows else ["  None found in what was read."])
        for item in rows:
            out.append(f"  [{item['area']}] {item['text']}")
            out += [f"      {url}" for url in item["urls"][:show]]
            if len(item["urls"]) > show:
                out.append(f"      and {len(item['urls']) - show} more")
    if report["top_overlap"] is not None:
        out += ["", f"Highest wording overlap between two pages: {report['top_overlap']:.0%}"]
    out += ["", "This shows whether crawlers may read these pages. It cannot show whether",
            "they came, whether a page is indexed, or whether an AI answer will cite it."]
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="ai_search_check.py", description="Can AI search crawlers reach and read your website?")
    parser.add_argument("site", help="for example localbest.us")
    parser.add_argument("--max-pages", type=int, default=25, help=f"default 25, limit {PAGE_LIMIT}")
    parser.add_argument("--delay", type=float, default=1.0,
                        help=f"seconds between requests, default 1, minimum {MIN_DELAY}")
    parser.add_argument("--include", default="", metavar="PATH",
                        help="only read listed pages whose path starts with this, e.g. /guides/")
    parser.add_argument("--overlap", type=float, default=60, metavar="PERCENT",
                        help="report page pairs sharing this much wording, default 60")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--version", action="version", version=VERSION)
    args = parser.parse_args(argv)
    report = check(args.site, args.max_pages, args.delay, args.include, args.overlap / 100)
    print(json.dumps(report, indent=2) if args.json else render(report))
    if report["error"]:
        return 2
    return 1 if any(item["level"] == "problem" for item in report["findings"]) else 0


if __name__ == "__main__":
    sys.exit(main())
