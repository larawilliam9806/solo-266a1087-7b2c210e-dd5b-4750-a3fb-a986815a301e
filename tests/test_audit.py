"""产物核查与发布摘要的端到端测试。"""
import hashlib
import io
import json
import threading
import time
import zipfile

import pytest

from app import audit, builder, storage
from app.web import create_app

from tests.test_incremental import (  # 复用既有测试夹具与辅助
    V1,
    conn_of,
    make_zip,
    upload,
    wait_status,
)


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNC_BUILDS", "1")
    application = create_app(data_dir=tmp_path / "data")
    application.config["SYNC_BUILDS"] = True
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def start_audit(client, build_id, token=None):
    data = {}
    if token is not None:
        data["token"] = token
    return client.post(
        f"/admin/builds/{build_id}/audit",
        data=data,
        follow_redirects=True,
    )


def load_report(app, audit_id):
    paths = app.extensions["manual_paths"]
    return json.loads(paths.audit_report(audit_id).read_text(encoding="utf-8"))


def page_map(report):
    return {p["id"]: p for p in report["pages"]}


# --------------------------------------------------------------------------- #
# 发布摘要
# --------------------------------------------------------------------------- #

def test_published_build_writes_digest_for_every_final_html(client, app):
    upload(client, V1)
    paths = app.extensions["manual_paths"]

    assert paths.digest(1).is_file()
    digest = json.loads(paths.digest(1).read_text(encoding="utf-8"))
    assert digest["build_id"] == 1
    assert digest["algorithm"] == "SHA-256"
    ids = {p["id"] for p in digest["pages"]}
    assert ids == {"index", "guide/install"}

    # 摘要逐页等于 output 中现存最终 HTML 的 SHA-256
    for entry in digest["pages"]:
        html = paths.output(1) / "pages" / (entry["id"] + ".html")
        assert entry["sha256"] == hashlib.sha256(html.read_bytes()).hexdigest()


def test_reused_pages_are_also_covered_by_digest(client, app):
    """零改动发布：复用页是本次 output 里的实体副本，摘要按本次产物计算。"""
    upload(client, V1)
    upload(client, dict(V1))
    paths = app.extensions["manual_paths"]

    with conn_of(app)() as conn:
        assert storage.get_build(conn, 2)["reused_count"] == 2
    digest = json.loads(paths.digest(2).read_text(encoding="utf-8"))
    assert len(digest["pages"]) == 2
    for entry in digest["pages"]:
        html = paths.output(2) / "pages" / (entry["id"] + ".html")
        assert entry["sha256"] == hashlib.sha256(html.read_bytes()).hexdigest()
        # 复用页内容与基准版一致
        base = paths.output(1) / "pages" / (entry["id"] + ".html")
        assert base.read_bytes() == html.read_bytes()


def test_digest_write_failure_fails_build_and_keeps_live_version(client, app, monkeypatch):
    upload(client, V1)

    def boom(paths, build_id):
        raise OSError("simulated disk failure")

    monkeypatch.setattr(builder, "write_digest", boom)
    upload(client, dict(V1))

    paths = app.extensions["manual_paths"]
    with conn_of(app)() as conn:
        row = storage.get_build(conn, 2)
        assert row["status"] == "FAILED"
        assert "摘要" in row["error"]
        assert storage.get_published_id(conn) == 1  # 线上版不动
    assert not paths.digest(2).exists()
    # 读者仍拿到线上版
    assert "欢迎阅读手册" in client.get("/view/index").get_data(as_text=True)


# --------------------------------------------------------------------------- #
# 核查：干净基线
# --------------------------------------------------------------------------- #

def test_clean_audit_marks_every_page_ok(client, app):
    upload(client, V1)
    resp = start_audit(client, 1)
    assert resp.status_code == 200

    with conn_of(app)() as conn:
        row = storage.get_audit(conn, 1)
        assert row["status"] == "DONE"
        assert row["build_id"] == 1
    report = load_report(app, 1)
    assert report["digest_present"] is True
    assert report["summary"]["ok"] == 2
    assert all(not p["flags"] for p in report["pages"])
    # 三方 hash 齐全且重渲染 == 摘要 == 现存
    for page in report["pages"]:
        assert page["rerender_hash"] == page["digest_hash"] == page["current_hash"]


def test_audit_page_lists_build_and_audit_history(client, app):
    upload(client, V1)
    start_audit(client, 1)
    detail = client.get("/admin/builds/1").get_data(as_text=True)
    assert "发起核查" in detail and "核查报告" in detail
    report_page = client.get("/admin/audits/1").get_data(as_text=True)
    assert "结论汇总" in report_page and "逐页对照" in report_page


