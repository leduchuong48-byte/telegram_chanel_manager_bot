# Real WebUI 广告净化操作台 V1 Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 为内容运营提供一个可执行真实群组广告扫描闭环的 WebUI 操作台，支持选群、发起真实扫描、展示真实结果，以及人工执行放行 / 拦截 / 确认净化。

**Architecture:** 基于现有 FastAPI + Jinja WebUI 结构扩展 `content_ops` 页面与后端路由，优先复用已有扫描/工具能力，不另起新系统。V1 采用“单页操作台 + 后端真实任务触发 + 结果列表人工处理”的闭环方案，显式展示群组、扫描范围、处理阶段、自动处理与人工处理边界，消除黑盒感。

**Tech Stack:** Python、FastAPI、Jinja2 模板、pytest、现有内容运营路由与工具路由、项目现有前端样式/脚本机制

---

### Task 1: 梳理 V1 页面骨架并加入真实群扫描入口

**Files:**
- Modify: `app/templates/content_ops.html`
- Modify: `app/routers/content_ops.py`
- Test: `tests/routers/test_content_ops_page.py`

**Step 1: Write the failing test**

在 `tests/routers/test_content_ops_page.py` 增加页面结构断言，至少覆盖以下内容：
- 页面包含“真实群扫描”入口文案
- 页面包含群组选择控件占位
- 页面包含扫描范围/批次说明区域
- 页面包含“发起真实扫描”按钮
- 页面包含“自动处理 / 人工确认”边界说明文案

示例测试骨架：

```python
def test_content_ops_page_shows_real_scan_console(client):
    response = client.get("/content-ops")
    html = response.text

    assert response.status_code == 200
    assert "真实群扫描" in html
    assert "选择群组" in html
    assert "扫描范围" in html
    assert "发起真实扫描" in html
    assert "自动处理" in html
    assert "人工确认" in html
```

**Step 2: Run test to verify it fails**

Run: `pytest tests/routers/test_content_ops_page.py::test_content_ops_page_shows_real_scan_console -v`

Expected: FAIL，提示页面未包含新的 V1 操作台文案或路由渲染上下文缺失。

**Step 3: Write minimal implementation**

最小实现要求：
- 在 `app/templates/content_ops.html` 中将当前内容运营页重构为 V1 操作台骨架：
  - 顶部：页面标题、V1 范围说明
  - 第一块：群组选择、批次/范围说明、发起扫描按钮
  - 第二块：任务状态/阶段说明占位
  - 第三块：扫描结果列表占位
  - 第四块：人工确认动作区说明
- 在 `app/routers/content_ops.py` 的页面渲染上下文中加入模板所需基础字段，如：
  - `available_groups`
  - `current_stage_label`
  - `global_model_name`
  - `v1_scope_note`

**Step 4: Run test to verify it passes**

Run: `pytest tests/routers/test_content_ops_page.py::test_content_ops_page_shows_real_scan_console -v`

Expected: PASS

**Step 5: Commit**

```bash
git add app/templates/content_ops.html app/routers/content_ops.py tests/routers/test_content_ops_page.py
git commit -m "feat: add v1 real group scan console shell"
```

---

### Task 2: 更新状态与进度文案，明确群组 / 范围 / 阶段 / 自动与人工边界

**Files:**
- Modify: `app/templates/content_ops.html`
- Modify: `app/routers/content_ops.py`
- Test: `tests/routers/test_content_ops_page.py`

**Step 1: Write the failing test**

增加状态区文案测试，要求页面能明确显示：
- 当前群组
- 当前扫描批次或消息范围
- 当前阶段（如：待启动 / 扫描中 / 待人工确认 / 已完成）
- 自动处理项与需人工处理项说明

示例测试骨架：

```python
def test_content_ops_page_shows_group_range_stage_copy(client):
    response = client.get("/content-ops")
    html = response.text

    assert "当前群组" in html
    assert "当前范围" in html or "当前批次" in html
    assert "当前阶段" in html
    assert "系统自动处理" in html
    assert "需要人工确认" in html
```

