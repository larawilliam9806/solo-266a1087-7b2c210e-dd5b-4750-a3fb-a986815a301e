"""产物核查：对已发布版本按原规则重渲染，并与发布摘要、现存文件三方对照。

核查只读取所选版本构建目录内的文件（sources / output / manifest / digest），
不写该目录、不触碰 current 软链，因此与正常构建和发布完全可并行。

逐页判定：
  * RELEASE_MISMATCH       发布时已与源码不符：重渲染结果 != 发布摘要中的 HTML hash
  * CHANGED_AFTER_RELEASE  发布后文件变动：现存 HTML hash != 发布摘要
  * MISSING_AFTER_RELEASE  发布后文件丢失：发布摘要有该页，现存 output 中已无文件
  同一页可同时带 RELEASE_MISMATCH 与 CHANGED_AFTER_RELEASE / MISSING_AFTER_RELEASE。

旧版本没有摘要、或个别页面缺源码 / 重渲染失败时，不猜测结论：
能确认的部分照常给出，无法判断的部分写明原因（UNKNOWN）。
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from . import builder, storage
from .storage import Paths

RELEASE_MISMATCH = "RELEASE_MISMATCH"
CHANGED_AFTER_RELEASE = "CHANGED_AFTER_RELEASE"
MISSING_AFTER_RELEASE = "MISSING_AFTER_RELEASE"
UNKNOWN = "UNKNOWN"

FLAG_LABELS = {
    RELEASE_MISMATCH: "发布时已与源码不符",
    CHANGED_AFTER_RELEASE: "发布后文件变动",
    MISSING_AFTER_RELEASE: "发布后文件丢失",
    UNKNOWN: "无法判断",
}


class AuditError(Exception):
    """核查无法进行（所选版本目录或清单缺失等）。"""


def run_audit(
    paths: Paths, conn: sqlite3.Connection, audit_id: int, build_id: int
) -> str:
    """执行一次核查。返回最终状态：DONE / FAILED。"""
    storage.set_audit_running(conn, audit_id)
    conn.commit()  # 立即释放写锁：核查以只读文件 IO 为主，不阻塞构建
    try:
        report = _audit_version(paths, build_id, audit_id)
    except AuditError as exc:
        storage.finish_audit(conn, audit_id, "FAILED", error=str(exc))
        conn.commit()
        return "FAILED"
    except Exception as exc:  # 核查失败绝不影响线上服务与其他构建
        storage.finish_audit(
            conn, audit_id, "FAILED", error=f"核查内部错误: {exc!r}"
        )
        conn.commit()
        return "FAILED"

    target = paths.audit_report(audit_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".audit.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    storage.finish_audit(
        conn, audit_id, "DONE", summary=report["summary"]
    )
    conn.commit()
    return "DONE"


# --------------------------------------------------------------------------- #
# 核查主流程
# --------------------------------------------------------------------------- #

def _audit_version(paths: Paths, build_id: int, audit_id: int) -> dict[str, Any]:
    build_dir = paths.build_dir(build_id)
    if not build_dir.is_dir():
        raise AuditError(f"构建 #{build_id} 的目录已不存在，无法核查")

    manifest = _load_json(build_dir / "manifest.json")
    if manifest is None:
        raise AuditError(f"构建 #{build_id} 缺少 manifest.json，无法确定页面清单")

    digest = storage.load_digest(paths, build_id)
    digest_present = digest is not None
    digest_map: dict[str, str] = {}
    if digest_present:
        digest_map = {p["id"]: p["sha256"] for p in digest.get("pages", [])}

    manifest_pages = {p["id"]: p for p in manifest.get("pages", [])}
    sources_root = paths.sources(build_id) / "pages"
    current_root = paths.output(build_id) / "pages"
    fragments = _load_fragments(paths.sources(build_id) / "fragments")

    # 页面全集：清单 + 摘要 + 源快照，避免漏判任何一侧存在的页面
    page_ids = set(manifest_pages) | set(digest_map)
    if sources_root.is_dir():
        for p in builder.discover_pages(sources_root):
            page_ids.add(builder.page_id_of(p, sources_root))

    notes: list[str] = []
    if not digest_present:
        notes.append(
            "该版本没有发布摘要（digest.json）：无法按摘要判定发布时与发布后状态，"
            "仅列出现存文件与源码重渲染的对照结果及无法判断的原因。"
        )

    pages_report: list[dict[str, Any]] = []
    for page_id in sorted(page_ids):
        pages_report.append(
            _audit_page(
                page_id=page_id,
                title=manifest_pages.get(page_id, {}).get("title", page_id),
                digest_present=digest_present,
                digest_hash=digest_map.get(page_id),
                sources_root=sources_root,
                current_root=current_root,
                fragments=fragments,
            )
        )

    _append_extra_file_notes(notes, digest_map, current_root, page_ids)

    summary = _summarize(pages_report)
    return {
        "audit_id": audit_id,
        "build_id": build_id,
        "created_at": storage.now_iso(),
        "digest_present": digest_present,
        "notes": notes,
        "summary": summary,
        "pages": pages_report,
    }


def _audit_page(
    *,
    page_id: str,
    title: str,
    digest_present: bool,
    digest_hash: str | None,
    sources_root: Path,
    current_root: Path,
    fragments: dict[str, str],
) -> dict[str, Any]:
    flags: list[str] = []
    reasons: list[str] = []

    rerender_hash, render_error = _rerender_page(page_id, sources_root, fragments)
    if render_error is not None:
        reasons.append(render_error)

    current_hash = _hash_current_page(current_root, page_id)

    if digest_present:
        # --- 发布时是否已与源码不符（重渲染 vs 发布摘要）---
        if digest_hash is None:
            flags.append(UNKNOWN)
            reasons.append("发布摘要中没有该页记录，发布时状态无法对照摘要判断")
        elif rerender_hash is None:
            flags.append(UNKNOWN)  # 可与发布后确认的异常并存
            reasons.append("缺少源码或重渲染失败，无法判断发布时是否与源码相符")
        elif rerender_hash != digest_hash:
            flags.append(RELEASE_MISMATCH)

        # --- 发布后文件变动 / 丢失（现存文件 vs 发布摘要）---
        if digest_hash is not None:
            if current_hash is None:
                flags.append(MISSING_AFTER_RELEASE)
            elif current_hash != digest_hash:
                flags.append(CHANGED_AFTER_RELEASE)
    else:
        # --- 旧版本无摘要：只能对照现存文件与源码重渲染结果 ---
        if rerender_hash is None:
            flags.append(UNKNOWN)  # 原因已在上面记录
        elif current_hash is None:
            flags.append(UNKNOWN)
            reasons.append(
                "现存文件已丢失，且无发布摘要，无法判断发布时是否包含该页"
            )
        elif current_hash != rerender_hash:
            flags.append(UNKNOWN)
            reasons.append(
                "现存文件与按源码重渲染的结果不一致，但无发布摘要，"
                "无法区分是发布时已不符还是发布后发生变动"
            )
        # 其余：无摘要但现存文件与重渲染一致 —— 可确认的一致，保持 OK

    status = "|".join(flags) if flags else "OK"
    return {
        "id": page_id,
        "title": title,
        "status": status,
        "flags": flags,
        "digest_hash": digest_hash,
        "rerender_hash": rerender_hash,
        "current_hash": current_hash,
        "reasons": reasons,
    }


def _rerender_page(
    page_id: str, sources_root: Path, fragments: dict[str, str]
) -> tuple[str | None, str | None]:
    """按构建时的原规则重渲染单页，返回 (HTML hash, 无法判断原因)。"""
    source = (sources_root / page_id).with_suffix(".md")
    if not source.is_file():
        return None, f"缺少该版本的页面源文件 sources/pages/{page_id}.md，无法按源码重渲染"
    try:
        text = builder._read_markdown(source, "页面", page_id)
        html = builder.render_page(text, fragments)
    except builder.BuildError as exc:
        return None, f"按原规则重渲染失败：{exc}"
    except OSError as exc:
        return None, f"源文件读取失败：{exc}"
    return builder.sha256_bytes(html.encode("utf-8")), None


def _hash_current_page(current_root: Path, page_id: str) -> str | None:
    target = (current_root / page_id).with_suffix(".html")
    if not target.is_file():
        return None
    try:
        return builder.hash_file(target)
    except OSError:
        return None


def _load_fragments(fragments_root: Path) -> dict[str, str]:
    fragments: dict[str, str] = {}
    if not fragments_root.is_dir():
        return fragments
    for fp in sorted(fragments_root.glob("*.md")):
        try:
            fragments[fp.name] = builder._read_markdown(fp, "片段", fp.name)
        except builder.BuildError:
            # 读取失败的片段不放入字典：引用它的页面重渲染时会得到明确的失败原因
            continue
    return fragments


def _append_extra_file_notes(
    notes: list[str],
    digest_map: dict[str, str],
    current_root: Path,
    known_ids: set[str],
) -> None:
    if not current_root.is_dir() or not digest_map:
        return
    extras: list[str] = []
    for html_path in sorted(current_root.rglob("*.html")):
        if not html_path.is_file():
            continue
        page_id = html_path.relative_to(current_root).with_suffix("").as_posix()
        if page_id not in known_ids:
            extras.append(page_id)
    if extras:
        notes.append(
            "现存 output 中存在发布摘要之外的 HTML 文件：" + ", ".join(extras)
        )


def _summarize(pages: list[dict[str, Any]]) -> dict[str, int]:
    summary = {
        "total": len(pages),
        "ok": 0,
        "release_mismatch": 0,
        "changed_after_release": 0,
        "missing_after_release": 0,
        "unknown": 0,
    }
    for page in pages:
        flags = page["flags"]
        if RELEASE_MISMATCH in flags:
            summary["release_mismatch"] += 1
        if CHANGED_AFTER_RELEASE in flags:
            summary["changed_after_release"] += 1
        if MISSING_AFTER_RELEASE in flags:
            summary["missing_after_release"] += 1
        if UNKNOWN in flags:
            summary["unknown"] += 1
        if not flags:
            summary["ok"] += 1
    return summary


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))
