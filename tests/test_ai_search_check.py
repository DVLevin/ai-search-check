"""Run with: python3 -m unittest discover -s tests   (no network needed)"""
import contextlib
import gzip
import io
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import ai_search_check as tool

SITE = "https://example.com"


class FakeFetcher:
    """Serves pages from a dict: path -> body, or (status, body, headers)."""

    def __init__(self, pages):
        self.pages, self.count, self.delay, self.asked = pages, 0, 0, []

    def get(self, url, robots=None, limit=0):
        self.count += 1
        path = url.replace(SITE, "") or "/"
        if robots and not robots.allowed(tool.AGENT, url):
            return tool.Response(url, 0, error="blocked by robots.txt for this tool")
        self.asked.append(path)
        value = self.pages.get(path, (404, "", {}))
        status, body, headers = value if isinstance(value, tuple) else (200, value, {})
        final = headers.pop("final", url) if headers else url
        body = body if isinstance(body, bytes) else body.encode()
        return tool.Response(url, status, final, headers, body)


def page(title="A title", path="/", words="", head=""):
    words = words or " ".join(f"{path.strip('/') or 'home'}{i}" for i in range(80))
    return (f'<html><head><title>{title}</title><link rel="canonical" href="{SITE}{path}">{head}'
            f"</head><body><main>{words}</main></body></html>")


def sitemap(*paths, date="2026-01-01"):
    rows = "".join(f"<url><loc>{SITE}{p}</loc><lastmod>{date}</lastmod></url>" for p in paths)
    return f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{rows}</urlset>'


def run(pages, **options):
    fetcher = FakeFetcher({"/robots.txt": "User-agent: *\nAllow: /", **pages})
    return tool.check(SITE, fetcher=fetcher, today="2026-12-22", **options), fetcher


def texts(report, level=None):
    return " | ".join(f["text"] for f in report["findings"] if level in (None, f["level"]))


class RobotsTests(unittest.TestCase):
    def allowed(self, text, path, agent="GPTBot"):
        return tool.Robots(text).allowed(agent, SITE + path)

    def test_empty_file_allows_everything(self):
        self.assertTrue(self.allowed("", "/x"))

    def test_named_group_replaces_the_star_group(self):
        text = "User-agent: *\nDisallow: /\n\nUser-agent: GPTBot\nAllow: /"
        self.assertTrue(self.allowed(text, "/x"))
        self.assertFalse(self.allowed(text, "/x", "Bingbot"))

    def test_named_group_with_no_rules_allows(self):
        self.assertTrue(self.allowed("User-agent: *\nDisallow: /\nUser-agent: GPTBot\nDisallow:", "/x"))

    def test_longest_rule_wins_whatever_the_order(self):
        text = "User-agent: *\nDisallow: /a\nAllow: /a/open"
        self.assertTrue(self.allowed(text, "/a/open/1"))
        self.assertFalse(self.allowed(text, "/a/shut"))

    def test_allow_wins_a_tie(self):
        self.assertTrue(self.allowed("User-agent: *\nDisallow: /a\nAllow: /a", "/a"))

    def test_wildcards_and_end_anchor(self):
        text = "User-agent: *\nDisallow: /*.pdf$\nDisallow: /*?sort="
        self.assertFalse(self.allowed(text, "/files/a.pdf"))
        self.assertTrue(self.allowed(text, "/files/a.pdf.html"))
        self.assertFalse(self.allowed(text, "/list?sort=up"))

    def test_shared_group_comments_and_case(self):
        text = "user-agent: gptbot # training\nUSER-AGENT: ClaudeBot\nDISALLOW: /private"
        self.assertFalse(self.allowed(text, "/private/x", "ClaudeBot"))
        self.assertFalse(self.allowed(text, "/private/x"))

    def test_crawl_delay_and_sitemap(self):
        robots = tool.Robots("Sitemap: https://example.com/s.xml\nUser-agent: *\nCrawl-delay: 4")
        self.assertEqual((robots.delay("anything"), robots.sitemaps), (4.0, ["https://example.com/s.xml"]))


