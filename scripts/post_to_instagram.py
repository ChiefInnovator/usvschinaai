#!/usr/bin/env python3
"""
Post ig-image.png to Instagram via the Graph API.

Requires environment variables:
  INSTAGRAM_ACCESS_TOKEN - Never-expiring Page Access Token
  IG_USER_ID             - Instagram Business Account ID

Instagram Graph API publishing process:
  1. Create media container: POST /{ig-user-id}/media?image_url=...&caption=...
  2. Publish: POST /{ig-user-id}/media_publish?creation_id=...
  3. Add the site link: POST /{media-id}/comments (requires instagram_manage_comments)
"""
from preconditions import preconditions
from model_store import load_data
import json
import os
import re
import sys
import time
from pathlib import Path

import requests
from dateutil.parser import parse as parse_date


@preconditions(models_path='path')
def load_caption_data(models_path):
    """Extract data for the Instagram caption from models.json."""
    data = load_data(models_path)
    entry = data["history"][0]
    timestamp = entry.get("timestamp", "")

    all_models = []
    for team_key in ["US", "CN"]:
        for m in entry["teams"][team_key]:
            all_models.append({
                "name": m["model"],
                "origin": team_key,
                "unified": float(m.get("unified", 0)),
            })
    all_models.sort(key=lambda m: m["unified"], reverse=True)
    top10 = all_models[:10]

    us_total = sum(m["unified"] for m in top10 if m["origin"] == "US")
    cn_total = sum(m["unified"] for m in top10 if m["origin"] == "CN")
    us_count = sum(1 for m in top10 if m["origin"] == "US")
    cn_count = sum(1 for m in top10 if m["origin"] == "CN")

    leader = "US" if us_total > cn_total else "China"
    margin = abs(us_total - cn_total)

    date_str = ""
    if timestamp:
        try:
            dt = parse_date(timestamp)
            date_str = dt.strftime("%B %d, %Y").replace(" 0", " ")
        except Exception:
            date_str = timestamp

    top_model = top10[0]["name"] if top10 else "Unknown"
    top_flag = "\U0001F1FA\U0001F1F8" if top10[0]["origin"] == "US" else "\U0001F1E8\U0001F1F3"

    return {
        "date_str": date_str,
        "us_total": f"{us_total:.2f}",
        "cn_total": f"{cn_total:.2f}",
        "us_count": us_count,
        "cn_count": cn_count,
        "leader": leader,
        "margin": f"{margin:.2f}",
        "top_model": top_model,
        "top_flag": top_flag,
    }


@preconditions(data='mapping')
def build_caption(data):
    """Build the Instagram post caption."""
    return (
        f"\U0001F1FA\U0001F1F8 US vs \U0001F1E8\U0001F1F3 China AI Scoreboard\n"
        f"\U0001F4C5 {data['date_str']}\n"
        f"\n"
        f"Team {data['leader']} leads by {data['margin']} points!\n"
        f"\n"
        f"\U0001F1FA\U0001F1F8 USA: {data['us_total']} ({data['us_count']} models in Top 10)\n"
        f"\U0001F1E8\U0001F1F3 China: {data['cn_total']} ({data['cn_count']} models in Top 10)\n"
        f"\n"
        f"\U0001F3C6 #1 Model: {data['top_flag']} {data['top_model']}\n"
        f"\n"
        f"#AI #ArtificialIntelligence #USvsChinaAI #AIrace "
        f"#MachineLearning #LLM #AIbenchmarks #FrontierAI "
        f"#TechCompetition #AIleaderboard"
    )


# Graph API version. v21.0 (Oct 2024) is at/near its ~2-year sunset window;
# keep this current when Meta announces deprecations.
GRAPH_API_BASE = "https://graph.facebook.com/v23.0"
FIRST_COMMENT = "Live board and full rankings: https://usvschina.ai"

# Other projects post to the same Instagram account. A post is this site's when
# its caption carries this marker; with_marker() puts it on every caption.
OWN_TAG = "#USvsChina"
OWN_POST = re.compile(r"usvschina|US vs.*China", re.I)


@preconditions(path="nonempty", access_token="nonempty", params="?mapping")
def graph_get(path, access_token, params=None):
    """Keep credentials out of request URLs and exception messages."""
    resp = requests.get(f"{GRAPH_API_BASE}/{path}", params=params,
                        headers={"Authorization": f"Bearer {access_token}"}, timeout=30)
    _raise_with_body(resp, path)
    return resp.json()


