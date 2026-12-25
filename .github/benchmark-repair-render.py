#!/usr/bin/env python3
"""Offline candidate repair for the unmerged December 24 slide in PR #138.

Run with Python 3.14 from an isolated checkout containing the patched generator
and the exact December 25 daily-data snapshot. This script never writes to the
checkout, contacts a caption model, or publishes. The output is a candidate
that must be installed locally and passed through prepare_publication.py.
"""
import argparse
from datetime import datetime
import json
from pathlib import Path
import sys

DATE = "2026-12-24"
STAMP = "2026-12-24T03:34:47+00:00"
HEAD_STAMP = "2026-12-25T03:34:43+00:00"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--render-png", action="store_true",
                        help="render the historical cover with the repository's Playwright renderer")
    args = parser.parse_args()
    root, out = args.repo.resolve(), args.out.resolve()
    if out == root or root in out.parents:
        raise SystemExit("Use a fresh output directory outside the repository")
    if out.exists() and any(out.iterdir()):
        raise SystemExit("Output directory must be empty")
    sys.path.insert(0, str(root / "scripts"))
    from model_store import load_data
    from social_formats import build_chart_facts, plan_today, read_history, write_history
    from social_render import fill, render_png
    from social_publish import slide_filename, slides_for
    from social_caption import fallback_caption, render_caption

    data = load_data(root / "models.json")
    if data["history"][0]["timestamp"] != HEAD_STAMP:
        raise SystemExit("Refusing to rewrite an unrelated or later daily snapshot")
    history = read_history(root / "data/social_history.jsonl")
    matches = [i for i, entry in enumerate(history) if entry.get("date") == DATE]
    if len(matches) != 1:
        raise SystemExit("Expected exactly one December 24 history record")
    i = matches[0]
    record = history[i]
    if (record.get("timestamp"), record.get("format"), record.get("palette"),
        record.get("benchmark")) != (STAMP, "benchmark_day", "graphite", "modelId"):
        raise SystemExit("Expected the exact pending PR #138 defect; no write performed")
    when = datetime.fromisoformat(STAMP)
    dated = {**data, "history": [s for s in data["history"]
                               if datetime.fromisoformat(s["timestamp"]) <= when]}
    if dated["history"][0]["timestamp"] != STAMP:
        raise SystemExit("Missing the exact December 24 snapshot")
    prior = [entry for entry in history if entry.get("date", "") < DATE]
    recent = [entry["benchmark"] for entry in prior if entry.get("benchmark")]
    plan = plan_today(dated, prior, today=when)
    charts = build_chart_facts(dated, recent, today=when)
    if (plan["format"], plan["palette"], plan["scores"], plan["unchanged_since"]) != (
            record["format"], record["palette"], record["scores"], None):
        raise SystemExit("Replayed story, palette, scores or skip decision changed; manual review required")
    if charts["benchmark"] in (None, "modelId", "profileId") or not charts["benchmark_top5"]:
        raise SystemExit("Patched generator has not selected a real benchmark")
    updated = history.copy()
    updated[i] = {**record, "benchmark": charts["benchmark"]}

    # Confirm the current published-plan candidate remains identical. The old
    # invalid history entry may affect benchmark rotation, but December 25 is
    # not a benchmark-day post and none of its image/caption inputs may change.
    current_when = datetime.fromisoformat(HEAD_STAMP)
    original_current = plan_today(data, history, today=current_when)
    fixed_current = plan_today(data, updated, today=current_when)
    if original_current != fixed_current:
        raise SystemExit("Current plan changed; review the full publication")
    fmt, pal, facts = fixed_current["format"], fixed_current["palette"], fixed_current["facts"]
    current_charts = []
    for hist in (history, updated):
        recent = [entry["benchmark"] for entry in hist
                  if entry.get("date", "") < facts["date"] and entry.get("benchmark")]
        current_charts.append(build_chart_facts(data, recent, today=current_when))
    for slide_fmt, slide_pal in slides_for(fmt, pal):
        if fill(slide_fmt, slide_pal, facts, current_charts[0]) != fill(slide_fmt, slide_pal, facts, current_charts[1]):
            raise SystemExit("Current slide HTML changed; review the full publication")
    saved = json.loads((root / "social/plan.json").read_text())
    names = [slide_filename(facts["date"], n, f, p)
             for n, (f, p) in enumerate(slides_for(fmt, pal), 1)]
    expected = {"format": fmt, "palette": pal, "weight": fixed_current["weight"],
                "date": facts["date"], "timestamp": facts["timestamp"], "slides": names,
                "urls": [f"https://usvschina.ai/social/{name}" for name in names],
                "caption": render_caption(fallback_caption(facts, fmt)),
                "caption_source": "deterministic", "generated_at": current_when.isoformat()}
    if saved != expected:
        raise SystemExit("Current social/plan.json does not match the deterministic replay")

    out.mkdir(parents=True, exist_ok=True)
    html = fill(plan["format"], plan["palette"], plan["facts"], charts)
    cover = slide_filename(DATE, 1, plan["format"], plan["palette"])
    if args.render_png:
        render_png(html, out / "social" / cover)
    (out / "preview.html").write_text(html, encoding="utf-8")
    write_history(updated, out / "data/social_history.jsonl")
    summary = {"date": DATE, "timestamp": STAMP, "format": plan["format"],
               "palette": plan["palette"], "old_benchmark": record["benchmark"],
               "benchmark": charts["benchmark"], "reporters": charts["benchmark_reporters"],
               "cohort": charts["benchmark_cohort"], "top5": charts["benchmark_top5"],
               "current_plan_unchanged": True, "current_slide_html_unchanged": True,
               "png_rendered": args.render_png}
    (out / "replay-result.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
