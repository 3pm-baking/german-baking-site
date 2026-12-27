#!/usr/bin/env python3
"""
Static site generator for 3pm German Baking.

Reads YAML files from content/products/ and generates static HTML pages in products/
Reads YAML files from content/locations/ and passes them to the landing page template.
Reads markdown files from content/blog/ and generates blog/index.html + blog/*.html
"""

import json
import os
import re
import subprocess
import sys
from calendar import Calendar
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime
from enum import StrEnum
from pathlib import Path
from typing import Self
from zoneinfo import ZoneInfo

import markdown as md
import yaml
from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import BaseModel, field_validator, model_validator

from mdext.code_block_title import CodeBlockTitleExtension
from preorder_checks import PreorderCheckError, run_preorder_checks

# Base URL of the tailgate order API (overridable for local testing)
TAILGATE_API_BASE = os.environ.get("TAILGATE_API_BASE", "https://order.germanbakingasheville.com").rstrip("/")


class Badge(StrEnum):
    """Food sensitivity / dietary badges.

    Values match the CSS class suffixes used in templates
    (e.g. ``badge--gf-option``, ``badge-icon--gf``).
    """

    GF_OPTION = "gf-option"
    GF = "gf"
    DAIRY_FREE_OPTION = "dairy-free-option"
    DAIRY_FREE = "dairy-free"
    LF_OPTION = "lf-option"
    LF = "lf"
    VEGETARIAN = "vegetarian"
    VEGAN = "vegan"

    @property
    def icon(self) -> str | None:
        """2-letter icon shown on the landing page product card, or None to hide."""
        return {
            Badge.GF_OPTION: "GF",
            Badge.GF: "GF",
            Badge.DAIRY_FREE_OPTION: "DF",
            Badge.DAIRY_FREE: "DF",
            Badge.LF_OPTION: "LF",
            Badge.LF: "LF",
            Badge.VEGETARIAN: None,
            Badge.VEGAN: "V",
        }[self]

    @property
    def aria_label(self) -> str:
        """Accessible label used in ``aria-label`` / ``title`` attributes."""
        return {
            Badge.GF_OPTION: "Gluten-Free option available",
            Badge.GF: "Gluten-Free",
            Badge.DAIRY_FREE_OPTION: "Dairy-Free option available",
            Badge.DAIRY_FREE: "Dairy-Free",
            Badge.LF_OPTION: "Lactose-Free option available",
            Badge.LF: "Lactose-Free",
            Badge.VEGETARIAN: "Vegetarian",
            Badge.VEGAN: "Vegan",
        }[self]

    @property
    def display_name(self) -> str:
        """Full human-readable name shown on product detail pages."""
        return {
            Badge.GF_OPTION: "Gluten-Free Option",
            Badge.GF: "Gluten-Free ✓",
            Badge.DAIRY_FREE_OPTION: "Dairy-Free Option",
            Badge.DAIRY_FREE: "Dairy-Free ✓",
            Badge.LF_OPTION: "Lactose-Free Option",
            Badge.LF: "Lactose-Free ✓",
            Badge.VEGETARIAN: "Vegetarian ✓",
            Badge.VEGAN: "Vegan ✓",
        }[self]


class ProductSection(BaseModel):
    title: str
    content: str
    type: str | None = None


class Product(BaseModel):
    title: str
    german_name: str
    slug: str | None = None
    image: str | None = None
    description: str
    meta_description: str | None = None
    page_title: str | None = None
    og_description: str | None = None
    price: float | None = None
    badges: list[Badge] = []
    sections: list[ProductSection] = []
    seasons: list[str] = []
    season_order: int | None = None
    always_available: bool = False

    @field_validator("sections", mode="before")
    @classmethod
    def coerce_null_sections(cls, v: object) -> object:
        return v if v is not None else []

    @model_validator(mode="after")
    def set_derived_defaults(self) -> Self:
        if self.page_title is None:
            self.page_title = f"{self.title} | 3pm German Baking"
        if self.og_description is None:
            self.og_description = self.description
        return self

    @property
    def has_page(self) -> bool:
        """Full product page content exists (=> clickable on the site)."""
        return bool(self.sections)


def format_schedule_display(sched: dict) -> str | None:
    """Derive a human-readable schedule string from structured schedule data.

    Handles ``interval_weeks`` for frequency prefixes (e.g. "Every other Saturday"
    vs "Saturdays") and formats dates/times in the style used by farmers markets.
    Returns ``None`` if the data is insufficient to generate a string.
    """
    day = sched.get("day_of_week", "")
    interval = sched.get("frequency", {}).get("interval_weeks", 1)

    if not day:
        return None

    # Day prefix — pluralize for weekly, prefix for biweekly
    if interval == 1:
        day_prefix = f"{day}s"
    elif interval == 2:
        day_prefix = f"Every other {day}"
    else:
        day_prefix = f"Every {interval} {day}s"

    # Parse ISO dates from the raw YAML values (still strings at this point)
    start = end = None
    try:
        if sched.get("start_date"):
            start = datetime.strptime(str(sched["start_date"]), "%Y-%m-%d")
    except ValueError, TypeError:
        pass
    try:
        if sched.get("end_date"):
            end = datetime.strptime(str(sched["end_date"]), "%Y-%m-%d")
    except ValueError, TypeError:
        pass

    if not start and not end:
        return None

    def _fmt_date(d: datetime) -> str:
        return d.strftime("%B %d").replace(" 0", " ")

    if start and end:
        date_str = f"{_fmt_date(start)} - {_fmt_date(end)}"
    elif start:
        date_str = f"Starting {_fmt_date(start)}"
    else:
        date_str = f"Through {_fmt_date(end)}"

    # Format times — handles both "15:30" and sexagesimal 540 (= 09:00)
    def _fmt_time(t: object) -> str | None:
        if t is None:
            return None
        raw = str(t)
        # PyYAML 1.1 parses 09:00 as sexagesimal → integer 540
        if raw.lstrip("-").isdigit():
            mins = int(raw)
            raw = f"{mins // 60:02d}:{mins % 60:02d}"
        parts = raw.split(":")
        if len(parts) != 2:
            return None
        try:
            h, m = int(parts[0]), int(parts[1])
        except ValueError:
            return None
        ampm = "am" if h < 12 else "pm"
        h12 = h if 1 <= h <= 12 else (h - 12 if h > 12 else 12)
        if h == 0:
            h12 = 12
        return f"{h12}:{m:02d}{ampm}" if m else f"{h12}{ampm}"

    start_time = _fmt_time(sched.get("start_time"))
    end_time = _fmt_time(sched.get("end_time"))
    time_str = f" · {start_time}-{end_time}" if start_time and end_time else ""

    return f"{day_prefix}, {date_str}{time_str}"


