"""端到端测试：用 Flask 测试客户端 + 临时数据目录。"""
import io
import threading
import time
import zipfile

import pytest

from app.web import create_app


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #

def make_zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


def upload(client, files: dict[str, str], token: str | None = None):
    data = {"package": (io.BytesIO(make_zip(files)), "manual.zip")}
    if token is not None:
        data["token"] = token
    return client.post("/admin", data=data, content_type="multipart/form-data",
                       follow_redirects=True)


def wait_status(conn_caller, build_id, expected, timeout=10):
    """轮询构建状态直到进入 expected 集合。"""
    deadline = time.time() + timeout
    from app import storage
    while time.time() < deadline:
        with conn_caller() as conn:
            row = storage.get_build(conn, build_id)
            if row["status"] in expected:
                return row["status"]
        time.sleep(0.02)
    raise AssertionError(f"build {build_id} did not reach {expected}")


FOOTER = "公共片段：版权所有。"
V1 = {
    "pages/index.md": "# 首页\n\n欢迎阅读手册。\n\n<!-- fragment: footer.md -->\n",
    "pages/guide/install.md": "# 安装\n\n第一步、第二步。\n",
    "fragments/footer.md": FOOTER,
}


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNC_BUILDS", "1")
    application = create_app(data_dir=tmp_path / "data")
    application.config["SYNC_BUILDS"] = True
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def conn_of(app):
    from app import storage
    paths = app.extensions["manual_paths"]
    return lambda: storage.connect(paths.db_file)


# --------------------------------------------------------------------------- #
# 测试
# --------------------------------------------------------------------------- #

def test_first_publish_renders_all_pages_and_expands_fragment(client, app):
    resp = upload(client, V1)
    assert resp.status_code == 200

    home = client.get("/").get_data(as_text=True)
    assert "首页" in home and "安装" in home

    page = client.get("/view/index").get_data(as_text=True)
    assert "欢迎阅读手册" in page
    assert "版权所有" in page  # 片段被展开
    assert "<!-- fragment:" not in page  # 标记已被替换

    body = client.get("/healthz").get_json()
    assert body["published_build"] == 1


def test_incremental_only_changed_page_is_rebuilt(client, app):
    upload(client, V1)
    v2 = {
        "pages/index.md": "# 首页\n\n欢迎阅读新版手册。\n\n<!-- fragment: footer.md -->\n",
        "pages/guide/install.md": "# 安装\n\n第一步、第二步。\n",  # 原样
        "fragments/footer.md": FOOTER,  # 片段原样
    }
    upload(client, v2)

    from app import storage
    with conn_of(app)() as conn:
        row = storage.get_build(conn, 2)
        assert row["status"] == "PUBLISHED"
        rebuilt = storage.get_build(conn, 2)
        import json
        assert json.loads(rebuilt["rebuilt_pages"]) == ["index"]
        assert row["reused_count"] == 1
        assert row["baseline_id"] == 1


def test_unchanged_build_reuses_everything(client, app):
    upload(client, V1)
    upload(client, dict(V1))
    from app import storage
    import json
    with conn_of(app)() as conn:
        row = storage.get_build(conn, 2)
        assert row["status"] == "PUBLISHED"
        assert json.loads(row["rebuilt_pages"]) == []
        assert row["reused_count"] == 2


def test_fragment_change_rebuilds_referencing_pages_only(client, app):
    upload(client, V1)
    v2 = dict(V1)
    v2["fragments/footer.md"] = "公共片段：版权所有，2026 修订。"
    upload(client, v2)
    from app import storage
    import json
    with conn_of(app)() as conn:
        row = storage.get_build(conn, 2)
        assert json.loads(row["rebuilt_pages"]) == ["index"]  # install 不引用片段
        assert row["reused_count"] == 1
    page = client.get("/view/index").get_data(as_text=True)
    assert "2026 修订" in page


def test_missing_fragment_fails_and_keeps_live_version(client, app):
    upload(client, V1)
    bad = {
        "pages/index.md": "# 首页\n\n<!-- fragment: missing.md -->\n",
        "pages/guide/install.md": "# 安装\n\n第一步、第二步。\n",
        "fragments/footer.md": FOOTER,
    }
    resp = upload(client, bad)
    assert "缺少引用的公共片段" in resp.get_data(as_text=True)

    from app import storage
    with conn_of(app)() as conn:
        assert storage.get_build(conn, 2)["status"] == "FAILED"
        assert storage.get_published_id(conn) == 1  # 线上版不动
    # 读者仍拿到旧版内容
    assert "欢迎阅读手册" in client.get("/view/index").get_data(as_text=True)


def test_nested_fragment_is_rejected(client, app):
    nested = {
        "pages/index.md": "# 首页\n\n<!-- fragment: a.md -->\n",
        "fragments/a.md": "外层\n<!-- fragment: b.md -->\n",
        "fragments/b.md": "内层\n",
    }
    resp = upload(client, nested)
    assert "嵌套引用" in resp.get_data(as_text=True)
    assert client.get("/").status_code == 200  # 没有线上版时首页给占位，不报 500


