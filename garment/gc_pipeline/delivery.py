"""Bind garment acceptance to exact output bytes and publish a complete job directory."""
import hashlib
import json
import shutil
import tempfile
from pathlib import Path


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def checked_files(directory, export):
    directory = Path(directory).resolve()
    paths = [export["stl"], *export.get("parts", {}).values()]
    manifest = {}
    for raw in paths:
        path = Path(raw).resolve()
        if path.parent != directory or path.name in manifest:
            raise ValueError(f"交付文件路径重复或不属于本轮：{path}")
        manifest[path.name] = sha256(path)
    return manifest


def publish(directory, dest, tag):
    directory = Path(directory).resolve()
    qc_path = directory / "qc_report.json"
    qc = json.loads(qc_path.read_text(encoding="utf-8"))
    if qc.get("passed") is not True:
        raise ValueError(f"未通过质检，候选件保留在 {directory}：" + "；".join(qc.get("issues", [])))
    export = json.loads((directory / "export_report.json").read_text(encoding="utf-8"))
    combined = Path(export["stl"])
    parts = {name: Path(value) for name, value in export.get("parts", {}).items()}
    checked = qc.get("checked_files", {})
    if set(checked) != {p.name for p in [combined, *parts.values()]} or not checked:
        raise ValueError("交付清单与质检签名不一致")
    height = f"{export['height_mm']:.0f}mm"
    files = [(combined, f"服装_{tag}_全部件_{height}.stl")]
    files.extend((p, f"服装_{tag}_{'素体' if name == 'body' else name}_{height}.stl")
                 for name, p in parts.items())
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    package = dest / f"服装_{tag}"
    with tempfile.TemporaryDirectory(dir=dest, prefix=".garment-") as temp:
        stage = Path(temp) / "package"
        stage.mkdir()
        for source, name in files:
            target = stage / name
            if target.parent != stage or target.exists() or source.resolve().parent != directory:
                raise ValueError(f"交付文件路径无效：{name}")
            shutil.copyfile(source, target)
            if sha256(target) != checked[source.name]:
                raise ValueError(f"质检后文件已改变：{source.name}")
        qc["published_files"] = {name:checked[source.name] for source, name in files}
        (stage / "qc_report.json").write_text(json.dumps(qc, ensure_ascii=False, indent=1), encoding="utf-8")
        for name in ("print.png", "layers.png"):
            if (directory / name).is_file():
                shutil.copyfile(directory / name, stage / name)
        stage.rename(package)
    return package / files[0][1], [str(package / name) for _, name in files[1:]]
