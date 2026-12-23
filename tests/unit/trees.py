"""Small trees and the diffs between them, made by git alone: no file touches this disk, which
may ignore letter case."""

from __future__ import annotations

import io
import tarfile
import tempfile
from collections.abc import Mapping
from pathlib import Path

from tryout.grade.apply import Trees


class Link(str):
    """The target of a symbolic link."""


class Exe(bytes):
    """The content of an executable file."""


Tree = Mapping[str, bytes | str]


def tar_of(tree: Tree) -> bytes:
    """``str`` is text, ``bytes`` is content as it is, ``Link`` a symbolic link."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", errors="surrogateescape") as tar:
        for name, content in tree.items():
            info = tarfile.TarInfo("./" + name)
            if isinstance(content, Link):
                info.type, info.linkname = tarfile.SYMTYPE, str(content)
                tar.addfile(info)
                continue
            data = content.encode() if isinstance(content, str) else bytes(content)
            info.size = len(data)
            info.mode = 0o755 if isinstance(content, Exe) else 0o644
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def diff_of(base: Tree, final: Tree, *options: str) -> bytes:
    """What the harness writes as agent.diff: git's own diff, with renames found."""
    with tempfile.TemporaryDirectory() as tmp:
        trees = Trees(Path(tmp))
        one = trees.load(io.BytesIO(tar_of(base)))
        two = trees.load(io.BytesIO(tar_of(final)))
        return trees.git("diff", "--binary", "--no-color", "--no-ext-diff", *options, one, two)
