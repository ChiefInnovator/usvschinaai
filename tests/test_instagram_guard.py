#!/usr/bin/env python3
"""The Instagram post must happen at most once in seven UTC days.

The workflow fires on every successful deploy, and a deploy follows every
push to main. On 2026-09-03 the same board was posted several times in a
few hours. The guard asks Instagram for this site's posts and skips if one was
made in the last seven days (other projects share the account and never count); it also refuses to post a snapshot that is not from today.
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

try:
    import post_to_instagram as pti
except ImportError:  # requests not installed
    pti = None

NOW = datetime(2026, 9, 4, 12, 0, tzinfo=timezone.utc)


class FakeResp:
    def __init__(self, payload, status=200):
        self._p, self.status_code = payload, status
        self.ok, self.text = status < 400, json.dumps(payload)
    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")
    def json(self):
        return self._p


@unittest.skipIf(pti is None, "requests not installed")
class AlreadyPostedThisWeekTests(unittest.TestCase):
    def _with(self, payload, status=200):
        """Serve `payload`; a post is this site's unless it brings its own caption."""
        for post in payload.get("data", []):
            post.setdefault("caption", "Board update\n\n#AI #USvsChina")
        self.addCleanup(setattr, pti.requests, "get", pti.requests.get)
        pti.requests.get = lambda *a, **k: FakeResp(payload, status)

    def test_other_projects_posts_never_count(self):
        reels = [{"id": "3", "timestamp": "2026-09-04T05:05:06+0000", "caption": "Another product #AI"},
                 {"id": "2", "timestamp": "2026-09-03T05:05:06+0000", "caption": None},
                 {"id": "1", "timestamp": "2026-09-02T05:05:06+0000", "caption": ""},
                 {"id": "0", "timestamp": "2026-09-02T04:05:06+0000",
                  "caption": "US vs China update on usvschina.ai #USvsChinaTrade"}]
        self._with({"data": reels})
        self.assertIsNone(pti.already_posted_this_week("t", "u", now=NOW))
        self.assertIsNone(pti.posted_since("2026-09-01", "t", "u"))
        self._with({"data": reels + [{"id": "0", "timestamp": "2026-09-01T03:47:29+0000"}]})
        self.assertEqual(pti.already_posted_this_week("t", "u", now=NOW), "2026-09-01T03:47:29+0000")
        self.assertEqual(pti.posted_since("2026-09-01", "t", "u"), "2026-09-01T03:47:29+0000")

    def test_own_post_behind_a_page_of_other_posts_still_blocks(self):
        pages = [{"data": [{"id": str(i), "timestamp": "2026-09-04T05:05:06+0000", "caption": "Other"}
                           for i in range(100)],
                  "paging": {"next": "ignored", "cursors": {"after": "cursor"}}},
                 {"data": [{"id": "ours", "timestamp": "2026-09-01T03:47:29+0000", "caption": "#USvsChina"}]}]
        self.addCleanup(setattr, pti.requests, "get", pti.requests.get)
        pti.requests.get = lambda *a, **k: FakeResp(pages.pop(0))
        self.assertEqual(pti.already_posted_this_week("t", "u", now=NOW), "2026-09-01T03:47:29+0000")

    def test_unreadable_time_on_an_own_post_fails_closed(self):
        self._with({"data": [{"id": "1", "timestamp": None}]})
        self.assertTrue(pti.already_posted_this_week("t", "u", now=NOW).startswith("UNKNOWN"))

    def test_every_published_caption_identifies_the_post(self):
        self.assertEqual(pti.with_marker("Hook\n\n#AI #USvsChina"), "Hook\n\n#AI #USvsChina")
        self.assertEqual(pti.with_marker("Hook\n\n#AI"), "Hook\n\n#AI\n\n#USvsChina")
        self.assertEqual(pti.with_marker("Hook\n\n#USvsChinaAI"), "Hook\n\n#USvsChinaAI\n\n#USvsChina")
        # The site link is dropped before publishing, so it cannot be the marker.
        published = pti.without_site_link(pti.with_marker("Hook\nhttps://usvschina.ai"))
        self.assertTrue(pti.OWN_POST.search(published))

    def test_post_earlier_today_blocks(self):
        self._with({"data": [{"id": "1", "timestamp": "2026-09-04T03:35:00+0000"}]})
        self.assertTrue(pti.already_posted_this_week("t", "u", now=NOW))

    def test_post_six_days_ago_blocks_and_seven_days_ago_allows(self):
        # Whole UTC days: a run a few minutes earlier than last week's still posts.
        self._with({"data": [{"id": "1", "timestamp": "2026-08-29T00:01:00+0000"}]})
        self.assertTrue(pti.already_posted_this_week("t", "u", now=NOW))
        self._with({"data": [{"id": "1", "timestamp": "2026-08-28T23:59:00+0000"}]})
        self.assertIsNone(pti.already_posted_this_week("t", "u", now=NOW))

    def test_timezone_is_respected(self):
        # 23:30 on the 28th in UTC-5 is 04:30 on the 29th UTC -> six days ago.
        self._with({"data": [{"id": "1", "timestamp": "2026-08-28T23:30:00-0500"}]})
        self.assertTrue(pti.already_posted_this_week("t", "u", now=NOW))

    def test_several_posts_today_still_blocks_and_reports_newest(self):
        self._with({"data": [
            {"id": "3", "timestamp": "2026-09-04T09:22:57+0000"},
            {"id": "2", "timestamp": "2026-09-04T05:14:00+0000"},
            {"id": "1", "timestamp": "2026-09-03T23:00:00+0000"},
        ]})
        self.assertEqual(pti.already_posted_this_week("t", "u", now=NOW), "2026-09-04T09:22:57+0000")

    def test_only_older_posts_in_the_window_allows(self):
        self._with({"data": [
            {"id": "2", "timestamp": "2026-08-27T09:00:00+0000"},
            {"id": "1", "timestamp": "2026-08-20T09:00:00+0000"},
        ]})
        self.assertIsNone(pti.already_posted_this_week("t", "u", now=NOW))

    def test_no_media_allows(self):
        self._with({"data": []})
        self.assertIsNone(pti.already_posted_this_week("t", "u", now=NOW))

    def test_posted_since_compares_the_newest_post_with_the_date(self):
        self._with({"data": [{"id": "1", "timestamp": "2026-09-03T10:07:00+0000"}]})
        self.assertEqual(pti.posted_since("2026-09-03", "t", "u"), "2026-09-03T10:07:00+0000")
        self.assertEqual(pti.posted_since("2026-09-01", "t", "u"), "2026-09-03T10:07:00+0000")
        self.assertIsNone(pti.posted_since("2026-09-04", "t", "u"))
        self._with({"data": []})
        self.assertIsNone(pti.posted_since("2026-09-04", "t", "u"))
        self._with({}, status=500)
        self.assertTrue(pti.posted_since("2026-09-04", "t", "u").startswith("UNKNOWN"))

    def test_api_failure_fails_closed(self):
        """A missed post is recoverable; a duplicate is not."""
        self._with({}, status=500)
        self.assertTrue(pti.already_posted_this_week("t", "u", now=NOW))


