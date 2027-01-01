#!/usr/bin/env python3
"""The daily post must vary by story and by colour, driven by the data."""
import json
import os
import time
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from social_formats import (CHART_FORMATS, FORMAT_PALETTES, NO_REPEAT_DAYS, PALETTES, build_day_facts,
                            build_chart_facts, choose_benchmark, choose_format, choose_palette,
                            detect_events, per_day_series, plan_today, prior_posts,
                            qualified_benchmarks, read_history, score_signature, write_history)


def row(model, origin, unified, iq=50.0, value=1.0, price_in=1.0):
    return {"model": model, "organization": "x", "unified": unified, "avgIq": iq,
            "value": value, "Input$/M": f"${price_in}", "Output$/M": "$1.00", "coverage": "5/8"}


def snapshot(ts, us, cn):
    return {"timestamp": ts, "teams": {"US": us, "CN": cn}}


def data(*entries):
    return {"history": list(entries)}


US = [row(f"US{i}", "US", 900 - i * 20) for i in range(10)]   # 900..720
CN = [row(f"CN{i}", "CN", 890 - i * 20) for i in range(10)]   # 890..710
T = "2026-09-04T09:31:36+00:00"
Y = "2026-09-03T03:30:00+00:00"


class FactsTests(unittest.TestCase):
    def test_totals_mirror_the_frontend_top10_rule(self):
        f = build_day_facts(data(snapshot(T, US, CN)))
        # combined top 10 alternates US/CN: 900,890,...,810
        self.assertEqual(f["totals"]["US"], 900 + 880 + 860 + 840 + 820)
        self.assertEqual(f["totals"]["CN"], 890 + 870 + 850 + 830 + 810)
        self.assertEqual(f["leader"], "US")

    def test_margin_matches_the_displayed_whole_number_totals(self):
        us = [row(f"US{i}", "US", 1100.96) for i in range(5)]   # 5504.8 -> shown 5505
        cn = [row(f"CN{i}", "CN", 432.86) for i in range(5)]    # 2164.3 -> shown 2164
        f = build_day_facts(data(snapshot(T, us, cn)))
        shown = f"{f['totals']['US']:.0f}", f"{f['totals']['CN']:.0f}"
        self.assertEqual(shown, ("5505", "2164"))
        self.assertEqual(f"{f['margin']:.0f}", "3341")

    @unittest.skipUnless(hasattr(time, "tzset"), "requires host timezone control")
    def test_naive_snapshot_dates_are_utc_on_non_utc_host(self):
        from social_caption import fallback_caption, render_caption
        from prepare_publication import verify_social_caption
        previous_tz = os.environ.get("TZ")
        try:
            # A naive midnight treated as local UTC+8 would become December 31 UTC.
            os.environ["TZ"] = "Asia/Makassar"
            time.tzset()
            for ts, day in (("2026-12-31T23:59:59", "2026-12-31"),
                            ("2027-01-01T00:00:00", "2027-01-01"),
                            ("2026-12-31T19:00:00-05:00", "2027-01-01")):
                with self.subTest(timestamp=ts):
                    facts = build_day_facts(data(snapshot(ts, US, CN)))
                    self.assertEqual(facts["date"], day)
                    caption = render_caption(fallback_caption(facts, "leaderboard"))
                    self.assertIn(f"rest of {day[:4]}?", caption)
                    verify_social_caption({"date": facts["date"], "timestamp": ts,
                        "caption": caption, "caption_source": "deterministic"}, ts)
        finally:
            if previous_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous_tz
            time.tzset()

    def test_previous_day_is_a_prior_date_not_an_earlier_run_today(self):
        earlier_today = snapshot("2026-09-04T05:10:00+00:00", US, CN)
        f = build_day_facts(data(snapshot(T, US, CN), earlier_today, snapshot(Y, CN, US)))
        self.assertIsNotNone(f["prev_totals"])
        self.assertEqual(f["prev_leader"], "CN")  # from Y, where teams were swapped

    def test_new_entrants_and_mover_detected(self):
        # US9 (720, rank 19 yesterday) jumps to 999 today: it enters the top 10
        # AND is the biggest mover. Everyone else shifts by at most one place.
        today_us = US[:9] + [row("US9", "US", 999)]
        f = build_day_facts(data(snapshot(T, today_us, CN), snapshot(Y, US, CN)))
        self.assertEqual(f["new_entrants"], ["US9"])
        self.assertEqual(f["biggest_mover"]["model"], "US9")
        self.assertEqual(f["biggest_mover"]["places"], 18)

    def test_brand_new_is_absent_from_the_whole_previous_board(self):
        # "Riser" was #19 yesterday and is #1 today: in the top 10 for the first
        # time, but NOT brand new. "Fresh" was nowhere yesterday: brand new.
        today_us = [row("Fresh", "US", 999), row("Riser", "US", 998)] + US[:8]
        prev_us = US + [row("Riser", "US", 500)]
        f = build_day_facts(data(snapshot(T, today_us, CN), snapshot(Y, prev_us, CN)))
        self.assertEqual(f["brand_new"], ["Fresh"])
        self.assertEqual(set(f["new_entrants"]), {"Fresh", "Riser"})

    def test_facts_are_small(self):
        import json
        f = build_day_facts(data(snapshot(T, US, CN), snapshot(Y, US, CN)))
        self.assertLess(len(json.dumps(f)), 6000, "facts dict is the caption token budget")