@preconditions(path="nonempty", access_token="nonempty", params="?mapping")
def graph_items(path, access_token, params=None):
    """Follow cursors without following URLs containing credentials."""
    params = dict(params or {})
    seen = set()
    while True:
        payload = graph_get(path, access_token, params)
        yield from payload["data"]
        paging = payload.get("paging", {})
        if not paging.get("next"):
            return
        after = paging.get("cursors", {}).get("after")
        if not after or after in seen:
            raise RuntimeError(f"Invalid pagination for {path}")
        seen.add(after)
        params["after"] = after


@preconditions(post_id="nonempty", access_token="nonempty", ig_user_id="nonempty")
def ensure_first_comment(post_id, access_token, ig_user_id):
    for comment in graph_items(f"{post_id}/comments", access_token,
                               params={"fields": "id,text,from", "limit": 100}):
        if (comment.get("text") == FIRST_COMMENT
                and str(comment.get("from", {}).get("id")) == str(ig_user_id)):
            print(f"Link comment already exists on post {post_id}: {comment['id']}")
            return comment["id"]
    return post_first_comment(post_id, access_token)


@preconditions(access_token="nonempty", ig_user_id="nonempty", days="positive")
def repair_recent_comments(access_token, ig_user_id, days=7):
    """Recover comments independently of the daily publishing guard."""
    from datetime import datetime, timedelta, timezone
    cutoff = max(datetime.now(timezone.utc) - timedelta(days=days),
                 datetime(2026, 9, 20, tzinfo=timezone.utc))
    for post in graph_items(f"{ig_user_id}/media", access_token,
                            params={"fields": "id,timestamp,caption,permalink", "limit": 100}):
        if parse_date(post["timestamp"]) < cutoff:
            continue
        # Only repair this campaign's posts, not unrelated account content.
        if not OWN_POST.search(post.get("caption") or ""):
            continue
        ensure_first_comment(post["id"], access_token, ig_user_id)


@preconditions(access_token="nonempty")
def require_comment_permission(access_token):
    app_id, app_secret = os.getenv("FB_APP_ID"), os.getenv("FB_APP_SECRET")
    inspector = f"{app_id}|{app_secret}" if app_id and app_secret else access_token
    # Never expose an exception URL containing the inspected token.
    try:
        resp = requests.get(f"{GRAPH_API_BASE}/debug_token",
                            params={"input_token": access_token},
                            headers={"Authorization": f"Bearer {inspector}"}, timeout=30)
    except requests.RequestException:
        raise RuntimeError("Token permission inspection could not reach Meta") from None
    if not resp.ok:
        raise RuntimeError(f"Token permission inspection failed (HTTP {resp.status_code})")
    info = resp.json().get("data", {})
    if not info.get("is_valid"):
        raise RuntimeError("Instagram token is invalid; refresh authorization before publishing")
    required = {"instagram_basic", "instagram_content_publish", "instagram_manage_comments",
                "pages_read_engagement"}
    missing = required - set(info.get("scopes", []))
    if missing:
        raise RuntimeError(f"Instagram token lacks permissions: {', '.join(sorted(missing))}. "
                           "Reauthorize the Meta app and update INSTAGRAM_ACCESS_TOKEN.")


@preconditions(caption='text')
def without_site_link(caption):
    """Drop site-link and first-comment lines from older plans and manual overrides."""
    kept = [line for line in caption.split("\n")
            if not re.search(r"(?i)usvschina\.ai|first comment", line)]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


@preconditions(post_id='nonempty', access_token='nonempty')
def post_first_comment(post_id, access_token):
    """Comment immediately after publishing; never republish on comment failure."""
    try:
        resp = requests.post(
            f"{GRAPH_API_BASE}/{post_id}/comments",
            data={"message": FIRST_COMMENT, "access_token": access_token},
            timeout=30,
        )
        _raise_with_body(resp, "first comment")
        comment_id = resp.json()["id"]
        for attempt in range(3):
            confirmed = graph_get(comment_id, access_token, {"fields": "id,text"})
            if confirmed.get("text") == FIRST_COMMENT:
                break
            if attempt == 2:
                raise ValueError("Comment text was not confirmed by readback")
            time.sleep(2)
    except (requests.RequestException, ValueError, KeyError) as exc:
        raise RuntimeError(
            f"Post {post_id} is published, but its link comment was not confirmed. "
            "Check the post's comments before adding the link manually; do not republish."
        ) from exc
    print(f"Link comment posted! Comment ID: {comment_id}")
    return comment_id


