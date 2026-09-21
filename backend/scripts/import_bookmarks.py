from __future__ import annotations

import argparse
import asyncio
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import SessionLocal, init_db
from app.models.link import LinkCategory, LinkEntry


@dataclass(slots=True)
class BookmarkRecord:
    category_name: str
    title: str
    url: str


class NetscapeBookmarkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.folder_stack: list[str] = []
        self.pending_folder_name: str | None = None
        self.expecting_folder_name = False
        self.inside_anchor = False
        self.current_href: str | None = None
        self.anchor_text_parts: list[str] = []
        self.records: list[BookmarkRecord] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_map = dict(attrs)
        if tag == "h3":
            self.expecting_folder_name = True
            self.pending_folder_name = ""
            return
        if tag == "dl":
            if self.pending_folder_name is not None:
                folder_name = self.pending_folder_name.strip()
                if folder_name:
                    self.folder_stack.append(folder_name)
                self.pending_folder_name = None
            return
        if tag == "a":
            self.inside_anchor = True
            self.current_href = attrs_map.get("href")
            self.anchor_text_parts = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "h3":
            self.expecting_folder_name = False
            return
        if tag == "a" and self.inside_anchor:
            self.inside_anchor = False
            href = (self.current_href or "").strip()
            title = " ".join(part.strip() for part in self.anchor_text_parts if part.strip()).strip()
            if href and title:
                self.records.append(
                    BookmarkRecord(
                        category_name=flatten_category_name(self.folder_stack),
                        title=title,
                        url=normalize_bookmark_url(href),
                    )
                )
            self.current_href = None
            self.anchor_text_parts = []
            return
        if tag == "dl" and self.folder_stack:
            self.folder_stack.pop()

    def handle_data(self, data: str) -> None:
        if self.expecting_folder_name and self.pending_folder_name is not None:
            self.pending_folder_name += data
        elif self.inside_anchor:
            self.anchor_text_parts.append(data)


TOP_LEVEL_WRAPPER = "Favorites bar"
HTTP_PREFIX_RE = re.compile(r"^https?://", re.IGNORECASE)


def flatten_category_name(path_segments: list[str]) -> str:
    trimmed = [segment.strip() for segment in path_segments if segment.strip()]
    if trimmed and trimmed[0] == TOP_LEVEL_WRAPPER:
        trimmed = trimmed[1:]
    return " / ".join(trimmed) if trimmed else "General"


def normalize_bookmark_url(value: str) -> str:
    stripped = value.strip()
    if HTTP_PREFIX_RE.match(stripped):
        return stripped
    return f"https://{stripped}"


def pick_icon_for_category(name: str) -> str:
    lowered = name.lower()
    keyword_groups = [
        ("cloud", ("gcp", "gke", "mig", "compute", "k8", "kubernetes", "cluster", "cloud")),
        ("database", ("sql", "db", "database", "spanner", "bigquery", "redis", "cache")),
        ("activity", ("monitor", "grafana", "prom", "observ", "alert", "slo", "victorops", "dash")),
        ("git-branch", ("github", "repo", "git", "golang", "source", "code")),
        ("settings", ("jenkins", "scheduler", "build", "deploy", "pipeline", "nexus")),
        ("lock", ("secret", "vault", "key", "auth", "iam", "cert")),
        ("network", ("network", "dns", "ingress", "lb", "proxy", "api")),
        ("terminal", ("shell", "cli", "terminal", "console", "ssh")),
        ("layers", ("infra", "terraform", "iac", "helm", "platform")),
        ("folder", ("checklist", "runbook", "docs", "links", "general")),
    ]
    for icon, keywords in keyword_groups:
        if any(keyword in lowered for keyword in keywords):
            return icon
    return "link"


async def get_or_create_category(
    db: AsyncSession,
    categories_by_name: dict[str, LinkCategory],
    next_position: list[int],
    name: str,
) -> tuple[LinkCategory, bool]:
    category = categories_by_name.get(name)
    if category is not None:
        if not category.icon:
            category.icon = pick_icon_for_category(name)
        return category, False

    category = LinkCategory(name=name, icon=pick_icon_for_category(name), position=next_position[0])
    next_position[0] += 1
    db.add(category)
    await db.flush()
    categories_by_name[name] = category
    return category, True


async def import_bookmarks(bookmarks_file: Path) -> tuple[int, int, int, int]:
    parser = NetscapeBookmarkParser()
    parser.feed(bookmarks_file.read_text(encoding="utf-8"))

    async with SessionLocal() as db:
        result = await db.execute(select(LinkCategory).order_by(LinkCategory.position, LinkCategory.id))
        existing_categories = result.scalars().all()
        categories_by_name = {category.name: category for category in existing_categories}
        next_category_position = [max((category.position for category in existing_categories), default=-1) + 1]

        existing_entries_result = await db.execute(select(LinkEntry.category_id, LinkEntry.url))
        existing_pairs = {(category_id, url) for category_id, url in existing_entries_result.all()}
        category_positions = {
            category_id: position or 0
            for category_id, position in (
                await db.execute(
                    select(LinkEntry.category_id, func.coalesce(func.max(LinkEntry.position) + 1, 0)).group_by(LinkEntry.category_id)
                )
            ).all()
        }

        created_categories = 0
        created_links = 0
        skipped_links = 0

        for record in parser.records:
            category, created_category = await get_or_create_category(
                db,
                categories_by_name,
                next_category_position,
                record.category_name,
            )
            if category.name == record.category_name and category.id not in category_positions:
                category_positions[category.id] = 0
            if created_category:
                created_categories += 1

            pair = (category.id, record.url)
            if pair in existing_pairs:
                skipped_links += 1
                continue

            entry = LinkEntry(
                category_id=category.id,
                title=record.title,
                url=record.url,
                description="",
                position=category_positions.get(category.id, 0),
            )
            category_positions[category.id] = entry.position + 1
            db.add(entry)
            existing_pairs.add(pair)
            created_links += 1

        await db.commit()
        return len(parser.records), created_categories, created_links, skipped_links


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Import Netscape-format bookmarks into Thanos Links")
    parser.add_argument("bookmarks_file", type=Path, help="Path to a Netscape-format bookmarks HTML export")
    return parser.parse_args()


async def main() -> None:
    args = parse_args()
    await init_db()
    total_records, created_categories, created_links, skipped_links = await import_bookmarks(args.bookmarks_file)
    print(
        f"Imported bookmark file: {total_records} links scanned, "
        f"{created_categories} categories created, {created_links} links created, {skipped_links} duplicates skipped"
    )


if __name__ == "__main__":
    asyncio.run(main())