@unittest.skipIf(pti is None, "requests not installed")
class SnapshotIsTodayTests(unittest.TestCase):
    def _models(self, ts):
        d = tempfile.mkdtemp()
        p = Path(d) / "models.json"
        p.write_text(json.dumps({"history": [{"timestamp": ts}]}))
        return p

    def test_today_allows(self):
        self.assertTrue(pti.snapshot_is_today(self._models("2026-09-04T03:30:00+00:00"), now=NOW))

    def test_yesterday_blocks(self):
        self.assertFalse(pti.snapshot_is_today(self._models("2026-09-03T03:30:00+00:00"), now=NOW))


if __name__ == "__main__":
    unittest.main(verbosity=2)


@unittest.skipIf(pti is None, "requests not installed")
class CarouselTests(unittest.TestCase):
    """Child containers with is_carousel_item, one CAROUSEL parent, one publish."""

    def _capture(self):
        calls = []
        class R:
            ok, status_code, text = True, 200, ""
            def __init__(self, payload): self._p = payload
            def json(self): return self._p
            def raise_for_status(self): pass
        def post(url, data=None, timeout=None):
            calls.append((url.rsplit("/", 1)[-1], dict(data)))
            n = len(calls)
            return R({"id": f"c{n}"})
        self.addCleanup(setattr, pti.requests, "post", pti.requests.post)
        self.addCleanup(setattr, pti, "wait_for_container", pti.wait_for_container)
        self.addCleanup(setattr, pti, "check_token_expiry", pti.check_token_expiry)
        pti.requests.post = post
        pti.wait_for_container = lambda *a, **k: None
        pti.check_token_expiry = lambda *a, **k: None
        self.addCleanup(setattr, pti, "graph_get", pti.graph_get)
        pti.graph_get = lambda *a, **k: {"id": "comment", "text": pti.FIRST_COMMENT}
        return calls

    def test_call_sequence(self):
        calls = self._capture()
        post_id = pti.post_carousel(["https://x/1.png", "https://x/2.png"], "cap", "tok", "user")
        kinds = [c[0] for c in calls]
        self.assertEqual(kinds, ["media", "media", "media", "media_publish", "comments"])
        self.assertEqual(calls[0][1]["is_carousel_item"], "true")
        self.assertEqual(calls[1][1]["image_url"], "https://x/2.png")
        self.assertEqual(calls[2][1]["media_type"], "CAROUSEL")
        self.assertEqual(calls[2][1]["children"], "c1,c2")
        self.assertEqual(calls[2][1]["caption"], "cap")
        self.assertEqual(calls[3][1]["creation_id"], "c3")
        self.assertEqual(post_id, "c4")
        self.assertEqual(calls[4][1]["message"], pti.FIRST_COMMENT)

    def test_site_link_moves_to_comment_for_both_formats(self):
        for carousel in (False, True):
            with self.subTest(carousel=carousel):
                calls = self._capture()
                caption = "Live board: https://usvschina.ai/\n\n#AI @richcrane"
                if carousel:
                    pti.post_carousel(["https://x/1.png", "https://x/2.png"], caption, "tok", "user")
                else:
                    pti.post_to_instagram("https://x/1.png", caption, "tok", "user")
                sent_caption = next(data["caption"] for _, data in calls if "caption" in data)
                self.assertNotIn("usvschina.ai", sent_caption)
                self.assertIn("#AI @richcrane", sent_caption)
                self.assertEqual(calls[-1], ("comments", {"message": pti.FIRST_COMMENT, "access_token": "tok"}))

    def test_old_plan_bare_domain_is_removed(self):
        self.assertEqual(pti.without_site_link("Hook\n\nLive board: usvschina.ai\n\n#AI"), "Hook\n\n#AI")
        self.assertEqual(pti.without_site_link("Hook\n\nLive board: link in the first comment.\n\n#AI"), "Hook\n\n#AI")

    def test_comment_failure_reports_published_post_without_republishing(self):
        from unittest.mock import patch
        calls = self._capture()
        post = pti.requests.post
        def fail_comment(url, **kwargs):
            if url.endswith("/comments"):
                self.assertTrue(url.endswith("/c2/comments"))
                raise pti.requests.Timeout("timeout")
            return post(url, **kwargs)
        with patch.object(pti.requests, "post", side_effect=fail_comment):
            with self.assertRaisesRegex(RuntimeError, "Post c2 is published"):
                pti.post_to_instagram("https://x/1.png", "cap", "tok", "user")
        self.assertEqual([kind for kind, _ in calls], ["media", "media_publish"])

    def test_rejects_wrong_slide_counts(self):
        self._capture()
        with self.assertRaises(ValueError):
            pti.post_carousel(["only-one"], "cap", "tok", "user")
        with self.assertRaises(ValueError):
            pti.post_carousel([f"s{i}" for i in range(11)], "cap", "tok", "user")