**Step 2: Run test to verify it fails**

Run: `pytest tests/routers/test_content_ops_page.py::test_content_ops_page_shows_group_range_stage_copy -v`

Expected: FAIL，提示缺少阶段与范围可视化文案。

**Step 3: Write minimal implementation**

最小实现要求：
- 模板中新增“任务状态卡片”与“处理边界说明卡片”
- 文案必须避免黑盒表达，改为显式表达：
  - 你正在处理哪个群
  - 本次扫描覆盖哪个范围/批次
  - 系统当前处于哪个阶段
  - 哪些由系统自动执行
  - 哪些必须由人工确认
- 在路由渲染上下文提供默认值，避免空页面

**Step 4: Run test to verify it passes**

Run: `pytest tests/routers/test_content_ops_page.py::test_content_ops_page_shows_group_range_stage_copy -v`

Expected: PASS

**Step 5: Commit**

```bash
git add app/templates/content_ops.html app/routers/content_ops.py tests/routers/test_content_ops_page.py
git commit -m "feat: clarify scan status and human review stages in content ops ui"
```

---

### Task 3: 打通 WebUI 发起真实扫描任务的后端 API

**Files:**
- Modify: `app/routers/content_ops.py`
- Modify: `app/routers/tools.py`
- Modify: `app/main.py`
- Test: `tests/routers/test_content_ops_api.py`

**Step 1: Write the failing test**

新增 API 测试，覆盖以下行为：
- WebUI 可通过 POST 接口提交真实扫描请求
- 请求至少包含群组标识与扫描范围/批次参数
- 后端优先复用现有工具能力，不允许只返回 mock/sample 成功
- 返回值包含任务标识、群组、范围、阶段、模型信息

示例测试骨架：

```python
def test_start_real_scan_job_from_webui(client):
    payload = {
        "group_id": "group_001",
        "scan_range": "latest_100"
    }

    response = client.post("/content-ops/api/scan-jobs", json=payload)
    data = response.json()

    assert response.status_code == 200
    assert data["group_id"] == "group_001"
    assert data["scan_range"] == "latest_100"
    assert "job_id" in data
    assert "stage" in data
    assert "model" in data
```

**Step 2: Run test to verify it fails**

Run: `pytest tests/routers/test_content_ops_api.py::test_start_real_scan_job_from_webui -v`

Expected: FAIL，提示路由不存在、参数未处理，或返回结构不符合预期。

**Step 3: Write minimal implementation**

最小实现要求：
- 在 `app/routers/content_ops.py` 新增 WebUI 使用的启动扫描接口，例如：
  - `POST /content-ops/api/scan-jobs`
- 复用 `app/routers/tools.py` 中已有真实扫描能力；如工具函数分散，先提炼轻量调用入口，不新增 V2 式调度系统
- 返回统一结构，至少包括：
  - `job_id`
  - `group_id`
  - `scan_range`
  - `stage`
  - `model`
  - `auto_processed_summary`
  - `pending_human_review_count`
- 在 `app/main.py` 确认新接口已挂载

**Step 4: Run test to verify it passes**

Run: `pytest tests/routers/test_content_ops_api.py::test_start_real_scan_job_from_webui -v`

Expected: PASS

**Step 5: Commit**

```bash
git add app/routers/content_ops.py app/routers/tools.py app/main.py tests/routers/test_content_ops_api.py
git commit -m "feat: wire webui to start real ad scan jobs"
```

---

### Task 4: 渲染真实扫描结果，并支持行级人工动作

**Files:**
- Modify: `app/templates/content_ops.html`
- Modify: `app/routers/content_ops.py`
- Modify: `app/routers/tools.py`
- Test: `tests/routers/test_content_ops_api.py`
- Test: `tests/routers/test_content_ops_page.py`

**Step 1: Write the failing test**

