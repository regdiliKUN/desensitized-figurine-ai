"""Prepare a clean source tree from pinned revisions, or verify local model weights."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
LOCK = json.loads((ROOT / "deployment/environment.json").read_text(encoding="utf-8"))


def git(directory, *args):
    return subprocess.check_output(["git", "-c", "core.longpaths=true", "-C", str(directory), *map(str, args)],
                                   env={**os.environ, "GIT_LFS_SKIP_SMUDGE": "1"})


def digest(path):
    with path.open("rb") as stream:
        h = hashlib.sha256()
        for chunk in iter(lambda: stream.read(4 << 20), b""):
            h.update(chunk)
        return h.hexdigest()


def copy_project(target):
    # Use tracked paths plus present first-party source under development. Never
    # enumerate ComfyUI assets, virtualenvs, finished models or private settings.
    names = git(ROOT, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                "--", ":/*", ":!ComfyUI/**")
    for name in names.decode("utf-8").split("\0"):
        p = Path(name)
        suffix = p.suffix.lower()
        if (len(p.parts) == 1 and (suffix in {".py", ".html", ".js", ".bat", ".ico"}
                                   or name in {".gitignore", "LICENSE", "README.md"})
                or p.parts[:2] == ("garment", "gc_pipeline") and suffix in {".py", ".yaml", ".json"}
                or p.parts[:2] == ("garment", "designs") and suffix == ".yaml"
                or p.parts[:2] == ("garment", "patches") and suffix == ".patch"
                or p.parts[:1] == ("deployment",) and suffix in {".patch", ".json", ".txt"}
                or p.parts[:1] == ("tests",) and suffix == ".py"
                or name in {"tools/restore_environment.py", "garment/README.md", "docs/环境复现.md"}):
            src = ROOT / p
            if src.is_file() and not src.is_symlink():
                dest = target / p
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)


def restore(destination, local):
    dest = destination.absolute()
    if dest.exists():
        raise ValueError(f"请选择尚不存在的新目录：{dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".fig-restore-", dir=dest.parent) as staging:
        target = Path(staging) / "project"
        target.mkdir()
        copy_project(target)
        for component in LOCK["repositories"]:
            rel, commit = component["path"], component["commit"]
            checkout = target / rel
            checkout.parent.mkdir(parents=True, exist_ok=True)
            checkout.mkdir(exist_ok=True)
            # An upstream custom_nodes/ directory can exist; each plugin gets its own checkout.
            git(checkout, "init", "--quiet")
            git(checkout, "config", "core.autocrlf", "false")
            remote = str((local / rel).resolve()) if local else component["url"]
            git(checkout, "fetch", "--quiet", "--no-tags", "--depth=1", remote, commit)
            git(checkout, "checkout", "--quiet", "--detach", "FETCH_HEAD")
            if git(checkout, "rev-parse", "HEAD").decode().strip() != commit:
                raise RuntimeError(f"{rel} 版本不符")
            if component.get("patch"):
                patch = target / component["patch"]
                if digest(patch) != component["patch_sha256"]:
                    raise ValueError(f"{patch.name} 与版本清单不符")
                git(checkout, "apply", "--check", patch)
                git(checkout, "apply", patch)
                git(checkout, "apply", "--reverse", "--check", patch)
            git(checkout, "remote", "add", "origin", component["url"])
            print(f"{rel}  {commit}", flush=True)
        gc = target / "garment/third_party/GarmentCode"
        shutil.copyfile(gc / "system.template.json", gc / "system.json")
        target.rename(dest)
    print(f"代码已恢复到 {dest}")


def verify_models(models, rembg_dir):
    files = [(models / entry["path"], entry) for entry in LOCK["comfy_models"]]
    if rembg_dir is not None:
        entry = LOCK["rembg"]
        files.append((rembg_dir / entry["name"], entry))
    failed = []
    for path, entry in files:
        if not path.is_file() or path.stat().st_size != entry["bytes"] or digest(path) != entry["sha256"]:
            failed.append(str(path))
        else:
            print(f"OK  {path}", flush=True)
    if failed:
        raise ValueError("缺失或 SHA-256 不符：" + ", ".join(failed))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    setup = sub.add_parser("restore", help="复制本项目运行源码并准备五个锁定的上游仓库")
    setup.add_argument("destination", type=Path)
    setup.add_argument("--from-local", type=Path, help="使用指定项目中的本地 Git 对象作为离线来源")
    check = sub.add_parser("weights", help="按字节数和 SHA-256 检查已有权重")
    check.add_argument("models", type=Path)
    check.add_argument("--rembg-dir", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "restore":
            restore(args.destination, args.from_local)
        else:
            verify_models(args.models, args.rembg_dir)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"失败：{exc}{os.linesep}")
