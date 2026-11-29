#!/usr/bin/env python3
"""
Weekly Tech Digest -> Discord.

Pulls from Hacker News, GitHub, arXiv and RSS feeds, scores items against
your keywords, optionally summarizes them with an LLM (Grok by default),
and posts the digest to a Discord webhook.

Standard library only: no pip install needed.

Env vars:
  DISCORD_WEBHOOK_URL  (required to post; otherwise prints to stdout)
  LLM_API_KEY          (optional; enables one-line summaries)
  LLM_MODEL            (optional; defaults to DEFAULT_LLM_MODEL below)
  LLM_BASE_URL         (optional; defaults to xAI's API)
  GITHUB_TOKEN         (optional; avoids GitHub API rate limits)

Usage:
  python digest.py            # fetch, post, update seen.json
  python digest.py --dry-run  # fetch and print, don't post or save
"""
import email.utils
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ============================ CONFIG ============================
# Edit these to match what you care about.
KEYWORDS = [
    "zero-knowledge", "zk", "zkp", "snark", "stark", "zkvm",
    "blockchain", "ethereum", "solidity", "smart contract",
    "cryptography", "security", "vulnerability",
    "llm", "ai agent", "agents", "machine learning",
    "rust", "python", "open source",
]

RSS_FEEDS = {
    "Ars Technica": "https://feeds.arstechnica.com/arstechnica/technology-lab",
    "GitHub Blog": "https://github.blog/feed/",
    "The Verge": "https://www.theverge.com/rss/index.xml",
}

HN_MIN_POINTS = 150                 # only HN stories above this score
ARXIV_CATEGORIES = ["cs.CR", "cs.AI"]  # crypto/security + AI
LOOKBACK_DAYS = 7
MAX_ITEMS = 25                      # total items in the digest
MAX_PER_SOURCE = 8                  # keep one source from dominating
SEEN_FILE = Path(__file__).with_name("seen.json")
SEEN_TTL_DAYS = 60
# Any OpenAI-compatible chat API works. Defaults are xAI (Grok).
#   Groq instead: LLM_BASE_URL=https://api.groq.com/openai/v1
DEFAULT_LLM_BASE_URL = "https://api.x.ai/v1"
DEFAULT_LLM_MODEL = "grok-3-mini"  # check xAI's docs for current model names
# ================================================================

UA = "tech-digest-bot/1.0 (+https://github.com)"
ATOM = "{http://www.w3.org/2005/Atom}"
_KW_PATTERNS = [re.compile(rf"\b{re.escape(k)}\b", re.I) for k in KEYWORDS]