新增两类测试：

1. 结果渲染测试
```python
def test_content_ops_page_renders_scan_result_rows(client):
    response = client.get("/content-ops")
    html = response.text

    assert "扫描结果" in html
    assert "放行" in html
    assert "拦截" in html
    assert "确认净化" in html
```

2. 行级动作 API 测试
```python
def test_content_ops_row_action_allow_block_sanitize_confirm(client):
    response = client.post(
        "/content-ops/api/result-actions",
        json={
            "job_id": "job_001",
            "item_id": "msg_001",
            "action": "allow"
        },
    )
    data = response.json()

    assert response.status_code == 200
    assert data["item_id"] == "msg_001"
    assert data["action"] == "allow"
    assert data["status"] in {"allowed", "blocked", "sanitized_confirmed"}
```

**Step 2: Run test to verify it fails**

Run: `pytest tests/routers/test_content_ops_api.py tests/routers/test_content_ops_page.py -v`

Expected: FAIL，提示结果区域不存在或动作接口缺失。

**Step 3: Write minimal implementation**

最小实现要求：
- `content_ops.html` 中增加结果表格/列表区域，列至少包含：
  - 群组
  - 消息/对象标识
  - 命中原因或标签
  - 当前建议状态
  - 可执行动作
- 行级动作仅保留 V1 范围内的三个按钮：
  - 放行
  - 拦截
  - 确认净化
- `app/routers/content_ops.py` 提供：
  - 获取最近任务结果的接口，或在页面上下文中渲染结果
  - `POST /content-ops/api/result-actions`
- `app/routers/tools.py` 复用或封装现有能力执行真实动作；如真实动作尚需调用已有服务，先做薄封装，不扩展审批流

**Step 4: Run test to verify it passes**

Run: `pytest tests/routers/test_content_ops_api.py tests/routers/test_content_ops_page.py -v`

Expected: PASS

**Step 5: Commit**

```bash
git add app/templates/content_ops.html app/routers/content_ops.py app/routers/tools.py tests/routers/test_content_ops_api.py tests/routers/test_content_ops_page.py
git commit -m "feat: render real scan results with row-level review actions"
```

---

### Task 5: 在 UI 与 API 中明确 V1 全局统一模型策略

**Files:**
- Modify: `app/templates/content_ops.html`
- Modify: `app/routers/content_ops.py`
- Test: `tests/routers/test_content_ops_api.py`
- Test: `tests/routers/test_content_ops_page.py`

**Step 1: Write the failing test**

增加模型策略展示测试，要求：
- 页面能看到“全局统一模型”说明
- API 返回值包含当前共享模型名称或标识
- 文案明确“广告扫描与标签分类当前共享同一模型”

示例测试骨架：

```python
def test_content_ops_page_shows_shared_model_note(client):
    response = client.get("/content-ops")
    html = response.text

    assert "全局统一模型" in html
    assert "广告扫描与标签分类共享同一模型" in html
```

```python
def test_start_real_scan_job_response_includes_shared_model(client):
    response = client.post("/content-ops/api/scan-jobs", json={
        "group_id": "group_001",
        "scan_range": "latest_100"
    })
    data = response.json()

    assert response.status_code == 200
    assert "model" in data
    assert data["model_mode"] == "shared"
```

**Step 2: Run test to verify it fails**

Run: `pytest tests/routers/test_content_ops_api.py tests/routers/test_content_ops_page.py -v`

Expected: FAIL，提示页面或接口未暴露模型策略信息。

**Step 3: Write minimal implementation**

最小实现要求：
- 模板中新增“模型策略说明”区块
- 路由上下文与 API 返回结构中加入：
  - `model`
  - `model_mode: shared`
  - `model_note`
- 文案明确：
  - V1 统一使用一个全局模型
  - 当前不提供按群组或按阶段切换模型
  - 避免用户误解为双模型模式已上线

**Step 4: Run test to verify it passes**

