#!/usr/bin/env python3
"""
curate_portfolio.py — Post-processing portfolio curator for portfolio_helper.py JSON reports.

Reads all portfolio_report_gemini_*_batch_*.json files in a folder, filters to keeps,
deduplicates near-identical scenes using scene_key, shortlists the highest-ranked
candidates, and makes ONE text-only Gemini call (no images re-sent) to:
  - Select the Top N (default: 20) images for a cohesive portfolio
  - Generate a Portfolio Title, Subtitle, and Theme Statement (+ alternative directions)
  - Sequence the selected images with curatorial roles (Opener, Anchor, Detail, Breather, Closer)
  - Write a complete Markdown editing checklist + structured JSON output

Usage:
    python curate_portfolio.py "G:/path/to/reports"
    python curate_portfolio.py "G:/path/to/reports" --top-n 20 --theme-hint "quiet moody autumn"
    python curate_portfolio.py "G:/path/to/reports" --dry-run
"""

import argparse
import glob
import json
import os
import re
import sys
import threading
import time
from datetime import datetime
from dotenv import load_dotenv
from google import genai
from google.genai import types

# ==========================================
# Configuration
# ==========================================
API_KEY = None
MODEL_NAME = "gemini-3.8-flash"  # fast & cheap for text-only curation; override with --model
DEFAULT_PATTERN = "portfolio_report_gemini_*_batch_*.json"
DEFAULT_TOP_N = 20
DEFAULT_SHORTLIST = 60
REQUEST_TIMEOUT_MS = 180_000     # 3 minutes (milliseconds)

TIER_RANK = {"hero": 4, "strong": 3, "supporting": 2, "archive": 1}


# ==========================================
# Loading, scoring, and deduplication
# ==========================================

def normalize_scene_key(key):
    """Normalizes scene_key for case/punctuation-insensitive duplicate grouping."""
    if not key or not isinstance(key, str):
        return ""
    cleaned = re.sub(r"[^a-z0-9]+", " ", key.lower()).strip()
    return cleaned


def compute_rank_tuple(item):
    """
    Returns a sortable tuple (higher is better) to break ties deterministically
    before sending finalists to the curator LLM.
    """
    t = item.get("technical_score") or 0
    c = item.get("composition_score") or 0
    a = item.get("artistic_score") or 0
    imp = item.get("impact_score") or 0

    raw_ps = item.get("portfolio_score")
    if isinstance(raw_ps, (int, float)):
        primary = float(raw_ps)
    else:
        # Fallback scaled to 0–100 if portfolio_score is missing
        count = 4 if item.get("impact_score") is not None else 3
        total = (t + c + a + imp) if count == 4 else (t + c + a)
        primary = (total / (count * 5)) * 100.0

    tier_val = TIER_RANK.get(str(item.get("portfolio_tier") or "").lower(), 0)
    ready_val = 1 if item.get("portfolio_ready") else 0
    return (primary, tier_val, ready_val, imp, a, c, t)


def display_score(item):
    """Returns portfolio_score (0–100) or computed fallback as an int/str."""
    ps = item.get("portfolio_score")
    if isinstance(ps, (int, float)):
        return int(round(ps))
    return int(round(compute_rank_tuple(item)[0]))


def format_themes(themes):
    if isinstance(themes, list):
        return ", ".join(str(t) for t in themes) if themes else "—"
    return str(themes) if themes else "—"


def load_batch_reports(folder_path, pattern):
    """Loads all matching batch JSON files and returns (all_items, report_files)."""
    search_glob = os.path.join(folder_path, pattern)
    files = sorted(set(glob.glob(search_glob)))
    all_items = []

    for fp in files:
        with open(fp, "r", encoding="utf-8") as f:
            data = json.load(f)

        if isinstance(data, dict) and isinstance(data.get("results"), list):
            items = data["results"]
        elif isinstance(data, list):
            items = data
        else:
            print(f"  Warning: skipping unrecognized JSON structure in {os.path.basename(fp)}")
            continue

        report_name = os.path.basename(fp)
        for item in items:
            if not isinstance(item, dict) or not item.get("filename"):
                continue
            enriched = dict(item)
            enriched["_source_report"] = report_name
            all_items.append(enriched)

    return all_items, files


