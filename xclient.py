"""X (Twitter) bookmarks client — fetch, enrich with threads + linked articles.

Ported from the Mac-side x_bookmarks.py. Pure X API; no ingestion server.
Auth via cookies: X_AUTH_TOKEN and X_CT0 (env, or ~/.x_cookies.env locally).

Public entry point: fetch_recent_bookmarks(limit) -> list[dict]
"""

import os
import re
import json
import time
import datetime
import logging
from pathlib import Path
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv

PAGE_SIZE = 20
DELAY_BETWEEN_PAGES = 1.5
MAX_RETRIES = 3
RETRY_BACKOFF = 2.0  # seconds, multiplied by attempt number

# Public Bearer token from X's web client (relatively stable).
BEARER_TOKEN = "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"

log = logging.getLogger("xclient")


# ── Query ID management ─────────────────────────────────────────────

def _load_query_config_from_tweety() -> tuple[str, dict] | None:
    """Try to load current query ID and features from a local tweety-ns install."""
    try:
        from tweety.builder import FlowData  # noqa: F401
        import inspect

        # Instantiate a dummy builder to read its constants
        builder = FlowData.__new__(FlowData)
        # We only need the URL constant and features dict
        url = getattr(builder, "URL_AUSER_BOOKMARK", "")
        if not url:
            return None
        # URL format: https://x.com/i/api/graphql/{queryId}/Bookmarks
        qid = url.split("/")[-2] if "/graphql/" in url else ""
        if not qid:
            return None

        # Reconstruct features from the builder's get_bookmarks method
        import re
        src = inspect.getsource(builder.get_bookmarks)
        features_match = re.search(r'"features"\s*:\s*(\{[^}]+\})', src)
        features = {}
        if features_match:
            # Best-effort: use the hardcoded features as fallback anyway
            pass

        return qid, None  # features fall through to hardcoded below
    except Exception:
        return None


def _get_query_config() -> tuple[str, dict]:
    """Return (query_id, features_dict), preferring tweety live config."""
    live = _load_query_config_from_tweety()
    if live and live[0]:
        log.info("Using query ID from tweety-ns: %s", live[0])
        return live[0], _hardcoded_features()

    log.info("Using hardcoded query ID (tweety-ns not available).")
    return "bN6kl72VsPDRIGxDIhVu7A", _hardcoded_features()


def _hardcoded_features() -> dict:
    return {
        "graphql_timeline_v2_bookmark_timeline": True,
        "rweb_lists_timeline_redesign_enabled": True,
        "responsive_web_graphql_exclude_directive_enabled": True,
        "verified_phone_label_enabled": True,
        "creator_subscriptions_tweet_preview_api_enabled": True,
        "responsive_web_graphql_timeline_navigation_enabled": True,
        "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
        "tweetypie_unmention_optimization_enabled": True,
        "responsive_web_edit_tweet_api_enabled": True,
        "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
        "view_counts_everywhere_api_enabled": True,
        "longform_notetweets_consumption_enabled": True,
        "responsive_web_twitter_article_tweet_consumption_enabled": True,
        "tweet_awards_web_tipping_enabled": True,
        "freedom_of_speech_not_reach_fetch_enabled": True,
        "standardized_nudges_misinfo": True,
        "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
        "longform_notetweets_rich_text_read_enabled": True,
        "longform_notetweets_inline_media_enabled": True,
        "responsive_web_media_download_video_enabled": True,
        "responsive_web_enhance_cards_enabled": False,
    }


