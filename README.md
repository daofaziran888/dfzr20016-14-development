# 客服意图自动分拣台

客服人员将用户咨询文本输入分拣台，系统基于本地规则匹配和文本相似度计算自动预测意图分类，低置信度转人工复核，复核结果回流参与下一次匹配优化。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 咨询登记 | `inquiry` | 咨询记录 | 用户编号、咨询内容、咨询渠道 |
| 意图预测 | `intent_predict` | 预测结果 | 原始咨询、预测分类、置信度分数 |
| 人工复核 | `human_review` | 复核记录 | 原预测分类、人工判定、修正原因 |
| 意图分类 | `category` | 意图类别 | 类别名称、关键词集、优先级 |
| 关键词库 | `keyword_lib` | 关键词 | 关键词、所属类别、匹配权重 |
| 相似案例 | `similar_case` | 历史案例 | 参考咨询、参考分类、相似度分值 |
| 用户反馈 | `feedback` | 反馈记录 | 关联咨询、反馈类型、反馈日期 |
| 转接路由 | `routing` | 路由规则 | 意图类别、目标坐席、转接条件 |
| 模型统计 | `model_stats` | 统计指标 | 统计日期、总预测量、准确率 |
| 批量导入 | `batch_load` | 导入批次 | 数据来源、导入数量、导入日期 |
| 坐席管理 | `agent` | 坐席信息 | 坐席姓名、技能组、在线状态 |
| 升级报送 | `escalation` | 升级记录 | 咨询编号、升级原因、当前处理 |
| 应答模板 | `template_reply` | 话术模板 | 模板名称、适用类别、话术内容 |
| 响应时效 | `sla` | 时效记录 | 咨询编号、首次响应、解决时长 |
| 质检抽样 | `quality` | 质检记录 | 被检咨询、质检标准、抽检评分 |
| 知识条目 | `knowledge` | 知识库 | 条目标题、所属分类、内容摘要 |
| 标注工具 | `label_tool` | 标注数据 | 原始文本、标注类别、标注人员 |
| 阈值配置 | `threshold` | 配置参数 | 参数名称、当前阈值、生效时间 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 工作台使用

分类器在本机用带标签的反馈样本构建 TF-IDF 向量，按余弦相似度寻找邻近样本。样本不足或类别分数接近时转人工复核，复核记录会进入后续预测。无需模型密钥。

浏览器打开前端根路径会自动跳到分拣台首页 `/desk/index.html`（`frontend/public/desk/`），它直接使用 `/api/triage/*` 与独立的 `runtime/triage.sqlite3`。

### 撤销复核凭据

客服在分拣台首页把主题点错后，可以撤销**指定的那一笔人工确认**：

- 每条反馈（`feedback` 表，编号即页面上的 `#id`）的每次「保存复核」都会追加一条 `review_decisions` 复核决定；撤销只把该决定置为 `已撤销`，并签发唯一撤销凭据（`revocation_credentials`，编号形如 `RVK-0012-D000002`）。
- 撤销后原反馈的 `reviewed` 清空、恢复为「可再办」，可凭凭据回到同一编号重新确认（产生新决定）；原机器建议 `suggested/score/example` 与命中样本始终保留在反馈上。
- 同一决定重复撤销幂等返回同一凭据，凭据只登记一次；同文的其他已确认反馈（如更早的 8 号 `账户登录`）是独立来源，不受影响。
- 每次预测在受理时冻结 `prediction_receipts` 取样回执：实际使用的内置样本与人工复核来源（编号、决定号、当时主题、状态）。旧预测永远保留当时回显，查看详情时的重算结果单独返回、不覆盖冻结结果。
- 预测只采用 `active` 的复核决定；撤销状态落库，服务重启后依然生效。撤销前已受理但未交付的预测，可按回执用原取样交付，或先查看证据撤销原因再按当前有效来源重算交付；撤销完成后受理的预测只关联仍有效来源。

主要接口：

```text
POST /api/triage/predict              # 预测并交付（响应含 receipt/sources）
POST /api/triage/predictions/accept  # 只受理、冻结回执，不交付
GET  /api/triage/recent               # 近期反馈（含复核状态与凭据）
GET  /api/triage/{id}                # 反馈详情：决定历史、凭据、回执、当前重算
POST /api/triage/{id}/review         # 保存人工确认
POST /api/triage/{id}/revoke         # 撤销该编号当前确认，签发凭据（幂等）
POST /api/triage/reviews/{decision_id}/revoke  # 按决定编号撤销
GET  /api/triage/revocations         # 全部撤销凭据
GET  /api/triage/revocations/{code}  # 凭据核对（含关联详情）
POST /api/triage/{id}/recompute      # 按当前有效来源重算（不落库）
POST /api/triage/{id}/deliver        # 交付受理中预测：mode=original|recompute
```

端到端场景与不变量见 `backend/tests/test_revocation_scenario.py`（8 号同文独立来源、12 号撤销凭据、13 号回执/重算、14 号撤销后取样、重启持久化、重复撤销幂等、12 号重新确认）。