def prepare_candidates(all_items, dedupe=True, shortlist_size=DEFAULT_SHORTLIST):
    """
    Filters keeps, removes duplicate filenames, optionally deduplicates by scene_key,
    ranks candidates, and returns (shortlist, stats).
    """
    keeps_raw = [it for it in all_items if it.get("keep")]
    discards_count = len(all_items) - len(keeps_raw)

    # Deduplicate exact same filename across overlapping reports (keep highest rank)
    by_filename = {}
    for it in keeps_raw:
        fn = it["filename"]
        if fn not in by_filename or compute_rank_tuple(it) > compute_rank_tuple(by_filename[fn]):
            by_filename[fn] = it
    unique_keeps = list(by_filename.values())
    dup_filenames_removed = len(keeps_raw) - len(unique_keeps)

    # Sort descending by rank
    unique_keeps.sort(key=compute_rank_tuple, reverse=True)

    # Deduplicate near-identical scenes using normalized scene_key
    deduped_scene_removed = []
    if dedupe:
        seen_scenes = set()
        filtered = []
        for it in unique_keeps:
            sk = normalize_scene_key(it.get("scene_key"))
            if sk and sk in seen_scenes:
                deduped_scene_removed.append(it["filename"])
                continue
            if sk:
                seen_scenes.add(sk)
            filtered.append(it)
    else:
        filtered = unique_keeps

    shortlist = filtered[:shortlist_size] if shortlist_size > 0 else filtered

    stats = {
        "total_evaluated": len(all_items),
        "discards": discards_count,
        "keeps_raw": len(keeps_raw),
        "dup_filenames_removed": dup_filenames_removed,
        "unique_keeps": len(unique_keeps),
        "scene_duplicates_removed": len(deduped_scene_removed),
        "scene_duplicate_files": deduped_scene_removed,
        "pool_after_dedupe": len(filtered),
        "shortlist_size": len(shortlist),
    }
    return shortlist, stats


def compact_candidate_for_llm(item):
    """Strips heavy editing text so the text-only curator call stays cheap and focused."""
    return {
        "filename": item.get("filename"),
        "portfolio_score": display_score(item),
        "portfolio_tier": item.get("portfolio_tier"),
        "portfolio_ready": item.get("portfolio_ready"),
        "edit_effort": item.get("edit_effort"),
        "scores": {
            "T": item.get("technical_score"),
            "C": item.get("composition_score"),
            "A": item.get("artistic_score"),
            "I": item.get("impact_score"),
        },
        "category": item.get("category"),
        "mood": item.get("mood"),
        "lighting": item.get("lighting"),
        "palette": item.get("palette"),
        "themes": item.get("themes"),
        "subject_scale": item.get("subject_scale"),
        "orientation": item.get("orientation"),
        "scene_key": item.get("scene_key"),
        "title": item.get("title"),
        "description": item.get("description"),
        "standout_reason": item.get("standout_reason"),
    }


# ==========================================
# Curator LLM call
# ==========================================