@preconditions(resp='response', context='text')
def _raise_with_body(resp, context):
    """raise_for_status, but print the Graph error JSON first.

    The error body (code/subcode/message) is the only way to distinguish an
    expired token from a rate limit from a media error — don't swallow it.
    """
    if not resp.ok:
        print(f"ERROR during {context}: HTTP {resp.status_code}")
        print(resp.text[:2000])
    resp.raise_for_status()


@preconditions(access_token='nonempty')
def check_token_expiry(access_token):
    """Warn when the access token expires within 30 days. Soft-fail."""
    try:
        info = graph_get("debug_token", access_token, {"input_token": access_token}).get("data", {})
        if not info.get("is_valid") or "expires_at" not in info:
            print("Token expiry could not be confirmed")
            return
        expires_at = info.get("expires_at")
        if not expires_at:  # 0 / absent = never expires
            print("Token check: no expiry (never-expiring token confirmed)")
            return
        from datetime import datetime, timezone
        remaining = datetime.fromtimestamp(expires_at, tz=timezone.utc) - datetime.now(timezone.utc)
        if remaining.days < 30:
            print(f"WARNING: Instagram access token expires in {remaining.days} day(s) — rotate it soon")
        else:
            print(f"Token check: expires in {remaining.days} day(s)")
    except Exception:
        print("Token expiry check failed; expiry is unknown")


@preconditions(creation_id='nonempty', access_token='nonempty', timeout_seconds='positive')
def wait_for_container(creation_id, access_token, timeout_seconds=60):
    """Poll the media container until Instagram reports FINISHED.

    Replaces a blind fixed sleep — the classic source of intermittent
    'Media ID is not available' publish failures.
    """
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        resp = requests.get(
            f"{GRAPH_API_BASE}/{creation_id}",
            params={"fields": "status_code", "access_token": access_token},
            timeout=30,
        )
        _raise_with_body(resp, "container status poll")
        status = resp.json().get("status_code", "")
        print(f"  container status: {status}")
        if status == "FINISHED":
            return
        if status == "ERROR":
            raise RuntimeError(f"Media container {creation_id} failed processing")
        time.sleep(5)
    raise RuntimeError(f"Media container {creation_id} not ready after {timeout_seconds}s")


@preconditions(image_url='nonempty', caption='text', access_token='nonempty', ig_user_id='nonempty')
def post_to_instagram(image_url, caption, access_token, ig_user_id):
    """Two-step Instagram Graph API publish."""
    check_token_expiry(access_token)

    # Step 1: Create media container
    print(f"Creating media container for {image_url}...")
    create_resp = requests.post(
        f"{GRAPH_API_BASE}/{ig_user_id}/media",
        data={
            "image_url": image_url,
            "caption": without_site_link(caption),
            "access_token": access_token,
            **tag_fields(),
            **collaborator_fields(),
        },
        timeout=60,
    )
    _raise_with_body(create_resp, "media container creation")
    creation_id = create_resp.json()["id"]
    print(f"Media container created: {creation_id}")

    # Wait for Instagram to download and process the image
    print("Waiting for container processing...")
    wait_for_container(creation_id, access_token)

    # Step 2: Publish
    print("Publishing...")
    publish_resp = requests.post(
        f"{GRAPH_API_BASE}/{ig_user_id}/media_publish",
        data={
            "creation_id": creation_id,
            "access_token": access_token,
        },
        timeout=60,
    )
    _raise_with_body(publish_resp, "media publish")
    post_id = publish_resp.json()["id"]
    print(f"Published! Post ID: {post_id}")
    post_first_comment(post_id, access_token)
    return post_id



