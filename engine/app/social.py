"""X (Twitter) and Reddit through Bright Data's licensed scrapers: URL canonicalization, the record
normalizers, and the discovery inputs. The provider flow itself (submit, poll, upsert) is shared with
LinkedIn in linkedin.py. The engine never fetches x.com or reddit.com directly.

job types
  x_profile        target = https://x.com/<handle>                        -> x_profiles
  x_posts          target = a post URL, or a profile URL (posts of that profile, discover_by=profile_url)
  reddit_posts     target = a post URL, a subreddit URL (discover_by=subreddit_url) or a keyword (discover_by=keyword)
  reddit_comments  target = a post URL                                    -> reddit_comments
"""
import re
from urllib.parse import urlsplit

X_HOSTS = ("x.com", "twitter.com", "mobile.twitter.com", "www.x.com", "www.twitter.com", "mobile.x.com")


def canon_x(url: str | None) -> str | None:
    """https://twitter.com/Ravi_Codes/?s=20 -> https://x.com/ravi_codes"""
    if not url:
        return None
    p = urlsplit(url if "://" in url else f"https://{url}")
    if (p.hostname or "").lower() not in X_HOSTS:
        return None
    path = p.path.rstrip("/").lower()
    return f"https://x.com{path}" if path else None


def canon_reddit(url: str | None) -> str | None:
    """https://old.reddit.com/r/developersIndia/comments/abc/x/?utm=1 -> https://www.reddit.com/r/developersindia/comments/abc/x"""
    if not url or "reddit.com" not in url:
        return None
    p = urlsplit(url if "://" in url else f"https://{url}")
    path = p.path.rstrip("/").lower()
    return f"https://www.reddit.com{path}" if path else None


def is_x_profile(url: str) -> bool:
    return bool(re.match(r"^https://x\.com/[a-z0-9_]{1,15}$", canon_x(url) or ""))


def discovery(job_type: str, target: str, payload: dict) -> tuple[str | None, dict]:
    """(discover_by, provider input) for one job."""
    extra = payload.get("input") or {}
    is_url = target.lower().startswith("http")
    if job_type == "x_posts" and is_url and is_x_profile(target):
        return payload.get("discover_by") or "profile_url", {"url": canon_x(target), **extra}
    if job_type == "reddit_posts" and not is_url:
        return payload.get("discover_by") or "keyword", {"keyword": target, "date": "All time", **extra}
    if job_type == "reddit_posts" and re.search(r"reddit\.com/r/[^/]+/?$", target, re.I):
        return payload.get("discover_by") or "subreddit_url", {"url": target, "sort_by": "Hot", **extra}
    return payload.get("discover_by"), {"url": target, **extra}


# ------------------------------------------------------------------ normalizers (Bright Data field names)
def _pick(r: dict, *keys):
    for k in keys:
        v = r.get(k)
        if v not in (None, "", [], {}):
            return v
    return None


def norm_x_profile(r: dict) -> dict | None:
    url = canon_x(_pick(r, "url", "input_url")) or canon_x((r.get("input") or {}).get("url"))
    if not url:
        return None
    return {"profile_url": url, "handle": "@" + url.rsplit("/", 1)[-1], "name": _pick(r, "profile_name", "name"),
            "bio": _pick(r, "biography", "description"), "followers": _pick(r, "followers"),
            "following": _pick(r, "following"), "posts_count": _pick(r, "posts_count"),
            "is_verified": _pick(r, "is_verified"), "location": _pick(r, "location"),
            "external_link": _pick(r, "external_link"), "date_joined": _pick(r, "date_joined")}


def norm_x_post(r: dict) -> dict | None:
    url = canon_x(_pick(r, "url"))
    if not url:
        return None
    return {"post_url": url, "post_id": str(_pick(r, "id") or "") or None,
            "author_handle": ("@" + r["user_posted"]) if r.get("user_posted") else None,
            "author_name": _pick(r, "name"), "text": _pick(r, "description"), "posted_at": _pick(r, "date_posted"),
            "likes": _pick(r, "likes"), "reposts": _pick(r, "reposts"), "replies": _pick(r, "replies"),
            "views": _pick(r, "views"), "hashtags": _pick(r, "hashtags"), "is_repost": _pick(r, "is_repost")}


def norm_reddit_post(r: dict) -> dict | None:
    url = canon_reddit(_pick(r, "url"))
    if not url:
        return None
    di = r.get("discovery_input") or {}
    return {"post_url": url, "post_id": _pick(r, "post_id"), "title": _pick(r, "title"),
            "body": _pick(r, "description", "description_markdown"), "author": _pick(r, "user_posted"),
            "subreddit": _pick(r, "community_name"), "subreddit_url": _pick(r, "community_url"),
            "upvotes": _pick(r, "num_upvotes"), "num_comments": _pick(r, "num_comments"),
            "posted_at": _pick(r, "date_posted"), "flair": _pick(r, "tag"),
            "found_via": di.get("keyword") or di.get("url")}


def norm_reddit_comment(r: dict) -> dict | None:
    url = canon_reddit(_pick(r, "url"))
    if not url:
        return None
    return {"comment_url": url, "comment_id": _pick(r, "comment_id"), "post_url": canon_reddit(_pick(r, "post_url")),
            "author": _pick(r, "user_posted"), "body": _pick(r, "comment"), "upvotes": _pick(r, "num_upvotes"),
            "num_replies": _pick(r, "num_replies"), "posted_at": _pick(r, "date_posted"),
            "subreddit": _pick(r, "community_name")}


TABLES = {
    "x_profile": ("x_profiles", "profile_url", norm_x_profile),
    "x_posts": ("x_posts", "post_url", norm_x_post),
    "reddit_posts": ("reddit_posts", "post_url", norm_reddit_post),
    "reddit_comments": ("reddit_comments", "comment_url", norm_reddit_comment),
}
INT_COLS = {"following", "posts_count", "replies", "views", "upvotes", "num_comments", "num_replies"}
