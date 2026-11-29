#!/usr/bin/env python3
"""
Daily Tech Pick -> Discord.

Every day: reads tech news sites, picks ONE new technology or update you
haven't seen yet, has an LLM (Grok by default) explain it in simple words,
and posts it to a Discord webhook.

Standard library only: no pip install needed.

Env vars:
  DISCORD_WEBHOOK_URL  (required to post; otherwise prints to stdout)
  LLM_API_KEY          (your Grok/xAI key; writes the simple explanation)
  LLM_MODEL            (optional; defaults to DEFAULT_LLM_MODEL below)
  LLM_BASE_URL         (optional; defaults to xAI's API)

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
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# ============================ CONFIG ============================
# Tech news sites (RSS). Add or remove any you like.
FEEDS = {
    "TechCrunch": "https://techcrunch.com/feed/",
    "The Verge": "https://www.theverge.com/rss/index.xml",
    "Ars Technica": "https://feeds.arstechnica.com/arstechnica/technology-lab",
    "MIT Technology Review": "https://www.technologyreview.com/feed/",
    "Engadget": "https://www.engadget.com/rss.xml",
}

# Words that signal "new technology / update" (boost ranking).
NEW_TECH_WORDS = [
    "launch", "launches", "launched", "release", "releases", "released",
    "announce", "announces", "announced", "unveil", "unveils", "unveiled",
    "introduces", "debuts", "new", "update", "rolls out", "beta", "first",
]
# Topics you care about most (bigger boost).
TOPICS = [
    "ai", "artificial intelligence", "chip", "robot", "quantum", "battery",
    "security", "cryptography", "zero-knowledge", "blockchain", "ethereum",
    "open source", "developer", "programming", "space", "ev",
]

LOOKBACK_DAYS = 3                   # only recent news
SEEN_FILE = Path(__file__).with_name("seen.json")
SEEN_TTL_DAYS = 60

# Any OpenAI-compatible chat API works. Defaults are xAI (Grok).
#   Groq instead: LLM_BASE_URL=https://api.groq.com/openai/v1
DEFAULT_LLM_BASE_URL = "https://api.x.ai/v1"
DEFAULT_LLM_MODEL = "grok-3-mini"   # check xAI's docs for current model names
# ================================================================

UA = "Mozilla/5.0 (compatible; tech-pick-bot/1.0)"
ATOM = "{http://www.w3.org/2005/Atom}"


def _patterns(words):
    return [re.compile(rf"\b{re.escape(w)}\b", re.I) for w in words]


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
    return min(new, 2) + 2 * min(topic, 3) + title_bonus


def fetch_feed(name, url, since):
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
                    "context": desc, "score": score(title, desc), "what": "", "why": ""})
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
    """Best unseen item; sites take turns day by day for variety."""
    fresh = [it for it in items if it["id"] not in seen and it["score"] > 0]
    if not fresh:
        return None
    sites = list(FEEDS)
    today_site = sites[date.today().toordinal() % len(sites)]
    best_overall = max(fresh, key=lambda x: x["score"])
    from_today = [it for it in fresh if it["source"] == today_site]
    best_today = max(from_today, key=lambda x: x["score"], default=None)
    # Use today's site unless something elsewhere is clearly more relevant.
    if best_today and best_today["score"] >= best_overall["score"] - 2:
        return best_today
    return best_overall


# ------------------------- Explaining ----------------------------
def page_text(url):
    """Best-effort: the article's first paragraphs, for a better explanation."""
    try:
        page = http(url, timeout=10)[:600_000].decode("utf-8", "ignore")
    except Exception:
        return ""
    paras = [clean(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", page, re.I | re.S)]
    return " ".join(p for p in paras if len(p) > 60)[:2500]


def fallback(it):
    sentences = re.split(r"(?<=[.!?])\s", it["context"])
    it["what"] = " ".join(sentences[:2]).strip()[:350]


def explain(it):
    fallback(it)
    key = os.getenv("LLM_API_KEY")
    if not key:
        print("[info] no LLM_API_KEY: using the article's own summary", file=sys.stderr)
        return
    base = (os.getenv("LLM_BASE_URL") or DEFAULT_LLM_BASE_URL).rstrip("/")
    model = os.getenv("LLM_MODEL") or DEFAULT_LLM_MODEL
    info = clean(f"{it['context']} {page_text(it['url'])}")[:3000]
    prompt = (
        "You explain new technology to a first-year college student who is new to tech. "
        "Use simple, everyday words and short sentences, like explaining to a friend. "
        "No jargon: if a technical term is unavoidable, explain it in a few plain words. "
        "Give:\n"
        "- what: 2-3 short sentences on what this new technology or update is\n"
        "- why: 1 short sentence on why it matters\n"
        "Use only the article info below; don't invent facts.\n"
        'Return JSON only: {"what": "...", "why": "..."}\n\n'
        f"Headline: {it['title']}\nSource: {it['source']}\nArticle info: {info or '(none)'}")
    body = {"model": model, "temperature": 0.3,
            "messages": [{"role": "user", "content": prompt}]}
    try:
        raw = http(f"{base}/chat/completions",
                   {"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
                   json.dumps(body).encode(), timeout=90)
        text = json.loads(raw)["choices"][0]["message"]["content"]
        ex = json.loads(text[text.find("{"): text.rfind("}") + 1])
        it["what"] = str(ex.get("what", "")).strip() or it["what"]
        it["why"] = str(ex.get("why", "")).strip()
    except Exception as e:  # never fail the post over the explanation
        print(f"[warn] Grok explanation skipped: {e}", file=sys.stderr)


# --------------------------- Posting -----------------------------
def format_post(it):
    title = it["title"].replace("*", "").replace("[", "(").replace("]", ")")[:200]
    lines = [f"## 🛰️ Today's Tech Pick: {datetime.now():%a, %b %d}",
             f"**{title}**", f"-# from {it['source']}", ""]
    if it["what"]:
        lines.append(it["what"])
    if it["why"]:
        lines += ["", f"**Why it matters:** {it['why']}"]
    lines += ["", f"[Read the full article](<{it['url']}>)"]
    return "\n".join(lines)[:1990]


def post_discord(text, dry_run):
    hook = os.getenv("DISCORD_WEBHOOK_URL")
    if dry_run or not hook:
        print(text)
        return
    http(hook, {"Content-Type": "application/json"},
         json.dumps({"content": text, "allowed_mentions": {"parse": []}}).encode())


def main():
    dry_run = "--dry-run" in sys.argv
    since = datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)

    items = []
    for name, url in FEEDS.items():
        try:
            got = fetch_feed(name, url, since)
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