@preconditions(image_urls='sequence', caption='text', access_token='nonempty', ig_user_id='nonempty')
def post_carousel(image_urls, caption, access_token, ig_user_id):
    """Publish a carousel: one child container per slide, then a parent.

    Every slide must be the same aspect ratio (the renderer emits 4:5 for all
    of them). Carousels get the most reach and saves on Instagram, and the
    grid shows only the first slide, so the cover carries the day's story and
    the full leaderboard still ships as a later slide.
    """
    check_token_expiry(access_token)
    if not 2 <= len(image_urls) <= 10:
        raise ValueError(f"carousel needs 2-10 slides, got {len(image_urls)}")

    child_ids = []
    for i, url in enumerate(image_urls, 1):
        print(f"Creating carousel item {i}/{len(image_urls)} for {url}...")
        resp = requests.post(
            f"{GRAPH_API_BASE}/{ig_user_id}/media",
            data={"image_url": url, "is_carousel_item": "true", "access_token": access_token, **tag_fields()},
            timeout=60,
        )
        _raise_with_body(resp, f"carousel item {i}")
        cid = resp.json()["id"]
        wait_for_container(cid, access_token)
        child_ids.append(cid)

    print("Creating carousel container...")
    parent = requests.post(
        f"{GRAPH_API_BASE}/{ig_user_id}/media",
        data={"media_type": "CAROUSEL", "children": ",".join(child_ids),
              "caption": without_site_link(caption), "access_token": access_token, **collaborator_fields()},
        timeout=60,
    )
    _raise_with_body(parent, "carousel container")
    creation_id = parent.json()["id"]
    wait_for_container(creation_id, access_token)

    print("Publishing carousel...")
    publish = requests.post(
        f"{GRAPH_API_BASE}/{ig_user_id}/media_publish",
        data={"creation_id": creation_id, "access_token": access_token},
        timeout=60,
    )
    _raise_with_body(publish, "carousel publish")
    post_id = publish.json()["id"]
    print(f"Published carousel! Post ID: {post_id}")
    post_first_comment(post_id, access_token)
    return post_id


# ---------------------------------------------------------------------------
# Tagging
# ---------------------------------------------------------------------------
# IG_TAG_USERNAME (default richcrane): mentioned in the caption and tagged on
# every image via user_tags (public accounts only; x/y are fractions of the
# image, placed bottom-right beside the site URL). IG_COLLABORATORS (opt-in,
# comma-separated, max 3) adds the post to those accounts' own grids via the
# collaborators field; the invited account has to accept.

DEFAULT_TAG_USERNAME = "richcrane"
TAG_POSITION = {"x": 0.92, "y": 0.96}


@preconditions()
def tag_username():
    return os.environ.get("IG_TAG_USERNAME", DEFAULT_TAG_USERNAME).strip().lstrip("@")


@preconditions()
def collaborators():
    raw = os.environ.get("IG_COLLABORATORS", "")
    names = [n.strip().lstrip("@") for n in raw.split(",") if n.strip()]
    return names[:3]


@preconditions(caption='text', username='?text')
def with_mention(caption, username=None):
    """Append an @mention once, on its own line, if it is not already there."""
    username = username or tag_username()
    if not username or f"@{username}" in caption:
        return caption
    return f"{caption.rstrip()}\n\n@{username}"


@preconditions(caption='text')
def with_marker(caption):
    """Add OWN_TAG unless the published text already identifies the post as this site's."""
    if OWN_POST.search(without_site_link(caption)):
        return caption
    return f"{caption.rstrip()}\n\n{OWN_TAG}"


@preconditions(username='?text')
def tag_fields(username=None):
    """Extra form fields for an image container so the account is tagged on it."""
    username = username or tag_username()
    if not username:
        return {}
    return {"user_tags": json.dumps([{"username": username, **TAG_POSITION}])}


@preconditions()
def collaborator_fields():
    names = collaborators()
    return {"collaborators": json.dumps(names)} if names else {}


# ---------------------------------------------------------------------------
# Once-per-week guard
# ---------------------------------------------------------------------------
# The workflow fires on every successful deploy, and a deploy follows every
# push to main - code changes included. On 2026-09-03 that produced several
# posts of the same day's board within a few hours. The rule is at most one
# post in any seven UTC days, and the source of truth for "did we post this
# week" is Instagram itself, not repo state: ask the account for this site's
# posts. Other projects' posts on the shared account never count. Counting from
# the last post rather than fixing a weekday means a missed day is made up the
# next day. Calendar days, not 168 hours: the nightly deploy varies by minutes,
# and an exact interval would skip a week's post whenever it ran a little
# earlier than the week before.
POST_INTERVAL_DAYS = 7