class Location(BaseModel):
    name: str
    schedule: str | dict | None = None
    schedule_display: str | None = None
    address: str | None = None
    url: str | None = None
    note: str | None = None
    notes: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    type: str | None = None
    # Pop-ups: explicit occurrence dates (ISO strings) instead of a recurring
    # schedule. Stale when every date is in the past.
    dates: list[date] | None = None
    # Hoisted from a structured schedule block (recurring markets)
    exclude_dates: list[date] | None = None
    extra_dates: list[date] | None = None
    interval_weeks: int = 1
    offset_weeks: int = 0
    # Computed at validation time — not read from YAML
    upcoming: bool = False
    active: bool = True
    stale: bool = False

    @model_validator(mode="before")
    @classmethod
    def normalize(cls, data: dict) -> dict:
        # Normalize notes -> note
        if "notes" in data and "note" not in data:
            data["note"] = data.pop("notes")

        # Strip redundant note prefixes that duplicate location name content
        if data.get("note") and data.get("name"):
            name = data["name"]
            note = data["note"]
            for match in re.finditer(r"\(([^)]+)\)", name):
                prefix = match.group(1).lower()
                if note.lower().startswith(prefix):
                    stripped = note[len(match.group(1)) :].lstrip(" —:,-–")
                    data["note"] = stripped if stripped else None
                    break

        # Pop-ups carry a display-only schedule string, not a structured block
        if data.get("schedule_display") and not isinstance(data.get("schedule"), dict):
            data["schedule"] = data["schedule_display"]

        # Handle structured schedule (new format)
        sched = data.get("schedule")
        if isinstance(sched, dict):
            # Extract dates from nested schedule if not already top-level
            if "start_date" not in data and sched.get("start_date"):
                data["start_date"] = sched["start_date"]
            if "end_date" not in data and sched.get("end_date"):
                data["end_date"] = sched["end_date"]
            freq = sched.get("frequency", {})
            data["interval_weeks"] = int(freq.get("interval_weeks", 1))
            data["offset_weeks"] = int(freq.get("offset_weeks", 0))
            if sched.get("exclude_dates"):
                data["exclude_dates"] = sched["exclude_dates"]
            if sched.get("extra_dates"):
                data["extra_dates"] = sched["extra_dates"]
            # Derive display string from structured data (with fallback)
            derived = format_schedule_display(sched)
            if derived:
                data["schedule"] = derived
            elif data.get("schedule_display"):
                data["schedule"] = data["schedule_display"]
            else:
                data["schedule"] = ""

        # Suppress note when it duplicates the schedule text
        if data.get("note") and data.get("schedule"):
            if data["note"].strip().lower() in data["schedule"].lower():
                data["note"] = None

        return data

    @model_validator(mode="after")
    def compute_status(self) -> Self:
        if self.dates:
            today = _today_et()
            self.upcoming = all(d > today for d in self.dates)
            self.active = today in self.dates
            self.stale = max(self.dates) < today
        elif self.start_date and self.end_date:
            today = _today_et()
            # Actual market days: the recurring cycle minus excludes plus
            # extras. "Season over" means the last one is in the past —
            # an excluded final end_date does not keep the card active.
            occurrences = self.occurrence_dates()
            if occurrences:
                self.upcoming = min(occurrences) > today
                self.active = today in occurrences
                self.stale = max(occurrences) < today
            else:
                self.upcoming = self.start_date > today
                self.active = self.start_date <= today <= self.end_date
                self.stale = self.end_date < today
        return self

    def occurrence_dates(self) -> set[date]:
        """Actual market days for a recurring schedule: on-cycle dates
        minus exclude_dates, plus extra_dates."""
        if not self.start_date or not self.end_date:
            return set()
        first = self.start_date + timedelta(weeks=self.offset_weeks)
        step = timedelta(weeks=self.interval_weeks)
        days = set()
        d = first
        while d <= self.end_date:
            days.add(d)
            d += step
        days -= set(self.exclude_dates or [])
        days |= set(self.extra_dates or [])
        return days


