#!/usr/bin/env python3
"""
Daily Tech Pick -> Discord.

Every day: reads tech news sites, picks ONE new technology or update you
haven't seen yet, has Groq explain it in simple words,
and posts it to a Discord webhook.

Standard library only: no pip install needed.

Env vars:
  DISCORD_WEBHOOK_URL  (required to post; otherwise prints to stdout)
  LLM_API_KEY          (your Groq key, starts with "gsk_")
  LLM_MODEL            (optional; defaults to DEFAULT_MODEL below)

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
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# ============================ CONFIG ============================
# Developer-focused sources (RSS), grouped by category.
# Categories take turns day by day: SWE -> AI -> Blockchain -> SWE ...
# If a feed fails, the run log shows "[warn] <name> failed"; just remove or replace it.
FEEDS = {
    "Software Engineering": {
        "GitHub Changelog": "https://github.blog/changelog/feed/",
        "InfoQ": "https://feed.infoq.com/",
        "The New Stack": "https://thenewstack.io/feed/",
        "Rust Blog": "https://blog.rust-lang.org/feed.xml",
        "Python Insider": "https://blog.python.org/feeds/posts/default",
    },
    "AI for Developers": {
        "Hugging Face": "https://huggingface.co/blog/feed.xml",
        "Simon Willison": "https://simonwillison.net/atom/everything/",
    },
    "Blockchain": {
        "Ethereum Foundation": "https://blog.ethereum.org/feed.xml",
    },
}

# Words that signal a real dev update (boost ranking).
NEW_TECH_WORDS = [
    "release", "releases", "released", "launch", "launches", "launched",
    "announce", "announces", "announcing", "introducing", "now available",
    "generally available", "ga", "beta", "preview", "new", "update", "v\\d",
]
# Developer topics (bigger boost).
TOPICS = [
    "api", "sdk", "framework", "library", "open source", "compiler", "language",
    "copilot", "actions", "cli", "database", "kubernetes", "docker", "cloud",
    "python", "rust", "typescript", "javascript", "go", "java",
    "llm", "model", "agent", "agents", "rag", "fine-tuning", "inference", "mcp",
    "ethereum", "solidity", "smart contract", "zero-knowledge", "zk", "rollup",
    "upgrade", "eip", "security", "vulnerability", "performance",
]

LOOKBACK_DAYS = 7                   # dev blogs post less often than news sites
ARTICLE_CHARS = 12000               # how much of the article Groq reads
SEEN_FILE = Path(__file__).with_name("seen.json")
SEEN_TTL_DAYS = 60

# Groq API. If this model gets retired, set the LLM_MODEL repo variable to a
# current one from https://console.groq.com/docs/models
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_MODEL = "openai/gpt-oss-120b"
# ================================================================

UA = "Mozilla/5.0 (compatible; tech-pick-bot/1.0)"
ATOM = "{http://www.w3.org/2005/Atom}"


def _patterns(words):
    # entries containing "\d" are treated as regex (e.g. version numbers like v2)
    return [re.compile(rf"\b{w if chr(92) in w else re.escape(w)}\b", re.I) for w in words]


_NEW, _TOPIC = _patterns(NEW_TECH_WORDS), _patterns(TOPICS)


def http(url, headers=None, data=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def clean(text):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", text or "")).split())


def parse_date(s):
    if not s:
        return None
    try:
        d = email.utils.parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def score(title, desc):
    t = f"{title} {desc}"
    new = sum(1 for p in _NEW if p.search(t))
    topic = sum(1 for p in _TOPIC if p.search(t))
    title_bonus = sum(1 for p in _NEW + _TOPIC if p.search(title))  # title matters most
    return 1 + min(new, 2) + 2 * min(topic, 3) + title_bonus  # curated feeds start at 1


def fetch_feed(category, name, url, since):
    root = ET.fromstring(http(url))
    entries = root.findall(".//item") or root.findall(f"{ATOM}entry")
    out = []
    for e in entries:
        title = clean(e.findtext("title") or e.findtext(f"{ATOM}title"))
        link = (e.findtext("link") or "").strip()
        if not link:
            l = e.find(f"{ATOM}link")
            link = l.get("href", "") if l is not None else ""
        published = parse_date(e.findtext("pubDate") or e.findtext(f"{ATOM}published")
                               or e.findtext(f"{ATOM}updated"))
        if not title or not link or (published and published < since):
            continue
        desc = clean(e.findtext("description") or e.findtext(f"{ATOM}summary"))[:1500]
        out.append({"id": link, "title": title, "url": link, "source": name,
                    "category": category,
                    "context": desc, "score": score(title, desc), "explanation": ""})
    return out


# --------------------------- Picking -----------------------------
def load_seen():
    try:
        return json.loads(SEEN_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_seen(seen, item):
    now = time.time()
    seen[item["id"]] = now
    cutoff = now - SEEN_TTL_DAYS * 86400
    SEEN_FILE.write_text(json.dumps({k: v for k, v in seen.items() if v > cutoff},
                                    indent=0, sort_keys=True))


def _words(title):
    return {w for w in re.findall(r"[a-z0-9]+", title.lower()) if len(w) > 3}


def pick(items, seen):
    """Best unseen item from today's category (SWE / AI / Blockchain take turns)."""
    fresh = [it for it in items if it["id"] not in seen]
    if not fresh:
        return None
    cats = list(FEEDS)
    start = date.today().toordinal() % len(cats)
    for cat in cats[start:] + cats[:start]:  # today's category, else the next one
        pool = [it for it in fresh if it["category"] == cat]
        if pool:
            return max(pool, key=lambda x: x["score"])
    return None