Run: `pytest tests/routers/test_content_ops_api.py tests/routers/test_content_ops_page.py -v`

Expected: PASS

**Step 5: Commit**

```bash
git add app/templates/content_ops.html app/routers/content_ops.py tests/routers/test_content_ops_api.py tests/routers/test_content_ops_page.py
git commit -m "docs: expose shared global model policy in webui and api"
```

---

### Task 6: 更新文档入口，统一 V1 操作台说明

**Files:**
- Modify: `README.md`
- Modify: `WEB_ADMIN_README.md`
- Modify: `docs/plans/2026-04-18-ad-scan-cleanup-center-design.md`
- Modify: `docs/operations/2026-04-18-operations-manual-ad-scan-cleanup-center-v1.md`
- Test: `tests/docs/test_v1_content_ops_docs.py`

**Step 1: Write the failing test**

新增轻量文档测试，至少检查关键文档中存在 V1 统一描述：
- WebUI 面向真实群组操作
- V1 最小闭环能力
- 全局统一模型
- 人工确认动作
- 内容运营文档中心入口引用

示例测试骨架：

```python
from pathlib import Path

def test_docs_cover_v1_real_scan_console_scope():
    files = [
        Path("README.md"),
        Path("WEB_ADMIN_README.md"),
        Path("docs/operations/2026-04-18-operations-manual-ad-scan-cleanup-center-v1.md"),
    ]

    joined = "\n".join(p.read_text(encoding="utf-8") for p in files if p.exists())

    assert "真实群" in joined
    assert "放行" in joined
    assert "拦截" in joined
    assert "确认净化" in joined
    assert "全局统一模型" in joined
```

**Step 2: Run test to verify it fails**

Run: `pytest tests/docs/test_v1_content_ops_docs.py -v`

Expected: FAIL，提示文档未完整覆盖 V1 闭环范围。

**Step 3: Write minimal implementation**

最小实现要求：
- `README.md`：
  - 增加内容运营 WebUI V1 能力概览
  - 链接到运维手册/设计文档/后台说明
- `WEB_ADMIN_README.md`：
  - 增加内容运营操作台入口说明
  - 解释真实扫描、真实结果、人工确认闭环
- `docs/plans/2026-04-18-ad-scan-cleanup-center-design.md`：
  - 补一段“V1 已收敛范围”摘要，避免读者误读为双模式同时交付
- `docs/operations/2026-04-18-operations-manual-ad-scan-cleanup-center-v1.md`：
  - 明确操作步骤：选群 -> 发起扫描 -> 查看结果 -> 放行/拦截/确认净化
  - 强调当前为全局统一模型
- 文档中心引用关系要清楚，避免入口分散

**Step 4: Run test to verify it passes**

Run: `pytest tests/docs/test_v1_content_ops_docs.py -v`

Expected: PASS

**Step 5: Commit**

```bash
git add README.md WEB_ADMIN_README.md docs/plans/2026-04-18-ad-scan-cleanup-center-design.md docs/operations/2026-04-18-operations-manual-ad-scan-cleanup-center-v1.md tests/docs/test_v1_content_ops_docs.py
git commit -m "docs: align v1 webui ad cleanup console documentation"
```

---

### Task 7: 完整验证 V1 闭环并整理交付说明

**Files:**
- Modify: `docs/operations/2026-04-18-operations-manual-ad-scan-cleanup-center-v1.md`
- Test: `tests/routers/test_content_ops_api.py`
- Test: `tests/routers/test_content_ops_page.py`
- Test: `tests/docs/test_v1_content_ops_docs.py`

**Step 1: Write the failing test**

这里不新增业务测试，补一个最小“闭环存在性”测试，确保关键接口和页面都可达：