@unittest.skipIf(pti is None, "requests not installed")
class TaggingTests(unittest.TestCase):
    def setUp(self):
        import os
        for k in ("IG_TAG_USERNAME", "IG_COLLABORATORS"):
            self.addCleanup(os.environ.pop, k, None)
            os.environ.pop(k, None)

    def test_default_handle_is_richcrane(self):
        self.assertEqual(pti.tag_username(), "richcrane")

    def test_mention_added_once_and_not_duplicated(self):
        c = pti.with_mention("Hook\n\n#AI")
        self.assertTrue(c.endswith("\n\n@richcrane"))
        self.assertEqual(pti.with_mention(c), c)

    def test_user_tags_field_shape(self):
        t = json.loads(pti.tag_fields()["user_tags"])
        self.assertEqual(t, [{"username": "richcrane", "x": 0.92, "y": 0.96}])
        self.assertTrue(0 <= t[0]["x"] <= 1 and 0 <= t[0]["y"] <= 1)

    def test_collaborators_opt_in_and_capped(self):
        import os
        self.assertEqual(pti.collaborator_fields(), {})
        os.environ["IG_COLLABORATORS"] = "@richcrane, mill5, a, b"
        self.assertEqual(json.loads(pti.collaborator_fields()["collaborators"]), ["richcrane", "mill5", "a"])

    def test_carousel_tags_every_child_and_collaborators_on_parent(self):
        import os
        os.environ["IG_COLLABORATORS"] = "richcrane"
        calls = []
        class R:
            ok, status_code, text = True, 200, ""
            def __init__(self, p): self._p = p
            def json(self): return self._p
            def raise_for_status(self): pass
        def post(url, data=None, timeout=None):
            calls.append((url.rsplit("/", 1)[-1], dict(data))); return R({"id": f"c{len(calls)}"})
        self.addCleanup(setattr, pti.requests, "post", pti.requests.post)
        self.addCleanup(setattr, pti, "wait_for_container", pti.wait_for_container)
        self.addCleanup(setattr, pti, "check_token_expiry", pti.check_token_expiry)
        pti.requests.post = post; pti.wait_for_container = lambda *a, **k: None; pti.check_token_expiry = lambda *a, **k: None
        self.addCleanup(setattr, pti, "graph_get", pti.graph_get)
        pti.graph_get = lambda *a, **k: {"id": "comment", "text": pti.FIRST_COMMENT}
        pti.post_carousel(["https://x/1.png", "https://x/2.png"], "cap", "tok", "user")
        self.assertIn("user_tags", calls[0][1]); self.assertIn("user_tags", calls[1][1])
        self.assertNotIn("user_tags", calls[2][1])
        self.assertEqual(json.loads(calls[2][1]["collaborators"]), ["richcrane"])