class EventTests(unittest.TestCase):
    def test_lead_change_outranks_everything(self):
        f = {"leader": "CN", "prev_leader": "US", "new_entrants": ["x"], "biggest_mover": {"places": 5}}
        self.assertEqual(detect_events(f)[0][1], "lead_change")

    def test_small_moves_are_not_a_story(self):
        f = {"leader": "US", "prev_leader": "US", "new_entrants": [], "biggest_mover": {"places": 1}}
        self.assertEqual(detect_events(f), [])


class ChooserTests(unittest.TestCase):
    quiet = {"leader": "US", "prev_leader": "US", "new_entrants": [], "biggest_mover": None}

    def test_no_format_repeats_within_window(self):
        recent = []
        for _ in range(12):
            fmt = choose_format(self.quiet, recent, today=datetime(2026, 9, 2, tzinfo=timezone.utc))
            self.assertNotIn(fmt, recent[-NO_REPEAT_DAYS:][-3:] if len(recent) >= 3 else [])
            recent.append(fmt)
        # Over 12 quiet days, at least 3 distinct formats appear.
        self.assertGreaterEqual(len(set(recent)), 3)

    def test_event_used_recently_falls_back_to_rotation(self):
        f = dict(self.quiet, new_entrants=["x"])
        fmt = choose_format(f, ["new_challenger"], today=datetime(2026, 9, 2, tzinfo=timezone.utc))
        self.assertNotEqual(fmt, "new_challenger")

    def test_sunday_is_the_trend(self):
        fmt = choose_format(self.quiet, [], today=datetime(2026, 9, 6, tzinfo=timezone.utc))  # a Sunday
        self.assertEqual(fmt, "trend_30d")


