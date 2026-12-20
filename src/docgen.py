"""
Generates the Markdown site published as the archive's index (the
nvidiavgpuarchive/index repository) from the verified database entries.

    <docdir>/README.md            front page: totals, and a table per category
    <docdir>/index/<a>/<b>.md     browse pages, one level per partition field
    <docdir>/details/<id>.md      one page per archived file
    <docdir>/dump.json            the raw entries (db.dump_completed_to_json)

Each category's entries are split into a tree: first by category, then by the
fields in its partition order (platform, platform version, ...). A group with
15 entries or fewer, or at the deepest level, becomes a plain file list,
except that the first two levels (the README's sections and table rows) are
always split.
Templates are in templates/; templates/static/ is copied over as is.
"""

import hashlib
import json
import os
import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from math import floor
from os.path import join
from typing import Any, TypedDict

from jinja2 import Environment, FileSystemLoader

import db
from errors import ArchiverError
from logger import get_logger
from utils.files import open_for_writing, proj_path, remove_dir, sanitize_filename
from utils.formatting import is_number

# A tree is {option value: subtree} down to lists of entry identifiers.
Tree = dict[str, Any] | list[str]

MAX_FILELIST_SIZE = 15  # groups this small aren't split further
ALWAYS_SPLIT_LEVELS = 2  # category and platform: the README's sections and rows
MAX_DEPTH = 5

# Fields used to order entries within a group, after the partition fields.
SORT_FIELDS = [
    "category",
    "platformName",
    "platformVersion",
    "version",
    "name",
    "description",
    "productName",
    "productFamilies",
    "releaseDate",
    "downloadType",
    "linkType",
]


@dataclass(frozen=True)
class Category:
    name: str  # the entries' meta["category"]
    template_prefix: (
        str  # README template variables are <prefix>_indexes and <prefix>_count
    )
    partition_order: list[str]


DRIVER_PARTITION_ORDER = [
    "category",
    "platformName",
    "platformVersion",
    "version",
    "name",
]
CATEGORIES = [
    Category("Driver", "driver", DRIVER_PARTITION_ORDER),
    Category("NonDriver", "non_driver", ["category", "platformName", "name"]),
    Category("GamingDriver", "gaming_driver", ["category", "platformName"]),
]

# The category level is the README itself, so breadcrumbs collapse it into a
# link to the README.
_COLLAPSED_LEVELS = 1


class JinjaEntry(TypedDict):
    identifier: str
    ia_meta: dict[str, Any]
    meta: dict[str, Any]
    file: dict[str, Any]


class JinjaBreadcrumb(TypedDict):
    name: str
    url: str | None


class JinjaListfile(TypedDict):
    entry: JinjaEntry
    url: str


class JinjaIndex(TypedDict):
    option_value: str
    nextlevel_url: str
    result_cnt: int
    newest_entry: JinjaListfile | None


