#!/usr/bin/env python3
"""Fail unless every commit carries the owner's identity.

Usage: python3 scripts/check_authors.py [git-log revision arguments, default HEAD]

Exit 0 when every commit's author email is one of ``OWNER_EMAILS`` and its committer email is
one of those or GitHub's ``noreply@github.com`` (web merges), and the banned word appears in
no author or committer name or email and no message (``Co-authored-by`` trailers included).
Exit 1 with one line per problem otherwise. Exit 2 if ``git log`` fails or finds no commits:
the check fails closed. Standard library only.
"""

from __future__ import annotations

import subprocess
import sys

OWNER_EMAILS = frozenset(
    {"amanyadavmhow2@gmail.com", "141989801+aman4563@users.noreply.github.com"}
)
COMMITTER_EXTRA = frozenset({"noreply@github.com"})
BANNED = "ethara"
FORMAT = "%H%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%B%x1e"
TIMEOUT_S = 120


def problems(log: str) -> list[str]:
    found: list[str] = []
    records = [record for record in log.split("\x1e") if record.strip()]
    for record in records:
        fields = record.lstrip("\n").split("\x1f")
        if len(fields) != 6:
            raise ValueError("unparseable git log record")
        sha, author, author_email, committer, committer_email, message = fields
        short = sha[:12]
        if author_email.lower() not in OWNER_EMAILS:
            found.append(f"{short}: author email {author_email!r} is not the owner's")
        if committer_email.lower() not in OWNER_EMAILS | COMMITTER_EXTRA:
            found.append(f"{short}: committer email {committer_email!r} is not the owner's")
        for label, value in (
            ("author name", author),
            ("author email", author_email),
            ("committer name", committer),
            ("committer email", committer_email),
            ("message", message),
        ):
            if BANNED in value.lower():
                found.append(f"{short}: banned word in the {label}")
    return found


def main(argv: list[str]) -> int:
    revisions = argv or ["HEAD"]
    try:
        result = subprocess.run(
            ["git", "log", f"--format={FORMAT}", *revisions, "--"],
            capture_output=True,
            timeout=TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"check-authors: git log failed: {exc}", file=sys.stderr)
        return 2
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        print(f"check-authors: git log failed ({result.returncode}): {detail}", file=sys.stderr)
        return 2
    log = result.stdout.decode("utf-8", "replace")
    if not log.strip():
        print("check-authors: git log found no commits", file=sys.stderr)
        return 2
    try:
        found = problems(log)
    except ValueError as exc:
        print(f"check-authors: git log failed: {exc}", file=sys.stderr)
        return 2
    for line in found:
        print(line)
    count = log.count("\x1e")
    print(f"check-authors: {count} commits, {len(found)} problems", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