class PaletteTests(unittest.TestCase):
    def test_every_format_has_two_palettes_that_exist(self):
        for fmt, opts in FORMAT_PALETTES.items():
            self.assertEqual(len(opts), 2, fmt)
            for p in opts:
                self.assertIn(p, PALETTES)

    def test_accent_is_never_the_ink_colour(self):
        """On newsprint the accent equalled the ink, so the #4 highlight bar vanished."""
        for name, pal in PALETTES.items():
            self.assertNotEqual(pal["accent"].lower(), pal["ink"].lower(), name)

    def test_each_palette_is_a_single_hue(self):
        """Variation belongs between posts, not inside one tile."""
        import colorsys
        def hs(hexs):
            r, g, b = (int(hexs[i:i+2], 16) / 255 for i in (1, 3, 5))
            h, l, s_ = colorsys.rgb_to_hls(r, g, b)
            return h * 360, s_
        for name, pal in PALETTES.items():
            (h1, s1), (h2, s2) = hs(pal["bg"]), hs(pal["bg2"])
            if s1 < 0.12 and s2 < 0.12:
                continue  # neutral (graphite, newsprint, midnight)
            d = abs(h1 - h2); d = min(d, 360 - d)
            self.assertLess(d, 30, f"{name}: bg hue {h1:.0f} vs bg2 hue {h2:.0f} - two hues in one palette")

    def test_chart_formats_use_neutral_surfaces_only(self):
        """Bars and lines carry team blue/red; on cobalt or sunrise they vanished."""
        # Chroma (RGB max - min), not HLS saturation: HLS rates near-black
        # #020617 as 84% saturated, which is nonsense for a surface.
        def chroma(hexs):
            r, g, b = (int(hexs[i:i+2], 16) / 255 for i in (1, 3, 5))
            return max(r, g, b) - min(r, g, b)
        for fmt in CHART_FORMATS:
            for name in FORMAT_PALETTES[fmt]:
                bg = PALETTES[name]["bg"]
                self.assertLess(chroma(bg), 0.15, f"{fmt} on {name}: coloured surface {bg} fights the team hues")
        # And the rule has teeth: the saturated palettes must fail it.
        self.assertGreater(chroma(PALETTES["cobalt"]["bg"]), 0.15)
        self.assertGreater(chroma(PALETTES["sunrise"]["bg"]), 0.15)

    def test_never_yesterdays_palette(self):
        for fmt in FORMAT_PALETTES:
            for yesterday in PALETTES:
                p = choose_palette(fmt, {"leader": "US"}, [yesterday])
                self.assertNotEqual(p, yesterday, f"{fmt} repeated {yesterday}")

    def test_lead_change_colour_follows_the_leader(self):
        self.assertEqual(choose_palette("lead_change", {"leader": "US"}, []), "cobalt")
        self.assertEqual(choose_palette("lead_change", {"leader": "CN"}, []), "signal")

    def test_consecutive_days_differ_in_colour(self):
        recent_p = []
        for day in range(10):
            fmt = choose_format(ChooserTests.quiet, [], today=datetime(2026, 9, 1 + day, tzinfo=timezone.utc))
            p = choose_palette(fmt, ChooserTests.quiet, recent_p)
            if recent_p:
                self.assertNotEqual(p, recent_p[-1])
            recent_p.append(p)


class OnePalettePerPostTests(unittest.TestCase):
    def test_all_slides_of_a_post_share_the_palette(self):
        import social_render
        seen = []
        social_render.render_png = lambda html_text, out: seen.append(out.name) or out
        plan = plan_today(data(snapshot(T, US, CN), snapshot(Y, US, CN)), history=[],
                          today=datetime(2026, 9, 4, tzinfo=timezone.utc))
        social_render.render_plan(plan, Path("/tmp/_unused"))
        palettes = {n.rsplit("_", 1)[-1].replace(".png", "") for n in seen}
        self.assertEqual(len(seen), 2)
        self.assertEqual(len(palettes), 1, f"slides used different palettes: {seen}")


