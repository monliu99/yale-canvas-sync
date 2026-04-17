#!/usr/bin/env python3
"""
Canvas Agent — downloads readings and assignments from Yale Canvas.

Usage:
  python canvas_agent.py                        # sync all current-quarter courses
  python canvas_agent.py --course mgt-561       # sync one course (partial name match)
  python canvas_agent.py --reauth               # force re-login
  python canvas_agent.py --refresh-syllabus     # re-parse all syllabus caches
"""

import argparse
import difflib
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests
import pdfplumber
from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / ".env")

# ── Config ────────────────────────────────────────────────────────────────────

CANVAS_BASE     = "https://yale.instructure.com"
ACADEMIC_ROOT   = Path("/Users/moliu/Documents/mba/02-academic")
CURRENT_QUARTER = "2026-spring-2"
COHORT          = "Green"
SESSION_FILE    = Path.home() / ".canvas_agent_session"
READINGS_CACHE  = ".syllabus_readings.json"

OTHER_COHORTS = {"blue", "red", "yellow", "orange", "purple"}

# Courses with no Canvas readings/assignments to sync
SKIP_COURSES = {"mgt-858-database-systems"}

# ── String helpers (shared convention with cleanup.py) ────────────────────────

def to_kebab(s: str) -> str:
    s = s.strip()
    s = s.replace("&", "and")
    s = re.sub(r"[\s_]+", "-", s)
    s = re.sub(r"[^\w-]", "", s)
    s = s.replace("_", "-")
    s = s.lower()
    s = re.sub(r"-+", "-", s)
    return s.strip("-")


def format_date(dt_str: Optional[str]) -> Optional[str]:
    if not dt_str:
        return None
    try:
        dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
        return dt.strftime("%Y%m%d")
    except (ValueError, AttributeError):
        return None


def today() -> str:
    return datetime.today().strftime("%Y%m%d")


def quarter_start_date(quarter_str: str) -> Optional[str]:
    m = re.match(r"(\d{4})-(spring|fall|summer|winter)-(\d)", quarter_str)
    if not m:
        return None
    year, term, part = int(m.group(1)), m.group(2), int(m.group(3))
    if term == "spring":
        return f"{year}0320" if part == 2 else f"{year}0301"
    elif term == "fall":
        return f"{year}1015" if part == 2 else f"{year}0825"
    return None

# ── Auth ──────────────────────────────────────────────────────────────────────

def save_session(cookies: list):
    SESSION_FILE.write_text(json.dumps(cookies))
    SESSION_FILE.chmod(0o600)


def load_session() -> Optional[list]:
    if SESSION_FILE.exists():
        try:
            return json.loads(SESSION_FILE.read_text())
        except (json.JSONDecodeError, ValueError):
            return None
    return None


def cookies_to_jar(cookies: list) -> dict:
    return {c["name"]: c["value"] for c in cookies}


def test_session(cookies: list) -> bool:
    try:
        r = requests.get(
            f"{CANVAS_BASE}/api/v1/users/self",
            cookies=cookies_to_jar(cookies),
            timeout=10,
        )
        return r.status_code == 200
    except requests.RequestException:
        return False


def do_login() -> list:
    from playwright.sync_api import sync_playwright
    print("Opening browser for Yale Canvas login...")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        ctx = browser.new_context()
        page = ctx.new_page()
        page.goto("https://canvas.yale.edu/login")
        print("\nPlease complete Yale SSO login in the browser.")
        print("This script will continue automatically once you reach the Canvas dashboard.\n")
        # Wait for the SSO redirect to land back on Canvas (up to 3 minutes)
        page.wait_for_url(f"{CANVAS_BASE}/**", timeout=180000)
        page.wait_for_load_state("networkidle", timeout=30000)
        final_url = page.url
        print(f"Canvas loaded: {final_url}")
        cookies = ctx.cookies()
        browser.close()
    canvas_cookies = [c for c in cookies if "instructure.com" in c.get("domain", "")]
    if not canvas_cookies:
        canvas_cookies = cookies  # fallback: use all cookies
    print(f"Captured {len(canvas_cookies)} cookies: {[c['name'] for c in canvas_cookies]}")
    return canvas_cookies


