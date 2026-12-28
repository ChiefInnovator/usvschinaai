#!/usr/bin/env python3
"""
Scrape LLM leaderboard data from llm-stats.com with staged architecture.
Supports --leaderboard-basic (Stage 1), --leaderboard-full (Stage 2), and full scrape (Stage 3).
"""
from preconditions import preconditions
import functools
import copy
import argparse
import csv
from model_store import load_data, save_data, read_catalog
import json
import os
import shutil
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from playwright.sync_api import Error as PlaywrightError, sync_playwright

from benchmark_names import canonicalize_benchmark_name, is_artifact_header
from avg_iq_benchmarks import MODEL_FIELDS, load_config
from cohort_selection import TEAM_SIZE, select_team
from model_families import superseded_models
from scoring import (  # noqa: E402  - single scoring implementation
    BENCHMARK_KNOWN_RANGES, MISSING_VALUE_MARKERS, build_benchmark_participation,
    calculate_derived_scores, entry_has_pricing, parse_to_number,
    resolve_benchmark_range, score_cohort, score_avg_iq_cohort, drop_sparse_benchmarks,
)

# Load .env at module import so OPENAI_API_KEY (and any other env vars) are
# available before run_gap_filling_pass needs them. CI provides these via
# GitHub Actions secrets directly so the load_dotenv call is a no-op there.
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent.parent / ".env")
except ImportError:
    # python-dotenv is optional at import time so the scraper can still run
    # in minimal environments. Gap-fill will skip if OPENAI_API_KEY is unset.
    pass

# Local module — gap-filling pass between sparse-drop and Pass 1
sys.path.insert(0, str(Path(__file__).parent))
from gap_fill_benchmarks import run_gap_filling_pass  # noqa: E402


@dataclass
class LeaderboardEntry:
    """Represents a single model row from the leaderboard table."""
    rank: int
    name: str
    country: str
    url: str
    columns: Dict[str, str] = field(default_factory=dict)  # Header -> raw value
    release_date: str = ""  # Normalized ISO day; columns["Released"] is a display label


# Benchmark records in the flight payload are flat objects delimited by `{` / `}`.
# Scanning between braces is more robust than a single cross-record regex: it can
# handle records where ``normalized_score`` is ``null`` (which a numeric-only pattern
# used to backtrack past, bridging into the next record's JSON and capturing garbage
# like `GDPval-AA","description":"GDPval-AA is an evaluation..."` as a "benchmark
# name"). ``[^{}]`` is safe as the flight JSON never nests objects inside a single
# benchmark record — arrays use ``[...]`` and string values don't include literal
# braces in llm-stats' schema.
_DETAIL_RECORD_PATTERN = re.compile(r"\{[^{}]*?\\\"benchmark_id\\\"[^{}]*?\}")
_DETAIL_NAME_PATTERN = re.compile(r'\\"name\\":\\"(.+?)\\",')
_DETAIL_NORM_PATTERN = re.compile(r'\\"normalized_score\\":(null|[0-9.]+)')


@preconditions(page='content_page')
def extract_detail_benchmarks(page) -> Dict[str, str]:
    """Parse benchmark scores from a model detail page's embedded Next.js flight payload.

    Uses the ``normalized_score`` field because it is consistently in the 0–1 range,
    whereas the raw ``score`` field sometimes ships as a fraction with a ``max_score``
    of 100 (e.g. SimpleVQA, ZEROBench) which yields nonsense if naively multiplied.
    Returns {benchmark_name: "xx.x%"} for supported benchmarks only.

    Records where ``normalized_score`` is ``null`` (e.g. GDPval-AA, OmniDocBench 1.5,
    Vending-Bench 2 — benchmarks where llm-stats has the raw score but hasn't decided
    how to project it onto a 0–1 scale) are skipped, not crash the parser.
    """
    try:
        html = page.content()
    except Exception:
        return {}

    results: Dict[str, str] = {}
    supported = {canonicalize_benchmark_name(alias)
                 for component in load_config()['benchmarks'] for alias in component['aliases']}
    for record_match in _DETAIL_RECORD_PATTERN.finditer(html):
        record = record_match.group(0)

        name_match = _DETAIL_NAME_PATTERN.search(record)
        norm_match = _DETAIL_NORM_PATTERN.search(record)
        if not name_match or not norm_match:
            continue

        raw_norm = norm_match.group(1)
        if raw_norm == "null":
            continue  # benchmark hasn't been normalized yet on llm-stats; skip

        try:
            # Flight embeds JSON inside a JSON string; decode both escaping layers.
            name = json.loads('"' + json.loads('"' + name_match.group(1) + '"') + '"')
            normalized = float(raw_norm)
        except ValueError:
            continue

        if canonicalize_benchmark_name(name) not in supported:
            continue

        if normalized < 0 or normalized > 1.0:
            continue  # guardrail for unexpected out-of-range values

        formatted = f"{normalized * 100:.1f}%"
        results.setdefault(name, formatted)

    return results