class ChartFactsTests(unittest.TestCase):
    def test_per_day_series_takes_latest_snapshot_per_day_oldest_first(self):
        hist = [snapshot("2026-09-04T09:00:00+00:00", US, CN), snapshot("2026-09-04T03:00:00+00:00", CN, US),
                snapshot("2026-09-03T03:00:00+00:00", US, CN)]
        s = per_day_series(hist)
        self.assertEqual([p["date"] for p in s], ["2026-09-03", "2026-09-04"])
        self.assertEqual(s[-1]["US"], 900 + 880 + 860 + 840 + 820)   # the 09:00 run, not 03:00

    def test_series_capped_at_30_days(self):
        hist = [snapshot(f"2026-08-{d:02d}T03:00:00+00:00", US, CN) for d in range(31, 0, -1)] + \
               [snapshot(f"2026-07-{d:02d}T03:00:00+00:00", US, CN) for d in range(31, 0, -1)]
        self.assertEqual(len(per_day_series(hist)), 30)

    def test_benchmark_rotates_and_skips_recent(self):
        q = ["A", "B", "C", "D"]
        self.assertEqual(choose_benchmark(q, [], 0), "A")
        self.assertEqual(choose_benchmark(q, [], 1), "B")
        self.assertEqual(choose_benchmark(q, ["B"], 1), "C")
        self.assertIsNone(choose_benchmark([], [], 5))

    def test_hydrated_reference_ids_are_never_benchmarks(self):
        # Dec 24's hydrated reference rows carried both identifiers.
        # Numeric-looking identifiers must also be excluded explicitly.
        us = [dict(r, modelId=f"model-{i}", profileId=str(100 + i),
                   GPQADiamond="75%") for i, r in enumerate(US)]
        cn = [dict(r, modelId=str(200 + i), profileId=f"profile-{i}",
                   GPQADiamond="70%") for i, r in enumerate(CN)]
        rows = us + cn
        self.assertEqual(qualified_benchmarks(rows), ["GPQADiamond"])
        charts = build_chart_facts(data(snapshot(T, us, cn)), ["modelId", "profileId"],
                                   today=datetime(2026, 12, 24, tzinfo=timezone.utc))
        self.assertEqual(charts["benchmark"], "GPQADiamond")
        self.assertEqual(charts["benchmark_reporters"], 20)
        self.assertEqual(len(charts["benchmark_top5"]), 5)

    def test_numeric_eligibility_and_chart_reporters_use_same_values(self):
        # Six rows: three finite values qualify; text, missing and nonfinite
        # values must never contribute to coverage or become graph bars.
        raw = ["40%", 0, 92.5, "not reported", "NaN", "Infinity"]
        rows = [dict(row(f"M{i}", "US", 900 - i), Valid=v,
                     TextOnly="unavailable", Sparse="10%" if i < 2 else "unknown",
                     **{"llm-stats ranking": str(i)}) for i, v in enumerate(raw)]
        self.assertEqual(qualified_benchmarks(rows), ["Valid"])
        charts = build_chart_facts(data(snapshot(T, rows[:3], rows[3:])),
                                   today=datetime(2026, 12, 24, tzinfo=timezone.utc))
        self.assertEqual(charts["benchmark"], "Valid")
        self.assertEqual(charts["benchmark_reporters"], 3)
        self.assertEqual(charts["benchmark_cohort"], 6)
        self.assertEqual([v["value"] for v in charts["benchmark_top5"]], [92.5, 40.0, 0.0])

    def test_invalid_and_missing_results_cannot_qualify(self):
        values = ["", " ", "—", "N/A", None, True, False, [], {}, "1e999",
                  float("nan"), float("inf"), "-Infinity"]
        rows = [dict(row(f"M{i}", "US", 900 - i), Invalid=v,
                     Nonfinite=("NaN", "Infinity", "-Infinity")[i % 3])
                for i, v in enumerate(values)]
        self.assertEqual(qualified_benchmarks(rows), [])
        charts = build_chart_facts(data(snapshot(T, rows, [])),
                                   today=datetime(2026, 12, 24, tzinfo=timezone.utc))
        self.assertIsNone(charts["benchmark"])
        self.assertEqual(charts["benchmark_reporters"], 0)
        self.assertEqual(charts["benchmark_top5"], [])

    def test_plan_skips_benchmark_day_if_no_numeric_benchmark_qualifies(self):
        us = [dict(r, modelId=str(i), profileId=f"profile-{i}", TextOnly="unknown")
              for i, r in enumerate(US)]
        d = data(snapshot(T, us, CN), snapshot(Y, us, CN))
        now = datetime(2026, 9, 4, tzinfo=timezone.utc)
        history = [
            {"date": "2026-09-02", "format": "head_to_head", "palette": "newsprint"},
            {"date": "2026-09-03", "format": "price_vs_power", "palette": "midnight"},
        ]
        self.assertEqual(plan_today(d, history, now)["format"], "leaderboard")
        history.append({"date": "2026-09-01", "format": "leaderboard", "palette": "graphite"})
        self.assertNotEqual(plan_today(d, history, now)["format"], "benchmark_day")
        valid = [dict(r, GPQADiamond="75%") for r in us]
        self.assertEqual(plan_today(data(snapshot(T, valid, CN)), history[:2], now)["format"],
                         "benchmark_day")

    def test_chart_facts_are_separate_from_caption_facts(self):
        d = data(snapshot(T, US, CN), snapshot(Y, US, CN))
        self.assertNotIn("trend", build_day_facts(d))
        c = build_chart_facts(d, [], today=datetime(2026, 9, 4, tzinfo=timezone.utc))
        self.assertEqual(len(c["trend"]), 2)
        self.assertTrue(c["value_top5"])
        self.assertEqual(c["value_top5"][0]["per_dollar"], round(c["value_top5"][0]["unified"] / c["value_top5"][0]["price_in"], 1))