# ------------------------- Explaining ----------------------------
def page_text(url):
    """Best-effort: the article's first paragraphs, for a better explanation."""
    try:
        page = http(url, timeout=10)[:600_000].decode("utf-8", "ignore")
    except Exception:
        return ""
    # Drop code that isn't article text (CSS/JS can sit inside paragraphs on some sites).
    page = re.sub(r"<(style|script|noscript|svg)[^>]*>.*?</\1>", " ", page, flags=re.I | re.S)
    paras = [clean(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", page, re.I | re.S)]
    return "\n".join(p for p in paras if len(p) > 40 and not is_boilerplate(p)
                     and not looks_like_code(p))[:ARTICLE_CHARS]


def looks_like_code(p):
    """CSS/JS leftovers like '.css-5e6xx3{font-family:var(--...)}'."""
    return bool(re.search(r"\.css-|var\(--|\{[^}]*:[^}]*;|function\s*\(", p))


_BOILERPLATE = re.compile(
    r"special thanks|thanks to|thank you|we thank|grateful|acknowledg|contribut(ed|ing) "
    r"(the )?(ideas|feedback)|subscribe|cookie|all rights reserved|posted by|"
    r"skip to content|background (starting|ending) image", re.I)


def is_boilerplate(p):
    """Credits, thank-yous, newsletter and cookie text: not the actual content."""
    return bool(_BOILERPLATE.search(p))


def fallback(it, article):
    """No LLM: the first real paragraphs of the article (never the credits)."""
    title_words = _words(it["title"])
    paras = []
    for p in article.split("\n"):
        if len(p) < 60 or is_boilerplate(p) or p in paras:
            continue
        if len(p) < 150 and len(_words(p) & title_words) >= len(title_words) * 0.6:
            continue  # just the headline repeated
        paras.append(p)
    if not paras and not is_boilerplate(it["context"]):
        paras = [it["context"]]
    it["explanation"] = "\n\n".join(paras[:3])[:1500] or "(No summary available. Open the article.)"
    it["explanation"] += "\n-# ⚠️ Groq didn't run, so this is the article's own intro."


EXPLAIN_PROMPT = """You explain developer news (software engineering, AI, blockchain) to a \
computer science student who wants to become a software engineer.

Be THOROUGH: cover everything important in the article, so the reader never needs to open it. \
But keep the language SIMPLE: short sentences, everyday words, like a friendly senior engineer \
teaching an intern. Whenever a technical term comes up, explain it in plain words right there \
(e.g. "an SDK, which is a ready-made toolkit for building on a platform").

Write in Discord markdown, using exactly these sections:

**TL;DR**
One sentence: what happened.

**What it is**
A short paragraph explaining the thing itself in plain terms. Assume the reader has never heard of it.

**What's new**
Bullet points (•) covering EVERY notable change, feature, number or detail in the article, each explained simply.

**How it works**
A simple explanation of how it works under the hood. Use an everyday analogy if it helps.

**Why it matters**
Why developers care: what problem it solves and who it affects.

**How you could use it**
1-2 concrete ideas for using this in a real project, side project or hackathon.

**Key terms**
Bullet list of 3-5 terms from the article with one-line plain definitions.

Ignore author credits, thank-you lists, reference lists and website navigation text: \
explain the actual content. \
Rules: use ONLY facts from the article below; never invent features, numbers or dates. \
If the article doesn't cover a section, write one honest line saying so instead of guessing. \
No intro or sign-off; start directly with **TL;DR**.

Headline: {title}
Source: {source}
Article:
{info}"""


def explain(it):
    article = page_text(it["url"])
    fallback(it, article)
    key = os.getenv("LLM_API_KEY")
    if not key:
        print("[warn] LLM_API_KEY is not set, so Groq was skipped. Check the secret's name.",
              file=sys.stderr)
        return
    model = os.getenv("LLM_MODEL") or DEFAULT_MODEL
    print(f"[info] using Groq model {model}", file=sys.stderr)
    info = article or it["context"]
    prompt = EXPLAIN_PROMPT.format(title=it["title"], source=it["source"],
                                   info=info or "(no article text available)")
    body = {"model": model, "temperature": 0.3, "max_tokens": 4000,
            "messages": [{"role": "user", "content": prompt}]}
    try:
        raw = http(GROQ_URL,
                   {"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
                   json.dumps(body).encode(), timeout=120)
        text = json.loads(raw)["choices"][0]["message"]["content"].strip()
        if text:
            it["explanation"] = text
            print(f"[ok] Groq ({model}) wrote {len(text)} chars", file=sys.stderr)
    except urllib.error.HTTPError as e:  # show xAI's actual error message
        detail = e.read().decode("utf-8", "ignore")[:300]
        print(f"[warn] Groq explanation skipped: HTTP {e.code}: {detail}", file=sys.stderr)
    except Exception as e:  # never fail the post over the explanation
        print(f"[warn] Groq explanation skipped: {e}", file=sys.stderr)


# --------------------------- Posting -----------------------------
def format_post(it):
    title = it["title"].replace("*", "").replace("[", "(").replace("]", ")")[:200]
    return "\n".join([
        f"## 🛰️ Today's Tech Pick: {datetime.now():%a, %b %d}",
        f"**{title}**",
        f"-# {it['category']} · from {it['source']}",
        "",
        it["explanation"],
        "",
        f"[Read the full article](<{it['url']}>)",
    ])


def chunk(text, limit=1900):
    """Split into Discord-sized messages (2000-char limit) on line boundaries."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:  # very long line: hard split
            chunks.append(cur + line[:limit])
            cur, line = "", line[limit:]
        if len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    return [c for c in chunks if c.strip()]


def post_discord(text, dry_run):
    hook = os.getenv("DISCORD_WEBHOOK_URL")
    for part in chunk(text):
        if dry_run or not hook:
            print(part)
            continue
        http(hook, {"Content-Type": "application/json"},
             json.dumps({"content": part, "allowed_mentions": {"parse": []}}).encode())
        time.sleep(1)  # keep the parts in order and stay under rate limits


def main():
    dry_run = "--dry-run" in sys.argv
    since = datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)

    items = []
    feeds = [(cat, name, url) for cat, group in FEEDS.items() for name, url in group.items()]
    for category, name, url in feeds:
        try:
            got = fetch_feed(category, name, url, since)
            print(f"[ok] {name}: {len(got)} items", file=sys.stderr)
            items += got
        except Exception as e:  # one bad site shouldn't stop the post
            print(f"[warn] {name} failed: {e}", file=sys.stderr)

    seen = load_seen()
    item = pick(items, seen)
    if not item:
        print("Nothing new today.", file=sys.stderr)
        return

    explain(item)
    post_discord(format_post(item), dry_run)
    if not dry_run:
        save_seen(seen, item)


if __name__ == "__main__":
    main()