@preconditions(access_token='nonempty', ig_user_id='nonempty', since='date')
def own_posts(access_token, ig_user_id, since):
    """This site's posts from `since` (YYYY-MM-DD, UTC) or later, newest first."""
    from datetime import timezone
    posts = []
    # Read every page: other projects can fill the first one with their posts.
    for post in graph_items(f"{ig_user_id}/media", access_token,
                            params={"fields": "id,timestamp,caption,permalink", "limit": 100}):
        if not OWN_POST.search(post.get("caption") or ""):
            continue
        posted = parse_date(post["timestamp"]).astimezone(timezone.utc)
        if posted.date().isoformat() >= since:
            posts.append((posted, post))
    return [post for _, post in sorted(posts, key=lambda pair: pair[0], reverse=True)]


@preconditions(access_token='nonempty', ig_user_id='nonempty', now='?datetime')
def already_posted_this_week(access_token, ig_user_id, now=None):
    """Return the timestamp of this site's newest post from the last seven UTC days, else None.

    Fails CLOSED: if Instagram cannot be asked, returns a sentinel string so
    the caller skips - a missed post is recoverable, a duplicate is not.
    """
    from datetime import datetime, timedelta, timezone
    now = now or datetime.now(timezone.utc)
    try:
        first_day = now.astimezone(timezone.utc).date() - timedelta(days=POST_INTERVAL_DAYS - 1)
        recent = own_posts(access_token, ig_user_id, first_day.isoformat())
    except Exception as exc:  # network, auth, schema - anything
        return f"UNKNOWN (could not query Instagram: {exc})"
    if not recent:
        return None
    # List every recent post so a manual clean-up knows exactly what remains;
    # the guard only sees what Instagram reports, and "I deleted the post" can
    # mean any one of several.
    print(f"Instagram reports {len(recent)} of this site's post(s) in the last {POST_INTERVAL_DAYS} days (UTC):")
    for item in recent:
        print(f"  {item.get('timestamp')}  id={item.get('id')}  {item.get('permalink', '')}")
    return recent[0].get("timestamp", "")


@preconditions(since='nonempty', access_token='nonempty', ig_user_id='nonempty')
def posted_since(since, access_token, ig_user_id):
    """Timestamp of this site's newest post if it is from `since` (YYYY-MM-DD, UTC) or later, else None.

    The plan says the scores have not changed since the post planned for
    `since`. That post may never have gone out (a failed run, an unmerged
    pull request), so Instagram decides: only a post that exists makes today
    a repeat. Fails CLOSED like already_posted_this_week().
    """
    try:
        posts = own_posts(access_token, ig_user_id, since)
    except Exception as exc:  # network, auth, schema - anything
        return f"UNKNOWN (could not query Instagram: {exc})"
    return posts[0]["timestamp"] if posts else None


@preconditions(models_path='path', now='?datetime')
def snapshot_is_today(models_path, now=None):
    """Only publish a board that was scraped today - never re-post stale data."""
    from datetime import datetime, timezone
    now = now or datetime.now(timezone.utc)
    with open(models_path) as f:
        history = json.load(f).get("history") or []
    if not history:
        return False
    ts = history[0].get("timestamp", "")
    try:
        scraped = datetime.fromisoformat(ts).astimezone(timezone.utc)
    except ValueError:
        return False
    return scraped.date() == now.date()

PLAN_FILE = Path(__file__).resolve().parent.parent / "social" / "plan.json"


@preconditions(path='path', now='?datetime')
def load_plan(path=PLAN_FILE, now=None):
    """Today's carousel plan written by social_publish.py, or None if it is
    missing, unreadable, incomplete, or from another UTC day."""
    from datetime import datetime, timezone
    try:
        plan = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    now = now or datetime.now(timezone.utc)
    if not isinstance(plan, dict) or plan.get("date") != now.strftime("%Y-%m-%d"):
        return None
    if not plan.get("urls") or not plan.get("caption"):
        return None
    return plan


@preconditions(url='text')
def _url_ok(url):
    try:
        r = requests.get(url, timeout=15, stream=True)
        r.close()
        return r.status_code == 200
    except requests.RequestException:
        return False


