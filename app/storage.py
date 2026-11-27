"""文件布局、SQLite 构建记录、提交快照。

目录布局::

    <data>/
      builds/<id>/
        sources/pages/...        # 提交时刻的源文件快照
        sources/fragments/...
        output/pages/...         # 本构建产出的 HTML（整站）
        manifest.json
      current -> builds/<id>/    # 当前线上版（原子切换）
      app.db

快照在提交（HTTP 请求处理）阶段就写入构建目录，因此两个并行构建
各自只读取自己目录里的源文件，互不影响。
"""
from __future__ import annotations

import io
import json
import re
import sqlite3
import threading
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# <!-- fragment: name.md --> ，文件名只允许单段，禁止路径分隔符
FRAGMENT_RE = re.compile(r"<!--\s*fragment:\s*([^\s/>\\]+?\.md)\s*-->")


class UploadError(Exception):
    """上传包不合法（缺文件、zip 损坏、非法路径等）。"""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Paths:
    root: Path

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        self.builds = self.root / "builds"
        self.audit_reports = self.root / "audit_reports"
        self.db_file = self.root / "app.db"
        self.current_link = self.root / "current"
        self.commit_lock = threading.Lock()

    def build_dir(self, build_id: int) -> Path:
        return self.builds / str(build_id)

    def sources(self, build_id: int) -> Path:
        return self.build_dir(build_id) / "sources"

    def output(self, build_id: int) -> Path:
        return self.build_dir(build_id) / "output"

    def manifest(self, build_id: int) -> Path:
        return self.build_dir(build_id) / "manifest.json"

    def digest(self, build_id: int) -> Path:
        return self.build_dir(build_id) / "digest.json"

    def audit_report(self, audit_id: int) -> Path:
        return self.audit_reports / f"{audit_id}.json"

    def current_dir(self) -> Path | None:
        link = self.current_link
        if link.is_symlink() or link.exists():
            return link.resolve()
        return None