def get_session(reauth: bool = False) -> list:
    if not reauth:
        cookies = load_session()
        if cookies and test_session(cookies):
            return cookies
        if cookies:
            print("Saved session has expired, re-authenticating...")
    cookies = do_login()
    save_session(cookies)
    print("Session saved.\n")
    return cookies

# ── Canvas API wrapper ────────────────────────────────────────────────────────

class CanvasAPI:
    def __init__(self, cookies: list):
        self.session = requests.Session()
        for c in cookies:
            self.session.cookies.set(c["name"], c["value"], domain="yale.instructure.com")
        self.session.headers["User-Agent"] = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
        self.session.headers["Accept"] = "application/json"

    def get(self, path: str, params: dict = None) -> list:
        url = f"{CANVAS_BASE}{path}"
        results = []
        while url:
            r = self.session.get(url, params=params, timeout=20)
            if r.status_code == 401:
                raise RuntimeError("Canvas session expired. Run with --reauth.")
            if not r.ok:
                raise RuntimeError(f"Canvas API error {r.status_code} for {r.url}\nResponse: {r.text[:500]}")
            r.raise_for_status()
            data = r.json()
            if isinstance(data, list):
                results.extend(data)
                url = r.links.get("next", {}).get("url")
                params = None
            else:
                return data
        return results

    def fresh_download_url(self, file_id: int) -> str:
        """Re-fetch file info to get a non-expired download URL."""
        info = self.get(f"/api/v1/files/{file_id}")
        return info["url"]

    def download(self, url: str, dest: Path):
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self.session.get(url, stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(dest, "wb") as f:
                for chunk in r.iter_content(chunk_size=65536):
                    f.write(chunk)

# ── Course mapping ────────────────────────────────────────────────────────────

def tokenize(s: str) -> set:
    return set(re.sub(r"[^\w\s]", " ", s.lower()).split())


def match_courses(local_folders: list, canvas_courses: list) -> dict:
    mapping = {}
    for folder in local_folders:
        folder_tokens = tokenize(folder.name.replace("-", " "))
        best_score = 0
        best_id = None
        for course in canvas_courses:
            combined = (course.get("course_code", "") + " " + course.get("name", ""))
            course_tokens = tokenize(combined)
            union = folder_tokens | course_tokens
            if not union:
                continue
            overlap = len(folder_tokens & course_tokens) / len(union)
            if overlap > best_score:
                best_score = overlap
                best_id = course["id"]
        if best_score > 0.15 and best_id:
            mapping[folder] = best_id
        else:
            print(f"  [warn] Could not match local folder '{folder.name}' to a Canvas course.")
    return mapping

# ── Syllabus parsing ──────────────────────────────────────────────────────────

def find_syllabus(course_folder: Path) -> Optional[Path]:
    for f in sorted(course_folder.iterdir()):
        if f.is_file() and "syllabus" in f.name.lower() and f.suffix.lower() == ".pdf":
            return f
    return None


def extract_pdf_text(path: Path) -> str:
    with pdfplumber.open(path) as pdf:
        return "\n".join(p.extract_text() or "" for p in pdf.pages)


def parse_syllabus_with_claude(text: str) -> list:
    import anthropic
    client = anthropic.Anthropic()
    prompt = f"""Extract ALL assigned readings and cases from this Yale MBA course syllabus.

STEP 1: Find the session schedule. It is often on the LAST PAGE of the syllabus as a compact table listing session numbers, dates, and topics. Use this to get the date for each session.

STEP 2: Go through EVERY session description in the syllabus body and extract:
- Assigned readings (articles, chapters, papers, book excerpts)
- Case studies assigned for a session
- Documents listed under "Assigned Readings:", "Required:", "Case:", "Read:", or similar headers
- Readings embedded inside session descriptions (e.g. after "Read:" or listed as bullet points)

Return a JSON array where each element has:
  - "date": the session date in YYYY-MM-DD format (from the schedule table, use the FIRST date if a range)
  - "session": session number as a string like "1", "2", "3" (from "Session N" or "Class N")
  - "title": the reading/case title as it appears in the syllabus

Do NOT include:
- The syllabus itself
- Homework, problem sets, or write-up instructions
- Lecture slides or class notes
- Optional or supplementary materials explicitly labeled as such
- Guest speaker bios or background research assignments

CRITICAL: Extract EVERY reading, not just cases. Most syllabi have far more articles and papers than cases.

Return valid JSON only, no prose or markdown fences.

Syllabus text:
{text}"""

    msg = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=4096,
        messages=[{"role": "user", "content": prompt}],
    )
    raw = msg.content[0].text.strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw)
    return json.loads(raw)


