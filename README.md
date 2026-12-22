# ai-search-check

Do your robots.txt and your pages let AI search crawlers in? One Python file, no dependencies, a plain report.

I run [LocalBest](https://localbest.us/), a site that helps people compare local businesses. The same boring questions come up for any site: is a crawler blocked, is a page marked noindex, are two pages nearly the same. This script checks them.

## Run it

You need Python 3.9 or newer.

```
python3 ai_search_check.py example.com
python3 ai_search_check.py example.com --include /guides/ --max-pages 50
python3 ai_search_check.py example.com --json
```

| Option | What it does | Default |
|---|---|---|
| `--max-pages` | Pages to read, spread evenly across the sitemap | 25, limit 500 |
| `--include` | Only pages whose path starts with this | all |
| `--delay` | Seconds between requests | 1, minimum 0.5 |
| `--overlap` | Report page pairs sharing this much wording | 60 (percent) |
| `--json` | JSON instead of text | off |

Exit code: 0 for no problems, 1 for at least one problem, 2 if the check could not run.

## What it checks

- **robots.txt** for eight crawlers and tokens: OAI-SearchBot, Claude-SearchBot, PerplexityBot, Googlebot, Bingbot, GPTBot, ClaudeBot and Google-Extended. A blocked search crawler is reported. A blocked training crawler is shown but not marked down, because that is your choice.
- **Sitemap:** missing or unreadable files, repeated addresses, addresses on other sites, missing or future dates.
- **Pages:** errors; noindex and redirects on pages the sitemap lists; canonical links; missing, repeated or long titles; and pages with almost no text in the HTML.
- **Overlap:** how much of the shorter page's wording also appears on the other one, in chunks of five words.

## A real run, on my own site

On 22 December 2026 I ran it on the guides section of LocalBest:

```
python3 ai_search_check.py localbest.us --include /guides/
```

```
AI search check: https://localbest.us/
2026-12-22, ai-search-check 1.0.0

Read 2 of 2 listed pages under /guides/ with 4 requests. The sitemap lists 178.

WHAT ROBOTS.TXT SAYS
  OAI-SearchBot     allowed             ChatGPT search results
  Claude-SearchBot  allowed             Claude search results
  PerplexityBot     allowed             Perplexity search results
  Googlebot         allowed             Google Search
  Bingbot           allowed             Bing search
  GPTBot            allowed             OpenAI model training
  ClaudeBot         allowed             Anthropic model training
  Google-Extended   allowed             a Google control token, not a separate crawler

PROBLEMS
  None found in what was read.

WORTH A LOOK
  None found in what was read.

NOTES
  [sitemap] 5 of 178 entries have no last-modified date.
  [pages] 1 page: title over 60 characters, which search results may cut short.
      (page address removed from this copy)

Highest wording overlap between two pages: 5%

This shows whether crawlers may read these pages. It cannot show whether
they came, whether a page is indexed, or whether an AI answer will cite it.
```

It read only the pages under that path. Leave out `--include` to sample the whole site. I removed one page address; the rest of the output is in [examples/](examples/localbest-us-guides.txt).

## What it cannot tell you

- **Whether a crawler came.** Your server logs know that.
- **Whether a page is indexed.** Use Google Search Console or Bing Webmaster Tools.
- **Whether an AI answer will cite you.** A clean report means the door is open. It doesn't mean anyone walks in.
- **Whether a firewall blocks crawlers.** robots.txt can say "welcome" while your CDN turns them away. This tool uses its own name and never pretends to be another bot, so it can't see that.
- **What JavaScript adds.** It reads the HTML as sent. A page that looks empty here may look fine in a browser.
- **Whether overlap is bad.** Shared wording is a reason to read both pages, not a penalty score. The 60-character title note is a rule of thumb too.

## Manners

One request at a time, at least half a second apart. It obeys robots.txt, including rules for its own name and `Crawl-delay`. It stops if robots.txt or a page answers 429 or 503 (a sitemap that does is reported, and the run continues), never follows redirects to another site, and refuses private and internal addresses. Its user agent is `ai-search-check/1.0.0` with a link to this page.

It is a command-line tool. The private-address check resolves the name before the request, so it does not fully protect a public web service. Please don't host it as one without adding network-level limits.

## Tests

```
python3 -m unittest discover -s tests
```

30 tests, no network needed.

## Who made this

Dima Levin. I run LocalBest, which is published by Cone Red Inc. LocalBest is free to use and may be paid by some of the companies it lists; a paid first row is labelled Sponsored. [How it works](https://localbest.us/method/).

This tool doesn't send anything to LocalBest or anyone else. It only talks to the site you check.

Crawler purposes come from the companies' own pages, read on 22 December 2026: [OpenAI](https://developers.openai.com/api/docs/bots), [Anthropic](https://support.claude.com/en/articles/8896518-does-anthropic-crawl-data-from-the-web-and-how-can-site-owners-block-the-crawler), [Perplexity](https://docs.perplexity.ai/guides/bots), [Google](https://developers.google.com/search/docs/crawling-indexing/google-common-crawlers). They change, so check before you block anything.

MIT licence.