class PlanTests(unittest.TestCase):
    NOW = datetime(2026, 9, 4, tzinfo=timezone.utc)

    def _posted(self, plan, date):
        return {"date": date, "format": plan["format"], "palette": plan["palette"], "scores": plan["scores"]}

    def test_same_scores_as_the_previous_post_are_flagged(self):
        d = data(snapshot(T, US, CN), snapshot(Y, US, CN))
        first = plan_today(d, history=[], today=self.NOW)
        self.assertIsNone(first["unchanged_since"])
        self.assertEqual(first["scores"], score_signature(first["facts"]))
        hist = json.loads(json.dumps([self._posted(first, "2026-09-03")]))   # as read back from disk
        self.assertEqual(plan_today(d, history=hist, today=self.NOW)["unchanged_since"], "2026-09-03")

    def test_any_top_ten_score_change_is_a_new_post(self):
        d = data(snapshot(T, US, CN), snapshot(Y, US, CN))
        first = plan_today(d, history=[], today=self.NOW)
        moved = self._posted(first, "2026-09-03")
        moved["scores"] = [[m, u + 0.1] for m, u in moved["scores"]]
        self.assertIsNone(plan_today(d, history=[moved], today=self.NOW)["unchanged_since"])
        # A record from before scores were stored never suppresses a post.
        old = {"date": "2026-09-03", "format": "leaderboard", "palette": "midnight"}
        self.assertIsNone(plan_today(d, history=[old], today=self.NOW)["unchanged_since"])

    def test_a_rerun_does_not_compare_the_day_with_itself(self):
        d = data(snapshot(T, US, CN), snapshot(Y, US, CN))
        first = plan_today(d, history=[], today=self.NOW)
        own = self._posted(first, first["facts"]["date"])
        self.assertEqual(prior_posts([own], first["facts"]["date"]), [])
        self.assertIsNone(plan_today(d, history=[own], today=self.NOW)["unchanged_since"])

    def test_recorded_history_rotates_the_format_every_day(self):
        us = [dict(r, GPQADiamond="75%") for r in US]
        cn = [dict(r, GPQADiamond="70%") for r in CN]
        d = data(snapshot(T, us, cn), snapshot(Y, us, cn))
        hist, formats = [], []
        for day in range(1, 9):
            plan = plan_today(d, history=hist, today=datetime(2026, 9, 7 + day, tzinfo=timezone.utc))
            formats.append(plan["format"])
            hist.append(self._posted(plan, f"2026-08-{day:02d}"))
        for a, b in zip(formats, formats[1:]):
            self.assertNotEqual(a, b)
        self.assertGreaterEqual(len(set(formats)), 4)

    def test_history_round_trips_through_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "h.jsonl"
            records = [{"date": "2026-09-03", "format": "leaderboard", "palette": "midnight",
                        "scores": [["A", 900.0], ["B", 832.5]]}]
            write_history(records, path)
            self.assertEqual(read_history(path), records)
            write_history(records, path)
            self.assertEqual(len(path.read_text().splitlines()), 1)

    def test_plan_is_stable_across_reruns_on_the_same_day(self):
        d = data(snapshot(T, US, CN), snapshot(Y, US, CN))
        first = plan_today(d, history=[], today=datetime(2026, 9, 4, tzinfo=timezone.utc))
        again = plan_today(d, history=[{"date": "2026-09-04", "format": first["format"], "palette": first["palette"]}],
                           today=datetime(2026, 9, 4, tzinfo=timezone.utc))
        self.assertEqual(first["format"], again["format"])
        self.assertEqual(first["palette"], again["palette"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