class DocGen:
    def __init__(self, docdir: str) -> None:
        self._docdir = docdir
        self._logger = get_logger("docgen")
        self._env = Environment(loader=FileSystemLoader(proj_path("templates")))

        os.makedirs(docdir, exist_ok=True)
        # The .docgen marker shows the folder is ours, so it's safe to clear.
        if not os.path.exists(join(docdir, ".docgen")) and os.listdir(docdir):
            raise ArchiverError("Docgen directory must be empty upon first running.")
        with open_for_writing(join(docdir, ".docgen")) as f:
            f.write(str(round(time.time(), -4)))

        remove_dir(join(docdir, "details"))
        remove_dir(join(docdir, "index"))

    def generate(self) -> None:
        self._logger.info("Dumping completed entries to json file... ")
        entries: dict[str, JinjaEntry] = db.dump_completed_to_json()
        with open(join(self._docdir, "dump.json"), "w") as f:
            json.dump(entries, f, indent=4)

        self._logger.info("Generating index...")
        trees = {}
        for category in CATEGORIES:
            identifiers = [
                k for k, e in entries.items() if e["meta"]["category"] == category.name
            ]
            trees[category.name] = _partition(
                entries, identifiers, category.partition_order
            )
        for category in CATEGORIES:
            self._write_pages(trees[category.name], entries, category.partition_order)

        self._logger.info("Generating README and static files...")
        self._write_readme(trees, entries)
        self._copy_static_files()
        self._logger.info("Done.")

    def _write_readme(
        self, trees: dict[str, dict[str, Any]], entries: dict[str, JinjaEntry]
    ) -> None:
        all_trees: dict[str, Any] = {}
        for tree in trees.values():
            all_trees.update(tree)
        newest = _newest_entry(all_trees, entries, DRIVER_PARTITION_ORDER)
        md5s = [e["file"]["md5"] for e in entries.values()]

        readme_meta = {
            "last_updated": newest["entry"]["meta"]["releaseDate"] if newest else "",
            "total_size": sum(e["file"]["size"] for e in entries.values()),
            # "%25" is a URL-encoded "%": the value goes into a shields.io badge URL.
            "duplicate_ratio": f"{round((1 - len(set(md5s)) / len(md5s)) * 100, 2)}%25",
        }
        template_args: dict[str, Any] = {}
        for category in CATEGORIES:
            subtree = trees[category.name].get(category.name, {})
            readme_meta[f"{category.template_prefix}_count"] = _count_leaves(subtree)
            template_args[f"{category.template_prefix}_indexes"] = [
                {
                    "option_value": option,
                    "nextlevel_url": "/" + _index_path([category.name, option]),
                    "result_cnt": _count_leaves(branch),
                    "newest_entry": _newest_entry(
                        branch, entries, category.partition_order
                    ),
                }
                for option, branch in subtree.items()
            ]

        with open_for_writing(join(self._docdir, "README.md")) as f:
            f.write(
                self._env.get_template("readme.md").render(
                    readme_meta=readme_meta, **template_args
                )
            )

    def _write_pages(
        self, tree: Tree, entries: dict[str, JinjaEntry], partition_order: list[str]
    ) -> None:
        """Write the browse pages and detail pages for one category's tree."""

        def visit(node: Tree | str, trail: list[str]) -> None:
            if isinstance(node, str):
                self._write_detail_page(entries[node], trail, partition_order)
            elif isinstance(node, list):
                self._write_filelist_page(node, trail, entries, partition_order)
                for identifier in node:
                    visit(identifier, trail)
            else:
                self._write_index_page(node, trail, entries, partition_order)
                for option, branch in node.items():
                    visit(branch, trail + [option])

        visit(tree, [])

    def _write_detail_page(
        self, entry: JinjaEntry, trail: list[str], partition_order: list[str]
    ) -> None:
        path = _detail_path(entry)
        self._render(
            "details.md",
            path,
            entry=entry,
            breadcrumbs=_breadcrumbs(trail, partition_order, entry),
        )

    def _write_filelist_page(
        self,
        identifiers: list[str],
        trail: list[str],
        entries: dict[str, JinjaEntry],
        partition_order: list[str],
    ) -> None:
        if not trail:  # the top level is the README
            return
        self._render(
            "filelist.md",
            _index_path(trail),
            filelists=[
                {"entry": entries[i], "url": "/" + _detail_path(entries[i])}
                for i in identifiers
            ],
            breadcrumbs=_breadcrumbs(trail, partition_order),
        )

    def _write_index_page(
        self,
        node: dict[str, Any],
        trail: list[str],
        entries: dict[str, JinjaEntry],
        partition_order: list[str],
    ) -> None:
        if not trail:  # the top level is the README
            return
        self._render(
            "index.md",
            _index_path(trail),
            indexes=[
                {
                    "option_value": option,
                    "nextlevel_url": "/" + _index_path(trail + [option]),
                    "result_cnt": _count_leaves(branch),
                    "newest_entry": _newest_entry(branch, entries, partition_order),
                }
                for option, branch in node.items()
            ],
            breadcrumbs=_breadcrumbs(trail, partition_order),
            cur_option=partition_order[len(trail)],
        )

    def _render(self, template: str, path: str, **variables: Any) -> None:
        with open_for_writing(join(self._docdir, path)) as f:
            f.write(self._env.get_template(template).render(**variables))
        self._logger.debug(f"Wrote '{path}'")

    def _copy_static_files(self) -> None:
        static_dir = proj_path("templates/static")
        for name in os.listdir(static_dir):
            src, dst = join(static_dir, name), join(self._docdir, name)
            if os.path.isdir(src):
                shutil.copytree(src, dst, dirs_exist_ok=True)
            elif os.path.isfile(src):
                shutil.copy2(src, dst)


# Building the tree
##