def get_readings_for_course(course_folder: Path, refresh: bool = False) -> list:
    cache_path = course_folder / READINGS_CACHE
    if cache_path.exists() and not refresh:
        return json.loads(cache_path.read_text())
    syllabus = find_syllabus(course_folder)
    if not syllabus:
        print(f"  [info] No syllabus PDF found — will download all module files.")
        return []
    print(f"  Parsing syllabus: {syllabus.name}")
    text = extract_pdf_text(syllabus)
    try:
        readings = parse_syllabus_with_claude(text)
    except Exception as e:
        print(f"  [warn] Syllabus parsing failed ({e}) — will download all module files.")
        return []
    if len(readings) < 3:
        print(f"  [warn] Only {len(readings)} reading(s) extracted — syllabus may not list readings explicitly. Downloading all files.")
        return []
    cache_path.write_text(json.dumps(readings, indent=2))
    print(f"  Extracted {len(readings)} required reading(s) from syllabus.")
    return readings

# ── Fuzzy matching ────────────────────────────────────────────────────────────

def normalize(s: str) -> str:
    return re.sub(r"[^\w\s]", " ", s.lower())


def fuzzy_match(filename: str, readings: list, threshold: float = 0.52) -> Optional[dict]:
    if not readings:
        return {"title": filename, "date": None, "session": None}  # no filter
    stem = normalize(Path(filename).stem)
    stem_tokens = set(stem.split())
    best_score = 0.0
    best_reading = None
    for reading in readings:
        title = normalize(reading.get("title", ""))
        title_tokens = set(title.split())
        seq_ratio = difflib.SequenceMatcher(None, stem, title).ratio()
        union = stem_tokens | title_tokens
        token_overlap = len(stem_tokens & title_tokens) / len(union) if union else 0
        score = max(seq_ratio, token_overlap)
        if score > best_score:
            best_score = score
            best_reading = reading
    return best_reading if best_score >= threshold else None

# ── Deduplication ─────────────────────────────────────────────────────────────

def already_exists(course_folder: Path, date: str, stem_kebab: str, session: Optional[int] = None) -> bool:
    prefix = f"{date}-{stem_kebab}"
    # Check in session sub-folder if session is known
    if session is not None:
        session_dirs = [d for d in course_folder.iterdir()
                        if d.is_dir() and not d.name.startswith(".")
                        and f"session-{session}" in d.name]
        for sd in session_dirs:
            if any(f.name.startswith(stem_kebab) for f in sd.iterdir() if not f.name.startswith(".")):
                return True
    # Check flat in course folder (legacy files)
    return any(
        f.name.startswith(prefix)
        for f in course_folder.iterdir()
        if not f.name.startswith(".")
    )

# ── Cohort filter ─────────────────────────────────────────────────────────────

_MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

def date_from_module_name(name: str, year: int = 2026) -> Optional[str]:
    """Extract date from module names like 'Class 1 - Jan 20 - Topic'."""
    m = re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})\b", name, re.IGNORECASE)
    if m:
        month = _MONTH_MAP[m.group(1).lower()[:3]]
        day = int(m.group(2))
        # Adjust year: fall courses are year-1
        return f"{year}{month:02d}{day:02d}"
    return None


def is_cohort_relevant(module_name: str) -> bool:
    name_lower = module_name.lower()
    for other in OTHER_COHORTS:
        if other in name_lower and COHORT.lower() not in name_lower:
            return False
    return True


def extract_session_number(name: str) -> Optional[int]:
    m = re.search(r"[Ss]ession\s+(\d+)", name)
    return int(m.group(1)) if m else None


def build_session_date_map(readings: list) -> dict:
    session_dates = {}
    for r in readings:
        sn = r.get("session")
        if sn is not None and r.get("date"):
            session_dates[int(sn)] = r["date"]
    return session_dates


def session_folder(course_folder: Path, date: str, session: Optional[int]) -> Path:
    if session is not None:
        return course_folder / f"{date}-session-{session}"
    return course_folder

# ── Core sync logic ───────────────────────────────────────────────────────────