@preconditions(urls='sequence', attempts='positive', delay='nonnegative')
def wait_for_urls(urls, attempts=8, delay=15):
    """Instagram fetches slides by URL at publish time, so every slide must be
    reachable first. Deploy has finished when this runs; the CDN may lag."""
    for i in range(attempts):
        missing = [u for u in urls if not _url_ok(u)]
        if not missing:
            return True
        print(f"  {len(missing)} slide(s) not reachable yet; retry {i + 1}/{attempts} in {delay}s")
        time.sleep(delay)
    return False


@preconditions()
def main():
    access_token = os.environ.get("INSTAGRAM_ACCESS_TOKEN")
    ig_user_id = os.environ.get("IG_USER_ID")

    if not access_token or not ig_user_id:
        print("ERROR: INSTAGRAM_ACCESS_TOKEN and IG_USER_ID must be set")
        sys.exit(1)

    require_comment_permission(access_token)
    repair_recent_comments(access_token, ig_user_id)
    if os.environ.get("IG_COMMENTS_ONLY", "").lower() in ("1", "true", "yes"):
        print("Instagram comment recovery complete; no media published.")
        return

    workspace = Path(__file__).resolve().parent.parent
    models_path = workspace / "models.json"

    if not models_path.exists():
        print("ERROR: models.json not found")
        sys.exit(1)

    image_url = "https://usvschina.ai/ig-image.png"

    force = os.environ.get("IG_FORCE", "").lower() in ("1", "true", "yes")
    if force:
        print("IG_FORCE set - bypassing the once-per-week and freshness guards")
    else:
        posted = already_posted_this_week(access_token, ig_user_id)
        if posted and posted.startswith("UNKNOWN"):
            raise RuntimeError("Could not verify existing Instagram posts; refusing to publish")
        if posted:
            print(f"Skipping: already posted this week ({posted}). Maximum one post every {POST_INTERVAL_DAYS} days.")
            return
        if not snapshot_is_today(models_path):
            print("Skipping: latest snapshot is not from today - not re-posting stale data.")
            return

    # The day's carousel comes from social/plan.json (social_publish.py, run by
    # the daily scrape). IG_CAROUSEL_URLS / IG_CAPTION still override it for a
    # manual post. Without a plan for today nothing is posted: the legacy
    # single tile is the monotonous grid the rotation replaces, and posting it
    # would spend the week's one post. IG_LEGACY_TILE=1 allows it explicitly.
    plan = load_plan()
    slides = [u.strip() for u in os.environ.get("IG_CAROUSEL_URLS", "").split(",") if u.strip()]
    use_plan = plan is not None and not slides
    if use_plan and plan.get("unchanged_since") and not force:
        shown = posted_since(plan["unchanged_since"], access_token, ig_user_id)
        if shown and shown.startswith("UNKNOWN"):
            raise RuntimeError("Could not verify existing Instagram posts; refusing to publish")
        if shown:
            print(f"Skipping: scores are unchanged since the {plan['unchanged_since']} post "
                  f"(latest post {shown}). Nothing new to show.")
            return
        print(f"Scores are unchanged since {plan['unchanged_since']}, but no post has gone out "
              "since then - posting.")
    if use_plan:
        slides = list(plan["urls"])
        print(f"Plan: {plan.get('format')} / {plan.get('palette')} ({len(slides)} slides, "
              f"caption via {plan.get('caption_source', '?')})")
    legacy_ok = os.environ.get("IG_LEGACY_TILE", "").lower() in ("1", "true", "yes")
    if not slides and not legacy_ok:
        print("Skipping: no social/plan.json for today. The daily scrape renders it; "
              "the legacy single tile is not posted (IG_LEGACY_TILE=1 to allow).")
        return

    data = load_caption_data(models_path)
    caption = with_mention(with_marker(os.environ.get("IG_CAPTION")
                                       or (plan["caption"] if use_plan else build_caption(data))))

    print(f"Caption:\n{caption}\n")

    if slides and not wait_for_urls(slides):
        print("ERROR: planned images never became reachable; not posting.")
        sys.exit(1)
    if len(slides) >= 2:
        post_carousel(slides, caption, access_token, ig_user_id)
    else:
        post_to_instagram(slides[0] if slides else image_url, caption, access_token, ig_user_id)
    print("Instagram post complete.")


if __name__ == "__main__":
    main()
