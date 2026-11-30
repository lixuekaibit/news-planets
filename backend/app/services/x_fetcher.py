from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.cookiejar import MozillaCookieJar
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

import httpx

from app.config import settings
from app.models import NewsSource
from app.services.cookie_store import load_httpx_cookies
from app.services.fetcher import (
    RawNewsCandidate,
    clean_html_text,
    compute_url_hash,
    normalize_url,
)

logger = logging.getLogger(__name__)

X_WEB_BEARER = (
    "Bearer AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs"
    "%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)
X_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_QUERY_IDS: dict[str, str] = {
    "UserByScreenName": "AMIBMjtxEEATh4z8V9GtRg",
    "UserTweets": "D6z-FJI2pKuwEeYYxVIGbg",
    "TweetResultByRestId": "U8lc5aomF5krJzZ9vJ9wxg",
}

_QUERY_ID_CACHE_TTL_SECONDS = 6 * 3600
_query_id_cache: dict[str, str] | None = None
_query_id_cache_ts: float = 0.0

_X_HOSTS = ("x.com", "twitter.com")
_RESERVED_PATHS = {
    "home",
    "explore",
    "search",
    "i",
    "status",
    "notifications",
    "messages",
    "settings",
    "compose",
    "intent",
    "login",
    "signup",
    "tos",
    "privacy",
    "hashtag",
}

_USER_FEATURES: dict[str, bool] = {
    "hidden_profile_subscriptions_enabled": True,
    "rweb_tipjar_consumption_enabled": True,
    "responsive_web_graphql_exclude_directive_enabled": True,
    "verified_phone_label_enabled": False,
    "subscriptions_verification_info_is_identity_verified_enabled": True,
    "subscriptions_verification_info_verified_guaranteed_enabled": True,
    "highlights_tweets_tab_ui_enabled": True,
    "responsive_web_twitter_article_notes_tab_enabled": True,
    "subscriptions_feature_can_gift_premium": True,
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "responsive_web_graphql_timeline_navigation_enabled": True,
    "profile_label_improvements_pcf_label_in_post_enabled": True,
}

_TWEET_FEATURES: dict[str, bool] = {
    "rweb_tipjar_consumption_enabled": True,
    "responsive_web_graphql_exclude_directive_enabled": True,
    "verified_phone_label_enabled": False,
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "responsive_web_graphql_timeline_navigation_enabled": True,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "communities_web_enable_tweet_community_results_fetch": True,
    "c9s_tweet_anatomy_moderator_badge_enabled": True,
    "articles_preview_enabled": True,
    "responsive_web_edit_tweet_api_enabled": True,
    "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
    "view_counts_everywhere_api_enabled": True,
    "longform_notetweets_consumption_enabled": True,
    "responsive_web_twitter_article_tweet_consumption_enabled": True,
    "tweet_awards_web_tipping_enabled": False,
    "freedom_of_speech_not_reach_fetch_enabled": True,
    "standardized_nudges_misinfo": True,
    "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
    "longform_notetweets_rich_text_read_enabled": True,
    "longform_notetweets_inline_media_enabled": True,
    "responsive_web_enhance_cards_enabled": False,
}


def is_x_url(url: str) -> bool:
    """Return True if url points to x.com or twitter.com."""
    try:
        host = (urlparse(url.strip()).hostname or "").lower().strip(".")
    except ValueError:
        return False
    if not host:
        return False
    return any(host == d or host.endswith(f".{d}") for d in _X_HOSTS)


def extract_x_screen_name(url: str) -> str | None:
    """Extract screen_name from https://x.com/<handle>, ignoring reserved paths."""
    if not is_x_url(url):
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None

    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return None

    handle = parts[0].lstrip("@").strip()
    if not handle or handle.lower() in _RESERVED_PATHS:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_]{1,30}", handle):
        return None
    return handle


def extract_x_tweet_id(url: str) -> str | None:
    """Extract numeric tweet ID from /status/<digits>."""
    if not is_x_url(url):
        return None
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return None
    m = re.search(r"/status/(\d+)", parsed.path)
    return m.group(1) if m else None