def build_curator_prompt(candidates, top_n, theme_hint=None):
    target_n = min(top_n, len(candidates))
    hint_block = (
        f"\nUSER THEME/DIRECTION GUIDANCE:\n{theme_hint.strip()}\n"
        if theme_hint and theme_hint.strip()
        else ""
    )

    compact_json = json.dumps(
        [compact_candidate_for_llm(c) for c in candidates],
        indent=2,
        ensure_ascii=False,
    )

    return f"""Role: Museum photo curator & portfolio editor.

TASK:
From the candidate photograph metadata below (NO images attached), select EXACTLY {target_n} photographs to form the strongest, most cohesive gallery portfolio.
{hint_block}
CURATION RULES:
1. Prioritize overall quality (portfolio_score, portfolio_tier, T/C/A/I scores) AND thematic/visual cohesion (mood, lighting, palette, themes).
2. Avoid near-duplicate scenes (check scene_key, description, and title carefully).
3. Build visual pacing and variety across subject_scale (wide, medium, close-up, macro) and orientation when quality allows.
4. Sequence the {target_n} images deliberately from 1 to {target_n}, assigning each a role from:
   Opener, Anchor, Supporting, Detail, Breather, Closer.
   - Open with an unmistakable, inviting hero frame.
   - Close with a resonant, lingering image.
5. Propose a compelling, gallery-ready portfolio_title, a concise subtitle, and a cohesive theme_statement (2-4 sentences). Do not use clichés like "Captured Moments" or "Through My Lens".
6. Provide 2-3 alternative_directions (different title + theme angles the photographer could pursue with this set).
7. Pick up to 5 alternates (honorable mentions not in the selected {target_n}) if enough candidates remain.
8. Use ONLY exact filenames that appear in the candidate list below.

OUTPUT FORMAT: Raw JSON object only (no markdown fences), with this exact schema:
{{
  "portfolio_title": "Gallery Title",
  "subtitle": "Short evocative subtitle",
  "theme_statement": "2-4 sentence curatorial statement unifying the selected images.",
  "visual_profile": {{
    "dominant_mood": "...",
    "dominant_lighting": "...",
    "color_palette": "...",
    "core_themes": ["tag1", "tag2", "tag3"]
  }},
  "alternative_directions": [
    {{
      "title": "Alternative Title",
      "theme": "1-2 sentences describing this alternate direction."
    }}
  ],
  "selected": [
    {{
      "sequence": 1,
      "filename": "<exact filename>",
      "role": "Opener",
      "why_selected": "One concise sentence explaining selection and placement."
    }}
  ],
  "alternates": [
    {{
      "filename": "<exact filename>",
      "why_alternate": "One concise sentence."
    }}
  ],
  "curation_notes": "Brief notes on pacing, cohesion, and recommended editing priorities."
}}

CANDIDATES ({len(candidates)} images):
{compact_json}
"""


def parse_json_object(text):
    text = text.strip()
    if text.startswith("```"):
        parts = text.split("```")
        if len(parts) >= 2:
            text = parts[1]
            if text.startswith("json"):
                text = text[4:]
            text = text.strip()
    return json.loads(text)


# ==========================================
# Output rendering
# ==========================================

def enrich_curation(curation, candidate_map):
    """Joins LLM-selected filenames back to full metadata dicts and flags any unknown filenames."""
    enriched_selected = []
    unknown_filenames = []
    seen = set()

    for idx, entry in enumerate(curation.get("selected", []), 1):
        fn = entry.get("filename", "")
        if fn in seen:
            continue
        meta = candidate_map.get(fn)
        if not meta:
            unknown_filenames.append(fn)
            continue
        seen.add(fn)
        enriched_selected.append({
            "sequence": len(enriched_selected) + 1,
            "filename": fn,
            "role": entry.get("role") or "Supporting",
            "why_selected": entry.get("why_selected") or "",
            "metadata": meta,
        })

    enriched_alternates = []
    for entry in curation.get("alternates", []):
        fn = entry.get("filename", "")
        if fn in seen:
            continue
        meta = candidate_map.get(fn)
        if not meta:
            unknown_filenames.append(fn)
            continue
        seen.add(fn)
        enriched_alternates.append({
            "filename": fn,
            "why_alternate": entry.get("why_alternate") or "",
            "metadata": meta,
        })

    return enriched_selected, enriched_alternates, unknown_filenames