def test_only_published_builds_can_be_audited(client, app):
    upload(client, V1)
    bad = {
        "pages/index.md": "# 首页\n\n<!-- fragment: missing.md -->\n",
        "fragments/footer.md": "x\n",
    }
    upload(client, bad)  # 构建 #2 失败
    resp = start_audit(client, 2)
    assert "只能核查已发布" in resp.get_data(as_text=True)
    with conn_of(app)() as conn:
        assert storage.list_audits_for_build(conn, 2) == []
    assert client.get("/admin/audits/999").status_code == 404


def test_audit_requires_admin_token_when_configured(tmp_path):
    import os
    os.environ["SYNC_BUILDS"] = "1"
    application = create_app(data_dir=tmp_path / "data")
    application.config["SYNC_BUILDS"] = True
    application.config["ADMIN_TOKEN"] = "secret"
    c = application.test_client()
    upload(c, V1, token="secret")

    resp = start_audit(c, 1)
    assert "管理令牌不正确" in resp.get_data(as_text=True)
    resp = start_audit(c, 1, token="secret")
    assert resp.status_code == 200
    with conn_of(application)() as conn:
        assert storage.get_audit(conn, 1)["status"] == "DONE"


# --------------------------------------------------------------------------- #
# 核查：发布后异常
# --------------------------------------------------------------------------- #

def test_audit_detects_post_release_change_and_loss(client, app):
    upload(client, V1)
    paths = app.extensions["manual_paths"]

    index_html = paths.output(1) / "pages/index.html"
    index_html.write_text(
        index_html.read_text(encoding="utf-8") + "<!-- tampered -->",
        encoding="utf-8",
    )
    install_html = paths.output(1) / "pages/guide/install.html"
    install_html.unlink()

    start_audit(client, 1)
    report = load_report(app, 1)
    pages = page_map(report)
    assert audit.CHANGED_AFTER_RELEASE in pages["index"]["flags"]
    assert audit.MISSING_AFTER_RELEASE in pages["guide/install"]["flags"]
    assert pages["guide/install"]["current_hash"] is None
    # 发布侧没有异常：重渲染仍与摘要一致
    assert audit.RELEASE_MISMATCH not in pages["index"]["flags"]
    assert report["summary"]["changed_after_release"] == 1
    assert report["summary"]["missing_after_release"] == 1
    assert report["summary"]["ok"] == 0


def test_audit_detects_release_time_mismatch(client, app):
    """发布时已与源码不符：改动版本快照源码，现存文件与摘要保持发布时原样。"""
    upload(client, V1)
    paths = app.extensions["manual_paths"]

    source = paths.sources(1) / "pages/index.md"
    source.write_text(
        source.read_text(encoding="utf-8").replace("欢迎阅读手册", "欢迎阅读被改过的手册"),
        encoding="utf-8",
    )
    start_audit(client, 1)
    pages = page_map(load_report(app, 1))
    assert pages["index"]["flags"] == [audit.RELEASE_MISMATCH]
    # 现存文件未动，发布后状态正常
    assert pages["index"]["current_hash"] == pages["index"]["digest_hash"]
    assert pages["guide/install"]["flags"] == []


def test_release_time_and_post_release_anomalies_coexist(client, app):
    upload(client, V1)
    paths = app.extensions["manual_paths"]

    source = paths.sources(1) / "pages/index.md"
    source.write_text(
        source.read_text(encoding="utf-8").replace("欢迎阅读手册", "源码侧改动"),
        encoding="utf-8",
    )
    index_html = paths.output(1) / "pages/index.html"
    index_html.write_text(
        index_html.read_text(encoding="utf-8") + "<!-- tampered -->",
        encoding="utf-8",
    )
    start_audit(client, 1)
    flags = page_map(load_report(app, 1))["index"]["flags"]
    assert set(flags) == {
        audit.RELEASE_MISMATCH,
        audit.CHANGED_AFTER_RELEASE,
    }


# --------------------------------------------------------------------------- #
# 核查：旧版本缺摘要 / 缺源码
# --------------------------------------------------------------------------- #

def test_old_version_without_digest_lists_verifiable_and_unknown(client, app):
    upload(client, V1)
    paths = app.extensions["manual_paths"]
    paths.digest(1).unlink()  # 模拟旧版本没有发布摘要

    start_audit(client, 1)
    report = load_report(app, 1)
    assert report["digest_present"] is False
    assert any("没有发布摘要" in note for note in report["notes"])
    pages = page_map(report)
    # 现存文件与源码重渲染一致：可确认的结果，不标异常
    assert pages["index"]["flags"] == []
    assert pages["index"]["rerender_hash"] == pages["index"]["current_hash"]


