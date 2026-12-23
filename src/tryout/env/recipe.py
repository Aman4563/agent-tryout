"""Per-repo recipes: how a repository is mined, built and tested (``recipes/<slug>.yaml``)."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from typing import Annotated, Literal

import yaml
from pydantic import Field, field_validator

from tryout import config
from tryout.schema import Strict

SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/(?!\.{1,2}$)[A-Za-z0-9._][A-Za-z0-9._-]*")


Reason = Annotated[str, Field(pattern=r"\S")]


class Credit(Strict):
    """Whose code and tests a task holds. The license text goes into each task's NOTICE."""

    license: str
    copyright: str
    license_file: str  # in the repository


class ReviewDrop(Strict):
    reason: Annotated[str, Field(pattern=r"[a-z0-9_]+")]
    detail: Reason


class Recipe(Strict):
    repo: str
    slug: str
    language: Literal["python", "typescript"]
    window_from: date  # merge dates, both included
    window_until: date
    base_image: str
    toolchain: dict[str, str]
    deps_files: list[str]
    install: list[str]
    prepare: list[str]
    env: dict[str, str]  # of every container of the repo: the agent's as well as the tests'
    test_cmd: str
    test_cmd_human: str
    typecheck_cmd: str | None
    test_globs: list[str]
    source_roots: list[str]
    tamper_globs: list[str]
    protected_paths: list[str]
    ignore_globs: list[str]
    target_package: str
    suite_timeout_s: int = 300
    split_overrides: dict[str, Literal["code", "test"]] = Field(default_factory=dict)
    # Pull requests that a person read and left out, each with the reason in words.
    excluded_prs: dict[int, Reason] = Field(default_factory=dict)
    # Kept ones whose issue points close to the fix, so that results can be told without them.
    hinted_prs: dict[int, Reason] = Field(default_factory=dict)
    # Mined ones that a person drops, whatever their tests show.
    dropped_by_review: dict[int, ReviewDrop] = Field(default_factory=dict)
    # Hidden tests that ask for something found in neither the issue, the old code nor the note
    # on names, by exact id with a public sentence each. They don't decide whether a task is
    # solved, but stay listed in its validation.
    set_aside: dict[int, dict[str, Reason]] = Field(default_factory=dict)
    # Test functions seen both to pass and to fail on the same code, with the count of runs.
    unsteady_tests: dict[str, Reason] = Field(default_factory=dict)
    credit: Credit | None = None

    @field_validator("repo")
    @classmethod
    def _owner_and_name(cls, value: str) -> str:
        if not _REPO_RE.fullmatch(value):
            raise ValueError("repo must be owner/name")
        return value

    @field_validator("slug")
    @classmethod
    def _plain_slug(cls, value: str) -> str:
        if not SLUG_RE.fullmatch(value):
            raise ValueError("slug must be lower-case letters, digits and dashes")
        return value

    @field_validator("base_image")
    @classmethod
    def _pinned(cls, value: str) -> str:
        if "@sha256:" not in value:
            raise ValueError("base_image must be pinned with @sha256:")
        return value

    @field_validator("test_cmd")
    @classmethod
    def _placeholders(cls, value: str) -> str:
        if "{junit}" not in value or "{tests}" not in value:
            raise ValueError("test_cmd must contain {junit} and {tests}")
        return value


def load_recipe(slug: str) -> Recipe:
    """Read and check ``recipes/<slug>.yaml``."""
    if not SLUG_RE.fullmatch(slug):
        raise ValueError(f"not a recipe slug: {slug!r}")
    text = (config.REPO_ROOT / "recipes" / f"{slug}.yaml").read_text(encoding="utf-8")
    recipe = Recipe.model_validate(yaml.safe_load(text))
    if recipe.slug != slug:
        raise ValueError(f"recipes/{slug}.yaml has slug {recipe.slug!r}")
    return recipe


def deps_key(recipe: Recipe, files: dict[str, bytes]) -> str:
    """Names a dependency image: 12 hex digits over the base image, the install commands and
    the dependency files (path to content). Nothing else of the repo or the recipe counts."""
    hashes = {path: hashlib.sha256(files[path]).hexdigest() for path in sorted(files)}
    inputs = json.dumps([recipe.base_image, recipe.install, hashes])
    return hashlib.sha256(inputs.encode()).hexdigest()[:12]


def _glob_regex(glob: str) -> str:
    parts = re.split(r"(\*\*/|\*\*|\*|\?)", glob)
    wildcards = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
    return "".join(wildcards.get(part) or re.escape(part) for part in parts)


def matches_any(path: str, globs: list[str]) -> bool:
    """True when the whole repo-relative ``path`` matches one of ``globs``.

    ``*`` and ``?`` stay within one path segment, ``**`` crosses them, and ``**/`` also
    matches no directory at all. A glob that starts with ``!`` takes the paths it matches out
    again, wherever it stands in the list.
    """
    taken_out = [glob[1:] for glob in globs if glob.startswith("!")]
    # DOTALL: a file name may hold a line break, and must not slip past a rule by it.
    if any(re.fullmatch(_glob_regex(glob), path, re.DOTALL) for glob in taken_out):
        return False
    return any(re.fullmatch(_glob_regex(glob), path, re.DOTALL) for glob in globs)