def render_markdown(curation, selected, alternates, stats, report_files, model_name, folder_path, date_str):
    title = curation.get("portfolio_title") or "Curated Portfolio"
    subtitle = curation.get("subtitle") or ""
    theme_stmt = curation.get("theme_statement") or ""
    vp = curation.get("visual_profile") or {}
    alt_dirs = curation.get("alternative_directions") or []
    notes = curation.get("curation_notes") or ""

    lines = []
    lines.append(f"# {title}")
    if subtitle:
        lines.append(f"*{subtitle}*\n")
    lines.append(
        f"**Curated:** {date_str}  |  **Model:** `{model_name}`  |  "
        f"**Source Folder:** `{folder_path}`\n"
    )

    lines.append("## Theme Statement")
    lines.append(f"{theme_stmt}\n")

    if vp:
        lines.append("## Visual Profile")
        lines.append(f"- **Dominant Mood:** {vp.get('dominant_mood') or '—'}")
        lines.append(f"- **Dominant Lighting:** {vp.get('dominant_lighting') or '—'}")
        lines.append(f"- **Color Palette:** {vp.get('color_palette') or '—'}")
        lines.append(f"- **Core Themes:** {format_themes(vp.get('core_themes'))}\n")

    lines.append("## Funnel Summary")
    lines.append(
        f"- **Report files read:** {len(report_files)}\n"
        f"- **Total evaluated:** {stats['total_evaluated']} "
        f"({stats['keeps_raw']} keeps, {stats['discards']} discards)\n"
        f"- **Unique keeps:** {stats['unique_keeps']} "
        f"({stats['dup_filenames_removed']} duplicate filename(s) merged)\n"
        f"- **After `scene_key` dedupe:** {stats['pool_after_dedupe']} "
        f"({stats['scene_duplicates_removed']} similar scene(s) collapsed)\n"
        f"- **Finalist shortlist sent to curator:** {stats['shortlist_size']}\n"
        f"- **Selected for portfolio:** {len(selected)}\n"
    )

    lines.append("---\n")
    lines.append(f"## Portfolio Sequence ({len(selected)} Images)\n")
    lines.append("| # | Role | Filename | Title | Category | Score | Tier | Effort | Scale / Orient |")
    lines.append("|---|---|---|---|---|---:|---|---|---|")
    for s in selected:
        m = s["metadata"]
        scale_orient = f"{m.get('subject_scale') or '—'} / {m.get('orientation') or '—'}"
        title_cell = (m.get("title") or "—").replace("|", "\\|")
        lines.append(
            f"| {s['sequence']} | {s['role']} | `{s['filename']}` | {title_cell} | "
            f"{m.get('category') or '—'} | {display_score(m)} | "
            f"{m.get('portfolio_tier') or '—'} | {m.get('edit_effort') or '—'} | {scale_orient} |"
        )
    lines.append("")

    lines.append("---\n")
    lines.append("## Detailed Sequence & Editing Checklist\n")
    for s in selected:
        m = s["metadata"]
        t = m.get("technical_score", "—")
        c = m.get("composition_score", "—")
        a = m.get("artistic_score", "—")
        imp = m.get("impact_score")
        imp_str = f"  |  I{imp}" if imp is not None else ""
        pr = "✅ Portfolio ready" if m.get("portfolio_ready") else "🔧 Needs edits"
        lines.append(f"### {s['sequence']}. {s['filename']} — *{s['role']}* ({pr})")
        lines.append(f"- **Title:** {m.get('title') or '—'}")
        lines.append(
            f"- **Scores:** Portfolio {display_score(m)}/100  |  T{t} C{c} A{a}{imp_str}  |  "
            f"**Tier:** `{m.get('portfolio_tier') or '—'}`  |  "
            f"**Edit Effort:** {m.get('edit_effort') or '—'}"
        )
        lines.append(f"- **Category:** {m.get('category') or '—'}")
        lines.append(
            f"- **Visual Profile:** Mood: {m.get('mood') or '—'}  |  "
            f"Lighting: {m.get('lighting') or '—'}  |  "
            f"Palette: {m.get('palette') or '—'}"
        )
        lines.append(f"- **Why Selected:** {s['why_selected'] or m.get('standout_reason') or '—'}")
        lines.append(f"- **Description:** {m.get('description') or '—'}")
        lines.append(f"- **Editing Suggestions:** {m.get('editing_suggestions') or '—'}")
        lines.append(f"- **Develop Adjustments:** `{m.get('develop_adjustments') or '—'}`")
        lines.append(f"- **Source Report:** `{m.get('_source_report') or '—'}`\n")

    if alternates:
        lines.append("---\n")
        lines.append(f"## Alternates / Honorable Mentions ({len(alternates)})\n")
        lines.append("| Filename | Title | Category | Score | Why Alternate |")
        lines.append("|---|---|---|---:|---|")
        for alt in alternates:
            m = alt["metadata"]
            why_cell = (alt["why_alternate"] or "—").replace("|", "\\|")
            title_cell = (m.get("title") or "—").replace("|", "\\|")
            lines.append(
                f"| `{alt['filename']}` | {title_cell} | {m.get('category') or '—'} | "
                f"{display_score(m)} | {why_cell} |"
            )
        lines.append("")

    if alt_dirs:
        lines.append("---\n")
        lines.append("## Alternative Title & Theme Directions\n")
        for d in alt_dirs:
            lines.append(f"- **{d.get('title') or 'Untitled'}:** {d.get('theme') or ''}")
        lines.append("")

    if notes:
        lines.append("---\n")
        lines.append("## Curation Notes\n")
        lines.append(f"{notes}\n")

    return "\n".join(lines)