def test_no_digest_with_tampered_file_is_unknown_with_reason(client, app):
    upload(client, V1)
    paths = app.extensions["manual_paths"]
    paths.digest(1).unlink()
    index_html = paths.output(1) / "pages/index.html"
    index_html.write_text(
        index_html.read_text(encoding="utf-8") + "<!-- tampered -->",
        encoding="utf-8",
    )
    start_audit(client, 1)
    page = page_map(load_report(app, 1))["index"]
    assert audit.UNKNOWN in page["flags"]
    assert any("无法区分" in r for r in page["reasons"])


def test_missing_source_page_is_unknown_but_post_release_check_continues(client, app):
    upload(client, V1)
    paths = app.extensions["manual_paths"]
    # 删掉该版本快照里的一页源码；再删掉对应现存 HTML
    (paths.sources(1) / "pages/guide/install.md").unlink()
    (paths.output(1) / "pages/guide/install.html").unlink()

    start_audit(client, 1)
    pages = page_map(load_report(app, 1))
    install = pages["guide/install"]
    # 发布时状态无法判断（缺源码），但发布后丢失仍可凭摘要确认
    assert audit.UNKNOWN in install["flags"]
    assert audit.MISSING_AFTER_RELEASE in install["flags"]
    assert any("缺少" in r for r in install["reasons"])
    # 其余页面照常给出确定结论
    assert pages["index"]["flags"] == []


def test_audit_fails_cleanly_when_build_dir_missing(client, app):
    upload(client, V1)
    paths = app.extensions["manual_paths"]
    import shutil
    shutil.rmtree(paths.build_dir(1))
    start_audit(client, 1)
    with conn_of(app)() as conn:
        row = storage.get_audit(conn, 1)
        assert row["status"] == "FAILED"
        assert row["error"]
    assert not paths.audit_report(1).exists()


# --------------------------------------------------------------------------- #
# 核查与构建并行互不干扰
# --------------------------------------------------------------------------- #

def test_audit_runs_alongside_concurrent_build_and_publish(tmp_path, monkeypatch):
    """核查进行期间，新构建照常执行并发布；核查只读所选版本目录。"""
    monkeypatch.delenv("SYNC_BUILDS", raising=False)
    app = create_app(data_dir=tmp_path / "data")
    app.config["SYNC_BUILDS"] = False
    paths = app.extensions["manual_paths"]
    client = app.test_client()

    upload(client, V1)
    wait_status(conn_of(app), 1, {"PUBLISHED", "FAILED"})

    release_audit = threading.Event()
    audit_reached = threading.Event()
    original_render = builder.render_page

    def gated_render(page_text, fragments, build_id=None):
        # 只拦截核查线程（audit 模块调用时 build_id 为 None），构建线程不受阻
        if build_id is None:
            audit_reached.set()
            release_audit.wait(timeout=10)
        return original_render(page_text, fragments, build_id)

    # 只给 audit 模块打补丁：构建线程仍走未打补丁的 builder.render_page
    monkeypatch.setattr(audit.builder, "render_page", gated_render)

    t_audit = threading.Thread(target=start_audit, args=(client, 1))
    t_audit.start()
    assert audit_reached.wait(timeout=10)

    # 核查卡在重渲染期间，提交一个新构建：必须能正常完成并发布
    v2 = {
        "pages/index.md": "# 首页\n\n核查期间的新发布。\n\n<!-- fragment: footer.md -->\n",
        "pages/guide/install.md": "# 安装\n\n第一步、第二步。\n",
        "fragments/footer.md": "公共片段：版权所有。\n",
    }
    upload(client, v2)
    wait_status(conn_of(app), 2, {"PUBLISHED", "FAILED"})
    with storage.connect(paths.db_file) as conn:
        assert storage.get_published_id(conn) == 2

    release_audit.set()
    t_audit.join(timeout=15)

    def audit_status():
        with storage.connect(paths.db_file) as conn:
            return storage.get_audit(conn, 1)["status"]

    deadline = time.time() + 10
    while time.time() < deadline and audit_status() in ("PENDING", "RUNNING"):
        time.sleep(0.05)
    assert audit_status() == "DONE"
    report = load_report(app, 1)
    # 核查对象始终是构建 #1 的文件，结论不受 #2 发布影响
    assert report["build_id"] == 1
    assert report["summary"]["ok"] == 2
    # 构建 #1 的目录在核查后仍完整（核查未写该目录）
    assert paths.digest(1).is_file()
    assert (paths.output(1) / "pages/index.html").is_file()
