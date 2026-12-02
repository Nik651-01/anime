import html
import os
import re
import sys
import time
from datetime import datetime, timezone

import feedparser
import requests
from google import genai

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; AnimeNewsBot/2.0; +https://github.com/Nik651-01/anime)",
    "Accept": "application/rss+xml, application/xml, text/xml, application/json, */*",
}

NEWS_FEEDS = [
    ("Anime News Network", "https://www.animenewsnetwork.com/news/rss.xml"),
    ("MyAnimeList", "https://myanimelist.net/rss/news.xml"),
    ("Crunchyroll", "https://cr-news-api-service.prd.crunchyrollsvc.com/v1/en-US/rss"),
]

ANILIST_URL = "https://graphql.anilist.co"
TELEGRAM_MAX_LEN = 4000


def clean_html_text(raw_text: str) -> str:
    if not raw_text:
        return ""
    text = re.sub(r"<[^>]+>", " ", raw_text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def sanitize_gemini_html(text: str) -> str:
    """Strip accidental Markdown code fences while keeping Telegram HTML intact."""
    text = text.strip()
    text = re.sub(r"^```(?:html)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def split_telegram_message(text: str, limit: int = TELEGRAM_MAX_LEN) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks = []
    current = []
    current_len = 0
    for line in text.split("\n"):
        line_len = len(line) + 1
        if current_len + line_len > limit and current:
            chunks.append("\n".join(current))
            current = [line]
            current_len = line_len
        else:
            current.append(line)
            current_len += line_len
    if current:
        chunks.append("\n".join(current))
    return chunks


def send_telegram_message(text: str, chat_id: str = TELEGRAM_CHAT_ID) -> None:
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for chunk in split_telegram_message(text):
        payload = {
            "chat_id": chat_id,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        res = requests.post(url, json=payload, timeout=15)
        if not res.ok:
            # Fallback to plain text if Telegram rejects malformed HTML tags
            payload.pop("parse_mode", None)
            requests.post(url, json=payload, timeout=15)


def ask_gemini(prompt: str) -> str:
    client = genai.Client(api_key=GEMINI_API_KEY)
    candidate_models = [
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-2.0-flash",
        "gemini-3-flash-preview",
    ]
    try:
        for m in client.models.list():
            name = m.name.replace("models/", "")
            if (
                "gemini" in name
                and ("flash" in name or "pro" in name)
                and "tts" not in name
                and "image" not in name
                and name not in candidate_models
            ):
                candidate_models.append(name)
    except Exception:
        pass

    for model_name in candidate_models:
        try:
            res = client.models.generate_content(model=model_name, contents=prompt)
            if res and res.text:
                return sanitize_gemini_html(res.text)
        except Exception as e:
            print(f"⚠️ {model_name} busy ({e}), trying next...")
            time.sleep(1)
    return "⚠️ Gemini AI is temporarily unavailable. Please try again shortly."


def fetch_rss_news(limit_per_source: int = 10, keyword: str = "") -> list[dict]:
    """Fetch and deduplicate anime news items from ANN, MAL, and Crunchyroll RSS feeds."""
    articles = []
    seen_titles = set()
    kw = keyword.lower().strip()

    for source_name, feed_url in NEWS_FEEDS:
        try:
            res = requests.get(feed_url, headers=HEADERS, timeout=12)
            res.raise_for_status()
            feed = feedparser.parse(res.content)
            count = 0
            for entry in feed.entries:
                title = clean_html_text(entry.get("title", ""))
                link = entry.get("link", "").strip()
                summary = clean_html_text(entry.get("summary", entry.get("description", "")))[:260]
                published = entry.get("published", entry.get("updated", ""))

                if not title or not link:
                    continue

                if kw and kw not in title.lower() and kw not in summary.lower():
                    continue

                norm_key = re.sub(r"[^a-z0-9]", "", title.lower())[:55]
                if norm_key in seen_titles:
                    continue
                seen_titles.add(norm_key)

                articles.append(
                    {
                        "source": source_name,
                        "title": title,
                        "link": link,
                        "summary": summary,
                        "published": published,
                    }
                )
                count += 1
                if count >= limit_per_source:
                    break
        except Exception as e:
            print(f"⚠️ Failed fetching {source_name} RSS: {e}")

    return articles


def fetch_anilist_media(search_title: str) -> dict:
    query = """
    query ($search: String) {
      Media(search: $search, type: ANIME) {
        title { english romaji }
        status
        episodes
        averageScore
        genres
        siteUrl
        startDate { year month day }
        nextAiringEpisode { episode airingAt }
      }
    }
    """
    try:
        res = requests.post(
            ANILIST_URL,
            json={"query": query, "variables": {"search": search_title}},
            timeout=12,
        )
        return res.json().get("data", {}).get("Media") or {}
    except Exception:
        return {}


def fetch_anilist_list(status: str, sort: str = "TRENDING_DESC", per_page: int = 10) -> list[dict]:
    query = """
    query ($status: MediaStatus, $sort: [MediaSort], $perPage: Int) {
      Page(perPage: $perPage) {
        media(type: ANIME, status: $status, sort: $sort, isAdult: false) {
          title { english romaji }
          format
          episodes
          averageScore
          genres
          siteUrl
          startDate { year month day }
          nextAiringEpisode { episode airingAt }
        }
      }
    }
    """
    try:
        res = requests.post(
            ANILIST_URL,
            json={
                "query": query,
                "variables": {"status": status, "sort": [sort], "perPage": per_page},
            },
            timeout=12,
        )
        return res.json().get("data", {}).get("Page", {}).get("media", [])
    except Exception as e:
        print(f"⚠️ AniList error: {e}")
        return []


def format_date(d: dict) -> str:
    if not d or not d.get("year"):
        return "TBA"
    year = d["year"]
    month = d.get("month")
    day = d.get("day")
    if month and day:
        return f"{year}-{month:02d}-{day:02d}"
    if month:
        return f"{year}-{month:02d}"
    return str(year)


def handle_news(query: str = "") -> str:
    if query:
        articles = fetch_rss_news(limit_per_source=15, keyword=query)
        media = fetch_anilist_media(query)

        if not articles and not media:
            return f"❓ No recent anime news or AniList entry found for <b>{html.escape(query)}</b>."

        raw_news = [
            f"- [{a['source']}] {a['title']} | {a['summary']} | URL: {a['link']}"
            for a in articles[:12]
        ]
        media_ctx = ""
        if media:
            title = media["title"]["english"] or media["title"]["romaji"]
            next_ep = media.get("nextAiringEpisode")
            next_str = (
                f"Ep {next_ep['episode']} on {datetime.fromtimestamp(next_ep['airingAt'], tz=timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"
                if next_ep
                else "N/A"
            )
            media_ctx = (
                f"AniList Info: {title} | Status: {media.get('status')} | "
                f"Score: {media.get('averageScore')}/100 | Next Ep: {next_str} | URL: {media.get('siteUrl')}"
            )

        prompt = f"""
You are an Anime News Anchor for a Telegram channel.
Summarize the latest news and release status for "{query}" using ONLY the verified items below.

Formatting rules:
- Use ONLY Telegram HTML tags (<b>, <i>, <a href="...">, <code>). Do NOT use Markdown (** or # or []()).
- Keep it concise, scannable, and hype-free.
- Include clickable <a href="URL">Source</a> links for every news item or AniList entry you cite.
- If no recent RSS articles matched, clearly state that no breaking headlines were found in today's RSS feeds and share the verified AniList status.

{media_ctx}

Matching News Headlines:
{chr(10).join(raw_news) if raw_news else "None found in current RSS feeds."}
"""
        return ask_gemini(prompt)

    articles = fetch_rss_news(limit_per_source=8)
    if not articles:
        return "⚠️ Could not fetch anime news feeds right now. Please try again later."

    raw_news = [
        f"- [{a['source']}] {a['title']} | {a['summary']} | URL: {a['link']}"
        for a in articles[:20]
    ]

    prompt = f"""
You are an Anime News Anchor curating a daily Telegram news digest.
Review these latest headlines from Anime News Network, MyAnimeList, and Crunchyroll, and compile the top 8–10 most important stories.

Formatting rules:
- Use ONLY Telegram HTML tags (<b>, <i>, <a href="...">). Do NOT use Markdown (** or # or []()).
- Group stories cleanly with emoji headers (e.g., 🆕 <b>Announcements & Sequels</b>, 🎬 <b>Trailers & Visuals</b>, 📅 <b>Releases & Industry</b>).
- For each story, write 1 crisp sentence explaining what happened and attach a clickable <a href="URL">Source Name</a> link.
- Do not invent any facts or URLs not present in the list below.

Latest Headlines:
{chr(10).join(raw_news)}
"""
    return ask_gemini(prompt)


def handle_trailers() -> str:
    articles = fetch_rss_news(limit_per_source=25)
    trailer_keywords = ("trailer", "video", "pv", "teaser", "visual", "promo", "preview", "opening", "ending", "theme song")
    matched = [
        a for a in articles
        if any(k in a["title"].lower() or k in a["summary"].lower() for k in trailer_keywords)
    ][:12]

    if not matched:
        return "🎬 No new anime trailers or visual announcements found in the latest feeds."

    lines = ["🎬 <b>Latest Anime Trailers, PVs & Visuals</b>\n"]
    for a in matched:
        lines.append(
            f"• <b>{html.escape(a['title'])}</b>\n"
            f"  <i>{html.escape(a['source'])}</i> — <a href=\"{html.escape(a['link'])}\">Watch / Read</a>"
        )
    return "\n\n".join(lines)


def handle_airing() -> str:
    shows = fetch_anilist_list(status="RELEASING", sort="TRENDING_DESC", per_page=10)
    if not shows:
        return "📺 Could not fetch currently airing anime from AniList."

    lines = ["📺 <b>Currently Airing Trending Anime</b>\n"]
    for s in shows:
        title = s["title"]["english"] or s["title"]["romaji"]
        score = f"⭐ {s['averageScore']}%" if s.get("averageScore") else "⭐ N/A"
        next_ep = s.get("nextAiringEpisode")
        if next_ep:
            air_dt = datetime.fromtimestamp(next_ep["airingAt"], tz=timezone.utc).strftime("%b %d, %H:%M UTC")
            ep_info = f"Next: Ep {next_ep['episode']} ({air_dt})"
        else:
            ep_info = "Schedule TBA"
        lines.append(
            f"• <a href=\"{html.escape(s['siteUrl'])}\"><b>{html.escape(title)}</b></a> ({score})\n"
            f"  🗓️ {ep_info}"
        )
    return "\n\n".join(lines)


def handle_upcoming() -> str:
    shows = fetch_anilist_list(status="NOT_YET_RELEASED", sort="POPULARITY_DESC", per_page=10)
    if not shows:
        return "⏳ Could not fetch upcoming anime from AniList."

    lines = ["⏳ <b>Most Anticipated Upcoming Anime</b>\n"]
    for s in shows:
        title = s["title"]["english"] or s["title"]["romaji"]
        fmt = s.get("format") or "TV"
        release = format_date(s.get("startDate"))
        genres = ", ".join((s.get("genres") or [])[:3])
        lines.append(
            f"• <a href=\"{html.escape(s['siteUrl'])}\"><b>{html.escape(title)}</b></a> [{fmt}]\n"
            f"  📅 Release: {release} | 🏷️ {html.escape(genres)}"
        )
    return "\n\n".join(lines)


def handle_trending() -> str:
    shows = fetch_anilist_list(status="RELEASING", sort="TRENDING_DESC", per_page=10)
    if not shows:
        return "🔥 Could not fetch trending anime right now."

    lines = ["🔥 <b>Top Trending Anime Right Now</b>\n"]
    for idx, s in enumerate(shows, 1):
        title = s["title"]["english"] or s["title"]["romaji"]
        score = f"{s['averageScore']}%" if s.get("averageScore") else "N/A"
        genres = ", ".join((s.get("genres") or [])[:3])
        lines.append(
            f"{idx}. <a href=\"{html.escape(s['siteUrl'])}\"><b>{html.escape(title)}</b></a> — ⭐ {score}\n"
            f"   🏷️ {html.escape(genres)}"
        )
    return "\n\n".join(lines)


def process_command(text: str, chat_id: str) -> None:
    parts = text.strip().split(maxsplit=1)
    cmd = parts[0].lower().split("@")[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    try:
        if cmd in ["/news", "/update", "/latest"]:
            status_msg = f"📰 <i>Fetching latest anime news{' for ' + html.escape(arg) if arg else ''}...</i>"
            send_telegram_message(status_msg, chat_id)
            send_telegram_message(handle_news(arg), chat_id)
        elif cmd in ["/trailers", "/pv"]:
            send_telegram_message("🎬 <i>Scanning feeds for new trailers &amp; PVs...</i>", chat_id)
            send_telegram_message(handle_trailers(), chat_id)
        elif cmd in ["/airing", "/today"]:
            send_telegram_message("📺 <i>Fetching currently airing anime schedule...</i>", chat_id)
            send_telegram_message(handle_airing(), chat_id)
        elif cmd == "/upcoming":
            send_telegram_message("⏳ <i>Fetching upcoming anime releases...</i>", chat_id)
            send_telegram_message(handle_upcoming(), chat_id)
        elif cmd == "/trending":
            send_telegram_message("🔥 <i>Fetching top trending anime...</i>", chat_id)
            send_telegram_message(handle_trending(), chat_id)
        elif cmd in ["/start", "/help"]:
            help_msg = (
                "📰 <b>Anime News Fetching Bot Ready!</b>\n\n"
                "Stay updated with breaking anime news, trailers, and airing schedules:\n"
                "• /news or /update — Daily digest from ANN, MAL &amp; Crunchyroll\n"
                "• /news <i>Anime Name</i> — Latest news &amp; status for a specific anime\n"
                "• /trailers (or /pv) — Newest trailers, PVs &amp; key visuals\n"
                "• /airing — Currently airing anime &amp; next episode times\n"
                "• /upcoming — Most anticipated upcoming anime releases\n"
                "• /trending — Top trending anime right now"
            )
            send_telegram_message(help_msg, chat_id)
        else:
            send_telegram_message(
                f"❓ Unknown command <code>{html.escape(cmd)}</code>. Send /help to see available commands.",
                chat_id,
            )
    except Exception as e:
        print(f"❌ Error: {e}")
        send_telegram_message(f"⚠️ Sorry, an error occurred while processing <code>{html.escape(cmd)}</code>.", chat_id)


def main() -> None:
    if not all([TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, GEMINI_API_KEY]):
        print("❌ ERROR: Missing GitHub Secrets (TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, GEMINI_API_KEY).")
        sys.exit(1)

    command_text = os.environ.get("BOT_COMMAND", "").strip() or "/news"
    print(f"⚡ Executing command: {command_text}")
    process_command(command_text, TELEGRAM_CHAT_ID)
    print("✅ Finished and shutting down!")


if __name__ == "__main__":
    main()
