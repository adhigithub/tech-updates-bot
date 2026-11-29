# 🛰️ Tech Digest Bot

A weekly digest of new tech from Hacker News, GitHub, arXiv and RSS feeds, posted to Discord. It costs $0/month to run.

## Setup (≈10 min)

1. **Create a public GitHub repo** and add `digest.py` and `.github/workflows/digest.yml`.
2. **Create a Discord webhook:** Server Settings → Integrations → Webhooks → New Webhook → Copy URL.
3. **Add repo secrets:** Settings → Secrets and variables → Actions:
   - `DISCORD_WEBHOOK_URL` (required)
   - `LLM_API_KEY` (optional; your xAI/Grok key, which adds one-line summaries)
   - Optional **variable** (Variables tab) `LLM_MODEL` to override the default Grok model
4. **Test it:** Actions tab → *Weekly Tech Digest* → **Run workflow**.

After that it runs automatically every Monday at 8am Central.

## Customize
Edit the `CONFIG` block at the top of `digest.py`:
- `KEYWORDS`: topics to prioritize (they boost rankings, and arXiv/RSS items must match at least one)
- `RSS_FEEDS`: add any blog or news feed
- `ARXIV_CATEGORIES`, `HN_MIN_POINTS`, `MAX_ITEMS`

## Run locally
```bash
python digest.py --dry-run   # prints the digest, doesn't post or save
```
