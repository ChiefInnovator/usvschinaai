# US vs China AI

- Never display benchmark weight percentages in the UI; show benchmark names only.

- A model goes on a country's list only when both its Avg IQ and its Value can
  be calculated. One without benchmark results or public pricing is never listed
  (`scripts/cohort_selection.py`).
- A benchmark a model has no result for uses its nearest previous version's
  result (same model family, `scripts/model_families.py` `predecessors`),
  marked in the UI with the version it came from. Research keeps looking for
  the model's own result, which replaces the inherited one.

- Always upgrade dependencies. Keep Python dependencies unpinned so workflows
  install their latest stable releases. The freshness and wheel checks run in
  their own job, which is never a required check: an upstream release must not
  stop data from publishing.
- Post to Instagram once a week: the next post is allowed seven UTC calendar days
  after the last, whatever the time of day (`scripts/post_to_instagram.py`).
  Other projects post to the same account. Only this repo's posts count toward
  the limit; they are recognized by the `#USvsChina` marker in the caption.

- Branch flow is same-repository feature branch -> develop -> main. A feature
  branch is any nonempty branch other than main, develop or master.
- Never push directly to main or develop. Use merge-commit pull requests;
  main accepts only develop, and develop accepts only feature branches.
- GitHub Copilot automatically reviews pull requests targeting develop only.
- Daily scrape and backfill open feature pull requests into develop. Data goes
  live only after develop is promoted to main through a pull request.
- The daily scrape always publishes its own data: it merges its pull request
  and promotes develop to main, both as merge-commit pull requests. None of
  these blocks publication; each is reported as a warning for a person to
  follow up: an incomplete or blocking review, an open thread, whoever opened
  it, a required check that fails or does not finish, and code on develop that
  is not on main yet, which goes live with the data. It stops only when its
  pull request is not the exact commit the run pushed or changes anything but
  generated data, when its checks cannot be read, or when develop moved during
  the run. A page counts as
  generated data only when the scrape's month and year stamps are all that
  changed in it.
  When the automatic review leaves a thread open, the run asks Copilot once to
  fix it. Copilot's commits on top of the run's commit are published under the
  same gates. When Copilot has finished, the run resolves each thread it
  answered with "Fixed:" or "No change needed:". The branch rules refuse a
  merge with an open thread, so any other thread is listed on the issue "Daily
  data: review findings to follow up" and resolved.
  The rulesets on develop and main let an administrator bypass them on a pull
  request. Only the daily run uses that (`gh pr merge --admin`), and only when a
  required check failed or did not finish. Never use it for any other merge.
  A run that finds an unmerged daily pull request builds on its data and closes
  it as superseded, so one daily pull request is open at a time.
  Code changes and backfill pull requests are always merged into develop by a
  person; do not extend automatic merging to them. Once on develop, they go
  live with the next daily run unless a person promotes them first.

## Review findings on daily data pull requests

These apply to pull requests from `feature/daily-scrape-*` branches, both when
reviewing them and when asked to fix a review finding on one.

- Snapshot rows preserve cohort selection order across evidence replay
  (`scripts/model_store.py`, `roster_identity`). Array position is not rank.
  Verify the final Unified sort in the consuming UI or summary before reporting
  a ranking problem. Do not reorder generated rows by hand.
- An AI-researched result may cite another vendor's page. That is valid when
  the page reports the model in its own comparison column or row. Open the
  cited source and read that column before treating a model and source mismatch
  as a defect. Report it only when the value is not that model's.
- These are how the data is built, not defects; do not report them. A source
  identifier listed as unmatched in `data/benchmark_source_refresh.json` is a
  model outside the roster. A model missing from a roster after a newer version
  of it was listed was replaced by that version, even when the newer one scores
  lower or misses the top ten (`scripts/model_families.py`). Labels and
  headlines in `news.json` are the feed's own text.
- Reply on every thread you were asked to address. Start the reply with
  "Fixed:" when you changed the data, "No change needed:" when the finding is
  wrong, or "Needs a person:" for anything else.
- To fix a finding, open the cited source first. If the finding is wrong,
  change nothing and reply on the thread with what the source shows.
- If the finding is right, retract the result with
  `python scripts/retract_ai_fill.py --model "<model>" --benchmark "<benchmark>" --reason "<what the source shows>"`,
  then run `python scripts/prepare_publication.py --write` and
  `python scripts/prepare_publication.py`. Commit every file they change.
- Never edit generated files by hand. Change only generated data: `models.json`,
  `current.json`, `og-image.png`, `ig-image.png`, `data/*.json`, `data/*.jsonl`
  and `social/*`. A fix that needs anything else is left for a person.
- Never run the scraper, AI research or social publishing to fix a finding.

- Every scoring algorithm change requires a full rescore of every retained
  historical snapshot before publication. This includes benchmark selection,
  weights, normalization, missing results, Value and evidence-selection logic.
- Preserve historical timestamps, roster membership and dated price profiles.
  History shows recalculated results under the current algorithm; never mix
  scoring revisions in a published graph or archive.
- Prepare and verify the complete publication before deployment. Never run
  paid research or remote social publishing as part of tests or a site build.