def _refresh_query_id_from_x_js() -> tuple[str, dict] | None:
    """Emergency fallback: extract current query ID from X's main JS bundle."""
    try:
        import re
        auth_token, ct0 = load_cookies()
        client = httpx.Client(
            cookies={"auth_token": auth_token, "ct0": ct0},
            headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"},
            timeout=20,
        )
        r = client.get("https://x.com/home")
        r.raise_for_status()

        js_urls = re.findall(r'(https://abs\.twimg\.com/responsive-web/client-web/main\.[a-f0-9]+\.js)', r.text)
        if not js_urls:
            return None

        r2 = client.get(js_urls[0])
        js = r2.text

        # Find bookmarks query ID
        pattern = r'queryId:"([A-Za-z0-9+/=_-]{20,48})",operationName:"([^"]*[Bb]ookmark[^"]*)"'
        matches = re.findall(pattern, js)
        for qid, op_name in matches:
            if "Bookmark" in op_name and "Delete" not in op_name and "Create" not in op_name and "Search" not in op_name:
                log.info("Auto-discovered query ID from X JS: %s (%s)", qid, op_name)
                return qid, _hardcoded_features()

        # Fallback: use any bookmark query that isn't a mutation
        for qid, op_name in matches:
            log.info("Auto-discovered bookmark query: %s (%s)", qid, op_name)
            return qid, _hardcoded_features()
    except Exception as e:
        log.warning("Failed to auto-discover query ID from X JS: %s", e)
    return None


# ── Cookie loading ──────────────────────────────────────────────────

def load_cookies() -> tuple[str, str]:
    """Load X auth_token and ct0 from ~/.x_cookies.env or environment."""
    env_path = Path.home() / ".x_cookies.env"
    if env_path.exists():
        load_dotenv(env_path)

    auth_token = os.getenv("X_AUTH_TOKEN", "").strip()
    ct0 = os.getenv("X_CT0", "").strip()

    if not auth_token or not ct0:
        raise RuntimeError("Missing X_AUTH_TOKEN or X_CT0 (env, or ~/.x_cookies.env)")

    return auth_token, ct0

# ── Article + thread enrichment ─────────────────────────────────────