def sync_course(api: CanvasAPI, course_folder: Path, course_id: int, refresh_syllabus: bool = False):
    print(f"\n{'─' * 60}")
    print(f"  {course_folder.name}  (Canvas ID {course_id})")
    readings = get_readings_for_course(course_folder, refresh=refresh_syllabus)
    has_syllabus = bool(readings) or (course_folder / READINGS_CACHE).exists()
    session_dates = build_session_date_map(readings) if readings else {}
    downloaded = 0
    skipped = 0
    fallback_date = today()

    # ── Modules (readings) ────────────────────────────────────────────────────
    modules = api.get(f"/api/v1/courses/{course_id}/modules", {"include[]": "items", "per_page": 50})
    print(f"  {len(modules)} module(s) found")
    for module in modules:
        if not is_cohort_relevant(module.get("name", "")):
            print(f"  [skip cohort] {module.get('name')}")
            continue
        items = module.get("items", [])
        item_types = [i.get("type") for i in items]
        print(f"  Module: {module.get('name')!r} — {len(items)} item(s): {item_types}")
        module_date = (format_date(module.get("unlock_at"))
                       or format_date(module.get("available_at"))
                       or date_from_module_name(module.get("name", ""))
                       or (session_dates.get(extract_session_number(module.get("name", "")))
                           if extract_session_number(module.get("name", "")) else None))
        module_session = extract_session_number(module.get("name", ""))
        for item in items:
            if item.get("type") != "File":
                continue
            file_id = item.get("content_id")
            if not file_id:
                continue
            try:
                file_info = api.get(f"/api/v1/files/{file_id}")
            except Exception:
                continue
            filename = file_info.get("display_name") or file_info.get("filename", "file")
            # Module files always download — use syllabus only for dates
            reading = fuzzy_match(filename, readings)
            date = None
            file_session = module_session
            if reading and reading.get("date"):
                date = format_date(reading["date"])
            if reading and reading.get("session"):
                try:
                    file_session = int(reading["session"])
                except (ValueError, TypeError):
                    pass
            date = date or module_date or fallback_date
            stem_kebab = to_kebab(Path(filename).stem)
            ext = Path(filename).suffix.lower()
            if already_exists(course_folder, date, stem_kebab, session=file_session):
                skipped += 1
                continue
            dest_folder = session_folder(course_folder, date, file_session)
            dest = dest_folder / f"{date}-{stem_kebab}{ext}" if file_session is None else dest_folder / f"{stem_kebab}{ext}"
            print(f"    ↓ {dest.relative_to(course_folder)}")
            try:
                fresh_url = api.fresh_download_url(file_id)
                api.download(fresh_url, dest)
                downloaded += 1
            except Exception as e:
                print(f"    [error] {e}")

    # ── Course Files tab ─────────────────────────────────────────────────────
    # Some courses upload files directly here instead of inside modules
    try:
        course_files = api.get(f"/api/v1/courses/{course_id}/files", {"per_page": 100})
    except RuntimeError as e:
        if "403" in str(e):
            print("  [info] Files tab not accessible for this course, skipping.")
            course_files = []
        else:
            raise
    print(f"  {len(course_files)} file(s) in Files tab")
    for file_info in course_files:
        filename = file_info.get("display_name") or file_info.get("filename", "file")
        reading = fuzzy_match(filename, readings)
        if has_syllabus and not reading:
            skipped += 1
            continue
        date = None
        file_session = None
        if reading and reading.get("date"):
            date = format_date(reading["date"])
        if reading and reading.get("session"):
            try:
                file_session = int(reading["session"])
            except (ValueError, TypeError):
                pass
        created = format_date(file_info.get("created_at"))
        q_start = quarter_start_date(CURRENT_QUARTER)
        if created and q_start and created < q_start:
            created = None
        date = date or created or fallback_date
        stem_kebab = to_kebab(Path(filename).stem)
        ext = Path(filename).suffix.lower()
        if already_exists(course_folder, date, stem_kebab, session=file_session):
            skipped += 1
            continue
        dest_folder = session_folder(course_folder, date, file_session)
        dest = dest_folder / f"{date}-{stem_kebab}{ext}" if file_session is None else dest_folder / f"{stem_kebab}{ext}"
        print(f"    ↓ {dest.relative_to(course_folder)}")
        try:
            fresh_url = api.fresh_download_url(file_info["id"])
            api.download(fresh_url, dest)
            downloaded += 1
        except Exception as e:
            print(f"    [error] {e}")

    # ── Assignments (file attachments only) ───────────────────────────────────
    assignments = api.get(f"/api/v1/courses/{course_id}/assignments", {"per_page": 50})
    for assignment in assignments:
        attachments = assignment.get("attachments") or []
        if not attachments:
            continue
        due = format_date(assignment.get("due_at")) or fallback_date
        assign_kebab = to_kebab(assignment.get("name", "assignment"))
        if len(attachments) == 1:
            f = attachments[0]
            filename = f.get("display_name") or f.get("filename", "file")
            stem_kebab = to_kebab(Path(filename).stem)
            ext = Path(filename).suffix.lower()
            if already_exists(course_folder, due, stem_kebab):
                skipped += 1
                continue
            dest = course_folder / f"{due}-{stem_kebab}{ext}"
            print(f"    ↓ {dest.name}")
            try:
                api.download(f["url"], dest)
                downloaded += 1
            except Exception as e:
                print(f"    [error] {e}")
        else:
            subfolder = course_folder / f"{due}-{assign_kebab}"
            subfolder.mkdir(exist_ok=True)
            for f in attachments:
                filename = f.get("display_name") or f.get("filename", "file")
                kebab_name = to_kebab(Path(filename).stem) + Path(filename).suffix.lower()
                dest = subfolder / kebab_name
                if dest.exists():
                    skipped += 1
                    continue
                print(f"    ↓ {subfolder.name}/{dest.name}")
                try:
                    api.download(f["url"], dest)
                    downloaded += 1
                except Exception as e:
                    print(f"    [error] {e}")

    print(f"  → {downloaded} downloaded, {skipped} skipped")
    return downloaded

# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Sync Canvas files to local MBA folders.")
    parser.add_argument("--course", help="Partial course folder name (e.g. mgt-561)")
    parser.add_argument("--reauth", action="store_true", help="Force re-login")
    parser.add_argument("--refresh-syllabus", action="store_true", help="Re-parse syllabus caches")
    parser.add_argument("--clean", action="store_true", help="Remove old downloads before syncing (keeps syllabus and cache)")
    args = parser.parse_args()

    cookie = get_session(reauth=args.reauth)
    api = CanvasAPI(cookie)

    quarter_folder = ACADEMIC_ROOT / CURRENT_QUARTER
    local_folders = sorted(
        f for f in quarter_folder.iterdir()
        if f.is_dir() and not f.name.startswith(".")
    )

    local_folders = [f for f in local_folders if f.name not in SKIP_COURSES]

    if args.course:
        local_folders = [f for f in local_folders if args.course.lower() in f.name.lower()]
        if not local_folders:
            print(f"No folder matching '{args.course}' in {quarter_folder}")
            sys.exit(1)

    print("Fetching Canvas course list...")
    canvas_courses = api.get("/api/v1/courses", {"enrollment_state": "active", "per_page": 50})
    # Prefer umbrella courses — filter out section-specific INACTIVE ones
    active_courses = [c for c in canvas_courses if not c.get("name", "").startswith("INACTIVE")]
    if not active_courses:
        active_courses = canvas_courses  # fallback
    print("Canvas courses found (active):")
    for c in active_courses:
        print(f"  [{c['id']}] {c.get('course_code','')} — {c.get('name','')}")
    course_map = match_courses(local_folders, active_courses)

    if not course_map:
        print("No courses matched. Try --reauth if your session expired.")
        sys.exit(1)

    total = 0
    if args.clean:
        for folder in course_map:
            print(f"  Cleaning {folder.name}...")
            for item in sorted(folder.iterdir()):
                if item.name.startswith("."):
                    continue
                if item.is_file() and "syllabus" in item.name.lower():
                    continue
                if item.is_dir():
                    shutil.rmtree(item)
                elif item.is_file():
                    item.unlink()
    for folder, course_id in course_map.items():
        total += sync_course(api, folder, course_id, refresh_syllabus=args.refresh_syllabus)

    print(f"\n{'═' * 60}")
    print(f"Total: {total} file(s) downloaded across {len(course_map)} course(s)")


if __name__ == "__main__":
    main()