class PlanTests(unittest.TestCase):
    """The poster publishes the carousel social_publish.py planned for today,
    and posts nothing at all without one - the legacy single tile is the
    monotonous grid the rotation replaces."""

    def _plan(self, date="2026-09-05", **over):
        p = {"date": date, "format": "head_to_head", "palette": "midnight", "caption_source": "gpt-5.6-luna",
             "urls": ["https://usvschina.ai/social/a.png", "https://usvschina.ai/social/b.png"], "caption": "Hook\n\n• a"}
        p.update(over)
        return p

    def _write(self, d, plan):
        path = Path(d) / "plan.json"
        path.write_text(json.dumps(plan))
        return path

    def test_todays_plan_loads(self):
        import tempfile
        now = datetime(2026, 9, 5, 4, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(pti.load_plan(self._write(d, self._plan()), now)["format"], "head_to_head")

    def test_stale_incomplete_or_missing_plan_is_ignored(self):
        import tempfile
        now = datetime(2026, 9, 5, 4, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(pti.load_plan(self._write(d, self._plan(date="2026-09-04")), now))
            self.assertIsNone(pti.load_plan(self._write(d, self._plan(urls=[])), now))
            self.assertIsNone(pti.load_plan(self._write(d, self._plan(caption="")), now))
            (Path(d) / "plan.json").write_text("{nope")
            self.assertIsNone(pti.load_plan(Path(d) / "plan.json", now))
            self.assertIsNone(pti.load_plan(Path(d) / "missing.json", now))

    def _run_main(self, plan, env, wait_ok=True, posted_since=None):
        import os
        calls = []
        self.addCleanup(setattr, pti, "posted_since", pti.posted_since)
        pti.posted_since = lambda since, *a: (self.asked.append(since), posted_since)[1]
        self.asked = []
        for name in ("load_plan", "already_posted_this_week", "snapshot_is_today", "wait_for_urls",
                     "post_carousel", "post_to_instagram", "load_caption_data", "build_caption",
                     "require_comment_permission", "repair_recent_comments"):
            self.addCleanup(setattr, pti, name, getattr(pti, name))
        pti.require_comment_permission = lambda *a: None
        pti.repair_recent_comments = lambda *a: None
        pti.load_plan = lambda *a, **k: plan
        pti.already_posted_this_week = lambda *a, **k: None
        pti.snapshot_is_today = lambda *a, **k: True
        pti.wait_for_urls = lambda urls, **k: wait_ok
        pti.post_carousel = lambda slides, caption, *a: calls.append(("carousel", slides, caption))
        pti.post_to_instagram = lambda url, caption, *a: calls.append(("single", url, caption))
        pti.load_caption_data = lambda p: {}
        pti.build_caption = lambda d: "LEGACY"
        keys = ("INSTAGRAM_ACCESS_TOKEN", "IG_USER_ID", "IG_CAROUSEL_URLS", "IG_CAPTION", "IG_LEGACY_TILE", "IG_FORCE")
        saved = {k: os.environ.get(k) for k in keys}
        for k in keys:
            os.environ.pop(k, None)
        os.environ.update({"INSTAGRAM_ACCESS_TOKEN": "t", "IG_USER_ID": "u", **env})
        try:
            pti.main()
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        return calls

    def test_plan_posts_the_carousel_with_its_caption_and_mention(self):
        calls = self._run_main(self._plan(), {})
        self.assertEqual(len(calls), 1)
        kind, slides, caption = calls[0]
        self.assertEqual((kind, slides), ("carousel", self._plan()["urls"]))
        self.assertTrue(caption.startswith("Hook"))
        self.assertIn("@richcrane", caption)

    def test_unchanged_scores_already_posted_are_not_posted_again(self):
        plan = self._plan(unchanged_since="2026-09-03")
        self.assertEqual(self._run_main(plan, {}, posted_since="2026-09-03T10:07:00+0000"), [])
        self.assertEqual(self.asked, ["2026-09-03"])

    def test_unchanged_scores_that_never_went_out_are_posted(self):
        calls = self._run_main(self._plan(unchanged_since="2026-09-03"), {}, posted_since=None)
        self.assertEqual(calls[0][0], "carousel")

    def test_unchanged_scores_fail_closed_when_instagram_cannot_be_asked(self):
        with self.assertRaises(RuntimeError):
            self._run_main(self._plan(unchanged_since="2026-09-03"), {}, posted_since="UNKNOWN (boom)")

    def test_changed_scores_post_without_asking(self):
        self.assertEqual(len(self._run_main(self._plan(), {}, posted_since="2026-09-04T10:07:00+0000")), 1)
        self.assertEqual(self.asked, [])

    def test_force_bypasses_the_unchanged_guard(self):
        calls = self._run_main(self._plan(unchanged_since="2026-09-03"), {"IG_FORCE": "1"},
                               posted_since="2026-09-03T10:07:00+0000")
        self.assertEqual(len(calls), 1)

    def test_manual_override_is_not_held_back_by_the_plans_unchanged_scores(self):
        calls = self._run_main(self._plan(unchanged_since="2026-09-03"),
                               {"IG_CAROUSEL_URLS": "https://x/1.png,https://x/2.png", "IG_CAPTION": "Manual"},
                               posted_since="2026-09-03T10:07:00+0000")
        self.assertEqual(calls[0][1], ["https://x/1.png", "https://x/2.png"])
        self.assertIn("#USvsChina", calls[0][2])
        self.assertEqual(self.asked, [])

    def test_no_plan_posts_nothing(self):
        self.assertEqual(self._run_main(None, {}), [])

    def test_single_image_plan_uses_planned_image_and_caption(self):
        plan = self._plan(urls=["https://usvschina.ai/social/leaderboard.png"])
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(pti.load_plan(self._write(d, plan),
                             datetime(2026, 9, 5, 4, tzinfo=timezone.utc)), plan)
        calls = self._run_main(plan, {})
        self.assertEqual(calls[0][:2], ("single", plan["urls"][0]))
        self.assertTrue(calls[0][2].startswith(plan["caption"]))

    def test_unreachable_single_plan_image_aborts_without_posting(self):
        with self.assertRaises(SystemExit):
            self._run_main(self._plan(urls=["https://x/image.png"]), {}, wait_ok=False)

    def test_legacy_tile_only_when_explicitly_allowed(self):
        calls = self._run_main(None, {"IG_LEGACY_TILE": "1"})
        self.assertEqual(calls[0][0], "single")
        self.assertTrue(calls[0][2].startswith("LEGACY"))

    def test_env_override_wins_over_the_plan(self):
        calls = self._run_main(self._plan(), {"IG_CAROUSEL_URLS": "https://x/1.png,https://x/2.png", "IG_CAPTION": "Manual"})
        self.assertEqual(calls[0][1], ["https://x/1.png", "https://x/2.png"])
        self.assertTrue(calls[0][2].startswith("Manual"))

    def test_unreachable_slides_abort_without_posting(self):
        with self.assertRaises(SystemExit):
            self._run_main(self._plan(), {}, wait_ok=False)