```python
def test_content_ops_v1_endpoints_exist(client):
    page = client.get("/content-ops")
    assert page.status_code == 200

    scan = client.post("/content-ops/api/scan-jobs", json={
        "group_id": "group_001",
        "scan_range": "latest_100"
    })
    assert scan.status_code == 200

    action = client.post("/content-ops/api/result-actions", json={
        "job_id": "job_001",
        "item_id": "msg_001",
        "action": "block"
    })
    assert action.status_code == 200
```

**Step 2: Run test to verify it fails**

Run: `pytest tests/routers/test_content_ops_api.py::test_content_ops_v1_endpoints_exist -v`

Expected: 若前序任务未完整接通则 FAIL；若已完成，可将本步视为对闭环的新增守护测试。

**Step 3: Write minimal implementation**

最小实现要求：
- 如前序任务已满足，本步主要补齐遗漏字段、错误返回或路由注册问题
- 在运维文档中新增“验证清单”小节，明确：
  - 页面可打开
  - 可选真实群组
  - 可发起真实扫描
  - 可查看真实结果
  - 可执行放行 / 拦截 / 确认净化
  - 页面会展示群组 / 范围 / 阶段 / 模型信息
- 说明部署路径可能不是 git 仓库，提交命令仅作为开发仓库模板

**Step 4: Run test to verify it passes**

Run: `pytest tests/routers/test_content_ops_api.py tests/routers/test_content_ops_page.py tests/docs/test_v1_content_ops_docs.py -v`

Expected: PASS

再运行一次完整相关测试集：

Run: `pytest tests/routers/test_content_ops_api.py tests/routers/test_content_ops_page.py tests/docs/test_v1_content_ops_docs.py -v`

Expected: PASS，全量 V1 WebUI 广告净化闭环相关测试通过。

**Step 5: Commit**

```bash
git add docs/operations/2026-04-18-operations-manual-ad-scan-cleanup-center-v1.md tests/routers/test_content_ops_api.py tests/routers/test_content_ops_page.py tests/docs/test_v1_content_ops_docs.py
git commit -m "test: verify v1 real webui ad cleanup flow end to end"
```

---

### Task 8: 部署前人工核对与提交模板整理

**Files:**
- Modify: `docs/operations/2026-04-18-operations-manual-ad-scan-cleanup-center-v1.md`

**Step 1: Write the failing test**

无需新增自动化测试。本任务是发布前的人工核对与提交模板整理。

**Step 2: Run test to verify it fails**

Run: `pytest tests/routers/test_content_ops_api.py tests/routers/test_content_ops_page.py tests/docs/test_v1_content_ops_docs.py -v`

Expected: PASS；如果失败，先回到对应任务修复，不进入交付。

**Step 3: Write minimal implementation**

在运维文档末尾增加“提交与部署说明”：
- 说明开发环境可使用 git 提交模板
- 说明部署目录可能不是 git 仓库，以下命令仅供源码仓库使用
- 给出建议提交顺序：
  1. 页面骨架与文案
  2. 扫描启动 API
  3. 结果与动作
  4. 模型说明
  5. 文档与验证

**Step 4: Run test to verify it passes**

Run: `pytest tests/routers/test_content_ops_api.py tests/routers/test_content_ops_page.py tests/docs/test_v1_content_ops_docs.py -v`

Expected: PASS

**Step 5: Commit**

```bash
git add docs/operations/2026-04-18-operations-manual-ad-scan-cleanup-center-v1.md
git commit -m "docs: add delivery notes for v1 webui rollout"
```

---

**实施边界提醒（V1 only）**
- 只做真实群组扫描闭环，不扩展双模式并行产品化能力
- 只做单一全局模型展示与使用说明，不做按群/按阶段模型切换
- 只做人工动作：放行 / 拦截 / 确认净化，不做审批流、多级复核、批量策略中心
- 优先复用 `app/routers/tools.py` 与现有扫描能力，不新建复杂任务系统

**提交说明**
- 如果当前部署路径不是 git 仓库，以上 `git add` / `git commit` 命令作为源码仓库实施模板保留
- 实际交付时，以源码仓库中的对应路径执行提交
