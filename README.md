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
| 每次发布留存逐页最终 HTML 的 SHA-256 | 原子切换前写 `digest.json`；复用页也是本次 output 的实体副本，一并按本次产物计算 |
| 摘要记录失败不影响线上 | 摘要写在换链之前，失败则构建标记 `FAILED`，`current` 保持指向旧版 |
| 已发布版本的产物核查 | 构建详情页发起：用该版快照的 Markdown 与公共片段按原规则重渲染，逐页三方对照 |
| 核查不阻塞构建/发布 | 独立审计线程池，只读所选版本目录，报告写到 `audit_reports/` |

### 构建状态

`PENDING → BUILDING → PUBLISHED`；失败为 `FAILED`；晚到的旧构建为 `DISCARDED`。

## 产物核查

手册正文出现异常时，维护者需要回答两个问题：**发布当时**产物是否已与源码不符，
以及**上线之后**文件有没有被动过或丢失。在构建详情页
（`/admin/builds/<id>`）对任一 `PUBLISHED` 版本发起核查即可。

核查流程（只读取所选版本构建目录内的文件，全程不写该目录、不触碰 `current`）：

1. 用该版本 `sources/` 里快照的 Markdown 与公共片段，按构建时的原规则
   （一层片段展开、相同 Markdown 渲染管线）逐页重新渲染并计算 SHA-256；
2. 与发布时写入的 `digest.json`（每页最终 HTML 的 SHA-256）对照；
3. 与该版本 `output/pages/` 下的现存文件对照。

逐页结论（同一页可同时带两类异常）：

| 标记 | 含义 | 判定方式 |
| --- | --- | --- |
| `RELEASE_MISMATCH` | 发布时已与源码不符 | 重渲染 hash ≠ 发布摘要 hash |
| `CHANGED_AFTER_RELEASE` | 发布后文件变动 | 现存文件 hash ≠ 发布摘要 hash |
| `MISSING_AFTER_RELEASE` | 发布后文件丢失 | 摘要有该页，现存 output 已无文件 |
| `UNKNOWN` | 无法判断 | 原因逐页列出，见下 |

旧版本与缺源码的兜底策略——只报告仍能确认的结果，并写明无法判断的原因：

- 旧版本没有 `digest.json`：无法按摘要区分“发布时不符”与“发布后变动”，
  仅对照现存文件与源码重渲染结果；两者一致属于可确认的一致，
  不一致或文件丢失则标 `UNKNOWN` 并注明无法区分原因；
- 个别页面缺源码或重渲染失败：发布时状态标 `UNKNOWN`（附原因），
  但只要摘要还在，发布后变动/丢失仍可独立确认；
- 现存 output 出现摘要之外的 HTML 文件时，在报告说明区列出。

核查在独立的审计线程池中运行，与构建线程池分离；核查期间新构建照常执行和发布，
两者互不阻塞。报告保存在 `data/audit_reports/<audit_id>.json`，
核查记录写入 SQLite `audits` 表，页面入口为 `/admin/audits/<id>`。

## 目录结构

```
data/
├── app.db                    # SQLite：构建记录、核查记录与当前发布版本号
├── current -> builds/2/      # 线上版软链（原子切换）
├── audit_reports/
│   └── <audit_id>.json       # 核查报告（三方 hash、异常标记、无法判断原因）
└── builds/
    └── <id>/
        ├── sources/          # 提交时刻的源文件快照（并行构建互不干扰）
        │   ├── pages/
        │   └── fragments/
        ├── output/pages/     # 整站 HTML（重建 + 复用基准的完整副本）
        ├── manifest.json     # 每页源文 hash、片段引用、标题
        └── digest.json       # 发布前留存：每页最终 HTML 的 SHA-256
```

每个构建的 `output/` 都是**完整站点**：重建页写新 HTML，未变页从基准版复制，
因此切换软链即可整站生效，不依赖其他构建目录。`digest.json` 在原子切换
`current` 之前写入；写入失败则本次发布失败，线上版本继续服务。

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
# 打开 /admin/builds/2 查看本次重建的页面，并可直接发起产物核查
```

## 测试

```bash
pip install -r requirements-dev.txt
pytest -q
```

覆盖：首次发布、正文增量、零改动全复用、片段联动、缺片段失败回退、嵌套片段拒绝、
页面删除、zip 路径穿越防护、坏包拒绝、管理令牌、并行构建快照隔离与旧构建丢弃；
发布摘要（含复用页、摘要失败回退）、产物核查（干净基线、发布时不符、发布后变动/丢失、
两类异常并存、旧版无摘要、缺源码无法判断、核查与构建并行互不干扰）。
