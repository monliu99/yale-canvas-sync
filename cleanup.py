#!/usr/bin/env python3
"""
MBA file cleanup script.
Renames course folders and files to follow the yyyymmdd-kebab-case convention.

Rules:
  - Quarter folders (2025-fall-1, etc.): untouched
  - Course folders: kebab-case (e.g. "MGT 401 Groups & Teams" -> "mgt-401-groups-and-teams")
  - Files at course-folder level: yyyymmdd-kebab-case.ext
  - Subfolders inside course folders: yyyymmdd-kebab-case
  - Files inside those subfolders: kebab-case.ext (no date)
  - Date comes from the filename if present, else from file mtime
  - Skips hidden files/folders (.) and Word temp files (~$)

Usage:
  python cleanup.py          # dry run — shows what would change
  python cleanup.py --apply  # actually rename
"""

import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

ROOT = Path("/Users/moliu/Documents/mba/02-academic")
DRY_RUN = "--apply" not in sys.argv


def mtime_date(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y%m%d")


def extract_date(name: str) -> tuple[Optional[str], str]:
    """Pull a leading yyyymmdd out of a name. Returns (date, remainder) or (None, name)."""
    m = re.match(r"^(\d{8})[\s\-_]*(.*)", name)
    if m:
        candidate, rest = m.group(1), m.group(2).strip()
        try:
            datetime.strptime(candidate, "%Y%m%d")
            return candidate, rest
        except ValueError:
            pass
    return None, name


def to_kebab(s: str) -> str:
    s = s.strip()
    s = s.replace("&", "and")
    s = re.sub(r"[\s_]+", "-", s)
    s = re.sub(r"[^\w-]", "", s)   # strip anything that's not alphanumeric or hyphen
    s = s.replace("_", "-")
    s = s.lower()
    s = re.sub(r"-+", "-", s)
    return s.strip("-")


def should_skip(path: Path) -> bool:
    name = path.name
    return name.startswith(".") or name.startswith("~$") or name == "README.md"


def new_course_folder_name(name: str) -> str:
    return to_kebab(name)


def new_subfolder_name(path: Path) -> str:
    name = path.name
    date, rest = extract_date(name)
    if not date:
        date = mtime_date(path)
        rest = name
    kebab = to_kebab(rest)
    return f"{date}-{kebab}" if kebab else date


def new_top_file_name(path: Path) -> str:
    stem, suffix = path.stem, path.suffix.lower()
    date, rest = extract_date(stem)
    if not date:
        date = mtime_date(path)
        rest = stem
    kebab = to_kebab(rest)
    return f"{date}-{kebab}{suffix}" if kebab else f"{date}{suffix}"


def new_sub_file_name(path: Path) -> str:
    stem, suffix = path.stem, path.suffix.lower()
    kebab = to_kebab(stem)
    return f"{kebab}{suffix}" if kebab else path.name


def collect_renames() -> list[tuple[Path, Path]]:
    renames = []

    def queue(old: Path, new_name: str):
        if old.name != new_name:
            renames.append((old, old.parent / new_name))

    for quarter_dir in sorted(ROOT.iterdir()):
        if not quarter_dir.is_dir() or should_skip(quarter_dir):
            continue

        for course_dir in sorted(quarter_dir.iterdir()):
            if not course_dir.is_dir() or should_skip(course_dir):
                continue

            # Files and subfolders inside the course folder
            for item in sorted(course_dir.iterdir()):
                if should_skip(item):
                    continue
                if item.is_file():
                    queue(item, new_top_file_name(item))
                elif item.is_dir():
                    # Files inside the subfolder (no date)
                    for subitem in sorted(item.iterdir()):
                        if should_skip(subitem) or not subitem.is_file():
                            continue
                        queue(subitem, new_sub_file_name(subitem))
                    # Then the subfolder itself
                    queue(item, new_subfolder_name(item))

            # Finally the course folder
            queue(course_dir, new_course_folder_name(course_dir.name))

    return renames


def main():
    renames = collect_renames()

    if not renames:
        print("Nothing to rename — everything already matches the convention.")
        return

    prefix = "DRY RUN — would rename" if DRY_RUN else "Renaming"
    print(f"{prefix} {len(renames)} item(s):\n")

    for old, new in renames:
        rel = old.relative_to(ROOT)
        print(f"  {rel}")
        print(f"  → {new.name}\n")

    if DRY_RUN:
        print(f"Run with --apply to execute.")
        return

    errors: list[str] = []
    applied = 0
    for old, new in renames:
        if not old.exists():
            errors.append(f"SKIP (gone?): {old}")
            continue
        if new.exists():
            errors.append(f"CONFLICT (target exists): {new}")
            continue
        old.rename(new)
        applied += 1

    print(f"{applied} rename(s) applied.")
    if errors:
        print(f"\n{len(errors)} error(s):")
        for e in errors:
            print(f"  {e}")


if __name__ == "__main__":
    main()