def resolve_output_paths(output_arg, folder_path, date_str):
    if not output_arg:
        base = os.path.join(folder_path, f"portfolio_curation_{date_str}")
        return f"{base}.md", f"{base}.json"
    out = output_arg.strip('"').strip("'")
    root, ext = os.path.splitext(out)
    if ext.lower() in (".md", ".json"):
        return f"{root}.md", f"{root}.json"
    return f"{out}.md", f"{out}.json"


def stream_curation_response(client, model_name, prompt):
    """
    Streams the Gemini response while displaying elapsed time and received character
    count so the terminal clearly shows progress instead of appearing frozen.
    """
    start = time.monotonic()
    first_chunk_event = threading.Event()
    stop_event = threading.Event()

    def heartbeat():
        while not stop_event.wait(0.5):
            if first_chunk_event.is_set():
                return
            elapsed = time.monotonic() - start
            print(f"\r  Waiting for response... {elapsed:.1f}s", end="", flush=True)

    hb = threading.Thread(target=heartbeat, daemon=True)
    hb.start()

    chunks = []
    total_chars = 0
    try:
        stream = client.models.generate_content_stream(
            model=model_name,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json"
            ),
        )
        for chunk in stream:
            text = chunk.text or ""
            if not first_chunk_event.is_set():
                first_chunk_event.set()
            if text:
                chunks.append(text)
                total_chars += len(text)
                elapsed = time.monotonic() - start
                print(
                    f"\r  Receiving JSON... {total_chars:,} chars ({elapsed:.1f}s)   ",
                    end="",
                    flush=True,
                )
    finally:
        stop_event.set()
        hb.join(timeout=1.0)

    elapsed = time.monotonic() - start
    print(f"\r  Done receiving {total_chars:,} chars in {elapsed:.1f}s.          ")
    return "".join(chunks)


# ==========================================
# Entry point
# ==========================================

