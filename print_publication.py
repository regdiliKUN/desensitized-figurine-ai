"""Commit a checked print run to the legacy flat output paths.

Writers serialize the short publication step. A journal and backups survive a
process crash; the next writer rolls back an interrupted commit before use.
The manifest is removed first and installed last, so it marks a complete set.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import tempfile
import time


@contextmanager
def _lock(directory):
    with (directory / ".print-publish.lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            if not stream.tell():
                stream.write(b"0")
                stream.flush()
            deadline = time.monotonic() + 120
            while True:
                stream.seek(0)
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("另一个转换仍在发布成品")
                    time.sleep(0.1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        yield


def _save_json(path, value):
    with path.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())


def _install(source, destination):
    """Stage on the destination filesystem, including custom report directories."""
    fd, temp = tempfile.mkstemp(prefix=".print-copy-", dir=destination.parent)
    os.close(fd)
    try:
        shutil.copy2(source, temp)
        os.replace(temp, destination)
    finally:
        Path(temp).unlink(missing_ok=True)


def _recover(journal, allowed_external):
    if not journal.exists():
        return
    raw = json.loads(journal.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("owner") != "figurine-print-publisher-v1":
        raise ValueError(f"发布日志路径已有其他文件：{journal}")
    work = Path(raw["work"])
    directory = journal.parent.resolve()
    if work.parent != directory or not work.name.startswith(".print-backup-") or work.is_symlink():
        raise ValueError("发布恢复目录无效")
    entries = raw["entries"]
    if not entries or not Path(entries[-1][0]).name.endswith("_manifest.json"):
        raise ValueError("发布恢复清单无效")
    for index, (target, backup) in enumerate(entries):
        dest = Path(target)
        if (dest.resolve().parent != directory and dest.resolve() not in allowed_external
                or dest.name.startswith(".") or dest.is_symlink()):
            raise ValueError(f"无法确认恢复目标，请使用原来的报告路径重试：{dest}")
        if backup is not None and (backup != f"{index}.bak" or not (work / backup).is_file()
                                   or (work / backup).is_symlink()):
            raise ValueError("发布恢复备份无效")
    # Unlink the public commit marker, restore contents, then restore it last.
    Path(entries[-1][0]).unlink(missing_ok=True)
    for target, backup in entries:
        dest = Path(target)
        if backup is None:
            dest.unlink(missing_ok=True)
        else:
            saved = work / backup
            if not dest.exists() or not os.path.samefile(saved, dest):
                _install(saved, dest)
    journal.unlink()
    for _, backup in entries:
        if backup:
            (work / backup).unlink()
    work.rmdir()


def publish(directory, files, manifest):
    """Map destination paths to checked sources (None removes an obsolete report)."""
    directory = Path(directory).resolve()
    manifest = Path(manifest)
    journal = directory / ".print-publish-journal.json"
    external = {dst.resolve() for dst in files if dst.resolve().parent != directory}
    # A custom --fidelity-report can be shared by two different output directories.
    locks = Path(tempfile.gettempdir()) / "figurine-print-publication"
    locks.mkdir(exist_ok=True)
    with _lock(locks):
        _recover(journal, external)
        work = Path(tempfile.mkdtemp(prefix=".print-backup-", dir=directory))
        entries = []
        try:
            ordered = [p for p in files if p != manifest] + [manifest]
            for index, dest in enumerate(ordered):
                if dest.is_symlink() or dest.name.startswith("."):
                    raise ValueError(f"无效的发布目标：{dest}")
                dest.parent.mkdir(parents=True, exist_ok=True)
                backup = None
                if dest.exists():
                    backup = f"{index}.bak"
                    try:
                        os.link(dest, work / backup)
                    except OSError:
                        shutil.copy2(dest, work / backup)
                entries.append((str(dest), backup))
            pending = work / "pending.json"
            _save_json(pending, {"owner": "figurine-print-publisher-v1",
                                 "work": str(work), "entries": entries})
            os.replace(pending, journal)
            manifest.unlink(missing_ok=True)
            for dest in ordered:
                src = files[dest]
                if src is None:
                    dest.unlink(missing_ok=True)
                else:
                    _install(src, dest)
            journal.unlink()  # Commit point. All files and the new manifest are present.
        except BaseException:
            if journal.exists():
                _recover(journal, external)
            raise
        finally:
            if work.exists() and not journal.exists():
                shutil.rmtree(work)