@preconditions(entries='sequence', filepath='path', headers='sequence', include_derived='bool', benchmark_headers='?sequence', rank_column_name='text', participation='?mapping', max_participation='?int', min_avg_iq='?number', max_avg_iq='?number', min_value='?number', max_value='?number', benchmark_min_max='?mapping', qualified_benchmarks='?set')
def write_csv(
    entries: List[LeaderboardEntry],
    filepath: Path,
    headers: List[str],
    include_derived: bool = True,
    benchmark_headers: Optional[List[str]] = None,
    rank_column_name: str = "Rank",
    participation: Optional[Dict[str, int]] = None,
    max_participation: Optional[int] = None,
    min_avg_iq: Optional[float] = None,
    max_avg_iq: Optional[float] = None,
    min_value: Optional[float] = None,
    max_value: Optional[float] = None,
    benchmark_min_max: Optional[Dict[str, tuple]] = None,
    qualified_benchmarks: Optional[set] = None,
):
    """Write entries to CSV file."""
    # Remove empty headers to avoid blank columns (llm-stats sometimes emits an empty col)
    cleaned_headers = [h for h in headers if h.strip()]
    # Don't duplicate Model/Country if they're already in headers
    base_headers = [rank_column_name]
    if "Model" not in cleaned_headers:
        base_headers.append("Model")
    if "Country" not in cleaned_headers:
        base_headers.append("Country")
    csv_headers = base_headers + cleaned_headers
    if include_derived and benchmark_headers:
        csv_headers.extend(["AvgIQ", "Value", "Unified"])
    
    with open(filepath, 'w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow(csv_headers)

        for entry in entries:
            row = [entry.rank]

            # Add Model and Country if not in headers
            if "Model" not in cleaned_headers:
                row.append(entry.name)
            if "Country" not in cleaned_headers:
                row.append(entry.country)

            # Add column values
            for header in cleaned_headers:
                if header == "URL":
                    row.append(entry.url)
                elif header == "Model":
                    row.append(entry.name)
                elif header == "Country":
                    row.append(entry.country)
                else:
                    row.append(entry.columns.get(header, ""))

            # Add derived scores with normalization
            if include_derived and benchmark_headers:
                scores = calculate_derived_scores(
                    entry,
                    benchmark_headers,
                    participation,
                    max_participation,
                    min_avg_iq,
                    max_avg_iq,
                    min_value,
                    max_value,
                    benchmark_min_max=benchmark_min_max,
                    qualified_benchmarks=qualified_benchmarks,
                )
                row.extend([
                    scores["avgIq"],
                    scores["value"],
                    scores["unified"]
                ])

            writer.writerow(row)
    
    print(f"  Written to: {filepath.name}")


@preconditions(entries='sequence', filepath='path', headers='sequence', include_derived='bool', benchmark_headers='?sequence', participation='?mapping', max_participation='?int', min_avg_iq='?number', max_avg_iq='?number', min_value='?number', max_value='?number', benchmark_min_max='?mapping', qualified_benchmarks='?set')
def write_json(
    entries: List[LeaderboardEntry],
    filepath: Path,
    headers: List[str],
    include_derived: bool = True,
    benchmark_headers: Optional[List[str]] = None,
    participation: Optional[Dict[str, int]] = None,
    max_participation: Optional[int] = None,
    min_avg_iq: Optional[float] = None,
    max_avg_iq: Optional[float] = None,
    min_value: Optional[float] = None,
    max_value: Optional[float] = None,
    benchmark_min_max: Optional[Dict[str, tuple]] = None,
    qualified_benchmarks: Optional[set] = None,
):
    """Write entries to JSON file in the current order."""
    cleaned_headers = [h for h in headers if h.strip()]
    out_rows = []
    for entry in entries:
        row: Dict[str, Any] = {
            "Rank": entry.rank,
            "Model": entry.name,
            "Country": entry.country,
        }
        for h in cleaned_headers:
            if h == "URL":
                row[h] = entry.url
            else:
                row[h] = entry.columns.get(h, "")
        if include_derived and benchmark_headers:
            scores = calculate_derived_scores(
                entry,
                benchmark_headers,
                participation,
                max_participation,
                min_avg_iq,
                max_avg_iq,
                min_value,
                max_value,
                benchmark_min_max=benchmark_min_max,
                qualified_benchmarks=qualified_benchmarks,
            )
            row.update({
                "AvgIQ": scores["avgIq"],
                "Value": scores["value"],
                "Unified": scores["unified"],
            })
        out_rows.append(row)

    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(out_rows, f, ensure_ascii=False, indent=2)
    print(f"  Written to: {filepath.name}")


@preconditions(entries='sequence', title='text', headers='sequence', max_col_width='int', model_col_extra='int', include_derived='bool', benchmark_headers='?sequence', rank_column_name='text', participation='?mapping', max_participation='?int', min_avg_iq='?number', max_avg_iq='?number', min_value='?number', max_value='?number', benchmark_min_max='?mapping', qualified_benchmarks='?set')
def format_table(
    entries: List[LeaderboardEntry],
    title: str,
    headers: List[str],
    max_col_width: int = 36,
    model_col_extra: int = 0,
    include_derived: bool = True,
    benchmark_headers: Optional[List[str]] = None,
    rank_column_name: str = "Rank",
    participation: Optional[Dict[str, int]] = None,
    max_participation: Optional[int] = None,
    min_avg_iq: Optional[float] = None,
    max_avg_iq: Optional[float] = None,
    min_value: Optional[float] = None,
    max_value: Optional[float] = None,
    benchmark_min_max: Optional[Dict[str, tuple]] = None,
    qualified_benchmarks: Optional[set] = None,
    scoring_result: Optional[Any] = None,
) -> str:
    """Format entries as a readable table with column width limits."""
    lines = []
    lines.append(f"\n{'=' * 80}")
    lines.append(f"{title}")
    lines.append(f"{'=' * 80}")
    
    # Build display headers
    display_headers = [rank_column_name, "Model"] + headers
    if include_derived and benchmark_headers:
        display_headers.extend(["AvgIQ", "Value", "Unified"])
    
    # Compute per-column widths, adding extra width for Model column if requested
    col_widths = [max_col_width for _ in display_headers]
    if len(col_widths) > 1:
        col_widths[1] = max_col_width + max(0, model_col_extra)
    
    # Truncate headers per-column and render header row
    truncated_headers = [h[:w] for h, w in zip(display_headers, col_widths)]
    header_row = " | ".join((f"{h:<{w}}")[:w] for h, w in zip(truncated_headers, col_widths))
    lines.append(header_row)
    lines.append("-" * len(header_row))
    
    # Data rows
    for entry in entries:
        row_values = [str(entry.rank), entry.name]
        
        # Add raw column values
        for header in headers:
            if header == "URL":
                row_values.append(entry.url)
            else:
                val = entry.columns.get(header, "")
                row_values.append(str(val))
        
        # Add derived scores with normalization
        if include_derived and benchmark_headers:
            scores = scoring_result.scores_for(entry) if scoring_result is not None else calculate_derived_scores(
                entry,
                benchmark_headers,
                participation,
                max_participation,
                min_avg_iq,
                max_avg_iq,
                min_value,
                max_value,
                benchmark_min_max=benchmark_min_max,
                qualified_benchmarks=qualified_benchmarks,
            )
            row_values.extend([
                str(scores["avgIq"]),
                str(scores["value"]),
                str(scores["unified"])
            ])
        
        # Truncate values per-column and format
        row_values = [v[:w] if len(v) > w else v for v, w in zip(row_values, col_widths)]
        row = " | ".join((f"{v:<{w}}")[:w] for v, w in zip(row_values, col_widths))
        lines.append(row)
    
    lines.append(f"{'=' * 80}\n")
    return "\n".join(lines)


# Display limit for basic/full diagnostic exports. Production metadata scraping
# discovers all released candidates and applies its top-10 limit after scoring.
COHORT_POOL_SIZE = 15
LEADERBOARD_URL = "https://llm-stats.com/leaderboards/llm-leaderboard"
# How many copies of the source dataset to compare. Two loads in three returned
# the older copy when this was measured; each load takes about half a second.
SOURCE_LOADS = 12


@preconditions(page='content_page')
def extract_leaderboard_metadata(page) -> Dict[str, Dict[str, Any]]:
    """Read model metadata no longer displayed in the leaderboard table."""
    html = page.content()
    decoder = json.JSONDecoder()
    frames = []
    for match in re.finditer(r'self\.__next_f\.push\(', html):
        try:
            frame, _ = decoder.raw_decode(html, match.end())
        except ValueError:
            continue
        if isinstance(frame, list) and len(frame) == 2 and frame[0] == 1 and isinstance(frame[1], str):
            frames.append(frame[1])
    payload = ''.join(frames)
    for match in re.finditer(r'"initialData"\s*:\s*', payload):
        records, _ = decoder.raw_decode(payload, match.end())
        if isinstance(records, list):
            models = {record['model_id']: record for record in records
                      if isinstance(record, dict) and isinstance(record.get('model_id'), str)}
            if models:
                return models
    raise ValueError('Leaderboard model metadata is missing; refusing to publish this scrape')


@preconditions(entries='sequence')
def dedupe_superseded_versions(entries: List["LeaderboardEntry"]) -> List["LeaderboardEntry"]:
    """Drop rows that are older versions of another model in the same cohort.

    Freed slots backfill from the next-ranked model, the same way the
    released-only filter behaves. See scripts/model_families.py for the
    family/version rules.
    """
    superseded = superseded_models([e.name for e in entries])

    seen_names = set()
    kept = []
    for idx, entry in enumerate(entries):
        if idx in superseded:
            print(f"    -- skipping {entry.name}: superseded by {superseded[idx]}")
            continue
        # Belt and braces: the same model listed twice under one name.
        if entry.name in seen_names:
            print(f"    -- skipping {entry.name}: duplicate row")
            continue
        seen_names.add(entry.name)
        kept.append(entry)
    return kept


@preconditions(entries='sequence', metadata='mapping', country='text', today='date', catalog='?mapping')
def discover_released_models(entries, metadata, country, today, catalog=None):
    """Complete the candidate pool from the source dataset, not its table page.

    Table rows retain their benchmark cells. Missing rows get current metadata
    and are enriched from detail pages and dated catalog evidence before scoring.
    Future/undated releases cannot supersede a released model.
    """
    metadata = dict(metadata)
    # The source sometimes serves a dataset older than the catalog. Retain
    # previously observed releases using dated evidence, never guessed dates.
    for model in (catalog or {}).get('models', {}).values():
        profiles = list(model.get('profiles', {}).values())
        if not profiles:
            continue
        profile = profiles[-1]
        url = profile.get('link', '')
        if not url.startswith('https://llm-stats.com/models/'):
            continue
        slug = url.rstrip('/').rsplit('/', 1)[-1]
        if slug in metadata or profile.get('origin') != country:
            continue
        dates = [obs['modelAvailableFrom']
                 for observations in model.get('benchmarks', {}).values()
                 for obs in observations.values() if obs.get('modelAvailableFrom')]
        if not dates:
            continue
        metadata[slug] = dict(name=model['name'], organization_country=country,
                              release_date=min(dates), organization=profile.get('organization'),
                              release_label=profile.get('created') or min(dates),
                              input_price=profile.get('Input$/M'), output_price=profile.get('Output$/M'))
        print(f"    ++ retained catalog release missing from source: {model['name']}")
    by_slug = {e.url.rstrip('/').rsplit('/', 1)[-1]: e for e in entries}
    candidates = []
    release_days = {}
    for slug, record in metadata.items():
        if record.get('organization_country') != country:
            continue
        released = record.get('release_date')
        if not released:
            continue
        # Fail on malformed source dates rather than silently admitting previews.
        release_day = datetime.strptime(released, '%Y-%m-%d').date().isoformat()
        if release_day > today:
            continue
        name = record.get('name')
        if not name or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', slug):
            raise ValueError('Invalid model identity in leaderboard dataset')
        entry = by_slug.get(slug)
        if entry is None:
            entry = LeaderboardEntry(0, name, country,
                                     f'https://llm-stats.com/models/{slug}', {})
            print(f'    ++ discovered outside displayed table: {name}')
        entry.columns.update({
            'Released': record.get('release_label') or release_day,
            'Organization': record.get('organization') or '',
            'Input $/M': str(record['input_price']) if record.get('input_price') is not None else '—',
            'Output $/M': str(record['output_price']) if record.get('output_price') is not None else '—',
        })
        entry.release_date = release_day
        candidates.append(entry)
        release_days[entry.url] = release_day
    if not candidates:
        raise ValueError(f'No released {country} models in source dataset')
    # Research has a bounded per-run budget. Newly released models must not
    # sit behind hundreds of older rows (especially retained catalog releases).
    candidates.sort(key=lambda e: release_days[e.url], reverse=True)
    return dedupe_superseded_versions(candidates)


@preconditions(page='page')
@functools.lru_cache(maxsize=1)  # one choice per run: both countries read the same copy
def freshest_metadata(page) -> Dict[str, Dict[str, Any]]:
    """The most complete source dataset over several loads of the leaderboard.

    llm-stats serves cached copies of different ages, sometimes within one run.
    On December 24, 26 and 27, 2026 the older copy lacked Claude Opus 5.6, which
    kept it off the board. New releases only add models, so the largest copy is
    taken as the newest. A load that fails is skipped; the caller reads its own.
    """
    copies = [{}]
    for _ in range(SOURCE_LOADS):
        try:
            page.goto(LEADERBOARD_URL, timeout=60000)
            page.wait_for_load_state("domcontentloaded")
            copies.append(extract_leaderboard_metadata(page))
        except (PlaywrightError, ValueError) as error:
            print(f"  Skipping one source copy: {error}")
    print(f"  Source copies: {[len(copy) for copy in copies[1:]]} models")
    return max(copies, key=len)


@preconditions(page='page', origin_code='text', timeout='positive')
def wait_for_country_rows(page, origin_code: str, timeout: float = 20.0) -> bool:
    """Wait until every table row belongs to the filtered country.

    The filter re-renders the table asynchronously. A fixed pause that is too
    short leaves rows from the other country in place, and the scrape then
    refuses to publish. Returns False when the wait cannot confirm the filter;
    the caller keeps its fixed pause and the per-row country check still guards.
    """
    try:
        countries = {slug: record.get('organization_country')
                     for slug, record in extract_leaderboard_metadata(page).items()}
    except Exception:
        return False
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            links = [row.query_selector("a") for row in page.query_selector_all("tbody tr")]
            # A row whose link has not rendered yet is not confirmed: it maps to no country.
            slugs = [(link.get_attribute("href") or "").rstrip('/').rsplit('/', 1)[-1] if link else ""
                     for link in links]
        except Exception:
            slugs = []  # the table is mid-render; look again
        if slugs and all(countries.get(slug) == origin_code for slug in slugs):
            return True
        time.sleep(0.5)
    return False


@preconditions(page='page', country_name='text', origin_code='text', max_models='int', stage='text')
def scrape_country_leaderboard(
    page,
    country_name: str,
    origin_code: str,
    max_models: int = 10,
    stage: str = "basic"
) -> Tuple[List[LeaderboardEntry], List[str], List[str]]:
    """
    Scrape top-10 models for a country from the leaderboard.
    """
    print(f"\nScraping {country_name} ({origin_code})...")
    
    freshest = freshest_metadata(page) if stage == 'metadata' else {}

    # Navigate to leaderboard
    page.goto(LEADERBOARD_URL, timeout=60000)
    page.wait_for_load_state("domcontentloaded")
    time.sleep(3)
    
    # Apply country filter. The exact selector is brittle — llm-stats sometimes
    # ships the filter as a labelled button, sometimes as a generic dropdown
    # trigger. Try a few shapes before giving up so a UI rename on their side
    # doesn't silently produce empty results.
    country_button_selectors = [
        "button:has-text('Country')",
        "button:has-text('country')",
        "[role='button']:has-text('Country')",
        "[data-testid*='country']",
    ]
    country_button = None
    for selector in country_button_selectors:
        try:
            country_button = page.wait_for_selector(selector, timeout=5000)
            if country_button:
                break
        except Exception:
            continue
    if not country_button:
        print(
            f"ERROR: Could not find the Country filter trigger on llm-stats. "
            f"The page DOM may have changed. Tried: {country_button_selectors}. "
            f"Update country_button_selectors in scrape_country_leaderboard()."
        )
        return [], [], []
    country_button.click()
    time.sleep(1)

    # Try different selectors for country option (flag emoji + name, or just name).
    country_selectors = [
        f"text='🇨🇳 {country_name}'",
        f"text='🇺🇸 {country_name}'",
        f"text='{country_name}'",
        f"[role='option']:has-text('{country_name}')",
        f"button:has-text('{country_name}')",
    ]

    country_option = None
    for selector in country_selectors:
        try:
            country_option = page.wait_for_selector(selector, timeout=5000)
            if country_option:
                break
        except Exception:
            continue

    if not country_option:
        print(
            f"ERROR: Could not find the {country_name} option in the country filter. "
            f"The dropdown DOM or labels may have changed. Tried: {country_selectors}. "
            f"Update country_selectors in scrape_country_leaderboard()."
        )
        return [], [], []

    country_option.click()
    if not wait_for_country_rows(page, origin_code):
        time.sleep(2)

    # Extract all table headers
    header_elements = page.query_selector_all("thead th")
    all_headers = [h.inner_text().strip() for h in header_elements]
    print(f"  Found {len(all_headers)} columns")
    
    # The configured benchmark list is the only import allowlist.
    supported = {canonicalize_benchmark_name(alias)
                 for component in load_config()['benchmarks'] for alias in component['aliases']}
    benchmark_headers = [h for h in all_headers if canonicalize_benchmark_name(h) in supported]
    retained_headers = set(benchmark_headers) | MODEL_FIELDS | {'Rank', 'Input', 'Output', 'Created', 'Description'}
    metadata = extract_leaderboard_metadata(page) if stage == 'metadata' or 'Released' not in all_headers else None
    if metadata is not None and len(freshest) > len(metadata):
        metadata = {**metadata, **freshest}
    metadata_fields = {'Released': 'release_date', 'Input $/M': 'input_price',
                       'Output $/M': 'output_price', 'Organization': 'organization'}
    
    # Extract rows
    rows = page.query_selector_all("tbody tr")
    print(f"  Found {len(rows)} rows")
    if stage == 'metadata':
        print(f"  Source dataset: {len(metadata)} models before country/release filtering")
    
    candidates: List[LeaderboardEntry] = []
    # Parse every row rather than stopping at max_models, so that models dropped
    # by the released-only filter below — or by the superseded-version dedupe
    # after the loop — are backfilled by the next-ranked model instead of
    # shrinking the cohort. The dedupe cannot run inline because the newer
    # sibling is not guaranteed to rank above the older one.
    for i, row in enumerate(rows):
        # Get model link
        link_elem = row.query_selector("a")
        if not link_elem:
            continue
        
        name = link_elem.inner_text().strip()
        url = link_elem.get_attribute("href")
        if stage == 'metadata':
            print(f"    source row {i + 1}: {name} ({url})")
        if not url.startswith("http"):
            url = f"https://llm-stats.com{url}"
        
        # Extract all cell values
        cells = row.query_selector_all("td")
        columns = {}
        
        for col_idx, header in enumerate(all_headers):
            if header not in retained_headers:
                continue
            if col_idx < len(cells):
                raw_value = cells[col_idx].inner_text().strip()
                # Special handling for Multimodal column: llm-stats renders this
                # as an icon (no readable text), so we have to look at the cell's
                # inner HTML to decide Yes/No. The class names below are llm-stats'
                # current Lucide icon set; if they ever swap icon libraries we
                # need to fall back to checking aria-label / title / role attrs.
                if header == "Multimodal":
                    html = cells[col_idx].inner_html().lower()

                    # Positive signals: a check icon, a generic "yes/true/supported"
                    # label, or a green colour utility class.
                    positive_signals = (
                        "lucide-check", "icon-check", "checkmark",
                        "text-green", "text-emerald", "fill-green",
                        'aria-label="yes"', 'aria-label="true"', 'aria-label="supported"',
                        'title="yes"', 'title="true"', 'title="supported"',
                    )

                    # Negative signals: an X / close icon, an explicit no/false
                    # label, or a grey/neutral colour utility class.
                    negative_signals = (
                        "lucide-x", "lucide-close", "icon-x", "icon-close",
                        "text-gray", "text-neutral", "text-slate", "text-zinc",
                        'aria-label="no"', 'aria-label="false"',
                        'title="no"', 'title="false"',
                    )

                    is_checkmark = any(sig in html for sig in positive_signals)
                    is_x = any(sig in html for sig in negative_signals)

                    if is_checkmark and not is_x:
                        raw_value = "Yes"
                    elif is_x or (raw_value in ["", "-"]):
                        raw_value = "No"
                    
                columns[header] = raw_value
        
        if metadata is not None:
            model_id = url.rstrip('/').rsplit('/', 1)[-1]
            record = metadata.get(model_id)
            if not record or 'release_date' not in record:
                raise ValueError(f'Missing release metadata for {name}; refusing to publish this scrape')
            if record.get('organization_country') != origin_code:
                raise ValueError(f'Country metadata mismatch for {name}; refusing to publish this scrape')
            for header, field in metadata_fields.items():
                value = record.get(field)
                columns[header] = str(value) if value is not None else '—'

        # Released-only filter: unreleased preview/checkpoint models show no
        # date in llm-stats' Released column ("-"). They have no pricing and
        # often selective benchmark reporting, so they distort the rankings —
        # exclude them from the cohort entirely.
        released = columns.get("Released", "").strip()
        if released in ("", "-", "—", "–"):
            print(f"    -- skipping {name}: no release date (unreleased)")
            continue

        candidates.append(LeaderboardEntry(
            rank=len(candidates) + 1,
            name=name,
            country=origin_code,
            url=url,
            columns=columns
        ))

    if stage == 'metadata':
        entries = discover_released_models(
            candidates, metadata, origin_code, datetime.now(timezone.utc).date().isoformat(),
            read_catalog())
    else:
        entries = dedupe_superseded_versions(candidates)[:max_models]
    for position, entry in enumerate(entries, 1):
        entry.rank = position
        print(f"    {position}. {entry.name}")

    if stage != 'metadata' and len(entries) < max_models:
        print(
            f"  WARNING: only {len(entries)} of {max_models} models left for "
            f"{origin_code} after filtering ({len(candidates)} rows parsed). "
            f"Scoring assumes a cohort of {max_models}."
        )

    imported_headers = [h for h in all_headers if h in retained_headers]
    if metadata is not None:
        imported_headers += [h for h in metadata_fields if h not in imported_headers]
    return entries, imported_headers, benchmark_headers


@preconditions(page='page')
def scrape_global_leaderboard(page) -> Dict[str, int]:
    """
    Scrape global leaderboard (no country filter) to get llm-stats rankings.
    Returns a dict mapping model names to their global ranking.
    """
    print(f"\nScraping global leaderboard (no country filter)...")
    
    # Navigate to leaderboard
    page.goto(LEADERBOARD_URL, timeout=60000)
    page.wait_for_load_state("domcontentloaded")
    time.sleep(3)
    
    # No country filter - just extract all models and their positions
    rows = page.query_selector_all("tbody tr")
    print(f"  Found {len(rows)} rows in global leaderboard")
    
    global_rankings = {}
    for i, row in enumerate(rows):
        # Get model link
        link_elem = row.query_selector("a")
        if not link_elem:
            continue
        
        name = link_elem.inner_text().strip()
        # Rank is based on row position (1-indexed)
        global_rankings[name] = i + 1
    
    return global_rankings


@preconditions(page='page', entries='sequence', known_benchmark_headers='?sequence', canonical_header_map='?mapping')
def enrich_with_metadata(
    page,
    entries: List[LeaderboardEntry],
    known_benchmark_headers: Optional[List[str]] = None,
    canonical_header_map: Optional[Dict[str, str]] = None,
) -> Tuple[List[LeaderboardEntry], List[str]]:
    """Extract metadata and detail-page benchmark scores from model detail pages.

    Pulls the meta description (as before) plus every benchmark score embedded in the
    detail page's flight payload. Scores that match an existing leaderboard header
    (fuzzy match via canonicalize_benchmark_name) fill in missing cells only; scores
    for benchmarks the leaderboard doesn't expose become new headers.

    Returns (entries, new_headers) where new_headers is the ordered list of benchmark
    names discovered on detail pages that were not already in known_benchmark_headers.
    """
    print(f"\nEnriching {len(entries)} models with descriptions and detail benchmarks...")

    if canonical_header_map is None:
        canonical_header_map = {}
    # Seed the canonical map from any already-known leaderboard headers so we can
    # detect fuzzy matches and fill blanks instead of creating duplicate columns.
    for header in (known_benchmark_headers or []):
        canonical_header_map.setdefault(canonicalize_benchmark_name(header), header)

    new_headers: List[str] = []

    for i, entry in enumerate(entries):
        print(f"  [{i+1}/{len(entries)}] {entry.name}")

        try:
            page.goto(entry.url, timeout=60000)
            page.wait_for_load_state("domcontentloaded")
            time.sleep(1)

            # Extract meta description
            try:
                desc_elem = page.query_selector("meta[name='description']")
                if desc_elem:
                    desc = desc_elem.get_attribute("content")
                    if desc:
                        entry.columns["description"] = desc[:200]
            except Exception:
                pass

            # Extract benchmark scores from the embedded flight payload
            detail_scores = extract_detail_benchmarks(page)
            for detail_name, detail_value in detail_scores.items():
                if is_artifact_header(detail_name):
                    print(f"    -- ignoring artifact header: {detail_name!r}")
                    continue
                canon = canonicalize_benchmark_name(detail_name)
                if not canon:
                    continue

                if canon in canonical_header_map:
                    # Known benchmark — fill in only if the existing cell is blank.
                    canonical_key = canonical_header_map[canon]
                    existing = entry.columns.get(canonical_key, "")
                    if existing in MISSING_VALUE_MARKERS:
                        entry.columns[canonical_key] = detail_value
                else:
                    # Brand-new benchmark — add it as a new column, using the
                    # detail-page name verbatim.
                    canonical_header_map[canon] = detail_name
                    entry.columns[detail_name] = detail_value
                    new_headers.append(detail_name)

        except Exception as e:
            print(f"    Warning: Failed to fetch metadata - {e}")
            continue

    return entries, new_headers


@preconditions(models_path='path')
def backup_models_json(models_path: Path) -> Path:
    """Create timestamped backup of models.json."""
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%S")
    backup_path = models_path.with_name(f"models.backup-{timestamp}.json")
    
    if models_path.exists():
        shutil.copy2(models_path, backup_path)
        print(f"Created backup: {backup_path.name}")
    
    return backup_path


@preconditions(us_entries='sequence', cn_entries='sequence', all_headers='sequence', benchmark_headers='sequence', participation='?mapping', max_participation='?int', min_avg_iq='?number', max_avg_iq='?number', min_value='?number', max_value='?number', benchmark_min_max='?mapping', qualified_benchmarks='?set', scoring_parameters='?mapping')
def build_history_entry(
    us_entries: List[LeaderboardEntry],
    cn_entries: List[LeaderboardEntry],
    all_headers: List[str],
    benchmark_headers: List[str],
    participation: Optional[Dict[str, int]] = None,
    max_participation: Optional[int] = None,
    min_avg_iq: Optional[float] = None,
    max_avg_iq: Optional[float] = None,
    min_value: Optional[float] = None,
    max_value: Optional[float] = None,
    benchmark_min_max: Optional[Dict[str, tuple]] = None,
    qualified_benchmarks: Optional[set] = None,
    scoring_result: Optional[Any] = None,
    scoring_parameters: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build models.json history entry from scraped data.

    `scoring_parameters` is ScoringResult.to_snapshot(): the qualified set and
    bounds the pool was scored with. The published rows are the top 10 per
    country, not the pool, so without it a later re-score (backfill) cannot
    reproduce these numbers."""
    # Get timezone-aware timestamp
    now_local = datetime.now()
    now_utc = datetime.now(timezone.utc)
    offset_seconds = (now_local - now_utc.replace(tzinfo=None)).total_seconds()
    offset_hours = int(offset_seconds / 3600)
    offset_minutes = int((abs(offset_seconds) % 3600) / 60)
    tz_sign = '+' if offset_hours >= 0 else '-'
    tz_str = f"{tz_sign}{abs(offset_hours):02d}:{offset_minutes:02d}"
    timestamp = now_local.strftime(f"%Y-%m-%dT%H:%M:%S{tz_str}")

    def entry_to_row(entry: LeaderboardEntry) -> Dict[str, Any]:
        """Convert LeaderboardEntry to models.json row format."""
        scores = scoring_result.scores_for(entry) if scoring_result is not None else calculate_derived_scores(
            entry,
            benchmark_headers,
            participation,
            max_participation,
            min_avg_iq,
            max_avg_iq,
            min_value,
            max_value,
            benchmark_min_max=benchmark_min_max,
            qualified_benchmarks=qualified_benchmarks,
        )

        # Get organization from table column, description from metadata enrichment
        organization = entry.columns.get("Organization", "")
        description = entry.columns.get("description", "")
        released = entry.columns.get("Released", "")

        row = {
            "model": entry.name,
            "organization": organization,
            "link": entry.url,
            "origin": entry.country,
            "description": description,
            "created": released,
            "avgIq": scores["avgIq"],
            "value": scores["value"],
            "unified": scores["unified"],
            # Coverage of the qualified benchmark set this model was scored on,
            # and whether it was kept only to avoid publishing a short team.
            "coverage": entry.columns.get("_coverage", ""),
            "provisional": entry.columns.get("_provisional") == "true",
        }

        # Add all raw column values (preserve original keys without modification)
        for header, value in entry.columns.items():
            if not header.strip():
                continue
            # Don't duplicate fields we already added
            if header in ["Organization", "description", "Released"]:
                continue
            # Provenance dict needs its inner keys space-stripped to match
            # the score keys on this row (see below for the score-key rule).
            if header in ("_coverage", "_provisional"):
                continue
            if header == "_provenance" and isinstance(value, dict):
                row["_provenance"] = {
                    inner.replace(" ", ""): entry_val
                    for inner, entry_val in value.items()
                }
                continue
            # Keep original header format for all other columns
            key = header.replace(" ", "")
            if key not in row:
                row[key] = value

        from avg_iq_benchmarks import selected_columns
        return selected_columns(row)
    
    us_rows = [entry_to_row(e) for e in us_entries]
    cn_rows = [entry_to_row(e) for e in cn_entries]
    
    entry: Dict[str, Any] = {
        "timestamp": timestamp,
        "teams": {
            "US": us_rows,
            "CN": cn_rows
        }
    }
    if scoring_parameters:
        entry["scoring"] = scoring_parameters
    return entry


@preconditions(new_entry='mapping', history='sequence')
def retain_model_metadata(new_entry, history):
    """Fill sparse scrape metadata from earlier exact-model profiles, never prices."""
    from avg_iq_benchmarks import MODEL_FIELDS
    fields = MODEL_FIELDS - {
        'model', 'origin', 'Input$/M', 'Output$/M', 'Input $/M', 'Output $/M',
        'llm-stats ranking',
    }
    missing = MISSING_VALUE_MARKERS | {'Unknown'}
    timestamp = datetime.fromisoformat(new_entry['timestamp'].replace('Z', '+00:00'))
    for snapshot in history:
        if datetime.fromisoformat(snapshot['timestamp'].replace('Z', '+00:00')) >= timestamp:
            continue
        for country, rows in new_entry['teams'].items():
            previous = {row['model']: row for row in snapshot['teams'].get(country, [])}
            for row in rows:
                old = previous.get(row['model'], {})
                for field in fields:
                    value, retained = row.get(field), old.get(field)
                    if (value is None or isinstance(value, str) and value.strip() in missing) and (
                        retained is not None and not (isinstance(retained, str) and retained.strip() in missing)
                    ):
                        row[field] = copy.deepcopy(retained)


@preconditions(models_path='path', new_entry='mapping')
def prepend_history(models_path: Path, new_entry: Dict[str, Any]):
    """Prepend new history entry to models.json."""
    for country in ('US', 'CN'):
        rows = new_entry.get('teams', {}).get(country)
        if not isinstance(rows, list) or not rows:
            raise ValueError(f'Refusing to publish empty or missing {country} roster')
    data = load_data(models_path)

    if 'history' not in data:
        data['history'] = []

    retain_model_metadata(new_entry, data['history'])
    data['history'].insert(0, new_entry)
    from avg_iq_benchmarks import load_config
    data.setdefault('metadata', {})['avgIqBenchmarks'] = [b['name'] for b in load_config()['benchmarks']]

    # Keep the static team badges in sync with the actual result. These were
    # once hand-written ("OVERALL WINNER" on the USA card) and went stale when
    # the lead changed hands — recompute from the new snapshot's top-10 totals
    # (same aggregation as the frontend and the OG/IG images).
    try:
        rows = [m for team in new_entry.get("teams", {}).values() for m in team]
        top10 = sorted(rows, key=lambda m: -float(m.get("unified", 0)))[:10]
        us_total = sum(float(m.get("unified", 0)) for m in top10 if m.get("origin") == "US")
        cn_total = sum(float(m.get("unified", 0)) for m in top10 if m.get("origin") == "CN")
        teams_meta = data.get("teams", {})
        if "usa" in teams_meta and "china" in teams_meta:
            if us_total == cn_total:
                teams_meta["usa"]["badge"] = teams_meta["china"]["badge"] = "TIED"
            else:
                teams_meta["usa"]["badge"] = "OVERALL WINNER" if us_total > cn_total else "RUNNER UP"
                teams_meta["china"]["badge"] = "OVERALL WINNER" if cn_total > us_total else "RUNNER UP"
    except Exception as e:
        print(f"Warning: could not recompute team badges ({e})")

    # Update footerText with the latest timestamp
    ts = new_entry.get("timestamp", "")
    if ts and "metadata" in data:
        try:
            from dateutil.parser import parse as parse_date
            dt = parse_date(ts)
            date_label = dt.strftime("%b %d, %Y").replace(" 0", " ")
        except Exception:
            date_label = ts[:10]
        data["metadata"]["footerText"] = (
            f"Data Audited {date_label} | Source: llm-stats.com | "
            "IQ = seventeen configured weights; missing results use the previous version's, else count as zero"
        )

    # Store observations once, then recompute every retained roster from them.
    save_data(data, models_path)
    from model_store import load_evidence
    from rescore_history import replay
    data = load_data(models_path)
    report = replay(data, load_evidence(models_path.parent / 'data/model_catalog.json'))
    save_data(data, models_path)
    from model_store import atomic_json
    atomic_json(models_path.parent / 'data/historical_benchmark_gaps.json', report['unresolved'])

    print(f"\n✅ Successfully prepended entry to models.json (+ wrote current.json)")


# URLs whose <lastmod> should get bumped every time the daily scraper runs.
# Static pages (about/privacy/terms) are intentionally excluded — their
# lastmod should only move when the content actually changes.
_DAILY_SITEMAP_URLS = {
    "https://usvschina.ai/",
    "https://usvschina.ai/history.html",
    "https://usvschina.ai/news.html",
}


_INDEX_META_DATE_PATTERN = re.compile(
    r'(<meta name="description"[^>]*content="[^"]*?Updated )([A-Z][a-z]+ \d{4})(\.")'
)


@preconditions(index_path='path', run_date='?text')
def update_index_meta_description(index_path: Path, run_date: Optional[str] = None) -> bool:
    """Rewrite the trailing "Updated <Month Year>." in index.html's meta description.

    The scraper runs daily; without this, the meta description (and the snippet
    Google / social previews show) drifts months out of date and starts hurting
    SEO/AEO trust signals. We anchor the rewrite on a tight regex so unrelated
    meta tags are untouched.
    """
    if not index_path.exists():
        print(f"Warning: {index_path.name} not found; skipping meta-description update.")
        return False

    if run_date:
        try:
            from dateutil.parser import parse as parse_date
            dt = parse_date(run_date)
        except Exception:
            dt = datetime.now()
    else:
        dt = datetime.now()

    new_label = dt.strftime("%B %Y")  # e.g. "April 2026"
    src = index_path.read_text(encoding="utf-8")

    match = _INDEX_META_DATE_PATTERN.search(src)
    if not match:
        print(f"Warning: meta description in {index_path.name} did not match expected "
              f"'Updated <Month Year>.' pattern; left unchanged.")
        return False

    if match.group(2) == new_label:
        return False  # already current; no rewrite needed

    new_src = _INDEX_META_DATE_PATTERN.sub(rf"\g<1>{new_label}\g<3>", src, count=1)
    index_path.write_text(new_src, encoding="utf-8")
    print(f"Updated index.html meta description: {match.group(2)} → {new_label}")
    return True


# Year-bearing strings that must not rot across a New Year rollover. Applied
# to every public page on each daily run — no manual bump needed. Patterns are
# anchored on the surrounding words so unrelated four-digit numbers (scores,
# benchmark names like "AIME 2025") are never touched.
_PAGE_YEAR_PATTERNS = (
    re.compile(r"(Compare Top AI Models )\d{4}"),
    re.compile(r"(AI Race Timeline )\d{4}"),
    re.compile(r"(&copy; )\d{4}( US vs CHINA AI)"),
)


@preconditions(paths='sequence', run_date='?text')
def update_page_years(paths: List[Path], run_date: Optional[str] = None) -> bool:
    """Rewrite the year in titles/OG tags/footers on every page to the run year.

    "Compare Top AI Models 2025" was still shipping in social previews in
    Aug 2026 — this keeps those strings current automatically at each rollover.
    Returns True if any file changed.
    """
    if run_date:
        try:
            from dateutil.parser import parse as parse_date
            year = parse_date(run_date).strftime("%Y")
        except Exception:
            year = datetime.now().strftime("%Y")
    else:
        year = datetime.now().strftime("%Y")

    changed_any = False
    for path in paths:
        if not path.exists():
            continue
        src = path.read_text(encoding="utf-8")
        new_src = src
        for pat in _PAGE_YEAR_PATTERNS:
            new_src = pat.sub(lambda m: m.group(1) + year + (m.group(2) if m.lastindex and m.lastindex > 1 else ""), new_src)
        if new_src != src:
            path.write_text(new_src, encoding="utf-8")
            print(f"Updated year strings in {path.name} → {year}")
            changed_any = True
    return changed_any


@preconditions(sitemap_path='path', run_date='?text')
def update_sitemap_lastmod(sitemap_path: Path, run_date: Optional[str] = None) -> bool:
    """Bump <lastmod> to today on every URL in _DAILY_SITEMAP_URLS.

    Parses the sitemap as plain text so we don't need an XML dependency and so
    the diff stays tight (only the dates change, indentation preserved).
    Returns True if the file was rewritten, False if nothing needed updating or
    the sitemap is missing.
    """
    if not sitemap_path.exists():
        print(f"Warning: sitemap {sitemap_path.name} not found; skipping lastmod update.")
        return False

    today = run_date or datetime.now().strftime("%Y-%m-%d")
    lines = sitemap_path.read_text(encoding="utf-8").splitlines(keepends=True)

    rewritten: List[str] = []
    current_loc: Optional[str] = None
    changed = False

    loc_pattern = re.compile(r"<loc>\s*([^<]+?)\s*</loc>")
    lastmod_pattern = re.compile(r"(<lastmod>)\s*[^<]*\s*(</lastmod>)")

    for line in lines:
        loc_match = loc_pattern.search(line)
        if loc_match:
            current_loc = loc_match.group(1).strip()
            rewritten.append(line)
            continue

        if current_loc in _DAILY_SITEMAP_URLS and lastmod_pattern.search(line):
            previous = re.search(r'<lastmod>\s*([^<]+)', line).group(1).strip()
            new_line = lastmod_pattern.sub(rf"\g<1>{max(previous, today)}\g<2>", line)
            if new_line != line:
                changed = True
            rewritten.append(new_line)
            continue

        rewritten.append(line)

    if changed:
        sitemap_path.write_text("".join(rewritten), encoding="utf-8")
        print(f"Updated sitemap lastmod → {today} on {len(_DAILY_SITEMAP_URLS)} daily URLs")
    return changed


@preconditions(path='path', run_date='text')
def update_llms_metadata(path: Path, run_date: str) -> bool:
    """Keep the AI resource map aligned with the snapshot and benchmark config."""
    if not path.exists():
        return False
    source = path.read_text(encoding='utf-8')
    updated = re.sub(r'^Updated: .*$', 'Updated: ' + run_date, source, flags=re.MULTILINE)
    names = ''.join('- ' + b['name'] + '\n' for b in load_config()['benchmarks'])
    updated = re.sub(r'(?<=<!-- benchmark-names:start -->\n).*?(?=<!-- benchmark-names:end -->)',
                     lambda _: names, updated, flags=re.DOTALL)
    if updated == source:
        return False
    path.write_text(updated, encoding='utf-8')
    return True


@preconditions(page='page', country_name='text', origin_code='text', stage='text')
def load_country(page, country_name, origin_code, stage):
    """Retry only read-only leaderboard acquisition, before enrichment or writes."""
    for attempt in range(3):
        try:
            result = scrape_country_leaderboard(
                page, country_name, origin_code, max_models=COHORT_POOL_SIZE, stage=stage)
            if not result[0]:
                raise ValueError(f"Empty {origin_code} leaderboard after country filtering")
            return result
        except (PlaywrightError, ValueError) as error:
            if attempt == 2:
                raise
            delay = 5 * (attempt + 1)
            print(f"Retrying {origin_code} leaderboard in {delay}s: {error}")
            time.sleep(delay)


@preconditions(args='namespace')
def run_scraper(args):
    """Main scraper execution."""
    workspace_dir = Path(__file__).parent.parent
    models_path = workspace_dir / "models.json"
    
    # Determine stage
    if args.leaderboard_basic:
        stage = "basic"
        stage_name = "Stage 1: Basic Leaderboard"
        stage_num = 1
    elif args.leaderboard_full:
        stage = "full"
        stage_name = "Stage 2: Full Leaderboard"
        stage_num = 2
    else:
        stage = "metadata"
        stage_name = "Stage 3: Full Scrape with Metadata"
        stage_num = 3
    
    print(f"\n{'='*80}")
    print(f"{stage_name}")
    print(f"{'='*80}")
    
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not args.debug)
        page = browser.new_page()
        
        try:
            # Scrape both countries
            us_entries, us_headers, us_benchmarks = load_country(page, "United States", "US", stage)
            cn_entries, cn_headers, cn_benchmarks = load_country(page, "China", "CN", stage)

            # Use US headers as canonical
            all_headers = us_headers
            benchmark_headers = us_benchmarks
            
            # Build participation weighting across combined entries (US + CN)
            combined_entries = us_entries + cn_entries
            participation_counts, max_participation = build_benchmark_participation(combined_entries, benchmark_headers)
            
            # Stage-specific behavior
            if stage == "basic":
                # Get global leaderboard rankings
                global_rankings = scrape_global_leaderboard(page)
                
                # Add llm-stats ranking to entries
                for entry in us_entries:
                    entry.columns["llm-stats ranking"] = str(global_rankings.get(entry.name, "N/A"))
                for entry in cn_entries:
                    entry.columns["llm-stats ranking"] = str(global_rankings.get(entry.name, "N/A"))
                
                # Combine and sort by leaderboard rank
                all_entries = us_entries + cn_entries
                def get_rank(entry):
                    rank_str = entry.columns.get("llm-stats ranking", "N/A")
                    if rank_str == "N/A":
                        return float('inf')
                    try:
                        return int(rank_str)
                    except ValueError:
                        return float('inf')
                
                all_entries.sort(key=get_rank)
                
                # Update entry.rank to be the llm-stats ranking
                for entry in all_entries:
                    rank_str = entry.columns.get("llm-stats ranking", "N/A")
                    if rank_str != "N/A":
                        try:
                            entry.rank = int(rank_str)
                        except ValueError:
                            pass
                
                print(format_table(
                    all_entries,
                    "🏆 Top 20 Models (US + China) Sorted by Leaderboard Rank",
                    ["Country", "URL"],
                    max_col_width=15,
                    include_derived=False,
                    rank_column_name="Rank"
                ))
                
                print("\nWriting CSV files...")
                write_csv(all_entries, workspace_dir / f"stage{stage_num}_combined.csv", ["llm-stats ranking", "Country", "URL"], include_derived=False, rank_column_name="Leaderboard Rank")
                write_csv(us_entries, workspace_dir / f"stage{stage_num}_us.csv", ["llm-stats ranking", "Country", "URL"], include_derived=False, rank_column_name="Leaderboard Rank")
                write_csv(cn_entries, workspace_dir / f"stage{stage_num}_cn.csv", ["llm-stats ranking", "Country", "URL"], include_derived=False, rank_column_name="Leaderboard Rank")
                
            elif stage == "full":
                # Get global leaderboard rankings
                global_rankings = scrape_global_leaderboard(page)
                
                # Combine entries and compute global rank for reference
                all_entries = us_entries + cn_entries
                for entry in all_entries:
                    rank_value = global_rankings.get(entry.name, float('inf'))
                    entry.rank = rank_value if isinstance(rank_value, int) else float('inf')
                
                # Calculate min/max for each benchmark (normalize scores across all models)
                benchmark_min_max = {}
                for b in benchmark_headers:
                    # Exclude benchmarks with a single participant from normalization as well
                    if participation_counts.get(b, 0) <= 1:
                        continue
                    values = []
                    for e in all_entries:
                        raw_val = e.columns.get(b, "")
                        if raw_val and raw_val not in MISSING_VALUE_MARKERS:
                            values.append(parse_to_number(raw_val))
                    if values:
                        benchmark_min_max[b] = (min(values), max(values))
                
                # Calculate min/max for normalization (first pass with benchmark normalization)
                avg_iq_values = []
                value_values = []
                for e in all_entries:
                    scores = calculate_derived_scores(e, benchmark_headers, participation_counts, max_participation, benchmark_min_max=benchmark_min_max)
                    avg_iq_values.append(scores["avgIq"])
                    # Unpriced models are excluded from the Value bounds — see
                    # entry_has_pricing.
                    if entry_has_pricing(e):
                        value_values.append(scores["value"])
                
                min_avg_iq = min(avg_iq_values) if avg_iq_values else 0
                max_avg_iq = max(avg_iq_values) if avg_iq_values else 1
                min_value = min(value_values) if value_values else 0
                max_value = max(value_values) if value_values else 1
                
                # Sort by Unified (desc) using normalized AvgIQ and Value
                all_entries.sort(
                    key=lambda e: -calculate_derived_scores(
                        e,
                        benchmark_headers,
                        participation_counts,
                        max_participation,
                        min_avg_iq,
                        max_avg_iq,
                        min_value,
                        max_value,
                        benchmark_min_max=benchmark_min_max,
                    )["unified"]
                )
                
                # Only display: Rank, Model, Country, Organization + derived scores
                display_headers = ["Country", "Organization"]
                
                print(format_table(
                    all_entries,
                    "🏆 Top 20 Models (US + China) - Comparison with Derived Scores",
                    display_headers,
                    max_col_width=15,
                    model_col_extra=5,
                    include_derived=True,
                    benchmark_headers=benchmark_headers,
                    participation=participation_counts,
                    max_participation=max_participation,
                    min_avg_iq=min_avg_iq,
                    max_avg_iq=max_avg_iq,
                    min_value=min_value,
                    max_value=max_value,
                    benchmark_min_max=benchmark_min_max
                ))
                
                print("\nWriting CSV/JSON files...")
                write_csv(
                    all_entries,
                    workspace_dir / f"stage{stage_num}_combined.csv",
                    all_headers,
                    include_derived=True,
                    benchmark_headers=benchmark_headers,
                    participation=participation_counts,
                    max_participation=max_participation,
                    min_avg_iq=min_avg_iq,
                    max_avg_iq=max_avg_iq,
                    min_value=min_value,
                    max_value=max_value,
                    benchmark_min_max=benchmark_min_max,
                )
                write_csv(
                    us_entries,
                    workspace_dir / f"stage{stage_num}_us.csv",
                    all_headers,
                    include_derived=True,
                    benchmark_headers=benchmark_headers,
                    participation=participation_counts,
                    max_participation=max_participation,
                    min_avg_iq=min_avg_iq,
                    max_avg_iq=max_avg_iq,
                    min_value=min_value,
                    max_value=max_value,
                    benchmark_min_max=benchmark_min_max,
                )
                write_csv(
                    cn_entries,
                    workspace_dir / f"stage{stage_num}_cn.csv",
                    all_headers,
                    include_derived=True,
                    benchmark_headers=benchmark_headers,
                    participation=participation_counts,
                    max_participation=max_participation,
                    min_avg_iq=min_avg_iq,
                    max_avg_iq=max_avg_iq,
                    min_value=min_value,
                    max_value=max_value,
                    benchmark_min_max=benchmark_min_max,
                )
                # Combined JSON export in the same (Unified-desc) order
                write_json(
                    all_entries,
                    workspace_dir / f"stage{stage_num}_combined.json",
                    all_headers,
                    include_derived=True,
                    benchmark_headers=benchmark_headers,
                    participation=participation_counts,
                    max_participation=max_participation,
                    min_avg_iq=min_avg_iq,
                    max_avg_iq=max_avg_iq,
                    min_value=min_value,
                    max_value=max_value,
                    benchmark_min_max=benchmark_min_max,
                )

                # Create per-country Unified summaries and top-3 lists
                summaries: Dict[str, Dict[str, Any]] = {}
                per_country_rows: Dict[str, List[Dict[str, Any]]] = {"US": [], "CN": []}
                # Precompute unified for each entry with same normalization
                for e in all_entries:
                    s = calculate_derived_scores(
                        e,
                        benchmark_headers,
                        participation_counts,
                        max_participation,
                        min_avg_iq,
                        max_avg_iq,
                        min_value,
                        max_value,
                        benchmark_min_max=benchmark_min_max,
                    )
                    per_country_rows.setdefault(e.country, []).append({
                        "Model": e.name,
                        "Country": e.country,
                        "Unified": s["unified"],
                        "AvgIQ": s["avgIq"],
                        "Value": s["value"],
                    })

                aggregates_csv = workspace_dir / f"stage{stage_num}_country_aggregates.csv"
                with open(aggregates_csv, "w", newline="", encoding="utf-8") as f:
                    writer = csv.writer(f)
                    writer.writerow(["Country", "Models", "TotalUnified", "AvgUnified"])
                    for code, rows in per_country_rows.items():
                        if not rows:
                            continue
                        total = sum(r["Unified"] for r in rows)
                        avg = total / len(rows)
                        summaries[code] = {"country": code, "models": len(rows), "totalUnified": round(total, 2), "avgUnified": round(avg, 2)}
                        writer.writerow([code, len(rows), round(total, 2), round(avg, 2)])
                print(f"  Written to: {aggregates_csv.name}")

                # Top 3 per country JSON summary
                summary_json = workspace_dir / f"stage{stage_num}_summary.json"
                top3: Dict[str, List[Dict[str, Any]]] = {}
                for code, rows in per_country_rows.items():
                    rows_sorted = sorted(rows, key=lambda r: -r["Unified"])[:3]
                    top3[code] = rows_sorted
                with open(summary_json, "w", encoding="utf-8") as f:
                    json.dump({"aggregates": summaries, "top3": top3}, f, ensure_ascii=False, indent=2)
                print(f"  Written to: {summary_json.name}")

                # Print concise top-3 per country to console
                for code in ("US", "CN"):
                    if code in top3:
                        print(f"Top 3 {code} by Unified:")
                        for i, r in enumerate(top3[code], 1):
                            print(f"  {i}. {r['Model']} — Unified {r['Unified']:.2f}")
                
            else:  # metadata stage
                # Enrich detail pages. Share one canonical-name map across both countries
                # so a benchmark first discovered for a US model isn't duplicated when
                # the same name shows up for a CN model.
                canonical_header_map: Dict[str, str] = {}
                us_entries, us_new_headers = enrich_with_metadata(
                    page, us_entries, benchmark_headers, canonical_header_map
                )
                cn_entries, cn_new_headers = enrich_with_metadata(
                    page, cn_entries, benchmark_headers + us_new_headers, canonical_header_map
                )

                # Merge new benchmarks into the working header lists
                discovered_headers: List[str] = []
                for h in us_new_headers + cn_new_headers:
                    if h not in benchmark_headers and h not in discovered_headers:
                        discovered_headers.append(h)
                if discovered_headers:
                    print(f"\nDiscovered {len(discovered_headers)} new benchmarks on detail pages:")
                    for h in discovered_headers:
                        print(f"  + {h}")
                    benchmark_headers = benchmark_headers + discovered_headers
                    all_headers = all_headers + discovered_headers

                combined_entries = us_entries + cn_entries

                # Research and scoring both use the configured seventeen components.
                # -------------------------------------------------------------
                # Gap-Filling Pass — runs BEFORE Pass 1 so the scoring sees the
                # enriched data from the start. See docs/ai_gap_filling.md.
                # --no-gap-fill disables refresh and AI research. Direct sources
                # do not require OPENAI_API_KEY; all seventeen components are researched.
                # -------------------------------------------------------------
                if not getattr(args, "no_gap_fill", False):
                    from refresh_benchmark_sources import refresh_sources, persist_ai_findings
                    refresh_sources(combined_entries, write=not args.dry_run)
                    from rescore_history import fill_current_entries
                    # Exact results only: an inherited value must not stop
                    # research from looking for the model's own result.
                    fill_current_entries(combined_entries, datetime.now(timezone.utc).isoformat(), inherit=False)
                    scrape_run_ts = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
                    try:
                        # Budgets are spent in list order: board models and real
                        # new releases first, alternating countries. The entries
                        # are shared, so fills land in combined_entries.
                        from ingest_benchmark_findings import model_first_seen
                        from research_priority import plan_research
                        published = load_data(models_path)['history']
                        board = {row['model'] for rows in published[0]['teams'].values()
                                 for row in rows} if published else set()
                        research_order = plan_research(
                            combined_entries, board, model_first_seen(),
                            datetime.now(timezone.utc), load_config()['benchmarks'])
                        run_gap_filling_pass(
                            research_order,
                            max_calls=getattr(args, "gap_fill_max_calls", 10),
                            scraper_run_ts=scrape_run_ts,
                        )
                        if not args.dry_run:
                            persist_ai_findings(combined_entries)
                    except Exception as gap_err:
                        print(f"[gap-fill] pass crashed ({gap_err}); proceeding to Pass 1 unaffected")
                else:
                    print("\n[gap-fill] disabled by --no-gap-fill")

                from rescore_history import fill_current_entries
                evidence_headers = fill_current_entries(combined_entries, datetime.now(timezone.utc).isoformat())
                benchmark_headers += [h for h in evidence_headers if h not in benchmark_headers]
                all_headers += [h for h in evidence_headers if h not in all_headers]
                scoring = score_avg_iq_cohort(combined_entries, benchmark_headers)
                benchmark_headers = scoring.benchmark_headers
                participation_counts, max_participation = scoring.participation, scoring.max_participation
                min_avg_iq, max_avg_iq = scoring.min_avg_iq, scoring.max_avg_iq
                min_value, max_value = scoring.min_value, scoring.max_value
                benchmark_min_max = scoring.benchmark_min_max
                qualified_benchmarks = scoring.qualified_benchmarks

                # -----------------------------------------------------------------
                # Pick each country's published top 10 by Unified Score. A model
                # whose Avg IQ or Value cannot be calculated (no benchmark
                # results, or no public pricing) is never listed. Benchmark
                # coverage is otherwise descriptive; it never gates selection.
                # -----------------------------------------------------------------
                def _final_unified(e: LeaderboardEntry) -> float:
                    return scoring.scores_for(e)["unified"]

                def _scorable(e: LeaderboardEntry) -> bool:
                    s = scoring.scores_for(e, round_results=False)
                    return s["avgIq"] > 0 and s["value"] > 0

                def _coverage(e: LeaderboardEntry) -> int:
                    return scoring.coverage(e)[0]

                qualified_set = qualified_benchmarks or set()
                for e in combined_entries:
                    e.columns["_coverage"] = f"{_coverage(e)}/{len(qualified_set)}"
                    e.columns.pop("_provisional", None)

                print(f"\nSelecting {TEAM_SIZE} per country by Unified Score "
                      f"(US {len(us_entries)}, CN {len(cn_entries)}):")
                picked = {}
                for code, pool in (("US", us_entries), ("CN", cn_entries)):
                    chosen = select_team(pool, _final_unified, TEAM_SIZE, eligible=_scorable)
                    left_out = [e for e in pool if e not in chosen]
                    picked[code] = chosen
                    print(f"  {code}: {len(chosen)} chosen, {len(left_out)} left out")
                    for e in left_out:
                        reason = "" if _scorable(e) else " (no Avg IQ or Value: ineligible)"
                        print(f"     -- {e.name} — {_coverage(e)}/{len(qualified_set)}, "
                              f"unified {_final_unified(e):.1f}{reason}")
                us_entries = picked["US"]
                cn_entries = picked["CN"]
                combined_entries = us_entries + cn_entries

                print(f"\nFinal Top 10:")
                for i, e in enumerate(sorted(combined_entries, key=_final_unified, reverse=True)[:10], 1):
                    print(f"  {i:>2}. {e.name} ({e.country})")

                # -----------------------------------------------------------------
                # From here on, every helper is called with qualified_benchmarks, so
                # if Pass 2 ran it governs scoring. If Pass 2 fell back, the variable
                # stays None and the helpers behave exactly as Pass 1.
                # -----------------------------------------------------------------

                print(format_table(
                    us_entries,
                    "🇺🇸 United States - Top 10 Models (Enriched)",
                    all_headers,
                    max_col_width=args.max_col_width,
                    include_derived=True,
                    benchmark_headers=benchmark_headers,
                    participation=participation_counts,
                    max_participation=max_participation,
                    min_avg_iq=min_avg_iq,
                    max_avg_iq=max_avg_iq,
                    min_value=min_value,
                    max_value=max_value,
                    benchmark_min_max=benchmark_min_max,
                    qualified_benchmarks=qualified_benchmarks,
                    scoring_result=scoring,
                ))

                print(format_table(
                    cn_entries,
                    "🇨🇳 China - Top 10 Models (Enriched)",
                    all_headers,
                    max_col_width=args.max_col_width,
                    include_derived=True,
                    benchmark_headers=benchmark_headers,
                    participation=participation_counts,
                    max_participation=max_participation,
                    min_avg_iq=min_avg_iq,
                    max_avg_iq=max_avg_iq,
                    min_value=min_value,
                    max_value=max_value,
                    benchmark_min_max=benchmark_min_max,
                    qualified_benchmarks=qualified_benchmarks,
                    scoring_result=scoring,
                ))

                # Metadata stage used to also write stage3_us.csv and stage3_cn.csv,
                # but models.json is the real output and those CSVs were redundant
                # clutter. They're intentionally not written here.

            # Write JSON if requested (or always for metadata stage, unless dry-run)
            if (args.write_json or stage == "metadata") and not args.dry_run:
                print("\nWriting JSON...")
                backup_path = backup_models_json(models_path)
                new_entry = build_history_entry(
                    us_entries,
                    cn_entries,
                    all_headers,
                    benchmark_headers,
                    participation_counts,
                    max_participation,
                    min_avg_iq,
                    max_avg_iq,
                    min_value,
                    max_value,
                    benchmark_min_max=benchmark_min_max,
                    qualified_benchmarks=qualified_benchmarks,
                    scoring_parameters=scoring.to_snapshot() if stage == "metadata" else None,
                    scoring_result=scoring if stage == "metadata" else None,
                )
                prepend_history(models_path, new_entry)

                # Bump sitemap.xml <lastmod> on the daily-refresh URLs so crawlers
                # actually see the new content as fresh. Uses the new entry's
                # timestamp date so local-time / UTC don't drift apart.
                ts_iso = new_entry.get("timestamp", "")
                try:
                    run_date = ts_iso[:10] if ts_iso else datetime.now().strftime("%Y-%m-%d")
                    update_sitemap_lastmod(workspace_dir / "sitemap.xml", run_date=run_date)
                    update_llms_metadata(workspace_dir / "llms.txt", run_date=run_date)
                except Exception as sitemap_err:
                    print(f"Warning: could not update sitemap.xml: {sitemap_err}")

                # Refresh the "Updated <Month Year>" suffix in index.html's meta
                # description so SEO previews (Google / social cards) reflect the
                # current month, not whatever month the file was last hand-edited.
                try:
                    update_index_meta_description(workspace_dir / "index.html", run_date=run_date)
                    update_page_years(
                        [workspace_dir / p for p in
                         ("index.html", "history.html", "news.html", "about.html", "privacy.html", "terms.html")],
                        run_date=run_date,
                    )
                except Exception as meta_err:
                    print(f"Warning: could not update index.html meta description: {meta_err}")

                # The backup is a pre-write safety net — once prepend_history has
                # successfully rewritten models.json, git is the real recovery
                # mechanism and the backup is just noise in the workspace.
                try:
                    if backup_path and backup_path.exists():
                        backup_path.unlink()
                        print(f"Removed backup {backup_path.name} (models.json write succeeded)")
                except Exception as cleanup_err:
                    print(f"Warning: could not remove backup {backup_path.name}: {cleanup_err}")

                print(f"\nTimestamp: {new_entry['timestamp']}")
                print(f"US models: {len(us_entries)}")
                print(f"CN models: {len(cn_entries)}")
            elif args.dry_run and stage == "metadata":
                # In dry-run mode, still build the entry so we can preview it, but
                # don't touch models.json.
                new_entry = build_history_entry(
                    us_entries,
                    cn_entries,
                    all_headers,
                    benchmark_headers,
                    participation_counts,
                    max_participation,
                    min_avg_iq,
                    max_avg_iq,
                    min_value,
                    max_value,
                    benchmark_min_max=benchmark_min_max,
                    qualified_benchmarks=qualified_benchmarks,
                )
                dry_path = workspace_dir / f"stage{stage_num}_dryrun.json"
                with open(dry_path, "w", encoding="utf-8") as f:
                    json.dump(new_entry, f, ensure_ascii=False, indent=2)
                print(f"\n[dry-run] Preview entry written to {dry_path.name} (models.json NOT modified)")
                print(f"Timestamp: {new_entry['timestamp']}")
                print(f"US models: {len(us_entries)}")
                print(f"CN models: {len(cn_entries)}")
                print(f"Benchmarks in final set: {len(benchmark_headers)}")
            
        finally:
            browser.close()


@preconditions()
def main():
    parser = argparse.ArgumentParser(
        description="Scrape llm-stats.com leaderboard with staged architecture"
    )
    
    parser.add_argument(
        "--leaderboard-basic",
        action="store_true",
        help="Stage 1: Extract basic leaderboard data (rank, name, country, URL)"
    )
    
    parser.add_argument(
        "--leaderboard-full",
        action="store_true",
        help="Stage 2: Extract all leaderboard columns with derived scores"
    )
    
    parser.add_argument(
        "--write-json",
        action="store_true",
        help="Write output to models.json (auto-enabled for Stage 3)"
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run the pipeline without modifying models.json. Metadata stage writes "
             "a preview to stageN_dryrun.json instead."
    )
    
    parser.add_argument(
        "--max-col-width",
        type=int,
        default=36,
        help="Maximum column width for table output (default: 36)"
    )
    
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Run browser in visible mode (not headless)"
    )

    parser.add_argument(
        "--no-gap-fill",
        action="store_true",
        help="Skip the AI gap-filling pass entirely. Pass 1 and Pass 2 still run."
    )

    parser.add_argument(
        "--gap-fill-max-calls",
        type=int,
        default=10,
        help="Maximum number of OpenAI calls per gap-filling pass (default: 10). "
             "0 applies cached fills only; set low (e.g. 2) for smoke testing."
    )

    args = parser.parse_args()
    
    run_scraper(args)


if __name__ == "__main__":
    main()
