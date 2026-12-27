"""按账号与用途确定存储位置，兼容旧成果，拒绝链接和越界路径。"""

import os
from pathlib import Path
from uuid import UUID

from fastapi import HTTPException

FOLDERS = {
    "plan": "plans", "outline": "outlines", "html": "presentations", "report": "reports",
    "chart": "charts", "csv": "datasets", "data": "datasets", "text": "texts",
}
SUFFIX = {"plan": ".slides.json", "outline": ".md", "html": ".html", "report": ".check.json",
          "chart": ".png", "screenshot": ".png", "csv": ".csv", "data": ".json", "text": ".txt"}


def identifier(value):
    try:
        if str(UUID(value)) == value:
            return value
    except (ValueError, TypeError, AttributeError):
        pass
    raise HTTPException(404, "无效的文件标识。")


def checked(path: Path):
    if path.is_symlink() or path.is_junction() or (path.exists() and path.resolve(strict=True) != path):
        raise HTTPException(503, "存储路径异常。")
    return path


def private(root, owner, *parts):
    path = checked(root)
    for segment in ("users", identifier(owner), *parts):
        if not segment or segment in (".", "..") or Path(segment).name != segment or ":" in segment:
            raise HTTPException(503, "存储路径异常。")
        path = checked(path / segment)
    return path


def artifact(root, owner, ident, kind, layout=2):
    identifier(ident)
    if layout == 1:
        return private(root, owner, "artifacts", ident)
    name = ident + SUFFIX[kind]
    if kind == "screenshot":
        return private(root, owner, "cache", "screenshots", name)
    return private(root, owner, "artifacts", FOLDERS[kind], name)


def files_under(root):
    """只遍历私有目录内的普通文件，不能把不可访问的目录按零字节处理。"""
    if not root.exists():
        return
    with os.scandir(checked(root)) as entries:
        for entry in entries:
            path = Path(entry.path)
            if entry.is_symlink() or entry.is_junction():
                raise HTTPException(503, "存储目录含链接，请检查后再试。")
            if entry.is_dir(follow_symlinks=False):
                yield from files_under(path)
            elif entry.is_file(follow_symlinks=False):
                yield path