def _partition(
    entries: dict[str, JinjaEntry], identifiers: list[str], partition_order: list[str]
) -> dict[str, Any]:
    """Split `identifiers` into a tree by the fields in `partition_order`, sorting each group."""
    max_depth = min(MAX_DEPTH, len(partition_order))
    sort_fields = partition_order + [f for f in SORT_FIELDS if f not in partition_order]

    def sort_key(identifier: str) -> tuple:
        meta = entries[identifier]["meta"]
        return tuple(_sort_key(meta.get(field, "")) for field in sort_fields)

    def split(group: list[str], level: int) -> Tree:
        group = sorted(group, key=sort_key, reverse=True)
        if level >= ALWAYS_SPLIT_LEVELS and (
            len(group) <= MAX_FILELIST_SIZE or level >= max_depth
        ):
            return group

        groups: dict[str, list[str]] = {}
        for identifier in group:
            option = entries[identifier]["meta"].get(partition_order[level], "OTHER")
            groups.setdefault(option, []).append(identifier)
        tree = {
            option: split(subgroup, level + 1) for option, subgroup in groups.items()
        }

        # If every branch would hold a single entry, list the entries directly.
        if level >= ALWAYS_SPLIT_LEVELS and all(
            isinstance(branch, list) and len(branch) == 1 and isinstance(branch[0], str)
            for branch in tree.values()
        ):
            return [branch[0] for branch in tree.values()]
        return tree

    return split(identifiers, 0)


def _sort_key(value: Any) -> tuple[int | float, int | float, str]:
    """
    Sort key for an option value, used with reverse=True so that newer
    versions come first: numbers compare numerically ("17.10" > "17.9"),
    and text compares alphabetically (letters are inverted, so that after the
    reversal the text reads A to Z). "OTHER" sorts last.
    """
    if value is None:
        value = ""
    elif isinstance(value, list):
        value = json.dumps(value)
    elif isinstance(value, dict):
        value = json.dumps(value, sort_keys=True)
    elif not isinstance(value, str):
        value = str(value)

    if not is_number(value):
        return 0, 0, _invert_letters(value)
    if "." not in value:
        return int(value), 0, value
    return floor(float(value)), float(".".join(value.split(".")[1:])), value


def _invert_letters(s: str) -> str:
    """Map A<->Z, B<->Y, ... (and a<->z, ...); other characters stay."""
    if s == "OTHER":
        return "0" * 10
    return "".join(
        (
            chr(ord("A") + ord("Z") - ord(c))
            if c.isupper()
            else chr(ord("a") + ord("z") - ord(c)) if c.islower() else c
        )
        for c in s
    )


def _leaves(tree: Tree) -> list[str]:
    """The tree's entry identifiers, in order."""
    if isinstance(tree, list):
        return [leaf for item in tree for leaf in _leaves(item)]
    if isinstance(tree, dict):
        return [leaf for branch in tree.values() for leaf in _leaves(branch)]
    return [tree]


def _count_leaves(tree: Tree) -> int:
    return len(_leaves(tree))


def _newest_entry(
    tree: Tree, entries: dict[str, JinjaEntry], partition_order: list[str]
) -> JinjaListfile | None:
    """The entry with the latest release date (ties go to the first in sort order), or None."""
    candidates = [entries[i] for i in _leaves(tree)]
    if not candidates:
        return None
    newest_date = max(
        (e["meta"]["releaseDate"] for e in candidates),
        key=lambda d: datetime.strptime(d, "%Y-%m-%d"),
    )
    newest = max(
        (e for e in candidates if e["meta"]["releaseDate"] == newest_date),
        key=lambda e: tuple(_sort_key(e["meta"].get(f, "")) for f in partition_order),
    )
    return {"entry": newest, "url": "/" + _detail_path(newest)}


# Paths and breadcrumbs
##


def _detail_path(entry: JinjaEntry) -> str:
    identifier_hash = hashlib.md5(entry["identifier"].encode("utf-8")).hexdigest()[:6]
    return f"details/{identifier_hash}_{sanitize_filename(entry['meta']['description'])}.md"


def _index_path(trail: list[str]) -> str:
    return "index/" + "/".join(map(sanitize_filename, trail)) + ".md"


def _breadcrumbs(
    trail: list[str], partition_order: list[str], entry: JinjaEntry | None = None
) -> list[JinjaBreadcrumb]:
    """
    Links from the README down to the current page. Bare numbers and "OTHER"
    are shown with their field name ("version : 17.1") so they make sense.
    """
    names = [
        (
            f"{partition_order[i]} : {option}"
            if is_number(option) or option == "OTHER"
            else option
        )
        for i, option in enumerate(trail)
    ]
    crumbs: list[JinjaBreadcrumb] = [
        {"name": names[i], "url": "/README.md"}
        for i in range(min(len(trail), _COLLAPSED_LEVELS))
    ]
    crumbs += [
        {"name": names[i], "url": "/" + _index_path(trail[: i + 1])}
        for i in range(_COLLAPSED_LEVELS, len(trail))
    ]
    if entry:
        crumbs.append(
            {"name": entry["meta"]["description"], "url": "/" + _detail_path(entry)}
        )
    return crumbs
