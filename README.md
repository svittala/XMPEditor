# XMP metadata tools

Two small, dependency-free Python 3 scripts for working with Adobe XMP sidecar
files (`.xmp`) that sit next to raw photos (e.g. `OV7A2905.CR3` +
`OV7A2905.xmp`). Runs on macOS and Windows with any Python 3.8+ — stdlib only,
nothing to `pip install`. `.acr` files (Adobe's binary Camera Raw cache) are
not handled by these tools.

- **`xmpread.py`** — view an image's metadata as a tree.
- **`xmpwrite.py`** — set Title, Description, Tags, Rating, and Pick.
- **`xmp_common.py`** — shared parsing/formatting code used by both; not run directly.

## Reading metadata

```
python3 xmpread.py PATH [PATH ...] [--json]
```

`PATH` can be an image file (its sibling `.xmp` is found automatically), a
`.xmp` file directly, or a directory (every `*.xmp` in it is shown).

```
$ python3 xmpread.py OV7A2905/OV7A2905.CR3
OV7A2905/OV7A2905.xmp
├─ File
│  ├─ Sidecar: OV7A2905/OV7A2905.xmp
│  ├─ Source Image: OV7A2905.CR3
│  └─ Dimensions: 6000×4000
├─ Camera & Lens
│  ├─ Make: Canon
│  ├─ Model: Canon EOS R6m2
│  ...
├─ Exposure
│  ├─ Shutter: 1/200 s
│  ├─ Aperture: f/7.1
│  ...
├─ Rating & Tags
│  ├─ Rating: — (not rated)
│  ├─ Title: —
│  ├─ Keywords: —
│  ...
└─ Develop (Camera Raw)
   ├─ Version: 18.5.1 (Process 15.4)
   ...
```

Add `--json` to get the same data (raw attributes plus parsed title,
description, creator, tags, etc.) as JSON for scripting.

## Updating metadata

```
python3 xmpwrite.py PATH [options]
```

`PATH` is a single image or `.xmp` file (not a directory). At least one of:

| Flag | Sets | Notes |
|---|---|---|
| `--title TEXT` | `dc:title` | short string |
| `--description TEXT` | `dc:description` | a longer paragraph |
| `--tags "a,b,c"` | `dc:subject` | **replaces** the keyword/category list |
| `--add-tags "a,b,c"` | `dc:subject` | **merges** into the existing list, no duplicates |
| `--rating 0-5` | `xmp:Rating` | star rating |
| `--pick -1\|0\|1` | `xmpDM:pick` | -1 reject, 0 unflagged, 1 pick |

Other options: `--out FILE` (write elsewhere, leave the original untouched),
`--no-backup` (skip the `.bak` safety copy), `--dry-run` (print the intended
diff, write nothing).

```
python3 xmpwrite.py OV7A2905/OV7A2905.CR3 \
  --title "Lake Reflection" \
  --description "A calm lake at sunrise with mirrored clouds." \
  --tags "Landscape,Water" \
  --rating 4 --pick 1
```

### How writes are done safely

- Before overwriting, a backup is written next to the original
  (`OV7A2905.xmp.bak`; timestamped if a `.bak` already exists). Use
  `--no-backup` to skip this.
- Edits are applied as **surgical text patches**, not a full XML rewrite — the
  file's attribute order, indentation, and every Camera Raw develop setting
  (`crs:*`) are left untouched; only the fields you asked to change (plus
  `xmp:MetadataDate`, refreshed like Adobe apps do) are modified.
- `--dry-run` shows a unified diff of exactly what would change before you
  commit to it.

After writing, run `xmpread.py` on the same file to confirm the change.

## Semantic search over culling reports (`search/`)

The `culling_helper_*.py` scripts produce Markdown reports (see `testresults/`)
that list kept images with a Category, Title, Description, and Editing
Suggestions. When you have hundreds of these, `search/` lets you find the right
image by meaning — either a ranked search or a natural-language chat — all
locally via Ollama.

Unlike the core tools above, this feature has third-party dependencies and
needs a running [Ollama](https://ollama.com). It is isolated under `search/`
and the vector store it builds (`chroma_db/`) is gitignored.

### Architecture

```
        ┌──────────────────────┐        ┌───────────────────────────────┐
        │  testresults/*.md     │        │  Ollama  (localhost:11434)    │
        │  culling reports      │        │  ┌─────────────┐ ┌──────────┐ │
        └──────────┬───────────┘        │  │nomic-embed- │ │ llama3.1 │ │
                   │                     │  │text (embed) │ │  (chat)  │ │
    parse_report() │ (reused, no         │  └──────▲──────┘ └────▲─────┘ │
    resolve_reports│  new markdown        └─────────┼─────────────┼───────┘
    _clean_field   │  parsing)                      │ embeddings   │ RAG answers
                   ▼                                │              │
        ┌──────────────────────┐  one doc/kept img │              │
        │  build_index.py       ├───────────────────┘              │
        │  (ingest / indexing)  │                                  │
        └──────────┬───────────┘                                  │
                   │ add_documents(ids=report:filename)            │
                   ▼                                               │
        ┌──────────────────────┐                                  │
        │  chroma_db/  (Chroma  │◄───── similarity_search ─────────┤
        │  persistent vectors)  │       (+ category filter)        │
        └──────────┬───────────┘                                  │
                   │  vectorstore + helpers                        │
                   ▼                                               │
        ┌──────────────────────┐                                  │
        │  search_core.py       │  semantic_search / list_          │
        │  (shared retrieval)   │  categories / answer_question ────┘
        └──────────┬───────────┘
                   │ imported by
                   ▼
        ┌──────────────────────┐
        │  app.py (Streamlit)   │   🔎 Search tab  →  ranked cards
        │  localhost:8501       │   💬 Ask tab     →  RAG chat + cited sources
        └──────────────────────┘
```

### Modules

| File | Role |
|---|---|
| `search/build_index.py` | Ingestion. Reuses `apply_culling_report.parse_report` (and `resolve_reports`, `_clean_field`) to turn each **kept** image into one Chroma document — no separate markdown parsing. Stable id `report:filename` so re-runs upsert. CLI: `--reports`, `--db`, `--rebuild`. |
| `search/search_core.py` | Shared, UI-free retrieval layer: `get_vectorstore`, `semantic_search` (with optional category filter), `list_categories`, and `answer_question` (RAG chain over `ChatOllama`). Model/path constants overridable via env vars. Imported by both `build_index.py` and `app.py` so config stays in one place. |
| `search/app.py` | Streamlit UI. **Search** tab runs `semantic_search`; **Ask** tab runs `answer_question` and lists the source images that grounded the answer. Sidebar: category filter, top-k, DB path, chat model. |
| `requirements-search.txt` | The feature's pip dependencies (`langchain`, `langchain-chroma`, `langchain-ollama`, `chromadb`, `streamlit`). Kept separate so the core XMP tools remain stdlib-only. |

Reused unchanged from the repo root: `apply_culling_report.py` (the report
parser) and `xmp_common.read_text`.

### One-time setup

```
pip install -r requirements-search.txt
ollama pull nomic-embed-text     # embeddings
ollama pull llama3.1             # chat / RAG model (default, heaviest)
```

`llama3.1` is the default but is heavy. For a lighter machine, pull one or both
of these instead (you only need the chat models you plan to use):

```
ollama pull qwen3:1.7b           # small, fast
ollama pull phi4-mini            # small, good quality for its size
ollama list                      # confirm what's installed
```

Ollama must be running at `http://localhost:11434` (the same instance the
culling helpers use).

### 1. Build the index

Each **kept** image becomes one searchable record (filename + category + title
+ description + editing suggestions). The existing report parser is reused, so
what gets indexed is exactly what the helpers wrote.

```
python3 search/build_index.py --reports testresults --rebuild
```

`--reports` takes a report file or a directory (repeatable); `--rebuild` clears
the collection first. Re-running without `--rebuild` upserts by a stable id
(`report:filename`), so growing the report set never creates duplicates.

### 2. Search

```
streamlit run search/app.py        # opens http://localhost:8501
```

- **Search tab** — type a query (e.g. "serene fjord with towering cliffs") and
  get ranked cards showing filename, description, and editing suggestions.
- **Ask tab** — ask a question (e.g. "which nature images need more contrast?")
  and the local LLM answers over the retrieved images, citing them by filename.
- The sidebar has a category filter, a top-k slider, and lets you point at a
  different Chroma path, and a **Chat model** dropdown (`llama3.1`,
  `qwen3:1.7b`, `phi4-mini`). The choice applies to the Ask tab and can be
  changed at any time; the model must already be pulled in Ollama.

#### Choosing the chat model

- **Per session:** use the sidebar dropdown.
- **Default model:** set `XMP_SEARCH_CHAT_MODEL`, e.g.
  `XMP_SEARCH_CHAT_MODEL=phi4-mini streamlit run search/app.py`.
- **Dropdown contents:** set `XMP_SEARCH_CHAT_MODELS` to a comma-separated list
  of Ollama tags, e.g. `XMP_SEARCH_CHAT_MODELS=phi4-mini,qwen3:4b,llama3.1`.
  The default model is always included.
- Reasoning models such as qwen3 may emit `<think>…</think>` text; it is
  stripped from answers automatically.

The embedding model and DB path can be overridden with `XMP_SEARCH_EMBED_MODEL`
and `XMP_SEARCH_DB` (see `search/search_core.py`). Changing the embedding model
requires rebuilding the index with `--rebuild`. Note the culling helper's `qwen2.5vl:7b` is a vision
model; RAG chat uses a text model (`llama3.1` by default).

## Portfolio culling & Top-20 curation workflow

Alongside the existing `culling_helper_gemini.py` / `system_prompt_gemini.txt`
workflow (left untouched for general culling), this repo includes a separate
two-stage pipeline for building a cohesive **Top-20 portfolio** with a
**title, theme statement, and sequence order**.

| File | Role |
|---|---|
| `portfoliohelper_prompt.txt` | Batch evaluation prompt that keeps all culling/Lightroom fields and adds ranking (`portfolio_score` 1–100, `portfolio_tier`, `impact_score`, `edit_effort`), cohesion (`mood`, `lighting`, `palette`, `themes`), framing (`subject_scale`, `orientation`), deduplication (`scene_key`), and `standout_reason`. |
| `portfolio_helper.py` | Batch vision scanner (copy of `culling_helper_gemini.py` with `.env` loading and enforced JSON output). Writes both `.md` (compatible with `apply_culling_report_gemini.py`) and companion `.json` per batch. |
| `curate_portfolio.py` | Post-processing curator. Reads all batch `.json` files, deduplicates by `scene_key`, shortlists the top candidates, and makes **one text-only Gemini call** (no images re-sent) to select the Top N, propose a title/theme (+ alternatives), sequence the set with roles, and output a Markdown editing checklist + JSON. |

### Setup

Install the Gemini dependencies and set `GEMINI_API_KEY` (in your shell or in a
`.env` file in the repo root):

```powershell
.\.venv\Scripts\pip install google-genai pillow python-dotenv
```

### Step 1 — Batch evaluate images

Processes images in batches of 10 (resized to max 1024 px long edge to save
tokens) and writes `portfolio_report_gemini_YYYY-MM-DD_batch_N.md` and `.json`
into the image folder:

```powershell
.\.venv\Scripts\python portfolio_helper.py "G:\path\to\photos"
```

Optional flags: `--prompt-file` (`-p`), `--model` (`-m`, default
`gemini-4-carbon`), `--batch-size` (`-b`, default `10`).

### Step 2 — Curate the Top 20, Title & Theme

Reads every `portfolio_report_gemini_*_batch_*.json` file in the folder, merges
duplicate filenames, collapses similar `scene_key` shots, and asks Gemini (text
only) to pick and sequence the final portfolio:

```powershell
# Preview the ranked/deduplicated shortlist with no API call
.\.venv\Scripts\python curate_portfolio.py "G:\path\to\photos" --dry-run

# Curate Top 20 (writes portfolio_curation_YYYY-MM-DD.md and .json)
.\.venv\Scripts\python curate_portfolio.py "G:\path\to\photos"

# Optional direction hint or custom model (defaults to gemini-3.8-flash)
.\.venv\Scripts\python curate_portfolio.py "G:\path\to\photos" `
  --top-n 20 --shortlist 60 `
  --theme-hint "quiet moody autumn" `
  --model gemini-3.8-flash
```

| Flag | Default | Purpose |
|---|---|---|
| `--pattern` | `portfolio_report_gemini_*_batch_*.json` | Glob pattern for input batch JSON files |
| `--top-n`, `-n` | `20` | Number of images to select for the portfolio |
| `--shortlist`, `-s` | `60` | Max deduplicated candidates sent to the curator LLM |
| `--theme-hint` | — | Optional thematic/stylistic guidance string |
| `--model`, `-m` | `gemini-3.8-flash` | Gemini model used for text-only curation |
| `--output`, `-o` | `<folder>/portfolio_curation_<date>` | Base path (or `.md`/`.json` path) for outputs |
| `--no-dedupe` | off | Keep multiple shots with the same `scene_key` |
| `--dry-run` | off | Print the shortlist and stats without calling Gemini |

The generated `portfolio_curation_*.md` includes the **Portfolio Title**,
**Subtitle**, **Theme Statement**, **Visual Profile**, **Funnel Summary**,
**Top-N Sequence table** (with roles: `Opener`, `Anchor`, `Supporting`,
`Detail`, `Breather`, `Closer`), a full **Editing Checklist** with each image's
Lightroom slider targets, **Alternates**, and **Alternative Title & Theme
Directions**.
