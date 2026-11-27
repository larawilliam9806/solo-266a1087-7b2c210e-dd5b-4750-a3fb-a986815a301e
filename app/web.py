"""Flask 应用工厂与路由。"""
from __future__ import annotations

import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from . import audit, builder, storage
from .storage import Paths, UploadError


def create_app(data_dir: str | os.PathLike[str] | None = None) -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "change-me")
    # 设置 SYNC_BUILDS=1 时在请求线程内同步构建，便于测试
    app.config["SYNC_BUILDS"] = os.environ.get("SYNC_BUILDS", "") == "1"
    app.config["ADMIN_TOKEN"] = os.environ.get("ADMIN_TOKEN", "")
    paths = Paths(data_dir or os.environ.get("DATA_DIR", "./data"))
    storage.init_db(paths)
    app.extensions["manual_paths"] = paths
    app.jinja_env.filters["from_json"] = json.loads
    app.jinja_env.filters["short_hash"] = (
        lambda h: (h[:12] + "…") if h else "—"
    )
    executor = ThreadPoolExecutor(
        max_workers=int(os.environ.get("BUILD_WORKERS", "4")),
        thread_name_prefix="build",
    )
    app.extensions["manual_executor"] = executor
    # 核查线程池与构建线程池分离：核查不阻塞新构建，构建也不阻塞核查
    audit_executor = ThreadPoolExecutor(
        max_workers=2, thread_name_prefix="audit"
    )
    app.extensions["manual_audit_executor"] = audit_executor

    def db() -> sqlite3.Connection:
        return storage.connect(paths.db_file)

    def submit_build(build_id: int, conn: sqlite3.Connection | None = None) -> None:
        """启动构建。

        同步模式：复用调用方连接（调用方负责关闭）。
        异步模式：后台任务自建独立连接，避免与请求连接争 SQLite 写锁。
        """
        if app.config["SYNC_BUILDS"]:
            builder.run_build(paths, conn, build_id)
            return

        def job() -> None:
            c = storage.connect(paths.db_file)
            try:
                builder.run_build(paths, c, build_id)
            finally:
                c.close()

        executor.submit(job)

    def submit_audit(audit_id: int, target_build_id: int) -> None:
        """启动产物核查。

        核查只读取所选版本目录的文件，与构建/发布互不阻塞；
        同步模式（SYNC_BUILDS=1）下在请求线程内执行，便于测试。
        """
        if app.config["SYNC_BUILDS"]:
            c = db()
            try:
                audit.run_audit(paths, c, audit_id, target_build_id)
            finally:
                c.close()
            return

        def job() -> None:
            c = storage.connect(paths.db_file)
            try:
                audit.run_audit(paths, c, audit_id, target_build_id)
            finally:
                c.close()

        audit_executor.submit(job)

    def current_manifest() -> dict | None:
        cur = paths.current_dir()
        if cur is None:
            return None
        try:
            return storage.load_manifest(cur)
        except (FileNotFoundError, json.JSONDecodeError):
            return None

    # ---------------- 读者：浏览已发布手册 ---------------- #

    @app.get("/")
    def index():
        manifest = current_manifest()
        return render_template("index.html", manifest=manifest)

    @app.get("/view/<path:page_id>")
    def view_page(page_id: str):
        cur = paths.current_dir()
        if cur is None:
            abort(404)
        pages_root = (cur / "output" / "pages").resolve()
        html_path = (cur / "output" / "pages" / page_id).with_suffix(".html")
        try:
            html_path.resolve().relative_to(pages_root)
        except ValueError:
            abort(404)
        if not html_path.is_file():
            abort(404)
        try:
            manifest = storage.load_manifest(cur)
        except (FileNotFoundError, json.JSONDecodeError):
            abort(404)
        info = next((p for p in manifest["pages"] if p["id"] == page_id), None)
        title = info["title"] if info else page_id
        return render_template(
            "page.html",
            html=html_path.read_text(encoding="utf-8"),
            title=title,
            manifest=manifest,
            page_id=page_id,
        )

    @app.get("/healthz")
    def healthz():
        conn = db()
        try:
            published = storage.get_published_id(conn)
        finally:
            conn.close()
        return {"status": "ok", "published_build": published}

    # ---------------- 维护者：提交与构建 ---------------- #

    def require_admin() -> bool:
        token = app.config["ADMIN_TOKEN"]
        if not token:
            return True
        return request.headers.get("X-Admin-Token") == token or request.form.get(
            "token"
        ) == token

    @app.route("/admin", methods=["GET", "POST"])
    def admin():
        if request.method == "POST":
            if not require_admin():
                flash("管理令牌不正确", "error")
                return redirect(url_for("admin"))
            file = request.files.get("package")
            if file is None:
                flash("请选择整版 zip 包", "error")
                return redirect(url_for("admin"))
            raw = file.read()
            conn = db()
            try:
                try:
                    build_id = storage.accept_submission(paths, conn, raw)
                    conn.commit()  # 快照记录落盘并释放写事务
                except UploadError as exc:
                    conn.rollback()
                    flash(f"提交被拒绝：{exc}", "error")
                    return redirect(url_for("admin"))
                if not app.config["SYNC_BUILDS"]:
                    # 先关闭请求连接，再让后台任务以独立连接构建
                    conn.close()
                submit_build(build_id, conn=conn)
            finally:
                conn.close()  # 同步模式在此关闭；重复关闭会被 sqlite3 忽略
            flash(f"已接收，构建 #{build_id} 已开始", "ok")
            return redirect(url_for("build_detail", build_id=build_id))

        conn = db()
        try:
            builds = storage.list_builds(conn)
            published = storage.get_published_id(conn)
        finally:
            conn.close()
        return render_template("admin.html", builds=builds, published=published)

    @app.get("/admin/builds/<int:build_id>")
    def build_detail(build_id: int):
        conn = db()
        try:
            row = storage.get_build(conn, build_id)
            if row is None:
                abort(404)
            rebuilt = json.loads(row["rebuilt_pages"] or "[]")
            published = storage.get_published_id(conn)
            audits = storage.list_audits_for_build(conn, build_id)
        finally:
            conn.close()
        return render_template(
            "build_detail.html",
            row=row,
            rebuilt=rebuilt,
            published=published,
            audits=audits,
        )

    @app.post("/admin/builds/<int:build_id>/audit")
    def start_audit(build_id: int):
        if not require_admin():
            flash("管理令牌不正确", "error")
            return redirect(url_for("admin"))
        conn = db()
        try:
            row = storage.get_build(conn, build_id)
            if row is None:
                abort(404)
            if row["status"] != "PUBLISHED":
                flash("只能核查已发布（PUBLISHED）的构建版本", "error")
                return redirect(url_for("build_detail", build_id=build_id))
            audit_id = storage.insert_audit(conn, build_id)
            conn.commit()
        finally:
            conn.close()
        submit_audit(audit_id, build_id)
        flash(f"已启动构建 #{build_id} 的产物核查（核查任务 #{audit_id}）", "ok")
        return redirect(url_for("audit_detail", audit_id=audit_id))

    @app.get("/admin/audits/<int:audit_id>")
    def audit_detail(audit_id: int):
        conn = db()
        try:
            row = storage.get_audit(conn, audit_id)
            if row is None:
                abort(404)
            build_row = storage.get_build(conn, row["build_id"])
            summary = json.loads(row["summary"] or "{}")
        finally:
            conn.close()
        report = None
        report_path = paths.audit_report(audit_id)
        if row["status"] == "DONE" and report_path.is_file():
            report = json.loads(report_path.read_text(encoding="utf-8"))
        return render_template(
            "audit_detail.html",
            row=row,
            build_row=build_row,
            summary=summary,
            report=report,
            flag_labels=audit.FLAG_LABELS,
        )

    @app.errorhandler(404)
    def not_found(_err):
        return render_template("404.html"), 404

    return app