class SafetyTests(unittest.TestCase):
    def refuse(self, url, address):
        with mock.patch("socket.getaddrinfo", return_value=[(0, 0, 0, "", (address, 0))]):
            with self.assertRaises(tool.Blocked):
                tool.assert_public(url)

    def test_private_addresses_are_refused(self):
        for address in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1", "fd00::1"):
            self.refuse("https://example.com/", address)

    def test_other_schemes_and_passwords_are_refused(self):
        self.refuse("file:///etc/passwd", "93.184.215.14")
        self.refuse("https://user:pw@example.com/", "93.184.215.14")

    def test_redirect_to_another_site_is_not_followed(self):
        fetcher = tool.Fetcher()
        moved = tool.Response(SITE, 302, headers={"Location": "https://internal.test/"})
        with mock.patch.object(tool, "assert_public"), \
                mock.patch.object(fetcher, "_once", return_value=moved) as once:
            reply = fetcher.get(SITE)
        self.assertEqual((once.call_count, reply.error), (1, "redirects to another site"))

    def test_redirect_target_is_checked_against_robots(self):
        fetcher = tool.Fetcher()
        moved = tool.Response(SITE + "/a", 301, headers={"Location": "/private"})
        robots = tool.Robots("User-agent: *\nDisallow: /private")
        with mock.patch.object(tool, "assert_public"), \
                mock.patch.object(fetcher, "_once", return_value=moved) as once:
            self.assertIn("robots.txt", fetcher.get(SITE + "/a", robots).error)
        self.assertEqual(once.call_count, 1)

    def test_delay_has_a_floor(self):
        self.assertEqual(tool.Fetcher(0).delay, tool.MIN_DELAY)


class SitemapTests(unittest.TestCase):
    def test_plain_and_gzip(self):
        body = sitemap("/a").encode()
        expected = ("urlset", [(SITE + "/a", "2026-01-01")])
        self.assertEqual(tool.parse_sitemap(body), expected)
        self.assertEqual(tool.parse_sitemap(gzip.compress(body)), expected)

    def test_rejects_html_and_entities(self):
        self.assertEqual(tool.parse_sitemap(b"<html><body>Hi</body></html>"), ("", []))
        self.assertEqual(tool.parse_sitemap(b'<!DOCTYPE x [<!ENTITY a "b">]><urlset/>'), ("", []))

    def test_missing_sitemap_is_worth_a_look_and_a_broken_promise_is_a_problem(self):
        report, _ = run({"/": page()})
        self.assertIn("No sitemap found", texts(report, "check"))
        promised = f"User-agent: *\nAllow: /\nSitemap: {SITE}/map.xml"
        report, _ = run({"/robots.txt": promised, "/": page()})
        self.assertIn("answered 404", texts(report, "problem"))

    def test_large_sitemaps_get_more_room_than_pages(self):
        fetcher, asked = tool.Fetcher(), []
        def once(url, limit):
            asked.append(limit)
            return tool.Response(url, 200, body=sitemap("/a").encode())
        with mock.patch.object(tool, "assert_public"), mock.patch.object(fetcher, "_once", once):
            rows = tool.read_sitemaps(fetcher, tool.Robots(), SITE + "/")[0]
        self.assertEqual((len(rows), asked), (1, [tool.MAX_SITEMAP_BYTES]))

    def test_sample_is_spread_out(self):
        self.assertEqual(tool.sample(list(range(100)), 4), [0, 25, 50, 75])


class PageTests(unittest.TestCase):
    def read(self, markup, headers=None):
        return tool.read_page(tool.Response(SITE + "/", 200, headers=headers, body=markup.encode()))

    def test_svg_title_does_not_replace_the_page_title(self):
        self.assertEqual(self.read("<svg><title>Icon</title></svg><title>Real &amp; true</title>")["title"],
                         "Real & true")

    def test_scripts_and_menus_are_not_counted(self):
        self.assertEqual(self.read("<nav>one two</nav><script>x y</script><p>three four</p>")["words"], 2)

    def test_noindex_in_meta_and_header(self):
        self.assertEqual(self.read('<meta name="ROBOTS" content="NOINDEX, follow">')["noindex"], ["robots"])
        self.assertEqual(self.read("", {"X-Robots-Tag": "bingbot: noindex"})["noindex"], ["bingbot"])
        self.assertEqual(self.read('<meta name="description" content="noindex explained">')["noindex"], [])

    def test_overlap(self):
        same = {(1,), (2,)}
        self.assertEqual((tool.overlap(same, same), tool.overlap(same, {(3,)}), tool.overlap(set(), same)),
                         (1.0, 0.0, 0.0))