class BlogPost(BaseModel):
    title: str
    date: date
    slug: str | None = None
    author: str = "3pm German Baking Team"
    excerpt: str
    image: str | None = None
    meta_description: str | None = None
    page_title: str | None = None
    og_description: str | None = None
    hide_featured_image: bool = False
    image_width: int = 800
    image_height: int = 533
    updated_date: date | None = None
    alt_text: str | None = None
    tags: list[str] = []
    related_products: list[str] = []
    word_count: int = 0
    reading_time: int = 0
    has_code: bool = False
    content_html: str = ""
    display_date: str = ""

    @model_validator(mode="after")
    def set_derived_defaults(self) -> Self:
        if self.page_title is None:
            self.page_title = f"{self.title} | 3pm German Baking Blog"
        if self.og_description is None:
            self.og_description = self.excerpt
        if self.slug is None:
            slug = re.sub(r"[^a-z0-9\s-]", "", self.title.lower())
            slug = re.sub(r"\s+", "-", slug)
            self.slug = slug.strip("-")
        self.display_date = self.date.strftime("%B %d, %Y")
        if self.author not in AUTHOR_EMAILS:
            raise ValueError(f"Unknown author '{self.author}' — add email to AUTHOR_EMAILS in build.py")
        text = re.sub(r"<[^>]+>", "", self.content_html)
        self.word_count = len(text.split())
        self.reading_time = max(1, (self.word_count + 199) // 200)
        return self


# Badge lookup dicts for templates — derived from the Badge enum so there is
# a single source of truth.
BADGE_ICONS = {b.value: b.icon for b in Badge}


def load_homepage_available_now_count() -> int:
    """How many in-season products the homepage grid features.

    Configured in the zentrale repo's data/product-availability.yaml
    (``homepage_available_now``) — the merchandising config file. Falls back
    to 15 (full lineup) when the file is unavailable (standalone site clone).
    """
    config_path = Path(__file__).parent.parent / "data" / "product-availability.yaml"
    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        return int(data.get("homepage_available_now", 15))
    except OSError, yaml.YAMLError:
        return 15


BADGE_LABELS = {b.value: b.aria_label for b in Badge}
BADGE_NAMES = {b.value: b.display_name for b in Badge}

#: Prefix that walks from a generated page back to the site root. Empty for a
#: page served from ``/``; ``../`` for one served from a subdirectory. Shared
#: partials (the product card) use it so the same markup works at either depth —
#: without it, a card rendered under /products/ asks for /products/images/… and
#: the customer gets a broken-image icon.
RELATIVE_ROOT_SUBDIR = "../"

#: Dietary filters offered above the Available Now grid, as (badge slug, label),
#: in the order the chips render. Only the badges actually in use today — an
#: "option available" badge means the item can be adapted on request, which is
#: not the same promise as the item being free of it, so it gets no chip.
DIET_FILTERS = (
    ("gf", "Gluten-Free"),
    ("dairy-free", "Dairy-Free"),
    ("vegan", "Vegan"),
)


def diet_filters(products: list[dict]) -> list[dict]:
    """Dietary filters the given products can actually satisfy.

    A chip is only rendered when at least one product carries the badge. A
    filter that hides every list on the page is worse than no filter: it reads
    as "we have nothing for you" instead of "nothing to filter by".
    """
    offered = []
    for slug, label in DIET_FILTERS:
        if any(slug in (product.get("badges") or []) for product in products):
            offered.append({"slug": slug, "label": label})
    return offered


# Author emails for RSS feed attribution (single source of truth)
AUTHOR_EMAILS = {
    "William": "william@germanbakingasheville.com",
    "Mary": "mary@germanbakingasheville.com",
    "3pm German Baking Team": "info@germanbakingasheville.com",
}


def load_also_available(content_dir: Path) -> list[dict]:
    """Load 'Also Available' items from content/products/also-available/.

    Returns:
        list of dicts with keys: title, german_name, description
    """
    also_available_dir = content_dir / "also-available"
    if not also_available_dir.exists():
        print(f"Warning: {also_available_dir} not found, skipping")
        return []

    items = []
    for yaml_file in sorted(also_available_dir.glob("*.yml")):
        raw = yaml.safe_load(yaml_file.read_text(encoding="utf-8"))
        if not raw:
            print(f"  (skipping empty file: {yaml_file.name})")
            continue
        if raw.get("website") is False:
            print(f"  (skipping website: false — {yaml_file.name})")
            continue
        items.append({
            "title": raw["title"],
            "german_name": raw.get("german_name", ""),
            "description": raw.get("description", ""),
            "badges": raw.get("badges", []),
        })

    print(f"Loaded {len(items)} item(s) for 'Also Available'")
    return items


def parse_location(filepath: Path) -> dict:
    """Parse a YAML file with farmers market / location data.

    Validates with the Location Pydantic model and computes upcoming/active/stale
    flags from start_date and end_date.

    Returns:
        dict with location metadata
    """
    raw = yaml.safe_load(filepath.read_text(encoding="utf-8"))
    if not raw:
        raise ValueError(f"File {filepath} is empty or invalid YAML")
    location = Location.model_validate(raw)
    return location.model_dump()


def load_locations(content_dir: Path) -> list:
    """Load farmers market / location data from content/locations/.

    Stale locations (past their last market day) are excluded from the
    returned list, except recurring markets: those linger as greyed-out
    thank-you cards. Pop-ups drop off once all their dates pass.

    Returns:
        list of active/upcoming location dicts, sorted by filename
        (01-, 02- prefix = display order). One card per market name:
        when several seasons share a name (e.g. spring + main), only
        the latest season is kept.
    """
    locations_dir = content_dir.parent / "locations"
    if not locations_dir.exists():
        print(f"Warning: {locations_dir} not found, skipping locations")
        return []

    yaml_files = sorted(locations_dir.glob("*.yml"))
    locations = []

    for yaml_file in yaml_files:
        try:
            location_data = parse_location(yaml_file)
            is_popup = location_data.get("type") == "popup"
            if location_data["stale"] and is_popup:
                print(f"  (skipping stale location: {location_data['name']})")
                continue
            locations.append(location_data)
        except Exception as e:
            print(f"✗ Error loading {yaml_file.name}: {e}")

    # One card per market: multiple registry seasons (spring, main, ...)
    # can share a name. Keep only the latest season so past seasons do
    # not stack up as repeated greyed cards.
    latest: dict[str, dict] = {}
    for loc in locations:
        name = loc["name"]
        current = latest.get(name)
        if current is None or (loc["end_date"] or date.min) > (current["end_date"] or date.min):
            if current is not None:
                print(f"  (dropping older season of {name})")
            latest[name] = loc
        else:
            print(f"  (dropping older season of {name})")

    locations = list(latest.values())
    print(f"Loaded {len(locations)} location(s) from locations/")
    return locations


# ---------------------------------------------------------------------------
# Market calendar builder
# ---------------------------------------------------------------------------


def _parse_date(value: object) -> date:
    """Return a date from a date object or ISO-format string."""
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def _is_market_day(d: date, schedule: dict) -> bool:
    """Check if *d* falls on a market day according to *schedule*.

    A date counts if it lands on the recurring cycle or is listed in the
    schedule's ``extra_dates`` (one-off added market days).
    """
    start = _parse_date(schedule["start_date"])
    end = _parse_date(schedule["end_date"])
    if d < start or d > end:
        return False
    freq = schedule.get("frequency", {})
    interval = int(freq.get("interval_weeks", 1)) * 7
    offset = int(freq.get("offset_weeks", 0)) * 7
    first = start + timedelta(days=offset)
    if (d - first).days % interval == 0:
        return True
    extra = schedule.get("extra_dates", [])
    return d in {_parse_date(x) for x in extra}


def _classify_cell(d: date, schedules: list[dict]) -> str | None:
    """Classify a single date against all market schedules.

    Returns ``'active'``, ``'excluded'``, ``'normal'``, or ``'off_season'``.
    The ``'today'`` class is handled client-side via JavaScript so the
    highlighted date reflects the visitor's Eastern Time, not build time.
    """
    active = False
    excluded = False
    for s in schedules:
        if not _is_market_day(d, s):
            continue
        raw_exclude = s.get("exclude_dates", [])
        ex_set = {_parse_date(x) for x in raw_exclude} if raw_exclude else set()
        if d in ex_set:
            excluded = True
        else:
            active = True
    if active:
        return "active"
    if excluded:
        return "excluded"
    for s in schedules:
        start = _parse_date(s["start_date"])
        end = _parse_date(s["end_date"])
        if start <= d <= end:
            return "normal"
    return "off_season"


def _today_et() -> date:
    return datetime.now(ZoneInfo("America/New_York")).date()


def _add_months(source: date, n: int) -> date:
    """Return the first of the month *n* months from *source*."""
    total = source.year * 12 + source.month - 1 + n
    return date(total // 12, total % 12 + 1, 1)


def _get_active_markets(d: date, schedules: list[dict]) -> list[str]:
    """Return the names of markets whose schedule includes *d*.
    Returns excluded dates too so the tooltip shows "which market" even on skipped days.
    """
    names: list[str] = []
    for entry in schedules:
        sched = entry["schedule"]
        if _is_market_day(d, sched):
            names.append(entry["name"])
    return names


def build_market_calendars(locations_dir: Path) -> list[dict]:
    """Build calendar data for the current and next month.

    Reads location YAML files directly to extract raw schedule data,
    then computes which days in each month are active market days.

    Returns a list of calendar dicts, one per month, each with::

        {"month_name": "July 2026",
         "weeks": [[{"day": 1, "kind": "active", "markets": ["West Asheville..."]}, ...], ...]}

    Returns an empty list if no schedules are found.
    """
    if not locations_dir.is_dir():
        return []

    schedules: list[dict] = []
    popup_schedules: list[dict] = []
    popup_date_count = 0
    for yaml_file in sorted(locations_dir.glob("*.yml")):
        raw = yaml.safe_load(yaml_file.read_text(encoding="utf-8"))
        if not raw:
            continue
        sched = raw.get("schedule")
        if isinstance(sched, dict):
            schedules.append({"name": raw.get("name", ""), "schedule": sched})
        elif raw.get("dates"):
            # Pop-ups carry an explicit `dates` list instead of a recurring
            # schedule. Turn each occurrence into a one-day pseudo-schedule
            # so the calendar highlights it like a market day.
            for d in raw["dates"]:
                d_parsed = _parse_date(d)
                popup_schedules.append({
                    "name": raw.get("name", ""),
                    "schedule": {
                        "start_date": d_parsed,
                        "end_date": d_parsed,
                        "frequency": {"interval_weeks": 1, "offset_weeks": 0},
                    },
                })
                popup_date_count += 1

    schedules += popup_schedules
    if not schedules:
        return []

    months: list[dict] = []
    cal = Calendar(firstweekday=6)  # Sunday first
    ref = _today_et()

    for offset in range(2):
        month_date = _add_months(ref, offset)
        y, m = month_date.year, month_date.month

        weeks: list[list[dict]] = []
        for cal_week in cal.monthdatescalendar(y, m):
            week: list[dict] = []
            for d in cal_week:
                if d.month != m:
                    week.append({"day": None, "kind": None, "markets": []})
                else:
                    regular_kind = _classify_cell(d, [e["schedule"] for e in schedules if e not in popup_schedules])
                    is_popup = any(_is_market_day(d, e["schedule"]) for e in popup_schedules)
                    if is_popup and regular_kind == "active":
                        kind = regular_kind  # regular market day wins styling
                    elif is_popup:
                        kind = "popup"
                    else:
                        kind = regular_kind
                    markets = _get_active_markets(d, schedules)
                    week.append({"day": d.day, "kind": kind, "markets": markets})
            weeks.append(week)

        months.append({
            "month_name": month_date.strftime("%B %Y"),
            "month_num": m,
            "year": y,
            "weeks": weeks,
        })

    popup_note = f" (incl. {popup_date_count} pop-up date(s))" if popup_date_count else ""
    print(f"Built market calendars for {months[0]['month_name']} and {months[1]['month_name']}{popup_note}")
    return months


def load_blog_posts(content_dir: Path) -> list[dict]:
    """Load blog posts from content/blog/*.md.

    Each file has YAML frontmatter followed by markdown content.
    Posts dated in the future are excluded unless PREVIEW=true is set.
    Posts are returned sorted by date (newest first).

    Returns:
        list of blog post dicts
    """
    preview = os.environ.get("PREVIEW", "").lower() in ("1", "true", "yes")
    blog_dir = content_dir.parent / "blog"
    if not blog_dir.exists():
        print("Warning: content/blog/ not found, skipping blog")
        return []

    raw_posts = []
    for md_file in sorted(blog_dir.glob("*.md"), reverse=True):
        raw_text = md_file.read_text(encoding="utf-8")
        parts = raw_text.split("---", 2)
        if len(parts) < 3:
            print(f"  (skipping {md_file.name}: no valid frontmatter)")
            continue

        frontmatter_raw = parts[1].strip()
        markdown_body = parts[2].strip()

        frontmatter = yaml.safe_load(frontmatter_raw)
        if not frontmatter:
            print(f"  (skipping empty file: {md_file.name})")
            continue

        frontmatter["has_code"] = bool(re.search(r"^[~`]{3,}\s*\w", markdown_body, re.MULTILINE))
        frontmatter["content_html"] = md.markdown(
            markdown_body,
            extensions=["extra", CodeBlockTitleExtension()],
        )
        post = BlogPost.model_validate(frontmatter)
        raw_posts.append(post)

    if not preview:
        today = _today_et()
        skipped = [p for p in raw_posts if p.date > today]
        for p in skipped:
            print(f"  (skipping future post: {p.title} [{p.date}])")
        raw_posts = [p for p in raw_posts if p.date <= today]
    else:
        print("  PREVIEW mode: including future-dated posts")

    posts = [p.model_dump(mode="json") for p in raw_posts]
    posts.sort(key=lambda p: p["date"], reverse=True)
    print(f"Loaded {len(posts)} blog post(s) from blog/")
    return posts


def _rfc822_filter(value: str) -> str:
    """Jinja2 filter: convert ISO date/datetime string to RFC 822 format."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return format_datetime(dt)


def _make_webp_filter(base_dir: Path):
    """Jinja2 filter: convert image path to WebP if a .webp file exists next to it.

    Template passes just the filename (e.g. ``cheesecake.jpg``); the ``images/``
    or ``../images/`` prefix is part of the template's HTML markup.
    """

    def _filter(name: str) -> str:
        if not name:
            return name
        webp_name = re.sub(r"\.(jpg|jpeg)$", ".webp", name)
        # Check images/ first (all product/blog images live there)
        if (base_dir / "images" / webp_name).exists():
            return webp_name
        # Also check raw path (e.g. if "images/foo.jpg" is passed directly)
        clean = re.sub(r"^(\.\./)+", "", webp_name)
        if (base_dir / clean).exists():
            return webp_name
        return name

    return _filter


def build_rss_feed(env: Environment, posts: list[dict]) -> None:
    """Generate the RSS 2.0 feed (feed.xml) from blog posts."""
    template = env.get_template("rss.xml")
    build_date = datetime.now(UTC).isoformat()
    enriched_posts = [{**post, "author_email": AUTHOR_EMAILS.get(post["author"])} for post in posts]
    xml = template.render(posts=enriched_posts, build_date=build_date)

    output_file = Path(__file__).parent / "feed.xml"
    if output_file.exists():
        old_xml = output_file.read_text(encoding="utf-8")
        # Strip the timestamp-only diff (lastBuildDate) from comparison
        old_stripped = re.sub(r"\s*<lastBuildDate>.*?</lastBuildDate>", "", old_xml)
        new_stripped = re.sub(r"\s*<lastBuildDate>.*?</lastBuildDate>", "", xml)
        if old_stripped == new_stripped:
            print(f"  feed.xml unchanged ({len(posts[:20])} post(s))")
            return
    output_file.write_text(xml, encoding="utf-8")
    print(f"✓ templates/rss.xml → feed.xml ({len(posts[:20])} post(s))")


def _get_popup_markets(locations_dir: Path) -> list[dict]:
    """Return markets happening today (preferred) or tomorrow.

    Checks raw location YAML files for active, non-excluded market days.
    Returns a list of dicts with name, time, address, url, when, and end_time.
    (``'today'`` or ``'tomorrow'``). Returns empty list if nothing matches.

    Set ``POPUP_PREVIEW=today|tomorrow`` to override the ``when`` field
    for testing (e.g. forcing "See you today!" even for a tomorrow market).
    """
    if not locations_dir.is_dir():
        return []

    today = _today_et()
    tomorrow = today + timedelta(days=1)
    preview = os.environ.get("POPUP_PREVIEW", "").lower()

    for target, when in ((today, "today"), (tomorrow, "tomorrow")):
        results = []
        for yaml_file in sorted(locations_dir.glob("*.yml")):
            raw = yaml.safe_load(yaml_file.read_text(encoding="utf-8"))
            if not raw:
                continue
            sched = raw.get("schedule")
            if not isinstance(sched, dict):
                continue
            extra_dates = sched.get("extra_dates", [])
            extra_set = {_parse_date(x) for x in extra_dates} if extra_dates else set()
            if not _is_market_day(target, sched) and target not in extra_set:
                continue
            ex_set = {_parse_date(x) for x in sched.get("exclude_dates", [])}
            if target in ex_set:
                continue
            results.append({
                "name": raw.get("name", ""),
                "time": _popup_time_str(sched),
                "address": raw.get("address", ""),
                "url": raw.get("url", ""),
                "when": when,
                "end_time": _raw_time_str(sched.get("end_time")),
                "date": target.isoformat(),
            })
        if results:
            if preview in ("today", "tomorrow"):
                for r in results:
                    r["when"] = preview
            return results

    return []


def _raw_time_str(t: object) -> str | None:
    """Convert a schedule time value to ``HH:MM`` string (e.g. ``"18:30"``)."""
    if t is None:
        return None
    raw = str(t)
    if raw.lstrip("-").isdigit():
        mins = int(raw)
        raw = f"{mins // 60:02d}:{mins % 60:02d}"
    parts = raw.split(":")
    if len(parts) != 2:
        return None
    try:
        int(parts[0]), int(parts[1])
    except ValueError:
        return None
    return f"{int(parts[0]):02d}:{int(parts[1]):02d}"


def _popup_time_str(sched: dict) -> str:
    """Format start/end times for popup display (e.g. ``9am–12pm``)."""

    def _fmt(t: object) -> str | None:
        if t is None:
            return None
        raw = str(t)
        if raw.lstrip("-").isdigit():
            mins = int(raw)
            raw = f"{mins // 60:02d}:{mins % 60:02d}"
        parts = raw.split(":")
        if len(parts) != 2:
            return None
        try:
            h, m = int(parts[0]), int(parts[1])
        except ValueError:
            return None
        ampm = "am" if h < 12 else "pm"
        h12 = h if 1 <= h <= 12 else (h - 12 if h > 12 else 12)
        if h == 0:
            h12 = 12
        return f"{h12}:{m:02d}{ampm}" if m else f"{h12}{ampm}"

    start = _fmt(sched.get("start_time"))
    end = _fmt(sched.get("end_time"))
    if start and end:
        return f"{start}-{end}"
    return start or end or ""


def build_blog_index(env: Environment, posts: list[dict]) -> None:
    """Generate the blog listing page (blog/index.html)."""
    template = env.get_template("blog-index.html")
    html = template.render(posts=posts)

    output_dir = Path(__file__).parent / "blog"
    output_dir.mkdir(exist_ok=True)
    output_file = output_dir / "index.html"
    output_file.write_text(html, encoding="utf-8")
    print("✓ templates/blog-index.html → blog/index.html")


def _upcoming_occurrences(loc: dict, today: date) -> list[date]:
    """Dates on or after *today* where this location holds a market.

    Recurring markets: on-cycle dates minus exclude_dates, plus
    extra_dates. Pop-ups: their explicit dates list.
    """
    if loc.get("dates"):
        return sorted(d for d in loc["dates"] if d >= today)
    start, end = loc.get("start_date"), loc.get("end_date")
    if not start or not end:
        return []
    first = start + timedelta(weeks=loc.get("offset_weeks", 0))
    step = timedelta(weeks=loc.get("interval_weeks", 1))
    days: set[date] = set()
    d = first
    while d <= end:
        days.add(d)
        d += step
    days -= set(loc.get("exclude_dates") or [])
    days |= set(loc.get("extra_dates") or [])
    return sorted(d for d in days if d >= today)


def next_market_day(locations: list) -> dict | None:
    """Soonest upcoming market day among non-stale locations.

    Returns {"date": date, "markets": [names]} or None when no market
    is scheduled ahead (off-season).
    """
    today = _today_et()
    best: dict | None = None
    for loc in locations:
        if loc["stale"]:
            continue
        upcoming = _upcoming_occurrences(loc, today)
        if not upcoming:
            continue
        day = upcoming[0]
        if best is None or day < best["date"]:
            best = {"date": day, "markets": [loc["name"]]}
        elif day == best["date"] and loc["name"] not in best["markets"]:
            best["markets"].append(loc["name"])
    return best


def build_404_page(env: Environment, locations: list, market_calendars: list) -> None:
    """Generate the branded 404 page.

    GitHub Pages serves 404.html automatically for any URL without a file,
    which beats the default "File not found" GitHub boilerplate. The page
    shows the next market day and the market calendar so a lost visitor
    lands on "where to find us" instead of a dead end.
    """
    template = env.get_template("404.html")
    # Only markets we currently attend: the homepage Find Us list keeps
    # past-season recurring markets as greyed-out thank-you cards, which
    # would answer "where to find us" with markets that are over.
    current = [loc for loc in locations if not loc["stale"]]
    html = template.render(
        locations=current,
        market_calendars=market_calendars,
        next_market=next_market_day(current),
    )
    output_file = Path(__file__).parent / "404.html"
    output_file.write_text(html, encoding="utf-8")
    print("✓ templates/404.html → 404.html")


def build_products_index(env: Environment, categories: dict) -> None:
    """Generate the all-products listing page (products/index.html).

    Groups: In Season, Always Available, Previously Available, Pantry.
    """
    template = env.get_template("products-index.html")
    groups = split_catalog(categories["catalog"])

    html = template.render(
        in_season=groups["in_season"],
        always_available=groups["always_available"],
        previously=groups["previously"],
        pantry=categories["pantry"],
        badge_icons=BADGE_ICONS,
        badge_labels=BADGE_LABELS,
        # This page is served from /products/, so the shared product card needs
        # a way back to the site root for its images and links.
        root=RELATIVE_ROOT_SUBDIR,
    )

    output_dir = Path(__file__).parent / "products"
    output_dir.mkdir(exist_ok=True)
    output_file = output_dir / "index.html"
    output_file.write_text(html, encoding="utf-8")
    print("✓ templates/products-index.html → products/index.html")


def build_blog_pages(env: Environment, posts: list[dict]) -> tuple[int, list]:
    """Generate individual blog post pages in blog/.

    Cleans up stale generated HTML files before building
    (e.g. leftover pages from a PREVIEW build that are no longer published).
    """
    output_dir = Path(__file__).parent / "blog"
    output_dir.mkdir(exist_ok=True)

    for html_file in output_dir.glob("*.html"):
        if html_file.name == "index.html":
            continue
        html_file.unlink()

    template = env.get_template("blog-post.html")
    built_count = 0
    errors = []

    for post in posts:
        try:
            html = template.render(post=post)
            output_file = output_dir / f"{post['slug']}.html"
            output_file.write_text(html, encoding="utf-8")
            print(f"✓ {post['slug']}.md → blog/{output_file.name}")
            built_count += 1
        except Exception as e:
            error_msg = f"✗ {post['slug']}: {str(e)}"
            print(error_msg)
            errors.append(error_msg)

    return built_count, errors


def update_sitemap(
    base_dir: Path,
    product_slugs: list[str] | None = None,
    blog_posts: list[dict] | None = None,
    product_dates: dict[str, str] | None = None,
) -> None:
    """Update lastmod dates and auto-generate sitemap entries.

    lastmod is content-derived, not build-derived: an all-equal "everything
    changed on every build" lastmod carries no crawl-prioritization signal
    and teaches Google to distrust it (2026-12-20 site sweep).

    Homepage lastmod stays build-date-driven: the homepage is assembled from
    live market-calendar, location, and availability state that is not dated
    in any single content file, so today's date is the honest lastmod for it.

    If product_slugs is provided, replaces content between <!-- PRODUCT_START -->
    and <!-- PRODUCT_END --> markers with generated product entries.
    If blog_posts is provided, replaces content between <!-- BLOG_START -->
    and <!-- BLOG_END --> markers with generated blog entries.
    """
    sitemap_path = base_dir / "sitemap.xml"
    if not sitemap_path.exists():
        print("Warning: sitemap.xml not found, skipping sitemap update")
        return

    today_str = _today_et().isoformat()
    content = sitemap_path.read_text(encoding="utf-8")

    # Update homepage lastmod (build-date-driven, see docstring)
    updated = re.sub(
        r"(<loc>https://germanbakingasheville\.com/</loc>\s*<lastmod>)[^<]*(</lastmod>)",
        rf"\g<1>{today_str}\g<2>",
        content,
    )

    if product_slugs is not None:
        product_entries = _generate_product_sitemap_entries(product_slugs, today_str, product_dates)
        if "<!-- PRODUCT_START -->" in updated and "<!-- PRODUCT_END -->" in updated:
            updated = re.sub(
                r"<!-- PRODUCT_START -->.*<!-- PRODUCT_END -->",
                f"<!-- PRODUCT_START -->\n{product_entries}\n  <!-- PRODUCT_END -->",
                updated,
                flags=re.DOTALL,
            )
            print(f"  sitemap.xml → product entries regenerated ({len(product_slugs)} product(s))")
        else:
            print("  Warning: PRODUCT_START/PRODUCT_END markers not found in sitemap.xml")

    if blog_posts is not None:
        blog_entries = _generate_blog_sitemap_entries(blog_posts, today_str)
        if "<!-- BLOG_START -->" in updated and "<!-- BLOG_END -->" in updated:
            updated = re.sub(
                r"<!-- BLOG_START -->.*<!-- BLOG_END -->",
                f"<!-- BLOG_START -->\n{blog_entries}\n  <!-- BLOG_END -->",
                updated,
                flags=re.DOTALL,
            )
            print(f"  sitemap.xml → blog entries updated ({len(blog_posts)} post(s))")
        else:
            print("  Warning: BLOG_START/BLOG_END markers not found in sitemap.xml")

    if updated == content:
        print("  sitemap.xml unchanged")
    else:
        sitemap_path.write_text(updated, encoding="utf-8")
        print("✓ sitemap.xml → lastmod dates refreshed (content-derived)")


def _generate_product_sitemap_entries(slugs: list[str], today_str: str, product_dates: dict[str, str] | None) -> str:
    """Generate sitemap <url> entries for all product pages.

    Product YAMLs carry no date field, so their content date (last git commit
    of the source YAML, computed by ``product_content_dates``) is passed in;
    fall back to today when a date is missing so an entry is never dropped.
    """
    dates = product_dates or {}
    entries = []
    for slug in sorted(slugs):
        entries.append("  <url>")
        entries.append(f"    <loc>https://germanbakingasheville.com/products/{slug}.html</loc>")
        entries.append(f"    <lastmod>{dates.get(slug, today_str)}</lastmod>")
        entries.append("    <changefreq>monthly</changefreq>")
        entries.append("    <priority>0.8</priority>")
        entries.append("  </url>")
    return "\n".join(entries)


def _generate_blog_sitemap_entries(posts: list[dict], today_str: str) -> str:
    """Generate sitemap <url> entries for blog index and all blog posts.

    Post lastmod is the frontmatter ``updated_date`` when set, else ``date``.
    The blog index lastmod follows the newest post content date, so it moves
    only when a post changes rather than on every build.
    """
    lastmods = [post.get("updated_date") or post["date"] for post in posts]
    blog_index_lastmod = max(lastmods, default=today_str)
    entries = [
        "  <url>",
        "    <loc>https://germanbakingasheville.com/blog/</loc>",
        f"    <lastmod>{blog_index_lastmod}</lastmod>",
        "    <changefreq>weekly</changefreq>",
        "    <priority>0.7</priority>",
        "  </url>",
    ]
    for post in posts:
        entries.append("  <url>")
        entries.append(f"    <loc>https://germanbakingasheville.com/blog/{post['slug']}.html</loc>")
        entries.append(f"    <lastmod>{post.get('updated_date') or post['date']}</lastmod>")
        entries.append("    <changefreq>monthly</changefreq>")
        entries.append("    <priority>0.7</priority>")
        entries.append("  </url>")
    return "\n".join(entries)


def _git_content_date(base_dir: Path, filepath: Path, fallback: str) -> str:
    """Last commit date (YYYY-MM-DD) that touched ``filepath``, else fallback."""
    try:
        result = subprocess.run(
            ["git", "log", "-1", "--format=%cs", "--", str(filepath)],
            cwd=base_dir,
            capture_output=True,
            text=True,
            check=True,
        )
        date_str = result.stdout.strip()
        return date_str if date_str else fallback
    except subprocess.CalledProcessError, OSError:
        return fallback


def product_content_dates(content_dir: Path, base_dir: Path, products: list[dict], fallback: str) -> dict[str, str]:
    """Content date per product slug, for sitemap lastmod.

    Reads the ``_source_path`` recorded by ``load_products_by_category`` and
    resolves it to the YAML's last git commit date. Products without git
    history (or a source path) fall back to ``fallback``.
    """
    dates = {}
    for product in products:
        source_path = product.get("_source_path")
        dates[product["slug"]] = (
            _git_content_date(base_dir, content_dir / source_path, fallback) if source_path else fallback
        )
    return dates


def parse_product(filepath: Path) -> dict:
    """Parse a YAML file with product data.

    Validates with the Product Pydantic model.

    Returns:
        dict with product metadata
    """
    raw = yaml.safe_load(filepath.read_text(encoding="utf-8"))
    if not raw:
        raise ValueError(f"File {filepath} is empty or invalid YAML")
    if not raw.get("slug"):
        # sync_products.py strips the slug field when writing synced files;
        # derive it from the filename the same way its build_slug_index does.
        raw["slug"] = re.sub(r"^\d+-", "", filepath.stem)
    product = Product.model_validate(raw)
    data = product.model_dump(mode="json")
    # has_page is a computed property — model_dump drops it, but templates
    # need it to decide clickability (full page content => linked).
    data["has_page"] = product.has_page
    return data


def load_products_by_category(content_dir: Path) -> dict:
    """
    Load products from the single catalog pool (also-available/) and pantry/.

    Returns:
        {
            'catalog': [product1, product2, ...],   # single pool, all products
            'pantry': [product3, product4, ...]
        }
    Catalog sorted by season_order (curation order), then title.
    """
    categories = {}

    for category, dirname in [("catalog", "also-available"), ("pantry", "pantry")]:
        category_dir = content_dir / dirname
        if not category_dir.exists():
            print(f"Warning: {category_dir} not found, skipping")
            categories[category] = []
            continue

        yaml_files = sorted(category_dir.glob("*.yml"))
        products = []

        for yaml_file in yaml_files:
            try:
                product_data = parse_product(yaml_file)
                # Source path (relative to content_dir) for sitemap lastmod
                # derivation (content date = last commit of the YAML; see
                # product_content_dates).
                product_data["_source_path"] = yaml_file.relative_to(content_dir).as_posix()
                products.append(product_data)
            except Exception as e:
                print(f"✗ Error loading {yaml_file.name}: {e}")

        if category == "catalog":
            products.sort(
                key=lambda p: (
                    p.get("season_order") if p.get("season_order") is not None else 999,
                    p["title"],
                )
            )

        categories[category] = products
        print(f"Loaded {len(products)} products from {dirname}/")

    return categories


def split_catalog(catalog: list[dict]) -> dict[str, list[dict]]:
    """Split the product pool into homepage/all-products page groups.

    Returns:
        {
            'in_season': products with a non-empty seasons list
                         (sorted by season_order — the curation order),
            'always_available': products with always_available: true,
            'previously': everything else
        }
    """
    in_season = [p for p in catalog if p.get("seasons")]
    always = [p for p in catalog if p.get("always_available") and not p.get("seasons")]
    in_season_slugs = {p["slug"] for p in in_season}
    always_slugs = {p["slug"] for p in always}
    previously = [p for p in catalog if p["slug"] not in in_season_slugs and p["slug"] not in always_slugs]
    return {"in_season": in_season, "always_available": always, "previously": previously}


def _in_offseason(locations: list, popups: list) -> bool:
    """True when every market shown on Find Us is past its last date.

    The daily rebuild flips this the morning after the final market: stale
    pop-ups already drop out of ``load_locations``, stale recurring markets
    linger as farewell cards, so "all stale (and at least one recurring
    card)" is the between-seasons state the template fills with the
    off-season block instead of blank calendar grids.
    """
    recurring = [loc for loc in locations if loc.get("type") != "popup"]
    if not recurring:
        return False
    return all(loc.get("stale") for loc in recurring) and all(
        loc.get("stale") for loc in popups
    )


def build_landing_page(
    env,
    categories,
    locations,
    blog_posts,
    market_calendars=None,
    tomorrow_markets=None,
    popups=None,
):
    """Generate the landing page (index.html) from template."""
    template = env.get_template("index.html")

    recent_posts = blog_posts[:3] if blog_posts else []
    groups = split_catalog(categories["catalog"])
    available_now_count = load_homepage_available_now_count()
    available_now = groups["in_season"][:available_now_count] + groups["always_available"]

    html = template.render(
        available_now=available_now,
        # The chips filter both product lists, so a badge that only a by-request
        # bake carries still earns a chip.
        diet_filters=diet_filters(available_now + groups["previously"]),
        in_season_count=len(groups["in_season"]),
        previously=groups["previously"],
        pantry_products=categories["pantry"],
        locations=locations,
        popups=popups or [],
        off_season=_in_offseason(locations, popups or []),
        badge_icons=BADGE_ICONS,
        badge_labels=BADGE_LABELS,
        # Served from the site root, so its cards need no prefix.
        root="",
        recent_posts=recent_posts,
        market_calendars=market_calendars or [],
        tomorrow_markets=tomorrow_markets or [],
        tailgate_api_base=TAILGATE_API_BASE,
    )

    # Write to root directory
    output_file = Path(__file__).parent / "index.html"
    output_file.write_text(html, encoding="utf-8")

    print("✓ templates/index.html → index.html")


def build_product_pages(env, categories, product_to_blog_posts=None):
    """Generate individual product detail pages.

    If *product_to_blog_posts* is provided (a dict mapping product slug → list
    of blog post dicts), attaches ``related_blog_posts`` to each product so
    templates can render "Related Blog Posts" links.
    """
    output_dir = Path(__file__).parent / "products"
    output_dir.mkdir(exist_ok=True)

    template = env.get_template("product.html")

    # Only products with full page content get detail pages (=> clickable).
    all_products = [p for p in categories["catalog"] + categories["pantry"] if p.get("sections")]

    if not all_products:
        print("Warning: No products found")
        return 0, []

    built_count = 0
    errors = []
    built_slugs: set[str] = set()

    for product_data in all_products:
        try:
            # Resolve related blog posts from blog frontmatter mapping
            related = (product_to_blog_posts or {}).get(product_data["slug"], [])
            product_data["related_blog_posts"] = related

            # Render template
            html = template.render(
                page=product_data,
                badge_names=BADGE_NAMES,
                # Served from /products/<slug>.html; product.html spells its own
                # "../images/" paths, so it does not need the shared prefix.
                root=RELATIVE_ROOT_SUBDIR,
                tailgate_api_base=TAILGATE_API_BASE,
            )

            # Write output file
            output_file = output_dir / f"{product_data['slug']}.html"
            output_file.write_text(html, encoding="utf-8")

            print(f"✓ {product_data['slug']}.yml → products/{output_file.name}")
            built_count += 1
            built_slugs.add(product_data["slug"])

        except Exception as e:
            error_msg = f"✗ {product_data['slug']}: {str(e)}"
            print(error_msg)
            errors.append(error_msg)

    # Clean up stale product pages (products that lost their full content)
    for html_file in output_dir.glob("*.html"):
        if html_file.stem not in built_slugs:
            html_file.unlink()
            print(f"  (removed stale product page: {html_file.name})")

    return built_count, errors


def build_static_pages(env: Environment, pages_dir: Path) -> int:
    """Generate static pages from markdown files in content/pages/.

    Each file has YAML frontmatter followed by markdown content.
    Rendered using templates/page.html.

    Returns the number of pages built.
    """
    if not pages_dir.exists():
        print("Warning: content/pages/ not found, skipping static pages")
        return 0

    template = env.get_template("page.html")
    built_count = 0

    for md_file in sorted(pages_dir.glob("*.md")):
        raw_text = md_file.read_text(encoding="utf-8")
        parts = raw_text.split("---", 2)
        if len(parts) < 3:
            print(f"  (skipping {md_file.name}: no valid frontmatter)")
            continue

        frontmatter_raw = parts[1].strip()
        markdown_body = parts[2].strip()

        frontmatter = yaml.safe_load(frontmatter_raw)
        if not frontmatter:
            print(f"  (skipping empty file: {md_file.name})")
            continue

        frontmatter["content_html"] = _tag_mailto_links(
            md.markdown(
                markdown_body,
                extensions=["extra"],
            )
        )

        html = template.render(page=frontmatter)
        if frontmatter.get("faq_schema"):
            faq_ld = _faq_schema_jsonld(frontmatter["content_html"])
            if faq_ld:
                html = html.replace(
                    "</head>",
                    f'  <script type="application/ld+json">\n{faq_ld}\n  </script>\n</head>',
                )
            else:
                print(f"  warning: {md_file.name} has faq_schema but no h3-question/p-answer pairs found")
        slug = frontmatter.get("slug", md_file.stem)
        output_file = Path(__file__).parent / f"{slug}.html"
        output_file.write_text(html, encoding="utf-8")
        print(f"✓ {md_file.name} → {output_file.name}")
        built_count += 1

    return built_count


def _tag_mailto_links(content_html: str) -> str:
    """Add the GA4 email_click event to mailto links in rendered markdown.

    Markdown cannot carry inline onclick attributes, so static pages get
    them post-render, matching the pattern the hand-written templates use
    (e.g. the landing page's email links).
    """
    onclick = "gtag('event', 'email_click', {email_to: 'info'});"
    return re.sub(
        r'<a href="(mailto:[^"]+)">',
        lambda m: f'<a href="{m.group(1)}" onclick="{onclick}">',
        content_html,
    )


def _faq_schema_jsonld(content_html: str) -> str | None:
    """Build FAQPage JSON-LD from an h3-question / p-answer markdown page.

    Pairs every h3 followed by one or more p tags into a Question with its
    acceptedAnswer. Answer text is the visible text only (tags stripped),
    per Google's structured-data policy that markup must match visible
    content. Returns None when no question/answer pairs exist.
    """
    questions: list[dict[str, str]] = []
    pair_re = re.compile(r"<h3>(?P<q>.*?)</h3>\s*(?P<a>(?:<p>.*?</p>\s*)+)", re.DOTALL)
    tag_re = re.compile(r"<[^>]+>")
    for match in pair_re.finditer(content_html):
        question = tag_re.sub("", match["q"]).strip()
        answer = " ".join(tag_re.sub("", p).strip() for p in re.findall(r"<p>(.*?)</p>", match["a"], re.DOTALL))
        if question and answer:
            questions.append({
                "@type": "Question",
                "name": question,
                "acceptedAnswer": {"@type": "Answer", "text": answer},
            })
    if not questions:
        return None
    return json.dumps(
        {
            "@context": "https://schema.org",
            "@type": "FAQPage",
            "mainEntity": questions,
        },
        indent=2,
        ensure_ascii=False,
    )


def emit_brand_artifacts(base_dir: Path) -> None:
    """Emit shared brand artifacts for other surfaces (order pages, newsletter).

    One source of truth: the site's own styles.css and templates. Consumers
    (tailgate order pages, newsletter landing) link or sync these instead of
    hand-copying tokens — drift becomes impossible by construction.
    """
    import re

    brand_dir = base_dir / "brand"
    brand_dir.mkdir(exist_ok=True)

    # tokens.css — the :root design-token block extracted from styles.css
    styles = (base_dir / "styles.css").read_text(encoding="utf-8")
    match = re.search(r":root\s*\{[^}]*\}", styles)
    if match:
        tokens = "/* Generated by site/build.py — do not edit. Source: styles.css :root */\n" + match.group(0) + "\n"
        (brand_dir / "tokens.css").write_text(tokens, encoding="utf-8")
        print(f"✓ brand/tokens.css generated ({len(tokens)} bytes)")

    # nav.html / footer.html — markup partials with a parameterized link base
    env = Environment(
        loader=FileSystemLoader(base_dir / "templates"),
        autoescape=select_autoescape(["html", "xml"]),
    )
    site_url = "https://germanbakingasheville.com"
    nav_html = env.get_template("partials/nav.html").render(nav_base=f"{site_url}/")
    (brand_dir / "nav.html").write_text(nav_html, encoding="utf-8")
    print("✓ brand/nav.html generated")

    footer_html = env.get_template("partials/footer.html").render()
    (brand_dir / "footer.html").write_text(footer_html, encoding="utf-8")
    print("✓ brand/footer.html generated")


def build_cart_page(env: Environment) -> None:
    """Generate /cart/ — the pre-order page (client-side, API-driven)."""
    template = env.get_template("cart.html")
    output_dir = Path(__file__).parent / "cart"
    output_dir.mkdir(exist_ok=True)
    html = template.render(tailgate_api_base=TAILGATE_API_BASE)
    (output_dir / "index.html").write_text(html, encoding="utf-8")
    print("✓ templates/cart.html → cart/index.html")


def tailgate_markets_json() -> str:
    """Market info for the order-status page, keyed by market name.

    The tailgate pickup-point labels ("West Asheville Tailgate Market") match
    the location YAML names, so the status page can show address, hours, and
    a Maps link for the market the customer picked up at.
    """
    locations_dir = Path(__file__).parent / "content" / "locations"
    markets = {}
    for filepath in sorted(locations_dir.glob("*.yml")):
        loc = parse_location(filepath)
        markets[loc["name"]] = {
            "address": loc.get("address"),
            "url": loc.get("url"),
            "schedule_display": loc.get("schedule_display"),
        }
    return json.dumps(markets, ensure_ascii=False)


def build_order_status_page(env: Environment) -> None:
    """Generate /order-status/ — magic-link order status (client-side)."""
    template = env.get_template("order-status.html")
    output_dir = Path(__file__).parent / "order-status"
    output_dir.mkdir(exist_ok=True)
    html = template.render(
        tailgate_api_base=TAILGATE_API_BASE,
        tailgate_markets_json=tailgate_markets_json(),
    )
    (output_dir / "index.html").write_text(html, encoding="utf-8")
    print("✓ templates/order-status.html → order-status/index.html")


# Seasonal Thanksgiving preorder page. The subset lives in the Tailgate drop
# (whole cakes only); these slugs must match the drop's item list exactly.
# Order is the display order of the menu.
THANKSGIVING_SLUGS = [
    "german-cheesecake",
    "russian-pull-cake",
    "baked-apple-cheesecake",
    "cinnamon-bun-cheesecake",
    "opa-karls-apple-cake",
    "pear-walnut-cake",
    "pumpkin-coffee-cake",
    "pear-chocolate-cake",
]
# Flip to False once the drop closes: the page switches to its closed state
# (newsletter capture) and the URL stays live year over year.
# Closed 2026-12-07: the Nov 24 pickup passed; the drop is closed in Tailgate.
THANKSGIVING_OPEN = False
# Customer-facing window copy; keep in step with the drop's cutoff/pickup.
THANKSGIVING_ORDER_CLOSE = "Sunday, November 22, 3:30 PM"
THANKSGIVING_PICKUP_DAY = "Tuesday, November 24"


def build_thanksgiving_page(env: Environment, categories: dict) -> None:
    """Generate thanksgiving.html — seasonal preorder landing page.

    Reuses the standard product cards and preorder.js steppers; the subset is
    enforced by the open Tailgate drop, so this page deliberately carries no
    prices of its own."""
    template = env.get_template("thanksgiving.html")
    by_slug = {p["slug"]: p for p in categories["catalog"]}
    missing = [s for s in THANKSGIVING_SLUGS if s not in by_slug]
    if missing:
        raise SystemExit(f"Error: thanksgiving slugs missing from catalog: {missing}")
    products = [by_slug[s] for s in THANKSGIVING_SLUGS]
    html = template.render(
        products=products,
        badge_icons=BADGE_ICONS,
        badge_labels=BADGE_LABELS,
        # Served one directory deep (/thanksgiving/), so cards need ../
        root="../",
        thanksgiving_open=THANKSGIVING_OPEN,
        order_close=THANKSGIVING_ORDER_CLOSE,
        pickup_day=THANKSGIVING_PICKUP_DAY,
        tailgate_api_base=TAILGATE_API_BASE,
    )
    # /thanksgiving/ directory, matching /cart/ and /orders/ so the URL
    # resolves identically on GitHub Pages and any static preview server.
    output_file = Path(__file__).parent / "thanksgiving" / "index.html"
    output_file.parent.mkdir(exist_ok=True)
    output_file.write_text(html, encoding="utf-8")
    state = "open" if THANKSGIVING_OPEN else "closed"
    print(f"\u2713 templates/thanksgiving.html \u2192 thanksgiving/index.html ({len(products)} items, {state})")


def build_orders_page(env: Environment) -> None:
    """Generate /orders/ — find-my-order recovery (client-side)."""
    template = env.get_template("orders.html")
    output_dir = Path(__file__).parent / "orders"
    output_dir.mkdir(exist_ok=True)
    html = template.render(tailgate_api_base=TAILGATE_API_BASE)
    (output_dir / "index.html").write_text(html, encoding="utf-8")
    print("✓ templates/orders.html → orders/index.html")


def build_all():
    """Main build function - generates landing page and product pages."""
    # Setup paths
    base_dir = Path(__file__).parent
    content_dir = base_dir / "content" / "products"
    templates_dir = base_dir / "templates"

    # Check directories exist
    if not content_dir.exists():
        print(f"Error: Content directory not found: {content_dir}")
        sys.exit(1)

    if not templates_dir.exists():
        print(f"Error: Templates directory not found: {templates_dir}")
        sys.exit(1)

    print("Building 3pm German Baking website...\n")

    # Minify CSS (writes styles.min.css, templates reference the .min version)
    try:
        from cssmin import cssmin as minify_css

        src = base_dir / "styles.css"
        dst = base_dir / "styles.min.css"
        original = src.read_text(encoding="utf-8")
        minified = minify_css(original)
        dst.write_text(minified, encoding="utf-8")
        saved = len(original) - len(minified)
        print(f"✓ styles.min.css generated ({len(original)} → {len(minified)} bytes, saved {saved} bytes)")
    except ImportError:
        print("  (cssmin not available, copying styles.css as-is)")
        (base_dir / "styles.min.css").write_text(
            (base_dir / "styles.css").read_text(encoding="utf-8"), encoding="utf-8"
        )

    # Shared brand artifacts for other surfaces (order pages, newsletter)
    emit_brand_artifacts(base_dir)

    # Load products by category
    categories = load_products_by_category(content_dir)

    # Load farmers market locations (pop-ups get their own Find Us block)
    all_locations = load_locations(content_dir)
    locations = [loc for loc in all_locations if loc.get("type") != "popup"]
    popups = [loc for loc in all_locations if loc.get("type") == "popup"]

    # Build market calendars for Find Us section
    market_calendars = build_market_calendars(base_dir / "content" / "locations")

    # Load blog posts
    blog_posts = load_blog_posts(content_dir)

    # Collect product slugs for sitemap (only products with detail pages)
    all_product_slugs = [
        p["slug"] for p in categories.get("catalog", []) + categories.get("pantry", []) if p.get("sections")
    ]

    # Build product → blog post mapping from blog frontmatter (related_products)
    # so product pages can show "Related Blog Posts" without declaring it in product YAML.
    product_to_blog_posts = {}
    for post in blog_posts:
        for product_slug in post.get("related_products", []):
            product_to_blog_posts.setdefault(product_slug, []).append(post)

    # Setup Jinja2
    env = Environment(
        loader=FileSystemLoader(templates_dir),
        autoescape=select_autoescape(["html", "xml"]),
    )
    analytics_disabled = os.environ.get("ANALYTICS_DISABLED", "").lower() in ("1", "true", "yes")
    env.globals["analytics_disabled"] = analytics_disabled
    # cache-busting version for the ordering script (mtime-based)
    env.globals["js_version"] = str(int((base_dir / "preorder.js").stat().st_mtime))

    env.filters["rfc822"] = _rfc822_filter
    env.filters["webp"] = _make_webp_filter(base_dir)

    print()  # Blank line

    # Build landing page
    tomorrow_markets = _get_popup_markets(base_dir / "content" / "locations")
    if tomorrow_markets:
        when = tomorrow_markets[0]["when"]
        print(f"  popup: {tomorrow_markets[0]['name']} ({when})")
    build_landing_page(
        env,
        categories,
        locations,
        blog_posts,
        market_calendars=market_calendars,
        tomorrow_markets=tomorrow_markets,
        popups=popups,
    )

    # Build static pages (privacy, terms, etc.)
    pages_dir = base_dir / "content" / "pages"
    page_count = build_static_pages(env, pages_dir)

    # Seasonal Thanksgiving preorder page (URL is permanent; state via flag)
    build_thanksgiving_page(env, categories)

    # Content-derived lastmod dates for product pages (git date of each
    # product YAML; see update_sitemap docstring)
    product_dates = product_content_dates(
        content_dir,
        base_dir,
        categories.get("catalog", []) + categories.get("pantry", []),
        _today_et().isoformat(),
    )

    # Update sitemap lastmod for homepage and regenerate product entries
    update_sitemap(base_dir, product_slugs=all_product_slugs, product_dates=product_dates)

    # Build product pages
    built_count, errors = build_product_pages(env, categories, product_to_blog_posts=product_to_blog_posts)

    # Build the all-products listing page
    build_products_index(env, categories)

    # Build blog
    build_blog_index(env, blog_posts)
    blog_count, blog_errors = build_blog_pages(env, blog_posts)
    build_rss_feed(env, blog_posts)
    build_404_page(env, locations, market_calendars)

    # Ordering pages (pre-order cart + order status)
    build_cart_page(env)
    build_order_status_page(env)
    build_orders_page(env)

    # Update sitemap with blog entries
    update_sitemap(
        base_dir,
        product_slugs=all_product_slugs,
        blog_posts=blog_posts,
        product_dates=product_dates,
    )

    # Ordering layer: verify the generated pages are actually wired up before
    # declaring the build good. These are build-time, so a mis-wired cart is a
    # failed build rather than a customer's empty cart.
    print()
    try:
        for note in run_preorder_checks(base_dir, TAILGATE_API_BASE):
            print(f"  {note}")
    except PreorderCheckError as exc:
        print(f"\n✗ Pre-order wiring check failed:\n{exc}")
        sys.exit(1)

    print(
        f"\nBuild complete! Landing page + {built_count} product pages"
        f" + {blog_count} blog posts + {page_count} static pages generated."
    )

    total_errors = errors + blog_errors
    if total_errors:
        print(f"\n{len(total_errors)} error(s) occurred:")
        for error in total_errors:
            print(f"  {error}")
        sys.exit(1)


if __name__ == "__main__":
    build_all()