# Separate unauthenticated client for fetching article content behind links
_web_client = httpx.Client(
    timeout=15,
    follow_redirects=True,
    headers={
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,*/*",
    },
)

_SKIP_DOMAINS = {"x.com", "twitter.com", "t.co", "youtu.be", "youtube.com"}

def _extract_article_urls(tweet_text: str) -> list[str]:
    """Pull non-X URLs from tweet text — these are the linked articles."""
    import re
    urls = re.findall(r'https?://[^\s\)\"\']+', tweet_text)
    result = []
    for url in urls:
        from urllib.parse import urlparse
        domain = urlparse(url).netloc.lstrip("www.")
        if domain not in _SKIP_DOMAINS and url not in result:
            result.append(url)
    return result[:3]  # max 3 links per tweet


def _fetch_article_text(url: str, max_chars: int = 6000) -> str:
    """Fetch and strip HTML from an article URL. Returns plain text or empty string."""
    import re
    try:
        r = _web_client.get(url, timeout=12)
        if r.status_code != 200 or "text/html" not in r.headers.get("content-type", ""):
            return ""
        text = r.text
        text = re.sub(r"<script[^>]*>.*?</script>", " ", text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<style[^>]*>.*?</style>", " ", text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"\s{3,}", "\n", text)
        return text[:max_chars].strip()
    except Exception as e:
        log.debug("fetch_article_text(%s): %s", url[:60], e)
        return ""


# TweetDetail query ID — used to fetch full conversation threads
# X rotates these; add auto-refresh logic mirrors the bookmark query ID handling
_TWEET_DETAIL_QUERY_ID = "VWFGPVAGkZMGRKGe3GFFnA"
_TWEET_DETAIL_FEATURES = {
    "rweb_lists_timeline_redesign_enabled": True,
    "responsive_web_graphql_exclude_directive_enabled": True,
    "verified_phone_label_enabled": True,
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "responsive_web_graphql_timeline_navigation_enabled": True,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "tweetypie_unmention_optimization_enabled": True,
    "responsive_web_edit_tweet_api_enabled": True,
    "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
    "view_counts_everywhere_api_enabled": True,
    "longform_notetweets_consumption_enabled": True,
    "responsive_web_twitter_article_tweet_consumption_enabled": True,
    "tweet_awards_web_tipping_enabled": True,
    "freedom_of_speech_not_reach_fetch_enabled": True,
    "standardized_nudges_misinfo": True,
    "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
    "longform_notetweets_rich_text_read_enabled": True,
    "longform_notetweets_inline_media_enabled": True,
    "responsive_web_enhance_cards_enabled": False,
}


def fetch_thread(client: httpx.Client, tweet_id: str, author_screen_name: str) -> str:
    """Fetch the full conversation thread for a tweet.
    Returns text of subsequent tweets by the same author, in order.
    Falls back to empty string on any error."""
    try:
        variables = {
            "focalTweetId": tweet_id,
            "count": 40,
            "referrer": "tweet",
            "with_rux_injections": False,
            "includePromotedContent": False,
            "withCommunity": True,
            "withQuickPromoteEligibilityTweetFields": True,
            "withBirdwatchNotes": True,
            "withVoice": True,
            "withV2Timeline": True,
        }
        url = f"https://x.com/i/api/graphql/{_TWEET_DETAIL_QUERY_ID}/TweetDetail"
        resp = client.get(url, params={
            "variables": json.dumps(variables),
            "features": json.dumps(_TWEET_DETAIL_FEATURES),
        }, timeout=15)
        if resp.status_code != 200:
            return ""

        data = resp.json()
        instructions = (
            data.get("data", {})
            .get("threaded_conversation_with_injections_v2", {})
            .get("timeline", {})
            .get("instructions", [])
        )

        thread_tweets = []
        past_focal = False  # only collect tweets AFTER the bookmarked one

        for instr in instructions:
            for entry in instr.get("entries", []) if instr.get("type") == "TimelineAddEntries" else []:
                items = []
                # Module entries (threads) contain multiple items
                if entry.get("content", {}).get("entryType") == "TimelineTimelineModule":
                    items = entry["content"].get("items", [])
                elif entry.get("content", {}).get("entryType") == "TimelineTimelineItem":
                    items = [{"item": entry["content"]}]

                for item_wrapper in items:
                    item_content = item_wrapper.get("item", {}).get("itemContent", {}) or item_wrapper.get("itemContent", {})
                    if item_content.get("itemType") != "TimelineTweet":
                        continue
                    tr = item_content.get("tweet_results", {}).get("result", {})
                    if tr.get("__typename") == "TweetWithVisibilityResults":
                        tr = tr.get("tweet", {})
                    legacy = tr.get("legacy", {})
                    if not legacy:
                        continue
                    tid = legacy.get("id_str", "")
                    screen = (
                        tr.get("core", {})
                        .get("user_results", {})
                        .get("result", {})
                        .get("legacy", {})
                        .get("screen_name", "")
                    )

                    if tid == tweet_id:
                        past_focal = True
                        continue

                    if not past_focal:
                        continue

                    # Only collect same-author continuation tweets (the thread)
                    if screen.lower() != author_screen_name.lstrip("@").lower():
                        break

                    text = _expand_tco_urls(legacy.get("full_text", ""), legacy)
                    # Also grab note_tweet text if present
                    nt = tr.get("note_tweet", {}).get("note_tweet_results", {}).get("result", {})
                    if nt.get("text"):
                        text = f"{text}\n\n{nt['text']}"
                    thread_tweets.append(text)

        if thread_tweets:
            return "\n\n---\n\n".join(thread_tweets)
    except Exception as e:
        log.debug("fetch_thread(%s): %s", tweet_id, e)
    return ""


def enrich_tweet(tweet: dict, client: httpx.Client) -> dict:
    """Enrich a tweet with article content from linked URLs and full thread text."""
    enriched_text = tweet["text"]
    additions = []

    # 1. Fetch article content behind any non-X links in the tweet
    article_urls = _extract_article_urls(tweet["text"])
    for url in article_urls:
        log.info("  Fetching linked article: %s", url[:70])
        content = _fetch_article_text(url)
        if content:
            additions.append(f"--- Article content from {url[:60]} ---\n{content}")

    # 2. Fetch thread continuation (tweets 2+ by the same author)
    tweet_id = tweet["url"].split("/status/")[-1].split("?")[0] if "/status/" in tweet["url"] else ""
    author = tweet["author"].lstrip("@")
    if tweet_id and author:
        log.info("  Fetching thread for tweet %s...", tweet_id)
        thread_text = fetch_thread(client, tweet_id, author)
        if thread_text:
            additions.append(f"--- Thread continuation ---\n{thread_text}")
            log.info("  Thread found: %d chars", len(thread_text))

    if additions:
        enriched_text = enriched_text + "\n\n" + "\n\n".join(additions)

    return {**tweet, "text": enriched_text}


# ── X API client ────────────────────────────────────────────────────

def build_client(auth_token: str, ct0: str) -> httpx.Client:
    """Create an httpx client authenticated to X's internal API."""
    return httpx.Client(
        cookies={"auth_token": auth_token, "ct0": ct0},
        headers={
            "Authorization": f"Bearer {BEARER_TOKEN}",
            "x-csrf-token": ct0,
            "x-twitter-active-user": "yes",
            "x-twitter-client-language": "en",
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Referer": "https://x.com/i/bookmarks",
        },
        timeout=30,
    )


# ── Bookmark fetching ───────────────────────────────────────────────

def fetch_bookmarks_page(
    client: httpx.Client,
    cursor: str | None,
    query_id: str,
    features: dict,
) -> dict:
    """Fetch a single page of bookmarks from X's GraphQL API."""
    variables = {"count": PAGE_SIZE, "includePromotedContent": False}
    if cursor:
        variables["cursor"] = cursor

    url = f"https://x.com/i/api/graphql/{query_id}/Bookmarks"
    resp = client.get(url, params={
        "variables": json.dumps(variables),
        "features": json.dumps(features),
    })
    resp.raise_for_status()
    return resp.json()


def fetch_with_retry(
    client: httpx.Client,
    cursor: str | None,
    query_id: str,
    features: dict,
) -> dict:
    """Fetch a page with retry logic and query-ID auto-refresh on 400."""
    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            return fetch_bookmarks_page(client, cursor, query_id, features)
        except httpx.HTTPStatusError as e:
            last_error = e
            if e.response.status_code == 400 and attempt < MAX_RETRIES:
                log.warning(
                    "400 Bad Request (attempt %d/%d) — query ID %s may be stale, "
                    "attempting auto-refresh...",
                    attempt, MAX_RETRIES, query_id,
                )
                refreshed = _refresh_query_id_from_x_js()
                if refreshed:
                    new_qid, new_features = refreshed
                    log.info("Refreshed query ID: %s", new_qid)
                    # Update module-level state via nonlocal-ish mutation
                    fetch_with_retry._cached_qid = new_qid
                    fetch_with_retry._cached_features = new_features
                    return fetch_bookmarks_page(client, cursor, new_qid, new_features)
            elif e.response.status_code == 429:
                wait = RETRY_BACKOFF * attempt * 2
                log.warning("429 rate limited — waiting %.1fs...", wait)
                time.sleep(wait)
            else:
                break
        except httpx.RequestError as e:
            last_error = e
            if attempt < MAX_RETRIES:
                wait = RETRY_BACKOFF * attempt
                log.warning("Network error (attempt %d/%d): %s — retrying in %.1fs",
                            attempt, MAX_RETRIES, e, wait)
                time.sleep(wait)

    raise last_error  # type: ignore[misc]


fetch_with_retry._cached_qid = None  # type: ignore[attr-defined]
fetch_with_retry._cached_features = None  # type: ignore[attr-defined]


def _parse_twitter_date(date_str: str) -> datetime.datetime | None:
    """Parse Twitter's created_at format: 'Mon Apr 28 12:30:00 +0000 2025'."""
    if not date_str:
        return None
    try:
        return datetime.datetime.strptime(date_str, "%a %b %d %H:%M:%S %z %Y")
    except ValueError:
        return None


def _timeline_instructions(raw: dict) -> list[dict]:
    """Return timeline instructions from either Bookmarks or UserTweets GraphQL payloads."""
    data = raw.get("data", {})
    bm = data.get("bookmark_timeline_v2", {}).get("timeline", {}).get("instructions")
    if bm:
        return bm
    user_res = data.get("user", {}).get("result", {})
    for key in ("timeline_v2", "timeline"):
        inst = user_res.get(key, {}).get("timeline", {}).get("instructions")
        if inst:
            return inst
    return []


def extract_tweets(raw: dict, cutoff: datetime.datetime | None = None) -> list[dict]:
    """Extract tweet entries from a Bookmarks or UserTweets API response.
    If cutoff is provided, tweets older than cutoff are skipped."""
    skipped_old = 0
    instructions = _timeline_instructions(raw)
    entries = []
    for instr in instructions:
        if instr.get("type") == "TimelineAddEntries":
            for entry in instr.get("entries", []):
                content = entry.get("content", {})
                if content.get("entryType") != "TimelineTimelineItem":
                    continue
                tweet_result = (
                    content.get("itemContent", {})
                    .get("tweet_results", {})
                    .get("result", {})
                )
                if not tweet_result:
                    continue
                if tweet_result.get("__typename") == "TweetWithVisibilityResults":
                    tweet_result = tweet_result.get("tweet", {})
                legacy = tweet_result.get("legacy", {})
                core = tweet_result.get("core", {})
                user_results = (
                    core.get("user_results", {})
                    .get("result", {})
                    .get("legacy", {})
                )
                if not legacy:
                    continue

                # Skip tweets older than the cutoff
                if cutoff:
                    created = _parse_twitter_date(legacy.get("created_at", ""))
                    if created and created < cutoff:
                        skipped_old += 1
                        continue

                # Extract media URLs from tweet entities
                media_urls = _extract_media_urls(legacy)

                # Expand t.co shortened URLs to their real destinations
                full_text = legacy.get("full_text", "")
                full_text = _expand_tco_urls(full_text, legacy)

                # If this bookmark is an X Article (note_tweet), extract the full article text
                note_text = ""
                note_tweet = tweet_result.get("note_tweet", {})
                if note_tweet:
                    ntr = note_tweet.get("note_tweet_results", {}).get("result", {})
                    note_text = ntr.get("text", "") or ""
                    if note_text:
                        full_text = f"{full_text}\n\n--- ARTICLE ---\n{note_text}"

                # X Articles (x.com/i/article/…): the timeline only carries title + preview.
                # The body lives behind a separate GraphQL query we don't call yet.
                art = (tweet_result.get("article") or {}).get("article") or {}
                if art.get("title") or art.get("preview_text"):
                    full_text = (
                        f"{full_text}\n\n--- X ARTICLE: {art.get('title', '')} ---\n"
                        f"{art.get('preview_text', '')}\n[preview only — full body not captured]"
                    )
                    note_text = note_text or art.get("preview_text", "")

                # Handle retweets: extract the retweeted source's content
                retweeted = None
                rts = legacy.get("retweeted_status_result", {})
                if rts:
                    rt_result = rts.get("result", {})
                    rt_legacy = rt_result.get("legacy", {})
                    rt_core = rt_result.get("core", {})
                    rt_user = (
                        rt_core.get("user_results", {})
                        .get("result", {})
                        .get("legacy", {})
                    )
                    if rt_legacy:
                        rt_full_text = rt_legacy.get("full_text", "")
                        rt_full_text = _expand_tco_urls(rt_full_text, rt_legacy)

                        # Check for note_tweet in the retweeted tweet
                        rt_note_text = ""
                        rt_note_tweet = rt_result.get("note_tweet", {})
                        if rt_note_tweet:
                            rt_ntr = rt_note_tweet.get("note_tweet_results", {}).get("result", {})
                            rt_note_text = rt_ntr.get("text", "") or ""
                            if rt_note_text:
                                rt_full_text = f"{rt_full_text}\n\n--- ARTICLE ---\n{rt_note_text}"

                        rt_media = _extract_media_urls(rt_legacy)
                        rt_author = f"@{rt_user.get('screen_name', 'unknown')}" if rt_user else "@unknown"
                        rt_url = (
                            f"https://x.com/{rt_user.get('screen_name', 'i')}"
                            f"/status/{rt_legacy.get('id_str', '')}"
                        ) if rt_user else ""

                        retweeted = {
                            "author": rt_author,
                            "url": rt_url,
                            "text": rt_full_text,
                            "media_urls": rt_media,
                            "has_note_tweet": bool(rt_note_text),
                        }

                        # Append retweeted content to the main tweet text for ingestion
                        full_text = (
                            f"{full_text}\n\n--- RETWEETED [{rt_author}] ---\n{rt_full_text}"
                        )
                        media_urls = media_urls + rt_media

                entries.append({
                    "text": full_text,
                    "author": f"@{user_results.get('screen_name', 'unknown')}",
                    "url": (
                        f"https://x.com/{user_results.get('screen_name', 'i')}"
                        f"/status/{legacy.get('id_str', '')}"
                    ),
                    "captured_at": legacy.get("created_at", ""),
                    "media_urls": media_urls[:4],
                    "has_note_tweet": bool(note_text),
                    "retweeted": retweeted,
                })
    return entries, skipped_old


def _expand_tco_urls(text: str, legacy: dict) -> str:
    """Replace t.co shortened URLs in tweet text with their expanded destinations."""
    entities = legacy.get("entities", {})
    url_entities = entities.get("urls", [])
    for u in url_entities:
        tco = u.get("url", "")
        expanded = u.get("expanded_url", "")
        if tco and expanded and tco in text:
            text = text.replace(tco, expanded)
    return text


def _extract_media_urls(legacy: dict) -> list[str]:
    """Extract image/video URLs from tweet legacy entities."""
    urls = []
    entities = legacy.get("entities", {})
    media_list = entities.get("media", [])
    for m in media_list:
        # Prefer media_url_https (direct image/video URL)
        media_url = m.get("media_url_https", "") or m.get("media_url", "")
        if media_url:
            # X returns thumbnails by default; request full-size by stripping :thumb suffix
            media_url = media_url.replace("&name=thumb", "&name=large")
            urls.append(media_url)
    # Also check extended_entities for video info
    extended = legacy.get("extended_entities", {})
    for m in extended.get("media", []):
        if m.get("type") == "video" or m.get("type") == "animated_gif":
            # Video: add preview image URL (thumbnail)
            preview = m.get("media_url_https", "") or m.get("media_url", "")
            if preview:
                preview = preview.replace("&name=thumb", "&name=large")
                urls.append(preview)
    return urls[:4]  # Max 4 URLs


def get_next_cursor(raw: dict) -> str | None:
    """Extract the bottom cursor for the next page of bookmarks or UserTweets."""
    instructions = _timeline_instructions(raw)
    for instr in instructions:
        if instr.get("type") == "TimelineAddEntries":
            for entry in instr.get("entries", []):
                content = entry.get("content", {})
                if content.get("entryType") == "TimelineTimelineCursor":
                    if content.get("cursorType") == "Bottom":
                        return content.get("value")
    return None




class CookiesExpired(Exception):
    """X rejected the session cookies (401/403)."""


def fetch_recent_bookmarks(limit: int = 50) -> list[dict]:
    """Fetch up to `limit` most-recent bookmarks, enriched with thread + article text.

    Raises CookiesExpired when X returns 401/403, so the caller can tell the user.
    """
    auth_token, ct0 = load_cookies()
    client = build_client(auth_token, ct0)
    query_id, features = _get_query_config()

    cursor = None
    tweets: list[dict] = []
    empty_streak = 0
    try:
        while len(tweets) < limit:
            try:
                raw = fetch_with_retry(client, cursor, query_id, features)
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (401, 403):
                    raise CookiesExpired(str(e)) from e
                raise
            if fetch_with_retry._cached_qid:
                query_id = fetch_with_retry._cached_qid
                features = fetch_with_retry._cached_features or features

            batch, _ = extract_tweets(raw)
            tweets.extend(batch)
            cursor = get_next_cursor(raw)
            if not cursor:
                break
            empty_streak = empty_streak + 1 if not batch else 0
            if empty_streak >= 3:
                break
            time.sleep(DELAY_BETWEEN_PAGES)

        return [enrich_tweet(t, client) for t in tweets[:limit]]
    finally:
        client.close()


# ── Retweets (UserTweets GraphQL via same session cookies) ───────────

def _discover_x_op_query_id(client: httpx.Client, op_name: str) -> str | None:
    """Extract current GraphQL queryId for `op_name` from X's live web JS bundle."""
    try:
        r = client.get("https://x.com/home")
        r.raise_for_status()
        js_urls = re.findall(r"(https://abs\.twimg\.com/responsive-web/client-web/main\.[a-f0-9]+\.js)", r.text)
        if not js_urls:
            return None
        r2 = client.get(js_urls[0])
        r2.raise_for_status()
        m = re.search(rf'queryId:"([A-Za-z0-9+/=_-]{{20,48}})",operationName:"{re.escape(op_name)}"', r2.text)
        if m:
            return m.group(1)
    except Exception as e:
        log.warning("Failed to discover queryId for %s: %s", op_name, e)
    return None


def _resolve_user_id(client: httpx.Client, screen_name: str = "") -> str:
    """Resolve numeric X user_id from X_USER_ID env, X_SCREEN_NAME/arg, or account settings."""
    env_uid = os.getenv("X_USER_ID", "").strip()
    if env_uid.isdigit() and not screen_name:
        return env_uid

    handle = (screen_name or os.getenv("X_SCREEN_NAME", "")).strip().lstrip("@")
    if not handle:
        # Ask X's authenticated v1.1 settings endpoint for the logged-in screen_name
        r = client.get("https://api.x.com/1.1/account/settings.json")
        if r.status_code in (401, 403):
            raise CookiesExpired(f"account/settings HTTP {r.status_code}")
        r.raise_for_status()
        handle = str(r.json().get("screen_name") or "").strip()
        if not handle:
            raise RuntimeError("Could not determine X screen_name; set X_SCREEN_NAME or X_USER_ID.")

    qid = _discover_x_op_query_id(client, "UserByScreenName") or "xmU6X_CKVnQ5lSrCbAmJsg"
    params = {
        "variables": json.dumps({"screen_name": handle, "withSafetyModeUserFields": True}),
        "features": json.dumps(_hardcoded_features()),
    }
    r = client.get(f"https://x.com/i/api/graphql/{qid}/UserByScreenName", params=params)
    if r.status_code in (401, 403):
        raise CookiesExpired(f"UserByScreenName HTTP {r.status_code}")
    r.raise_for_status()
    uid = str(r.json().get("data", {}).get("user", {}).get("result", {}).get("rest_id") or "")
    if not uid:
        raise RuntimeError(f"Could not resolve rest_id for @{handle}")
    return uid


def fetch_recent_retweets(screen_name: str = "", limit: int = 30) -> list[dict]:
    """Fetch up to `limit` most-recent Retweets from the user's X timeline.

    Unwraps each retweet to return the original post's author/url/text/media
    enriched with thread + linked article text. Raises CookiesExpired on 401/403.
    """
    auth_token, ct0 = load_cookies()
    client = build_client(auth_token, ct0)
    try:
        user_id = _resolve_user_id(client, screen_name=screen_name)
        qid = _discover_x_op_query_id(client, "UserTweets") or "E3opIU6e_0k622k4a6m1ig"
        features = _hardcoded_features()

        cursor: str | None = None
        retweets: list[dict] = []
        pages = 0
        while len(retweets) < limit and pages < 8:
            variables: dict = {
                "userId": user_id,
                "count": PAGE_SIZE,
                "includePromotedContent": False,
                "withQuickPromoteEligibilityTweetFields": False,
                "withVoice": True,
                "withV2Timeline": True,
            }
            if cursor:
                variables["cursor"] = cursor
            params = {
                "variables": json.dumps(variables),
                "features": json.dumps(features),
            }
            r = client.get(f"https://x.com/i/api/graphql/{qid}/UserTweets", params=params)
            if r.status_code in (401, 403):
                raise CookiesExpired(f"UserTweets HTTP {r.status_code}")
            r.raise_for_status()
            raw = r.json()
            pages += 1

            batch, _ = extract_tweets(raw)
            for t in batch:
                rt = t.get("retweeted")
                if not rt or not rt.get("url"):
                    continue
                retweets.append({
                    "text": rt["text"],
                    "author": rt["author"],
                    "url": rt["url"],
                    "captured_at": t.get("captured_at", ""),
                    "media_urls": rt.get("media_urls", [])[:4],
                    "has_note_tweet": bool(rt.get("has_note_tweet")),
                    "retweeted_by": t.get("author", ""),
                })
                if len(retweets) >= limit:
                    break

            cursor = get_next_cursor(raw)
            if not cursor:
                break
            time.sleep(DELAY_BETWEEN_PAGES)

        return [enrich_tweet(t, client) for t in retweets[:limit]]
    finally:
        client.close()
