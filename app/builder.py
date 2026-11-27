"""整站构建与增量发布。

增量规则（以提交时的线上版为基准）：
  * 基准版不存在该页面            -> 重建（新页面）
  * 页面 Markdown 源文 hash 变化  -> 重建
  * 页面引用的任一公共片段变化    -> 重建（片段含嵌套引用直接判失败）
  * 其余页面                      -> 复用基准版 HTML（整文件复制）

发布规则：
  * 整站构建成功后才原子切换 current 软链；任何异常都保留线上版
  * 构建结束时若已有更新或同等版本发布，本构建标记 DISCARDED，绝不覆盖
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading
from pathlib import Path
from typing import Any

import markdown

from . import storage
from .storage import FRAGMENT_RE, Paths

# markdown.Markdown 实例在 reset/convert 时会改写自身状态，不是线程安全的；
# 构建线程与核查线程可能并行渲染，因此每个线程持有独立实例。
_MD_LOCAL = threading.local()


def _markdown() -> markdown.Markdown:
    md = getattr(_MD_LOCAL, "md", None)
    if md is None:
        md = markdown.Markdown(
            extensions=["tables", "fenced_code", "toc", "sane_lists"]
        )
        _MD_LOCAL.md = md
    return md


class BuildError(Exception):
    """构建失败（缺片段、嵌套片段、编码错误等）。"""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hash_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


# --------------------------------------------------------------------------- #
# 渲染
# --------------------------------------------------------------------------- #

def _read_markdown(path: Path, kind: str, name: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise BuildError(f"{kind} {name} 不是合法的 UTF-8 文本") from exc
    except FileNotFoundError as exc:  # pragma: no cover - 防御
        raise BuildError(f"{kind} {name} 读取失败") from exc


def _fragment_refs(text: str) -> list[str]:
    return FRAGMENT_RE.findall(text)


def render_page(
    page_text: str,
    fragments: dict[str, str],
    build_id: int | None = None,
) -> str:
    """一层片段替换后渲染为 HTML 片段。

    re.sub 只扫描原始文本、不重扫替换结果，天然只展开一层；
    片段内部若再写 fragment 标记会被显式拒绝。
    build_id 仅用于测试时区分并行构建。
    """
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in fragments:
            raise BuildError(f"缺少引用的公共片段: {name}")
        if _fragment_refs(fragments[name]):
            raise BuildError(f"片段 {name} 内部再次引用了片段，嵌套引用不被允许")
        return fragments[name]

    expanded = FRAGMENT_RE.sub(replace, page_text)
    md = _markdown()
    md.reset()
    return md.convert(expanded)


def extract_title(text: str, page_id: str) -> str:
    for line in text.splitlines():
        m = re.match(r"#\s+(.+?)\s*$", line)
        if m:
            return m.group(1).strip()
    return page_id.split("/")[-1]


# --------------------------------------------------------------------------- #
# 构建主流程
# --------------------------------------------------------------------------- #

def discover_pages(pages_root: Path) -> list[Path]:
    return sorted(p for p in pages_root.rglob("*.md") if p.is_file())


def page_id_of(path: Path, pages_root: Path) -> str:
    rel = path.relative_to(pages_root).with_suffix("")
    return rel.as_posix()


def output_path(output_root: Path, page_id: str) -> Path:
    """输出路径，防越界（页面 id 来自受控快照，这里再兜一层底）。"""
    target = (output_root / "pages" / page_id).with_suffix(".html").resolve()
    base = (output_root / "pages").resolve()
    if base not in target.parents and target != base:
        raise BuildError(f"页面路径越界: {page_id}")
    return target


def run_build(paths: Paths, conn: sqlite3.Connection, build_id: int) -> str:
    """执行一次构建。返回最终状态：PUBLISHED / DISCARDED / FAILED。"""
    storage.set_building(conn, build_id)
    conn.commit()  # 立即释放写锁：构建期间只做文件 IO，不应阻塞其他构建的 DB 写
    try:
        result = _build(paths, conn, build_id)
    except BuildError as exc:
        storage.finish_build(conn, build_id, "FAILED", error=str(exc))
        conn.commit()
        return "FAILED"
    except Exception as exc:  # 任何意外都不能影响线上版
        storage.finish_build(conn, build_id, "FAILED", error=f"内部错误: {exc!r}")
        conn.commit()
        return "FAILED"

    status = _commit(paths, conn, build_id, result)
    conn.commit()
    return status


def _build(paths: Paths, conn: sqlite3.Connection, build_id: int) -> dict[str, Any]:
    src = paths.sources(build_id)
    pages_root = src / "pages"
    fragments_root = src / "fragments"
    out = paths.output(build_id)
    out.mkdir(parents=True, exist_ok=True)

    row = storage.get_build(conn, build_id)
    baseline_id = row["baseline_id"]
    baseline_dir = paths.build_dir(baseline_id) if baseline_id else None
    baseline_manifest: dict[str, Any] = {}
    if baseline_dir is not None:
        try:
            baseline_manifest = storage.load_manifest(baseline_dir)
        except (FileNotFoundError, json.JSONDecodeError):
            baseline_dir = None  # 基准产物缺失时退化为全量重建
    baseline_pages = {p["id"]: p for p in baseline_manifest.get("pages", [])}

    # 载入全部片段并检查嵌套
    fragments: dict[str, str] = {}
    if fragments_root.is_dir():
        for fp in sorted(fragments_root.glob("*.md")):
            text = _read_markdown(fp, "片段", fp.name)
            if _fragment_refs(text):
                raise BuildError(f"片段 {fp.name} 内部再次引用了片段，嵌套引用不被允许")
            fragments[fp.name] = text

    rebuilt: list[str] = []
    reused = 0
    manifest_pages: list[dict[str, Any]] = []

    for page_path in discover_pages(pages_root):
        page_id = page_id_of(page_path, pages_root)
        raw = page_path.read_bytes()
        text = _read_markdown(page_path, "页面", page_id)
        refs = _fragment_refs(text)
        missing = [r for r in refs if r not in fragments]
        if missing:
            raise BuildError(f"页面 {page_id} 缺少引用的公共片段: {', '.join(missing)}")

        source_hash = sha256_bytes(raw)
        fragment_hash = sha256_bytes(
            b"\x00".join(fragments[r].encode("utf-8") for r in refs)
        )
        base_info = baseline_pages.get(page_id)
        unchanged = (
            base_info is not None
            and base_info.get("source_hash") == source_hash
            and base_info.get("fragment_hash") == fragment_hash
        )

        target = output_path(out, page_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        base_html = (
            baseline_dir / "output" / "pages" / Path(page_id)
            if baseline_dir is not None
            else None
        )
        if base_html is not None:
            base_html = base_html.with_suffix(".html")

        if unchanged and base_html is not None and base_html.is_file():
            shutil.copyfile(base_html, target)
            reused += 1
            html = base_html.read_text(encoding="utf-8")
        else:
            html = render_page(text, fragments, build_id=build_id)
            target.write_text(html, encoding="utf-8")
            rebuilt.append(page_id)

        manifest_pages.append(
            {
                "id": page_id,
                "title": extract_title(text, page_id),
                "source_hash": source_hash,
                "fragment_hash": fragment_hash,
                "fragments": refs,
            }
        )

    manifest = {
        "build_id": build_id,
        "baseline_id": baseline_id,
        "created_at": storage.now_iso(),
        "pages": manifest_pages,
    }
    paths.manifest(build_id).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {
        "manifest": manifest,
        "rebuilt": rebuilt,
        "reused": reused,
        "page_count": len(manifest_pages),
    }


# --------------------------------------------------------------------------- #
# 发布摘要：逐页最终 HTML 的 SHA-256
# --------------------------------------------------------------------------- #

def build_digest(paths: Paths, build_id: int) -> dict[str, Any]:
    """对本次产物 output/pages 下的每个最终 HTML 计算 SHA-256。

    复用页在构建时已整文件复制到本构建的 output，因此同样按本次产物计算。
    """
    pages_root = paths.output(build_id) / "pages"
    entries: list[dict[str, str]] = []
    for html_path in sorted(pages_root.rglob("*.html")):
        if not html_path.is_file():
            continue
        rel = html_path.relative_to(pages_root)
        page_id = rel.with_suffix("").as_posix()
        entries.append({"id": page_id, "sha256": hash_file(html_path)})
    return {
        "build_id": build_id,
        "algorithm": "SHA-256",
        "created_at": storage.now_iso(),
        "pages": entries,
    }


def write_digest(paths: Paths, build_id: int) -> Path:
    """在发布前把逐页 HTML 摘要写入构建目录，返回摘要文件路径。

    摘要记录失败时由调用方把构建标记为 FAILED 且不切换线上版本，
    因此该函数内不吞掉任何异常。
    """
    digest = build_digest(paths, build_id)
    target = paths.digest(build_id)
    tmp = target.with_name(f".digest.tmp.{os.getpid()}")
    tmp.write_text(
        json.dumps(digest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(tmp, target)
    return target


def _commit(paths: Paths, conn: sqlite3.Connection, build_id: int, result: dict) -> str:
    """整站已构建成功：与可能并发完成的构建比较，只允许更新的版本发布。"""
    with paths.commit_lock:
        published = storage.get_published_id(conn)
        if published is not None and build_id <= published:
            # 旧构建晚完成：丢弃，绝不能覆盖已发布的新版
            storage.finish_build(conn, build_id, "DISCARDED", error=(
                f"更新的版本（构建 #{published}）已发布，本构建丢弃"
            ))
            conn.commit()
            return "DISCARDED"
        # 先留存逐页 HTML 摘要，再原子切换；摘要失败则整次发布失败，线上版不动
        try:
            write_digest(paths, build_id)
        except Exception as exc:  # 任何意外都不能影响线上版
            storage.finish_build(
                conn, build_id, "FAILED", error=f"发布摘要记录失败: {exc!r}"
            )
            conn.commit()
            return "FAILED"
        _atomic_swap_link(paths.current_link, paths.build_dir(build_id))
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('published_id', ?)",
            (str(build_id),),
        )
        storage.finish_build(
            conn,
            build_id,
            "PUBLISHED",
            rebuilt_pages=result["rebuilt"],
            reused_count=result["reused"],
            page_count=result["page_count"],
        )
        # 锁内提交：释放写锁，保证后进入临界区的构建能立即读到最新 published_id
        conn.commit()
        return "PUBLISHED"


def _atomic_swap_link(link: Path, target: Path) -> None:
    tmp = link.parent / f".current.tmp.{os.getpid()}"
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    os.symlink(target.resolve(), tmp)
    os.replace(tmp, link)  # rename 在同一文件系统上是原子操作