def http(url, headers=None, data=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def keyword_hits(text):
    return sum(1 for p in _KW_PATTERNS if p.search(text or ""))


def make_item(id_, title, url, source, base, context=""):
    title = " ".join((title or "").split())
    hits = keyword_hits(f"{title} {context}")
    return {
        "id": id_, "title": title, "url": url, "source": source,
        "score": min(base, 3.0) + hits, "hits": hits,
        "context": " ".join((context or "").split())[:300], "summary": "",
    }


def parse_date(s):
    if not s:
        return None
    try:
        d = email.utils.parsedate_to_datetime(s)          # RSS (RFC 822)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))  # Atom (ISO)
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# ---------------------------- Sources ----------------------------
def fetch_hn(since):
    q = urllib.parse.urlencode({
        "tags": "story",
        "numericFilters": f"created_at_i>{int(since.timestamp())},points>{HN_MIN_POINTS}",
        "hitsPerPage": 50,
    })
    data = json.loads(http(f"https://hn.algolia.com/api/v1/search?{q}"))
    out = []
    for h in data.get("hits", []):
        url = h.get("url") or f"https://news.ycombinator.com/item?id={h['objectID']}"
        out.append(make_item(f"hn:{h['objectID']}", h.get("title"), url,
                             "Hacker News", h.get("points", 0) / 300))
    return out


def fetch_github(since):
    q = urllib.parse.urlencode({
        "q": f"created:>{since:%Y-%m-%d}", "sort": "stars", "order": "desc", "per_page": 20,
    })
    headers = {"Accept": "application/vnd.github+json"}
    if os.getenv("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    data = json.loads(http(f"https://api.github.com/search/repositories?{q}", headers))
    out = []
    for r in data.get("items", []):
        desc = r.get("description") or ""
        title = f"{r['full_name']} ({r['stargazers_count']}★)"
        out.append(make_item(f"gh:{r['id']}", title, r["html_url"], "GitHub (new & rising)",
                             r["stargazers_count"] / 1000, context=desc))
    return out


def fetch_arxiv(since):
    q = urllib.parse.urlencode({
        "search_query": " OR ".join(f"cat:{c}" for c in ARXIV_CATEGORIES),
        "sortBy": "submittedDate", "sortOrder": "descending", "max_results": 100,
    })
    root = ET.fromstring(http(f"https://export.arxiv.org/api/query?{q}", timeout=40))
    out = []
    for e in root.findall(f"{ATOM}entry"):
        published = parse_date(e.findtext(f"{ATOM}published"))
        if published and published < since:
            continue
        it = make_item(f"arxiv:{e.findtext(f'{ATOM}id')}", e.findtext(f"{ATOM}title"),
                       e.findtext(f"{ATOM}id"), "arXiv", 0.5,
                       context=e.findtext(f"{ATOM}summary"))
        if it["hits"]:  # papers must match a keyword
            out.append(it)
    return out


def fetch_feed(name, url, since):
    root = ET.fromstring(http(url))
    entries = root.findall(".//item") or root.findall(f"{ATOM}entry")
    out = []
    for e in entries:
        title = e.findtext("title") or e.findtext(f"{ATOM}title")
        link = (e.findtext("link") or "").strip()
        if not link:
            l = e.find(f"{ATOM}link")
            link = l.get("href", "") if l is not None else ""
        date = parse_date(e.findtext("pubDate") or e.findtext(f"{ATOM}published")
                          or e.findtext(f"{ATOM}updated"))
        if not link or (date and date < since):
            continue
        desc = re.sub(r"<[^>]+>", " ", e.findtext("description")
                      or e.findtext(f"{ATOM}summary") or "")
        it = make_item(f"rss:{link}", title, link, name, 0.3, context=desc)
        if it["hits"]:  # news must match a keyword
            out.append(it)
    return out


# --------------------------- Pipeline ----------------------------
def load_seen():
    try:
        return json.loads(SEEN_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_seen(seen, new_items):
    now = time.time()
    seen.update({it["id"]: now for it in new_items})
    cutoff = now - SEEN_TTL_DAYS * 86400
    seen = {k: v for k, v in seen.items() if v > cutoff}
    SEEN_FILE.write_text(json.dumps(seen, indent=0, sort_keys=True))


def select(items, seen):
    items = sorted(items, key=lambda x: x["score"], reverse=True)
    picked, urls, per_source = [], set(), {}
    for it in items:
        if it["id"] in seen or it["url"] in urls:
            continue
        if per_source.get(it["source"], 0) >= MAX_PER_SOURCE:
            continue
        picked.append(it)
        urls.add(it["url"])
        per_source[it["source"]] = per_source.get(it["source"], 0) + 1
        if len(picked) >= MAX_ITEMS:
            break
    return picked


def page_description(url):
    """Best-effort: grab a page's meta/og description so we know what a link is about."""
    try:
        page = http(url, timeout=8)[:300_000].decode("utf-8", "ignore")
    except Exception:
        return ""
    for pat in (
        r'<meta[^>]+(?:property|name)=["\'](?:og:|twitter:)?description["\'][^>]*content=["\']([^"\']+)',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\'](?:og:|twitter:)?description',
    ):
        m = re.search(pat, page, re.I)
        if m:
            return html.unescape(m.group(1)).strip()
    return ""


def add_context(items):
    """Fill in context for items that have none (e.g. Hacker News links)."""
    for it in items:
        if not it["context"]:
            it["context"] = " ".join(page_description(it["url"]).split())[:300]


def fallback_summary(it):
    """No LLM? Use the first sentence of the item's own description."""
    text = it["context"]
    if not text:
        return ""
    first = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0]
    return first if len(first) <= 220 else first[:217].rstrip() + "…"


def summarize(items):
    for it in items:  # baseline, overwritten by LLM summaries if available
        it["summary"] = fallback_summary(it)
    key = os.getenv("LLM_API_KEY")
    if not key or not items:
        print("[info] no LLM_API_KEY: using source descriptions", file=sys.stderr)
        return
    base = (os.getenv("LLM_BASE_URL") or DEFAULT_LLM_BASE_URL).rstrip("/")
    model = os.getenv("LLM_MODEL") or DEFAULT_LLM_MODEL
    listing = "\n".join(
        f"{i}. {it['title']} [{it['source']}] {it['context'][:200]}" for i, it in enumerate(items))
    prompt = (
        "You write a weekly tech digest for a computer science student who wants to understand "
        "each item WITHOUT clicking the link. For each numbered item, write 1-2 plain-English "
        "sentences (max 40 words): what happened or what it is, then why it matters. "
        "Explain jargon briefly. Base it only on the text given; if the text is too thin, "
        "say what the title suggests and keep it short. Don't invent details. "
        'Return JSON exactly like {"summaries": ["...", "..."]}, same order and count.\n\n'
        + listing)
    body = {"model": model, "temperature": 0.2,
            "messages": [{"role": "user", "content": prompt}]}
    try:
        raw = http(f"{base}/chat/completions",
                   {"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
                   json.dumps(body).encode(), timeout=90)
        text = json.loads(raw)["choices"][0]["message"]["content"]
        text = text[text.find("{"): text.rfind("}") + 1]  # tolerate ```json fences
        for it, s in zip(items, json.loads(text)["summaries"]):
            it["summary"] = str(s).strip()
    except Exception as e:  # summaries are optional; never fail the digest
        print(f"[warn] summaries skipped: {e}", file=sys.stderr)


def format_digest(items):
    header = f"## 🛰️ Tech Digest: {datetime.now():%b %d, %Y}"
    lines, groups = [header], {}
    for it in items:
        groups.setdefault(it["source"], []).append(it)
    for source, group in groups.items():
        lines.append(f"\n**{source}**")
        for it in group:
            title = it["title"].replace("[", "(").replace("]", ")")[:200]
            lines.append(f"• **{title}** ([link](<{it['url']}>))")
            if it["summary"]:
                lines.append(f"> {it['summary']}")
    return "\n".join(lines)


def chunk(text, limit=1900):
    """Split on line boundaries to stay under Discord's 2000-char limit."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        line = line[:limit]
        if len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    return chunks


def post_discord(text, dry_run):
    hook = os.getenv("DISCORD_WEBHOOK_URL")
    for c in chunk(text):
        if dry_run or not hook:
            print(c)
            continue
        http(hook, {"Content-Type": "application/json"},
             json.dumps({"content": c, "allowed_mentions": {"parse": []}}).encode())
        time.sleep(1)  # be gentle with Discord rate limits


def main():
    dry_run = "--dry-run" in sys.argv
    since = datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)

    sources = [("Hacker News", lambda: fetch_hn(since)),
               ("GitHub", lambda: fetch_github(since)),
               ("arXiv", lambda: fetch_arxiv(since))]
    sources += [(n, (lambda n=n, u=u: fetch_feed(n, u, since))) for n, u in RSS_FEEDS.items()]

    items = []
    for name, fn in sources:
        try:
            got = fn()
            print(f"[ok] {name}: {len(got)} items", file=sys.stderr)
            items += got
        except Exception as e:  # one bad source shouldn't kill the run
            print(f"[warn] {name} failed: {e}", file=sys.stderr)

    seen = load_seen()
    picked = select(items, seen)
    if not picked:
        print("Nothing new this week.", file=sys.stderr)
        return

    add_context(picked)
    summarize(picked)
    post_discord(format_digest(picked), dry_run)
    if not dry_run:
        save_seen(seen, picked)


if __name__ == "__main__":
    main()
