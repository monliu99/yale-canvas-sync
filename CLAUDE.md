# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this project does

Downloads readings and assignments in bulk from Yale Canvas (yale.instructure.com) to a local MBA folder structure. Uses Claude (via Anthropic API) to parse syllabus PDFs and extract reading schedules. Filters by cohort (e.g. "Green" vs "Blue") so only relevant materials are downloaded.

## Running

```bash
# Install deps (playwright needs a one-time browser install)
pip install -r requirements.txt
playwright install chromium

# Sync all current-quarter courses
python canvas_agent.py

# Sync a single course (partial name match against local folder)
python canvas_agent.py --course mgt-561

# Force re-login (opens browser for Yale SSO)
python canvas_agent.py --reauth

# Re-parse all cached syllabi via Claude
python canvas_agent.py --refresh-syllabus

# Remove old downloads then re-sync (keeps syllabus and cache files)
python canvas_agent.py --clean
python canvas_agent.py --clean --refresh-syllabus --course mgt-430

# Rename files/folders to follow naming convention (dry run by default)
python cleanup.py
python cleanup.py --apply
```

Requires `ANTHROPIC_API_KEY` in `.env`.

## Architecture

**`canvas_agent.py`** — single-file app with these sections:
1. **Config** (top) — `CURRENT_QUARTER`, `COHORT`, `ACADEMIC_ROOT`, `SKIP_COURSES`. Update these each term.
2. **Auth** — Opens a Chromium window via Playwright for Yale SSO. Session cookies are persisted to `~/.canvas_agent_session` (600 perms). Auto-refreshes on expiry.
3. **`CanvasAPI`** — Wraps Canvas REST API with cookie auth. Handles pagination (follows `Link: next`). Uses `fresh_download_url()` to avoid expired file URLs.
4. **Course matching** — `match_courses()` maps local folders under the quarter directory to Canvas courses via token-set overlap (Jaccard). Folder names like `mgt-561-negotiation` match against Canvas course codes.
5. **Syllabus pipeline** — Finds a `*syllabus*.pdf` in each course folder, extracts full text via pdfplumber, sends to Claude Haiku to get a JSON array of `{date, session, title}`. Prompt instructs Claude to find the schedule table (often on the last page) first, then extract all readings per session. Results cached per-course in `.syllabus_readings.json`.
6. **Fuzzy matching** — `fuzzy_match()` compares filenames against syllabus readings using SequenceMatcher + token overlap (threshold 0.52) to determine if a Canvas file is a required reading. Used to assign dates and to filter Files-tab downloads. Files that don't match any reading are skipped when a syllabus exists.
7. **Session date lookup** — `build_session_date_map()` builds `{session_number: date}` from parsed syllabus. `extract_session_number()` pulls session numbers from Canvas module names (e.g. "Session 5 - Topic"). Used as a date fallback when module names lack explicit dates.
8. **`sync_course()`** — The main sync logic, downloads from three sources in order:
   - **Modules** (always downloaded; syllabus used for dates via fuzzy match or session lookup)
   - **Files tab** (filtered by syllabus readings if a syllabus was found; pre-term upload dates are discarded)
   - **Assignments** (only file attachments — most Yale SOM assignments are embedded text with no attachments)

**`cleanup.py`** — Standalone utility to rename downloaded files to follow the `yyyymmdd-kebab-case` naming convention. Dry-run by default; pass `--apply` to execute. Shares the `to_kebab()` helper with the main script.

## Naming convention

Files in session sub-folders: `{yyyymmdd}-session-{n}/{kebab-case-name}.ext`
Files without a session: `{yyyymmdd}-{kebab-case-name}.ext`
Folders (course): `mgt-561-negotiation`
Folders (assignment subfolders): `{yyyymmdd}-{kebab-case-assignment-name}`

Date priority for modules: `unlock_at` → `available_at` → month/day in module name → session lookup from syllabus → today.
Date priority for Files tab: syllabus match → `created_at` (discarded if before quarter start) → today.
Date priority for assignments: `due_at`.

## Key config to update per term

- `CURRENT_QUARTER` — e.g. `"2026-spring-2"`
- `SKIP_COURSES` — courses without Canvas materials to sync
- `COHORT` — your cohort name for filtering section-specific modules