def connect(db_file: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_file, check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def init_db(paths: Paths) -> None:
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.builds.mkdir(parents=True, exist_ok=True)
    paths.audit_reports.mkdir(parents=True, exist_ok=True)
    with connect(paths.db_file) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS builds (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                status TEXT NOT NULL,            -- PENDING/BUILDING/PUBLISHED/FAILED/DISCARDED
                baseline_id INTEGER,
                error TEXT,
                rebuilt_pages TEXT,
                reused_count INTEGER DEFAULT 0,
                page_count INTEGER DEFAULT 0,
                created_at TEXT NOT NULL,
                finished_at TEXT
            );
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                build_id INTEGER NOT NULL,       -- 被核查的已发布构建
                status TEXT NOT NULL,            -- PENDING/RUNNING/DONE/FAILED
                error TEXT,
                summary TEXT,                    -- 统计摘要 JSON
                created_at TEXT NOT NULL,
                finished_at TEXT
            );
            """
        )
        _sync_published_from_disk(conn, paths)


def _sync_published_from_disk(conn: sqlite3.Connection, paths: Paths) -> None:
    """数据卷已存在但数据库是新的（或重建）时，从 current 软链恢复线上版本号。"""
    row = conn.execute("SELECT value FROM meta WHERE key='published_id'").fetchone()
    if row is not None:
        return
    cur = paths.current_dir()
    if cur is None:
        return
    try:
        manifest = json.loads((cur / "manifest.json").read_text(encoding="utf-8"))
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('published_id', ?)",
            (str(manifest["build_id"]),),
        )
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        pass


# --------------------------------------------------------------------------- #
# 构建记录
# --------------------------------------------------------------------------- #

def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def get_published_id(conn: sqlite3.Connection) -> int | None:
    value = get_meta(conn, "published_id")
    return int(value) if value is not None else None


def insert_build(conn: sqlite3.Connection, baseline_id: int | None) -> int:
    cur = conn.execute(
        "INSERT INTO builds(status, baseline_id, created_at) VALUES('PENDING', ?, ?)",
        (baseline_id, now_iso()),
    )
    return int(cur.lastrowid)


def set_building(conn: sqlite3.Connection, build_id: int) -> None:
    conn.execute(
        "UPDATE builds SET status='BUILDING' WHERE id=?", (build_id,)
    )


def finish_build(
    conn: sqlite3.Connection,
    build_id: int,
    status: str,
    *,
    error: str | None = None,
    rebuilt_pages: list[str] | None = None,
    reused_count: int = 0,
    page_count: int = 0,
) -> None:
    conn.execute(
        """
        UPDATE builds
           SET status=?, error=?, rebuilt_pages=?, reused_count=?,
               page_count=?, finished_at=?
         WHERE id=?
        """,
        (
            status,
            error,
            json.dumps(rebuilt_pages or [], ensure_ascii=False),
            reused_count,
            page_count,
            now_iso(),
            build_id,
        ),
    )


def get_build(conn: sqlite3.Connection, build_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM builds WHERE id=?", (build_id,)).fetchone()


def list_builds(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM builds ORDER BY id DESC"))


# --------------------------------------------------------------------------- #
# 提交：写快照 + 建构建记录
# --------------------------------------------------------------------------- #

def accept_submission(paths: Paths, conn: sqlite3.Connection, raw: bytes) -> int:
    """校验 zip 并把源文件快照到新构建目录，返回构建 ID。

    失败时清理半成品并抛出 UploadError，线上版本不受任何影响。
    """
    if not raw:
        raise UploadError("上传内容为空")
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise UploadError("不是有效的 zip 文件") from exc

    baseline_id = get_published_id(conn)
    build_id = insert_build(conn, baseline_id)
    base = paths.sources(build_id)
    try:
        _extract_snapshot(zf, base)
    except UploadError:
        conn.execute("DELETE FROM builds WHERE id=?", (build_id,))
        _rmtree(base.parent)
        raise
    return build_id


def _extract_snapshot(zf: zipfile.ZipFile, dest: Path) -> None:
    seen_pages: set[Path] = set()
    seen_fragments: set[str] = set()
    page_count = 0
    for info in zf.infolist():
        if info.is_dir():
            continue
        name = info.filename.replace("\\", "/")
        if not name.lower().endswith(".md"):
            continue  # 只接受 Markdown，其余条目忽略
        parts = [p for p in name.split("/") if p not in ("", ".")]
        if ".." in parts:
            raise UploadError(f"非法路径（包含 ..）: {info.filename}")
        if parts[0] == "fragments":
            if len(parts) != 2:
                raise UploadError(
                    f"片段必须平铺在 fragments/ 下且只允许一层: {info.filename}"
                )
            fragment_name = parts[1]
            if fragment_name in seen_fragments:
                raise UploadError(f"片段重名: {fragment_name}")
            seen_fragments.add(fragment_name)
            target = dest.joinpath(*parts)
        else:
            # pages/ 前缀可选；非 fragments 目录下的一律视为页面
            if parts and parts[0] == "pages":
                rel_parts = parts[1:]
            else:
                rel_parts = parts
            if not rel_parts:
                raise UploadError(f"非法页面路径: {info.filename}")
            target = dest / "pages" / Path(*rel_parts)
            if target in seen_pages:
                raise UploadError(f"页面重名: {'/'.join(rel_parts)}")
            seen_pages.add(target)
            page_count += 1
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(zf.read(info))
    if page_count == 0:
        raise UploadError("包内没有任何手册页面（pages/**/*.md）")


def _rmtree(path: Path) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)


# --------------------------------------------------------------------------- #
# 线上版本读取
# --------------------------------------------------------------------------- #

def load_manifest(build_dir: Path) -> dict[str, Any]:
    return json.loads((build_dir / "manifest.json").read_text(encoding="utf-8"))


def load_digest(paths: Paths, build_id: int) -> dict[str, Any] | None:
    """读取发布摘要；旧版构建没有摘要文件时返回 None。"""
    path = paths.digest(build_id)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# 产物核查记录
# --------------------------------------------------------------------------- #

def insert_audit(conn: sqlite3.Connection, build_id: int) -> int:
    cur = conn.execute(
        "INSERT INTO audits(build_id, status, created_at) VALUES(?, 'PENDING', ?)",
        (build_id, now_iso()),
    )
    return int(cur.lastrowid)


def set_audit_running(conn: sqlite3.Connection, audit_id: int) -> None:
    conn.execute("UPDATE audits SET status='RUNNING' WHERE id=?", (audit_id,))


def finish_audit(
    conn: sqlite3.Connection,
    audit_id: int,
    status: str,
    *,
    error: str | None = None,
    summary: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        """
        UPDATE audits
           SET status=?, error=?, summary=?, finished_at=?
         WHERE id=?
        """,
        (
            status,
            error,
            json.dumps(summary or {}, ensure_ascii=False),
            now_iso(),
            audit_id,
        ),
    )


def get_audit(conn: sqlite3.Connection, audit_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM audits WHERE id=?", (audit_id,)).fetchone()


def list_audits_for_build(conn: sqlite3.Connection, build_id: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM audits WHERE build_id=? ORDER BY id DESC", (build_id,)
        )
    )
