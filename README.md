# 增量软件手册发布站

基于 Flask 的软件手册增量发布系统。维护者上传**整版** Markdown 压缩包，系统只重建
发生变化的页面，其余页面复用线上基准版 HTML；构建全程在独立目录进行，成功后原子切换，
失败不影响线上版本。

## 功能与设计约束

| 需求 | 实现方式 |
| --- | --- |
| 维护者网页提交整版 Markdown | `POST /admin` 上传 zip：`pages/**/*.md` + 平铺的 `fragments/*.md` |
| 按文件名引用一层公共片段 | 页面内写 `<!-- fragment: footer.md -->`；只展开一层，片段内禁止再引用 |
| 以提交时线上版为基准 | 构建记录保存 `baseline_id`，即提交时刻的 `published_id` |
| 只渲染新增 / 正文改动 / 片段改动的页面 | 对比每个页面的源文 SHA-256 与引用片段的合并 SHA-256，未变则直接复制基准 HTML |
| 列出本次重建的页面 | 构建详情页 `/admin/builds/<id>` 展示重建清单与复用页数 |
| 读者浏览已发布手册 | `/` 目录页、`/view/<页面 id>` 阅读页 |
| 两次构建并行、各自用提交时源文件 | 提交阶段即把 zip 快照到 `builds/<id>/sources/`，构建只读本目录 |
| 整站构建成功后才切换 | `current` 软链通过 `symlink + rename` 原子替换 |
| 缺片段 / 构建失败继续提供线上版 | 失败构建标记 `FAILED`，`current` 不动 |
| 旧构建晚完成不能覆盖新版 | 发布临界区比较构建 ID，`build_id <= 已发布 ID` 时标记 `DISCARDED` 并丢弃产物 |

### 构建状态

`PENDING → BUILDING → PUBLISHED`；失败为 `FAILED`；晚到的旧构建为 `DISCARDED`。

## 目录结构

```
data/
├── app.db                    # SQLite：构建记录与当前发布版本号
├── current -> builds/2/      # 线上版软链（原子切换）
└── builds/
    └── <id>/
        ├── sources/          # 提交时刻的源文件快照（并行构建互不干扰）
        │   ├── pages/
        │   └── fragments/
        ├── output/pages/     # 整站 HTML（重建 + 复用基准的完整副本）
        └── manifest.json     # 每页 hash、片段引用、标题
```

每个构建的 `output/` 都是**完整站点**：重建页写新 HTML，未变页从基准版复制，
因此切换软链即可整站生效，不依赖其他构建目录。

## 本地运行

```bash
pip install -r requirements.txt
SYNC_BUILDS=0 python -m app.server      # http://localhost:8000
```

## Docker Compose

```bash
docker compose up -d --build
```

数据持久化在命名卷 `manual-data`（挂载到容器 `/data`）。环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DATA_DIR` | `/data` | 数据目录 |
| `BUILD_WORKERS` | `4` | 并行构建线程数 |
| `ADMIN_TOKEN` | 空 | 非空时上传需要令牌（表单字段或 `X-Admin-Token` 头） |
| `SECRET_KEY` | `change-me` | Flask 会话密钥，生产环境务必修改 |

## 上传包格式

```
manual.zip
├── pages/
│   ├── index.md
│   └── guide/
│       ├── install.md
│       └── faq.md
└── fragments/
    └── footer.md          # 必须平铺，不允许 fragments 子目录
```

- 页面支持任意层级子目录；`pages/` 前缀可省略。
- 片段引用语法：`<!-- fragment: footer.md -->`，文件名不含路径分隔符。
- 片段只展开**一层**：片段文件中再出现引用标记会直接判构建失败。
- 引用了不存在的片段 → 构建失败，线上版本继续服务。

## 快速体验

```bash
python examples/make_sample.py v1 /tmp/v1.zip
curl -F "package=@/tmp/v1.zip" http://localhost:8000/admin
python examples/make_sample.py v2 /tmp/v2.zip   # 改一页正文 + 改片段
curl -F "package=@/tmp/v2.zip" http://localhost:8000/admin
# 打开 /admin/builds/2 查看本次重建的页面
```

## 测试

```bash
pip install -r requirements-dev.txt
pytest -q
```

覆盖：首次发布、正文增量、零改动全复用、片段联动、缺片段失败回退、嵌套片段拒绝、
页面删除、zip 路径穿越防护、坏包拒绝、管理令牌、并行构建快照隔离与旧构建丢弃。
