"""按清单生成独立源码包，仅收录代码、依赖、迁移、测试和项目文档，保留原目录。"""

from datetime import datetime
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
FILES = ("README.md", "LICENSE", "THIRD_PARTY_NOTICES.md", "licenses/Apache-2.0.txt", ".gitignore",
         "PaperLens.cmd", "alembic.ini", "requirements.txt", "requirements-dev.txt", "requirements-models.txt",
         "requirements-graph.txt", "compose.retrieval.yaml", "compose.queue.yaml", "compose.grobid.yaml")
FOLDERS = {
    "app": {".py", ".js", ".css", ".html"},
    "scripts": {".py"},
    "tests": {".py", ".txt"},
    "migrations": {".py", ".sql", ".mako"},
    "docs": {".md", ".png", ".svg", ".json", ".csv", ".txt"},
}


def sources():
    for name in FILES:
        yield ROOT / name
    for folder, allowed in FOLDERS.items():
        for path in sorted((ROOT / folder).rglob("*")):
            rel = path.relative_to(ROOT)
            if any(s.startswith(".") or s in {"__pycache__", "secrets", "data", "storage"} for s in rel.parts):
                continue
            if path.suffix in allowed and path.is_file():
                yield path


def main():
    output = ROOT / "dist" / f"PaperLens2.0-{datetime.now():%Y%m%d-%H%M%S}.zip"
    output.parent.mkdir(exist_ok=True)
    with ZipFile(output, "x", compression=ZIP_DEFLATED) as archive:
        for path in sources():
            if path.resolve() != path.absolute():
                raise RuntimeError(f"源码目录中存在链接，请先核对 {path}")
            archive.write(path, "PaperLens2.0/" + path.relative_to(ROOT).as_posix())
    with ZipFile(output) as archive:
        if archive.testzip() is not None:
            raise RuntimeError("压缩包完整性检查失败。")
        print(f"{len(archive.namelist())} 个文件已写入 {output}")


if __name__ == "__main__":
    main()
