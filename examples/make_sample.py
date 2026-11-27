#!/usr/bin/env python3
"""生成示例手册 zip 包，用于快速体验。

用法:
    python examples/make_sample.py v1 /tmp/manual-v1.zip
    python examples/make_sample.py v2 /tmp/manual-v2.zip   # 改动一页 + 片段
"""
import io
import sys
import zipfile

FOOTER = {
    "v1": "公共页脚片段 v1：本手册由增量发布系统驱动。",
    "v2": "公共页脚片段 v2：片段更新后，引用它的页面都会重建。",
}

INSTALL = {
    "v1": "# 安装指南\n\n## 环境要求\n\n- Python 3.12\n- Docker（可选）\n\n<!-- fragment: footer.md -->\n",
    "v2": "# 安装指南\n\n## 环境要求\n\n- Python 3.12+\n- Docker（可选）\n\n```bash\npip install -r requirements.txt\n```\n\n<!-- fragment: footer.md -->\n",
}

PAGES = {
    "pages/index.md": (
        "# 产品简介\n\n这是一份持续发布的软件手册。\n\n<!-- fragment: footer.md -->\n"
    ),
    "pages/guide/install.md": INSTALL,
    "pages/guide/faq.md": (
        "# 常见问题\n\n## 构建失败会怎样？\n\n线上版本继续提供，不会被半成品覆盖。\n"
    ),
}


def main(version: str, out_path: str) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in PAGES.items():
            text = content[version] if isinstance(content, dict) else content
            zf.writestr(name, text)
        zf.writestr("fragments/footer.md", FOOTER[version])
    with open(out_path, "wb") as f:
        f.write(buf.getvalue())
    print(f"wrote {out_path} ({version})")


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("v1", "v2"):
        print(__doc__)
        sys.exit(1)
    main(sys.argv[1], sys.argv[2])