def _build_x_auth(url: str, source_name: str = "") -> tuple[MozillaCookieJar, dict[str, str]] | None:
    """Load x.txt cookies and verify auth_token + ct0 are present."""
    jar = load_httpx_cookies(url, source_name)
    if jar is None:
        return None

    auth_token = ""
    ct0 = ""
    for cookie in jar:
        if cookie.name == "auth_token" and cookie.value:
            auth_token = cookie.value
        elif cookie.name == "ct0" and cookie.value:
            ct0 = cookie.value

    if not auth_token or not ct0:
        return None

    headers = {
        "User-Agent": X_BROWSER_UA,
        "authorization": X_WEB_BEARER,
        "x-csrf-token": ct0,
        "x-twitter-auth-type": "OAuth2Session",
        "x-twitter-active-user": "yes",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    return jar, headers


async def discover_x_query_ids(client: httpx.AsyncClient, profile_url: str) -> dict[str, str]:
    """Discover X Web GraphQL queryIds from main.<hash>.js and cache for 6 hours."""
    global _query_id_cache, _query_id_cache_ts

    now = time.monotonic()
    if _query_id_cache is not None and (now - _query_id_cache_ts) < _QUERY_ID_CACHE_TTL_SECONDS:
        return dict(_query_id_cache)

    discovered = dict(DEFAULT_QUERY_IDS)
    try:
        resp = await client.get(profile_url)
        if resp.status_code == 200 and resp.text:
            js_matches = re.findall(
                r'(?:https?:)?//[^"\'\s<>]+/main\.[a-z0-9]+\.js|/[^"\'\s<>]*main\.[a-z0-9]+\.js',
                resp.text,
            )
            seen_js: list[str] = []
            for raw_js in js_matches:
                abs_js = urljoin(profile_url, raw_js)
                if abs_js not in seen_js:
                    seen_js.append(abs_js)

            op_pattern = re.compile(
                r'queryId\s*:\s*"([^"]+)"\s*,\s*operationName\s*:\s*"(UserByScreenName|UserTweets|TweetResultByRestId)"'
            )
            for js_url in seen_js[:2]:
                js_resp = await client.get(js_url)
                if js_resp.status_code != 200:
                    continue
                for qid, op_name in op_pattern.findall(js_resp.text):
                    if qid:
                        discovered[op_name] = qid
    except Exception as exc:
        logger.debug("Failed to discover X GraphQL queryIds from %s: %s", profile_url, exc)

    _query_id_cache = dict(discovered)
    _query_id_cache_ts = now
    return discovered


def _extract_user_screen_name(tweet_node: dict[str, Any]) -> str:
    user_res = (
        tweet_node.get("core", {})
        .get("user_results", {})
        .get("result", {})
    )
    if not isinstance(user_res, dict):
        return ""
    for container in (user_res.get("legacy"), user_res.get("core")):
        if isinstance(container, dict):
            sn = str(container.get("screen_name") or "").strip()
            if sn:
                return sn
    return ""


def _extract_note_or_full_text(tweet_node: dict[str, Any], legacy: dict[str, Any]) -> str:
    note_text = (
        tweet_node.get("note_tweet", {})
        .get("note_tweet_results", {})
        .get("result", {})
        .get("text")
    )
    if isinstance(note_text, str) and note_text.strip():
        return note_text.strip()
    return str(legacy.get("full_text") or "").strip()


def _extract_media_list(legacy: dict[str, Any]) -> list[dict[str, Any]]:
    ext_media = legacy.get("extended_entities", {}).get("media")
    if isinstance(ext_media, list) and ext_media:
        return [m for m in ext_media if isinstance(m, dict)]
    ent_media = legacy.get("entities", {}).get("media")
    if isinstance(ent_media, list) and ent_media:
        return [m for m in ent_media if isinstance(m, dict)]
    return []


def _unwrap_tweet_result(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Unwrap TweetWithVisibilityResults and retweets while preserving outer rest_id/created_at."""
    if not isinstance(raw, dict):
        return None

    node = raw
    if node.get("__typename") == "TweetWithVisibilityResults" and isinstance(node.get("tweet"), dict):
        node = node["tweet"]
    if node.get("__typename") == "TweetTombstone":
        return None

    legacy = node.get("legacy")
    if not isinstance(legacy, dict):
        if not node.get("rest_id"):
            return None
        legacy = {}

    outer_rest_id = str(node.get("rest_id") or legacy.get("id_str") or "").strip()
    outer_created_at = legacy.get("created_at")
    outer_author = _extract_user_screen_name(node)

    rt_container = legacy.get("retweeted_status_result") or node.get("retweeted_status_result")
    if isinstance(rt_container, dict) and isinstance(rt_container.get("result"), dict):
        rt_node = rt_container["result"]
        if rt_node.get("__typename") == "TweetWithVisibilityResults" and isinstance(rt_node.get("tweet"), dict):
            rt_node = rt_node["tweet"]
        if rt_node.get("__typename") != "TweetTombstone":
            rt_legacy = rt_node.get("legacy") if isinstance(rt_node.get("legacy"), dict) else {}
            rt_author = _extract_user_screen_name(rt_node)
            rt_text = _extract_note_or_full_text(rt_node, rt_legacy)
            rt_media = _extract_media_list(rt_legacy)
            if rt_author:
                annotated_text = f"RT @{rt_author}: {rt_text}" if rt_text else f"RT @{rt_author}"
            else:
                annotated_text = f"RT: {rt_text}" if rt_text else ""

            merged_legacy = {
                **rt_legacy,
                "created_at": outer_created_at or rt_legacy.get("created_at"),
                "full_text": annotated_text,
            }
            if rt_media:
                merged_legacy["extended_entities"] = {"media": rt_media}

            return {
                "rest_id": outer_rest_id,
                "legacy": merged_legacy,
                "core": node.get("core") or rt_node.get("core") or {},
                "_resolved_text": annotated_text,
                "_resolved_media": rt_media,
                "_author_handle": outer_author,
                "_retweet_author": rt_author,
            }

    text = _extract_note_or_full_text(node, legacy)
    media = _extract_media_list(legacy)
    return {
        **node,
        "rest_id": outer_rest_id,
        "legacy": legacy,
        "_resolved_text": text,
        "_resolved_media": media,
        "_author_handle": outer_author,
        "_retweet_author": None,
    }


def _to_large_image_url(raw_url: str) -> str:
    parsed = urlparse(raw_url.strip())
    query_items = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False) if k != "name"]
    query_items.append(("name", "large"))
    return urlunparse(parsed._replace(query=urlencode(query_items)))


def _build_tweet_title(text: str, author_handle: str, has_video: bool) -> str:
    for line in text.splitlines():
        cleaned = re.sub(r"\s+", " ", line).strip()
        if cleaned:
            if len(cleaned) > 90:
                return cleaned[:89].rstrip() + "…"
            return cleaned
    if has_video:
        return f"@{author_handle} 的视频推文" if author_handle else "X 视频推文"
    return f"@{author_handle} 的推文" if author_handle else "X 推文"


def _parse_tweet_node(node: dict[str, Any], fallback_screen_name: str) -> dict[str, Any] | None:
    """Normalize a raw or unwrapped X GraphQL tweet node."""
    unwrapped = node if "_resolved_text" in node else _unwrap_tweet_result(node)
    if not unwrapped:
        return None

    tweet_id = str(unwrapped.get("rest_id") or "").strip()
    if not tweet_id:
        return None

    author_handle = str(unwrapped.get("_author_handle") or fallback_screen_name or "").strip()
    url = (
        f"https://x.com/{author_handle}/status/{tweet_id}"
        if author_handle
        else f"https://x.com/i/status/{tweet_id}"
    )

    legacy = unwrapped.get("legacy") or {}
    text = str(unwrapped.get("_resolved_text") or "").strip()

    published_at: datetime | None = None
    created_at_raw = legacy.get("created_at")
    if isinstance(created_at_raw, str) and created_at_raw.strip():
        try:
            dt = parsedate_to_datetime(created_at_raw.strip())
            published_at = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            published_at = None

    has_video = False
    image_urls: list[str] = []
    seen_imgs: set[str] = set()
    for media in unwrapped.get("_resolved_media") or []:
        m_type = str(media.get("type") or "").lower()
        if m_type in ("video", "animated_gif"):
            has_video = True
        elif m_type == "photo":
            raw_img = str(media.get("media_url_https") or media.get("media_url") or "").strip()
            if raw_img:
                large_url = _to_large_image_url(raw_img)
                if large_url not in seen_imgs:
                    seen_imgs.add(large_url)
                    image_urls.append(large_url)

    content_type = "video" if has_video else "article"
    title = _build_tweet_title(text, author_handle, has_video)

    return {
        "id": tweet_id,
        "url": url,
        "title": title,
        "text": text,
        "published_at": published_at,
        "content_type": content_type,
        "image_urls": image_urls,
        "has_video": has_video,
        "author_handle": author_handle,
    }


def _extract_timeline_tweet_nodes(payload: dict[str, Any]) -> list[dict[str, Any]]:
    user_result = payload.get("data", {}).get("user", {}).get("result", {})
    timeline = (
        user_result.get("timeline_v2", {}).get("timeline")
        or user_result.get("timeline", {}).get("timeline")
        or {}
    )
    instructions = timeline.get("instructions") or []
    nodes: list[dict[str, Any]] = []

    for inst in instructions:
        if not isinstance(inst, dict):
            continue
        inst_type = inst.get("type")
        entries: list[dict[str, Any]] = []
        if inst_type == "TimelineAddEntries" or isinstance(inst.get("entries"), list):
            entries.extend(e for e in (inst.get("entries") or []) if isinstance(e, dict))
        if inst_type == "TimelinePinEntry" or isinstance(inst.get("entry"), dict):
            pin_entry = inst.get("entry")
            if isinstance(pin_entry, dict):
                entries.append(pin_entry)

        for entry in entries:
            entry_id = str(entry.get("entryId") or "")
            if not entry_id.startswith("tweet-"):
                continue
            tweet_raw = (
                entry.get("content", {})
                .get("itemContent", {})
                .get("tweet_results", {})
                .get("result")
            )
            if isinstance(tweet_raw, dict):
                nodes.append(tweet_raw)

    return nodes


async def fetch_x_user_timeline(
    source: NewsSource,
    planet_slug: str,
    planet_name: str,
) -> list[RawNewsCandidate]:
    """Fetch recent two days of posts for an X user via X Web GraphQL API."""
    from app.services.subscription_fetcher import is_within_recent_two_days

    screen_name = extract_x_screen_name(source.url)
    if not screen_name:
        logger.warning("Could not extract X screen_name from %s", source.url)
        return []

    auth = _build_x_auth(source.url, source.name)
    if auth is None:
        logger.warning(
            "Missing valid X cookies (auth_token + ct0) for %s; please export Netscape cookies to backend/data/cookies/x.txt",
            source.name,
        )
        return []

    jar, headers = auth
    profile_url = f"https://x.com/{screen_name}"

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(20.0, connect=8.0),
            follow_redirects=True,
            cookies=jar,
            headers=headers,
        ) as client:
            query_ids = await discover_x_query_ids(client, profile_url)

            user_qid = query_ids.get("UserByScreenName", DEFAULT_QUERY_IDS["UserByScreenName"])
            user_resp = await client.get(
                f"https://x.com/i/api/graphql/{user_qid}/UserByScreenName",
                params={
                    "variables": json.dumps(
                        {"screen_name": screen_name, "withSafetyModeUserFields": True},
                        separators=(",", ":"),
                    ),
                    "features": json.dumps(_USER_FEATURES, separators=(",", ":")),
                },
            )
            user_resp.raise_for_status()
            user_data = user_resp.json()
            user_id = str(
                user_data.get("data", {}).get("user", {}).get("result", {}).get("rest_id") or ""
            ).strip()
            if not user_id:
                logger.warning("X UserByScreenName returned no rest_id for @%s", screen_name)
                return []

            tweets_qid = query_ids.get("UserTweets", DEFAULT_QUERY_IDS["UserTweets"])
            count = max(20, source.max_items)
            tweets_resp = await client.get(
                f"https://x.com/i/api/graphql/{tweets_qid}/UserTweets",
                params={
                    "variables": json.dumps(
                        {
                            "userId": user_id,
                            "count": count,
                            "includePromotedContent": False,
                            "withQuickPromoteEligibilityTweetFields": True,
                            "withVoice": True,
                            "withV2Timeline": True,
                        },
                        separators=(",", ":"),
                    ),
                    "features": json.dumps(_TWEET_FEATURES, separators=(",", ":")),
                },
            )
            tweets_resp.raise_for_status()
            tweets_payload = tweets_resp.json()
    except Exception as exc:
        logger.warning("X GraphQL timeline fetch failed for %s: %s", source.url, exc)
        return []

    results: list[RawNewsCandidate] = []
    seen_ids: set[str] = set()

    for idx, raw_node in enumerate(_extract_timeline_tweet_nodes(tweets_payload)):
        parsed = _parse_tweet_node(raw_node, screen_name)
        if not parsed:
            continue
        if parsed["id"] in seen_ids:
            continue
        if not is_within_recent_two_days(parsed["published_at"], settings.scheduler_timezone):
            continue

        seen_ids.add(parsed["id"])
        norm_url = normalize_url(parsed["url"])
        results.append(
            RawNewsCandidate(
                planet_id=source.planet_id,
                planet_slug=planet_slug,
                planet_name=planet_name,
                source_name=source.name,
                url=norm_url,
                url_hash=compute_url_hash(norm_url),
                title=parsed["title"],
                excerpt=clean_html_text(parsed["text"], max_len=360),
                published_at=parsed["published_at"],
                base_score=max(50, 88 - idx * 2),
                content_type=parsed["content_type"],
            )
        )
        if len(results) >= source.max_items:
            break

    return results


async def fetch_x_tweet_detail(url: str, source_name: str = "") -> tuple[str, list[str], bool] | None:
    """Fetch full text, large image URLs, and video flag for a single X tweet."""
    tweet_id = extract_x_tweet_id(url)
    if not tweet_id:
        return None

    auth = _build_x_auth(url, source_name)
    if auth is None:
        return None

    jar, headers = auth
    fallback_handle = extract_x_screen_name(url) or ""

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(18.0, connect=8.0),
            follow_redirects=True,
            cookies=jar,
            headers=headers,
        ) as client:
            query_ids = await discover_x_query_ids(client, url)
            detail_qid = query_ids.get("TweetResultByRestId", DEFAULT_QUERY_IDS["TweetResultByRestId"])
            resp = await client.get(
                f"https://x.com/i/api/graphql/{detail_qid}/TweetResultByRestId",
                params={
                    "variables": json.dumps(
                        {
                            "tweetId": tweet_id,
                            "withCommunity": False,
                            "includePromotedContent": False,
                            "withVoice": False,
                        },
                        separators=(",", ":"),
                    ),
                    "features": json.dumps(_TWEET_FEATURES, separators=(",", ":")),
                },
            )
            resp.raise_for_status()
            payload = resp.json()
    except Exception as exc:
        logger.info("X TweetResultByRestId failed for %s: %s", url, exc)
        return None

    raw_result = payload.get("data", {}).get("tweetResult", {}).get("result")
    if not isinstance(raw_result, dict):
        return None

    parsed = _parse_tweet_node(raw_result, fallback_handle)
    if not parsed:
        return None

    return parsed["text"], parsed["image_urls"], parsed["has_video"]
