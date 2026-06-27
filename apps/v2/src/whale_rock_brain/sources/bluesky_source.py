"""Bluesky ingestion — public social chatter as the retail/operator voice.

Reddit's API is blocked from datacenter IPs (403 on the .json endpoints and from
cloud egress), so it can't run on the deployed site. Bluesky's AT Protocol search
fills the same role: real-time public posts from retail traders, operators, and
practitioners. It needs no auth and no key.

Two implementation facts learned by testing the live API:

1. The host matters. ``public.api.bsky.app`` blocks ``searchPosts`` at the edge
   (HTML 403), but ``api.bsky.app`` serves it unauthenticated.
2. The ``OR`` operator is unreliable — ``"JFrog OR Artifactory"`` returns FEWER
   hits than either term alone, the same trap the HN Algolia API has. So we do NOT
   build one OR-query. We issue one request per distinctive term (from
   ``bluesky_terms`` in data/tickers.json, falling back to aliases) and merge,
   exactly like the Reddit source fanned out across subreddits.
"""
from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..observability import log
from ..schemas import SourceItem, TimeWindow, WINDOW_DAYS


SEARCH_URL = "https://api.bsky.app/xrpc/app.bsky.feed.searchPosts"
USER_AGENT = "whale-rock-brain/0.3 (alt-data research dashboard)"
HEADERS = {"User-Agent": USER_AGENT, "Accept": "application/json"}
TIMEOUT = 12.0
LIMIT_PER_TERM = 25
MAX_TERMS = 3


def _short_id(raw: str) -> str:
    return f"B-{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:6]}"


def _parse_created(s: str | None) -> datetime | None:
    """Parse an ISO-8601 createdAt into a naive UTC datetime."""
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _post_url(uri: str, handle: str) -> str:
    """Build the human bsky.app URL from the at:// uri and author handle."""
    rkey = uri.rsplit("/", 1)[-1] if uri else ""
    if handle and rkey:
        return f"https://bsky.app/profile/{handle}/post/{rkey}"
    return uri or ""


def _post_to_item(post: dict[str, Any], term: str) -> SourceItem | None:
    record = post.get("record") or {}
    text = (record.get("text") or "").strip()
    uri = post.get("uri") or ""
    author = post.get("author") or {}
    handle = author.get("handle") or "unknown"
    likes = post.get("likeCount") or 0
    reposts = post.get("repostCount") or 0
    replies = post.get("replyCount") or 0
    published = _parse_created(record.get("createdAt"))

    # Engagement floor — drop zero-engagement one-liners (bot/link spam). Keep
    # anything with a like, repost, reply, or a substantive body.
    if likes + reposts + replies == 0 and len(text) < 80:
        return None
    if not text:
        return None

    title = text.split("\n", 1)[0][:120] or f"@{handle} post"
    raw_text = f"[Bluesky @{handle} · {likes} likes · {reposts} reposts · {replies} replies]\n{text[:1500]}"

    return SourceItem(
        id=_short_id(uri),
        source="bluesky",
        title=title,
        url=_post_url(uri, handle),
        author=handle,
        published_at=published,
        raw_text=raw_text.strip(),
        metadata={
            "handle": handle,
            "likes": likes,
            "reposts": reposts,
            "replies": replies,
            "term": term,
        },
    )


async def _search_term(
    client: httpx.AsyncClient, term: str
) -> list[dict[str, Any]] | None:
    """Return the raw post list for one search term, or None on rate-limit."""
    params = {"q": term, "limit": str(LIMIT_PER_TERM), "sort": "latest"}
    try:
        r = await client.get(SEARCH_URL, params=params, headers=HEADERS, timeout=TIMEOUT)
        if r.status_code == 429:
            return None
        if r.status_code != 200:
            log.warning("bluesky.http_error", term=term, status=r.status_code)
            return []
        return r.json().get("posts", []) or []
    except Exception as exc:
        log.warning("bluesky.fetch_failed", term=term, error=str(exc))
        return []


async def fetch(
    ticker_meta: dict[str, Any], time_window: TimeWindow = "1month"
) -> tuple[list[SourceItem], str]:
    terms: list[str] = ticker_meta.get("bluesky_terms") or ticker_meta.get("aliases") or []
    terms = [t for t in terms if t][:MAX_TERMS]
    if not terms:
        return [], "skipped: no bluesky_terms or aliases configured"

    days = WINDOW_DAYS.get(time_window, 30)
    cutoff = datetime.utcnow() - timedelta(days=days)

    seen: set[str] = set()
    items: list[SourceItem] = []
    failures = 0
    rate_limited = False

    async with httpx.AsyncClient(follow_redirects=True) as client:
        for term in terms:
            posts = await _search_term(client, term)
            if posts is None:
                rate_limited = True
                continue
            if not posts:
                failures += 1
                continue
            for post in posts:
                item = _post_to_item(post, term)
                if item is None or item.id in seen:
                    continue
                # Client-side window filter (search has no reliable date param).
                if item.published_at is not None and item.published_at < cutoff:
                    continue
                seen.add(item.id)
                items.append(item)
            await asyncio.sleep(0.3)  # gentle pacing between term searches

    if not items:
        if rate_limited:
            return [], "rate-limited (Bluesky asked us to slow down)"
        return [], f"failed: 0 posts across {failures}/{len(terms)} terms"
    return items, f"ok: {len(items)} posts across {len(terms) - failures}/{len(terms)} terms"