class ReportTests(unittest.TestCase):
    def test_healthy_site_has_no_findings(self):
        report, _ = run({"/sitemap.xml": sitemap("/", "/a"), "/": page("Home"), "/a": page("A", "/a")})
        self.assertEqual(report["findings"], [])
        self.assertIn("None found in what was read", tool.render(report))

    def test_common_faults_are_reported(self):
        words = "the same words again and again " * 20
        report, _ = run({
            "/sitemap.xml": sitemap("/a", "/b", "/gone", "/hidden", date="2027-05-01"),
            "/": page("Home"), "/a": page("Same", "/a", words), "/b": page("Same", "/", words),
            "/hidden": page("Hidden", "/hidden", head='<meta name="robots" content="noindex">')})
        problems, looks = texts(report, "problem"), texts(report, "check")
        for expected in ("in the future", "Answered 404", "marked noindex"):
            self.assertIn(expected, problems)
        for expected in ('share the title "Same"', "different address", "share at least 60%"):
            self.assertIn(expected, looks)

    def test_pages_blocked_for_this_tool_are_never_requested(self):
        report, fetcher = run({"/robots.txt": "User-agent: *\nDisallow: /b",
                               "/sitemap.xml": sitemap("/a", "/b"), "/": page(), "/a": page("A", "/a")})
        self.assertNotIn("/b", fetcher.asked)
        self.assertIn("1 sampled pages skipped", texts(report))

    def test_blocked_search_crawler_is_a_problem_but_training_is_a_choice(self):
        base = {"/sitemap.xml": sitemap("/"), "/": page()}
        blocked, _ = run({**base, "/robots.txt": "User-agent: OAI-SearchBot\nDisallow: /"})
        self.assertIn("OAI-SearchBot may not read", texts(blocked, "problem"))
        training, _ = run({**base, "/robots.txt": "User-agent: GPTBot\nDisallow: /"})
        self.assertEqual(training["findings"], [])

    def test_stops_when_robots_is_unavailable_or_asks_for_a_long_wait(self):
        for robots in ((503, "", {}), (429, "", {}), "User-agent: *\nCrawl-delay: 600"):
            report, fetcher = run({"/robots.txt": robots, "/": page()})
            self.assertTrue(report["error"])
            self.assertEqual(fetcher.asked, ["/robots.txt"])

    def test_stops_sampling_when_asked_to_slow_down(self):
        report, fetcher = run({"/sitemap.xml": sitemap("/a", "/b"), "/": (429, "", {}),
                               "/a": page("A", "/a")})
        self.assertNotIn("/a", fetcher.asked)
        self.assertIn("Stopped early", texts(report))

    def test_page_cap_and_include(self):
        site = {"/sitemap.xml": sitemap(*[f"/g/{i}" for i in range(9)], "/other"), "/": page()}
        site.update({f"/g/{i}": page(f"G{i}", f"/g/{i}") for i in range(9)})
        report, fetcher = run(site, max_pages=3, include="/g/")
        self.assertEqual(report["scope"]["pages_read"], 3)
        self.assertTrue(all(p.startswith(("/g/", "/robots", "/sitemap")) for p in fetcher.asked))

    def test_exit_codes(self):
        for findings, error, code in (([], "", 0), ([{"level": "problem"}], "", 1), ([], "x", 2)):
            with mock.patch.object(tool, "check", return_value={"findings": findings, "error": error}), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(tool.main(["example.com", "--json"]), code)


if __name__ == "__main__":
    unittest.main()
