import io
import tarfile
from pathlib import Path

import pytest

from tryout import config
from tryout.sandbox.collect import diff_trees


@pytest.fixture(autouse=True)
def staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    return tmp_path / "staging"


def make_tar(files: dict[str, bytes], links: dict[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tar.addfile(info)
    return buf.getvalue()


def test_diff_trees_ignores_dotgit_and_forces_ignored_files(staging: Path) -> None:
    base = make_tar({"./a.txt": b"one\n", "./.gitignore": b"*.log\nsecret/\n"})
    final = make_tar(
        {
            "./a.txt": b"one\ntwo\n",
            "./.gitignore": b"*.log\nsecret/\n",
            "./new.log": b"hidden by gitignore\n",
            "./secret/x.py": b"print(1)\n",
            "./.git/config": b"[core]\n",
            "./sub/.git/HEAD": b"ref: refs/heads/main\n",
        }
    )
    diff = diff_trees(base, final)
    assert "+two" in diff
    assert "new.log" in diff and "+hidden by gitignore" in diff
    assert "secret/x.py" in diff
    assert ".git/" not in diff
    assert list(staging.iterdir()) == [], "diff_trees must clean up after itself"


def test_diff_trees_deletion_and_no_change() -> None:
    base = make_tar({"./a.txt": b"one\n", "./b.txt": b"gone\n"})
    assert diff_trees(base, base) == ""
    diff = diff_trees(base, make_tar({"./a.txt": b"one\n"}))
    assert "deleted file" in diff and "b.txt" in diff


def test_diff_trees_ignores_tree_gitattributes() -> None:
    base = make_tar({"./a.txt": b"x\r\n"})
    final = make_tar({"./a.txt": b"x\r\ny\r\n", "./.gitattributes": b"* text=auto eol=lf\n"})
    diff = diff_trees(base, final)
    assert "+y\r\n" in diff


def test_diff_trees_binary_files_use_binary_patch() -> None:
    base = make_tar({"./a.bin": b"\x00\x01\x02"})
    final = make_tar({"./a.bin": b"\x00\x01\x03\xff"})
    assert "GIT binary patch" in diff_trees(base, final)


def test_diff_trees_rejects_path_escape() -> None:
    base = make_tar({"./a.txt": b"one\n"})
    with pytest.raises(tarfile.FilterError):
        diff_trees(base, make_tar({"../escape.txt": b"x\n"}))
    with pytest.raises(tarfile.FilterError):
        diff_trees(base, make_tar({}, links={"./link": "/etc/passwd"}))