def main():
    load_dotenv()

    parser = argparse.ArgumentParser(
        description="Post-processing portfolio curator: picks Top N images, title, theme & sequence from batch JSON reports."
    )
    parser.add_argument(
        "folder", nargs="?",
        help="folder containing portfolio_report_gemini_*_batch_*.json files (prompted if omitted)",
    )
    parser.add_argument(
        "--pattern", default=DEFAULT_PATTERN,
        help=f"glob pattern for batch JSON files (default: {DEFAULT_PATTERN})",
    )
    parser.add_argument(
        "--top-n", "-n", type=int, default=DEFAULT_TOP_N,
        help=f"number of images to select for the portfolio (default: {DEFAULT_TOP_N})",
    )
    parser.add_argument(
        "--shortlist", "-s", type=int, default=DEFAULT_SHORTLIST,
        help=f"max deduplicated top candidates sent to the curator LLM (default: {DEFAULT_SHORTLIST})",
    )
    parser.add_argument(
        "--theme-hint", default=None,
        help="optional direction hint, e.g. \"quiet moody autumn\" or \"diverse best-of showcase\"",
    )
    parser.add_argument(
        "--model", "-m", default=MODEL_NAME,
        help=f"Gemini model for text-only curation (default: {MODEL_NAME})",
    )
    parser.add_argument(
        "--output", "-o", default=None,
        help="output path base or .md/.json path (default: <folder>/portfolio_curation_<date>.md/.json)",
    )
    parser.add_argument(
        "--no-dedupe", action="store_true",
        help="disable scene_key deduplication across batches",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="load, deduplicate, and print the ranked shortlist without calling Gemini",
    )
    args = parser.parse_args()

    folder_path = args.folder or input("Enter the folder path containing the batch JSON reports: ").strip()
    if folder_path.startswith('"') and folder_path.endswith('"'):
        folder_path = folder_path[1:-1]

    if not os.path.isdir(folder_path):
        print(f"Error: '{folder_path}' is not a valid directory.")
        sys.exit(1)

    all_items, report_files = load_batch_reports(folder_path, args.pattern)
    if not report_files:
        print(f"No JSON report files matching '{args.pattern}' found in: {folder_path}")
        sys.exit(1)

    shortlist, stats = prepare_candidates(
        all_items,
        dedupe=not args.no_dedupe,
        shortlist_size=args.shortlist,
    )

    print(f"Read {len(report_files)} report file(s) from: {folder_path}")
    print(
        f"Evaluated: {stats['total_evaluated']}  |  "
        f"Keeps: {stats['unique_keeps']} ({stats['dup_filenames_removed']} dup filename(s) merged)  |  "
        f"Discards: {stats['discards']}"
    )
    if not args.no_dedupe:
        print(
            f"After scene_key dedupe: {stats['pool_after_dedupe']}  "
            f"({stats['scene_duplicates_removed']} similar scene(s) collapsed)"
        )
    print(f"Shortlist: {stats['shortlist_size']} candidate(s)  |  Target portfolio: Top {min(args.top_n, len(shortlist))}\n")

    if not shortlist:
        print("No kept images found to curate.")
        sys.exit(1)

    if args.dry_run:
        print("DRY RUN — Top shortlisted candidates (no API call made):")
        for idx, item in enumerate(shortlist, 1):
            print(
                f"  {idx:2d}. {item['filename']:40s}  score={display_score(item):3d}  "
                f"tier={str(item.get('portfolio_tier') or '—'):10s}  "
                f"cat={str(item.get('category') or '—'):13s}  "
                f"scene={item.get('scene_key') or '—'}"
            )
        return

    api_key = os.environ.get("GEMINI_API_KEY") or API_KEY
    if not api_key:
        print("Error: No Gemini API key found.")
        print("  Set GEMINI_API_KEY in your environment or .env file.")
        sys.exit(1)

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS),
    )
    prompt = build_curator_prompt(shortlist, args.top_n, theme_hint=args.theme_hint)

    print(f"Calling Gemini ({args.model}) for text-only curation (Ctrl+C to cancel)...")
    try:
        raw_text = stream_curation_response(client, args.model, prompt)
    except KeyboardInterrupt:
        print("\nCancelled by user.")
        sys.exit(130)
    except Exception as e:
        print(f"\nError communicating with Gemini: {e}")
        sys.exit(1)

    date_str = datetime.now().strftime("%Y-%m-%d")
    md_path, json_path = resolve_output_paths(args.output, folder_path, date_str)

    try:
        curation = parse_json_object(raw_text)
    except json.JSONDecodeError as e:
        raw_path = os.path.splitext(md_path)[0] + "_raw.txt"
        with open(raw_path, "w", encoding="utf-8") as f:
            f.write(raw_text)
        print(f"Warning: Could not parse JSON response ({e}). Saved raw output to: {raw_path}")
        sys.exit(1)

    candidate_map = {it["filename"]: it for it in shortlist}
    selected, alternates, unknown = enrich_curation(curation, candidate_map)
    if unknown:
        print(f"Warning: Curator referenced {len(unknown)} unknown filename(s) (ignored): {', '.join(unknown)}")

    md_content = render_markdown(
        curation, selected, alternates, stats, report_files, args.model, folder_path, date_str
    )
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(md_content)

    output_payload = {
        "date": date_str,
        "model": args.model,
        "folder": folder_path,
        "stats": stats,
        "report_files": [os.path.basename(p) for p in report_files],
        "portfolio_title": curation.get("portfolio_title"),
        "subtitle": curation.get("subtitle"),
        "theme_statement": curation.get("theme_statement"),
        "visual_profile": curation.get("visual_profile"),
        "alternative_directions": curation.get("alternative_directions"),
        "curation_notes": curation.get("curation_notes"),
        "selected": selected,
        "alternates": alternates,
    }
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(output_payload, f, indent=2, ensure_ascii=False)

    print(f"\nPortfolio Title: {curation.get('portfolio_title') or '—'}")
    print(f"Selected: {len(selected)} image(s)  |  Alternates: {len(alternates)}")
    print(f"Markdown saved: {md_path}")
    print(f"JSON saved:     {json_path}")


if __name__ == "__main__":
    main()