def test_removed_page_disappears_after_publish(client, app):
    upload(client, V1)
    v2 = {
        "pages/index.md": V1["pages/index.md"],
        "fragments/footer.md": FOOTER,
        # guide/install 被删除
    }
    upload(client, v2)
    assert client.get("/view/guide/install").status_code == 404
    assert client.get("/view/index").status_code == 200


def test_zip_path_traversal_is_rejected(client, app):
    upload(client, V1)
    evil = make_zip({"../evil.md": "# x\n", "pages/a.md": "# A\n"})
    resp = client.post(
        "/admin",
        data={"package": (io.BytesIO(evil), "evil.zip")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "非法路径" in resp.get_data(as_text=True)
    from app import storage
    with conn_of(app)() as conn:
        # 失败的提交不产生构建记录，线上版仍是 #1
        assert storage.get_published_id(conn) == 1
        assert storage.list_builds(conn)[0]["id"] == 1


def test_bad_zip_and_empty_package_are_rejected(client, app):
    resp = client.post(
        "/admin",
        data={"package": (io.BytesIO(b"not a zip"), "x.zip")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "zip" in resp.get_data(as_text=True)

    resp = client.post(
        "/admin",
        data={"package": (io.BytesIO(make_zip({"fragments/only.md": "# x"})), "x.zip")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert "没有任何手册页面" in resp.get_data(as_text=True)


def test_admin_token_is_enforced_when_configured(tmp_path):
    import os
    os.environ["SYNC_BUILDS"] = "1"
    application = create_app(data_dir=tmp_path / "data")
    application.config["SYNC_BUILDS"] = True
    application.config["ADMIN_TOKEN"] = "secret"
    c = application.test_client()

    resp = upload(c, V1)
    assert "管理令牌不正确" in resp.get_data(as_text=True)
    resp = upload(c, V1, token="secret")
    assert resp.status_code == 200
    assert c.get("/healthz").get_json()["published_build"] == 1


def test_parallel_builds_use_independent_snapshots_and_stale_is_discarded(
    tmp_path, monkeypatch
):
    """两个构建并行：各自读提交时快照；先发布的新版本不被晚完成的旧构建覆盖。"""
    import os
    monkeypatch.delenv("SYNC_BUILDS", raising=False)
    app = create_app(data_dir=tmp_path / "data")
    app.config["SYNC_BUILDS"] = False
    paths = app.extensions["manual_paths"]
    client = app.test_client()
    from app import storage, builder

    # 先发布 #1 作为基准（异步线程，需等待完成）
    upload(client, V1)
    wait_status(conn_of(app), 1, {"PUBLISHED", "FAILED"})
    with storage.connect(paths.db_file) as conn:
        assert storage.get_published_id(conn) == 1

    # 构建 #2 在渲染阶段阻塞；#3 不受影响，先完成发布
    release_old = threading.Event()
    old_reached_render = threading.Event()
    original_render = builder.render_page

    def gated_render(page_text, fragments, build_id=None):
        if build_id == 2:
            old_reached_render.set()
            release_old.wait(timeout=10)
        return original_render(page_text, fragments, build_id)

    monkeypatch.setattr(builder, "render_page", gated_render)

    # 与线上有一处差异，确保 #2 会真正调用 render_page 并在阻塞点等待
    v_old = {
        "pages/index.md": "# 首页\n\n旧提交的改动。\n<!-- fragment: footer.md -->\n",
        "pages/guide/install.md": "# 安装\n\n第一步、第二步。\n",
        "fragments/footer.md": FOOTER,
    }
    v_new = {
        "pages/index.md": "# 首页\n\n并行提交的新内容。\n<!-- fragment: footer.md -->\n",
        "pages/guide/install.md": "# 安装\n\n第一步、第二步。\n",
        "fragments/footer.md": FOOTER,
    }

    t_old = threading.Thread(target=upload, args=(client, v_old))
    t_old.start()

    # 等 #2 真正进入被阻塞的渲染阶段，再提交 #3
    assert old_reached_render.wait(timeout=10)

    t_new = threading.Thread(target=upload, args=(client, v_new))
    t_new.start()
    t_new.join(timeout=15)
    wait_status(conn_of(app), 3, {"PUBLISHED", "FAILED"})

    with storage.connect(paths.db_file) as conn:
        assert storage.get_published_id(conn) == 3

    # #3 已发布后再放行 #2 —— 它必须被丢弃，不能覆盖 #3
    release_old.set()
    t_old.join(timeout=15)
    wait_status(conn_of(app), 2, {"DISCARDED", "FAILED", "PUBLISHED"})

    with storage.connect(paths.db_file) as conn:
        rows = {r["id"]: r for r in storage.list_builds(conn)}
        assert rows[2]["status"] == "DISCARDED"
        assert rows[3]["status"] == "PUBLISHED"
        assert storage.get_published_id(conn) == 3

    # 两个构建的源快照相互独立：#2 的目录里是旧提交，#3 是新内容
    old_index = (paths.sources(2) / "pages/index.md").read_text(encoding="utf-8")
    new_index = (paths.sources(3) / "pages/index.md").read_text(encoding="utf-8")
    assert "旧提交的改动" in old_index
    assert "并行提交的新内容" in new_index

    page = client.get("/view/index").get_data(as_text=True)
    assert "并行提交的新内容" in page
