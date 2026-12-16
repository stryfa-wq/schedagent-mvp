# SchedAgent MVP v0.3

一个确定性求解内核（CP-SAT + 独立校验器）+ 一个进程内编排器（Python）+ 一个 MCP Server + Excel 作为输入输出主界面。

> 一句话：这个方案里的“智能体”不是某个框架，而是 `aps_agent/orchestrator.py` 那一百多行 Python。它做意图解析、工具调度和结果渲染，不做数值计算，不依赖 LLM，可以单独测试。MCP Server 是它对外说话的嘴，CP-SAT 和校验器是它信得过的手。

LLM 不在内部链路里“算”。`aps insert` 走纯 Python 进程内编排；MCP Server 只把同一组函数暴露给对话客户端。

## 快速开始

要求 Python 3.11+（已在 3.14 + OR-Tools 9.15.6755 上验证）。

```bash
uv venv --python 3.14
source .venv/bin/activate
uv pip install -e ".[dev]"
```

或直接使用 `uv run`：

```bash
uv sync --extra dev            # 首次需要联网解析依赖
uv run aps demo --excel examples/job_shop_sample/sample.xlsx
uv run aps solve --excel examples/job_shop_sample/sample.xlsx
uv run aps insert --baseline output/baseline.json \
  --job-id P-041 --product Housing --quantity 200 \
  --due-date 2026-12-16 --priority 1 --protect urgent \
  --output output/insert_result.json
uv run aps validate --excel examples/job_shop_sample/sample.xlsx --baseline output/baseline.json
```

运行测试（无网络、无 API key）：

```bash
uv run pytest
# 或（依赖已装进当前 venv 时，无需 uv 再解析）
.venv/bin/pytest
```

## 架构

| 层 | 内容 | 实现 |
|---|---|---|
| L1 数据层 | 五 sheet Excel 导入导出；Pydantic 模型；缺列/类型错报错到 sheet+列+行 | `io_excel.py` + `models.py` |
| L2 确定性内核 | CP-SAT 基线求解；插单局部重排；独立校验器 | `solver_cpsat.py` + `insert_reroute.py` + `validator.py` |
| L3 进程内编排器 | 解析急单 → 冻结窗口 → 三种策略重排 → 渲染解释 | `orchestrator.py` + `explain.py` |
| L4 对外接口 | CLI（`aps demo/solve/insert/validate`）；MCP Server（stdio，四个工具） | `cli.py` + `mcp_server/server.py` |

## 项目结构

```text
scheduling-agent-mvp/
├── README.md
├── pyproject.toml
├── config.json                # 目标权重（延迟、换线），不硬编码
├── aps_agent/
│   ├── models.py              # Job / Operation / Resource / InsertRequest / InsertPlan
│   ├── io_excel.py            # 多 sheet xlsx 读写 + 示例数据 + 结果/甘特图
│   ├── solver_cpsat.py        # CP-SAT：可选区间 + no_overlap + circuit 换线
│   ├── insert_reroute.py      # 冻结窗口 + 三种策略的局部重排
│   ├── validator.py           # 独立校验（不 import solver）
│   ├── orchestrator.py        # ★ 进程内编排器：run_insert 三策略
│   ├── explain.py             # 模板渲染（orchestrator 与 MCP 共用）
│   └── cli.py                 # demo / solve / insert / validate
├── mcp_server/
│   └── server.py              # FastMCP stdio；四个薄包装工具
├── examples/job_shop_sample/
│   └── sample.xlsx            # 五 sheet 示例工作簿
└── tests/
    ├── test_validator.py      # 人为制造重叠，validator 必须 FAIL
    ├── test_orchestrator.py   # 直接调 run_insert，不依赖 LLM/MCP
    ├── test_io_excel.py
    └── test_mcp_server.py
```

## Excel 输入格式

工作簿包含五个 sheet，第一行是表头：

- **Jobs**：`job_id`, `product`, `quantity`, `due_date`, `priority`, 可选 `release_date`, `material_ready_date`
- **Operations**：`op_id`, `job_id`, `seq`, `duration_min`, `eligible_resources`, 可选 `name`, `family`
- **Resources**：`resource_id`, 可选 `name`
- **Changeovers**：`from_family`, `to_family`, `minutes`
- **Calendar**：`resource_id`, `day`, `shift_start_min`, `shift_end_min`, 可选 `date`（`day` 是相对 epoch 的 1-based 天数；`date` 提供时会校验与 epoch 一致）

时间统一用“相对 epoch 的分钟数”；交期按当天结束（24:00）计算。`eligible_resources` 支持逗号分隔多台设备。

缺少必填列、类型错误或跨表引用错误会抛出 `ExcelFormatError`，消息包含 `sheet`、`column`、`row`。

## CP-SAT 建模要点

- 每个工序一个区间变量；按 `eligible_resources` 生成可选区间和 presence 布尔变量，恰好选择一个设备。
- 同一设备的所有区间加 `add_no_overlap`。
- 设备上的顺序相关换线用 `add_circuit` 表达：节点 0 是虚拟首尾，每个候选工序有 self-loop（未分配到该设备）和先后弧；弧上约束 `start[right] >= end[left] + setup`。
- 工序顺序：前序 `end <= 后序 start`。
- 日历：工序必须完整落在设备的某个工作窗口内，通过允许的 `start` 域约束实现。
- 目标函数：加权延迟 + 换线分钟 + 换线次数（权重在 `config.json`）；`urgent` 策略把急单的权重提高到支配所有其他项，`min_changeover` 让换线分钟优先于延迟。

## 插单编排（orchestrator.run_insert）

输入是一个已求解的 `ScheduleResult` 和一个 `InsertRequest`：

```json
{
  "job_id": "P-041",
  "product": "Housing",
  "quantity": 200,
  "due_date": "2026-12-16",
  "priority": 1,
  "protect": "urgent"
}
```

`run_insert` 固定依次运行 `urgent`、`high_priority`、`min_changeover` 三个策略，返回三个 `InsertPlan`。每个 plan 包含 `urgent_job_on_time`、`affected_orders`（`order_id`, `delay_min`, `reason`）、`changeover_delta`、`rendered_text`、`validation_passed`、`recommended`，以及一个不进入 JSON 的完整 `schedule`。

渲染格式固定，例如：

```text
方案 urgent（保护急单）：P-041 准时（完成 2026-12-16 16:00）；J-007 延迟 50h45m，原因：CNC-1 被急单 P-041 占用；...；换线 +4 [推荐]
```

关键约束：冻结窗口 `freeze_window_min`（默认 120）内的基线工序资源与开始时间保持不变，编排器会从结果里再次校验。原因字符串来自两版排程的差异（哪台设备被谁占用、是否需要换线），不依赖 LLM。

## MCP Server

四个工具（stdio）：

| 工具 | 作用 |
|---|---|
| `solve_baseline` | 读 Excel → 求解 → 写 `baseline.json` / `result.xlsx` / `cert.txt` |
| `insert_order` | 读 `baseline.json` + 急单 JSON → 三方案 → 写 `insert_result.json` |
| `validate_schedule` | 独立校验，返回 PASS/FAIL + 违规列表 |
| `explain_impact` | 读取 `insert_result.json`，返回渲染文本 |

启动：

```bash
aps-mcp
# 或
uv run python mcp_server/server.py
```

在 Claude Desktop / DeepSeek Harness / Cursor 的 MCP 配置中注册 stdio 命令（指向项目虚拟环境中的 `aps-mcp`，并设置工作目录为项目根目录）。

`insert_order` 的 `rendered_text` 与 CLI `aps insert` 使用同一个 `explain.render_plans`，输出逐字节一致。

## 测试与验收

`uv run pytest` 当前覆盖 26 个测试：

- `tests/test_validator.py`：手工制造设备重叠必须 FAIL 并指出两个工序；缺失工序、设备资格、日历违规、求解结果必须 PASS、validator 不 import solver。
- `tests/test_orchestrator.py`：直接调用 `run_insert`，断言三个策略顺序、字段、渲染文本、冻结窗口、重复 job_id 与未知产品报错、无 LLM/MCP 依赖。
- `tests/test_io_excel.py`：五 sheet 往返、缺列/坏单元格报错定位到 sheet+列+行、结果工作簿。
- `tests/test_mcp_server.py`：四个工具注册、`insert_order` 文本与 orchestrator 一致、solve/validate 往返、explain_impact。

CLI 验收命令：

```bash
uv run aps demo --excel examples/job_shop_sample/sample.xlsx
uv run aps solve --excel examples/job_shop_sample/sample.xlsx
uv run aps insert --baseline output/baseline.json --order '{"job_id":"P-041","product":"Housing","quantity":200,"due_date":"2026-12-16","priority":1,"protect":"urgent"}'
uv run aps validate --excel examples/job_shop_sample/sample.xlsx --baseline output/baseline.json
```

示例基线：`status=OPTIMAL`、`tardiness=0`、`changeover=150`、validator PASS。

## 已知边界

- 换线目前按工序的 `family` 计算，同一 family 不换线；未建模并行多机同族工序的合并。
- 日历窗口为每天一段，不处理跨午夜班次。
- 急单路由复用同产品既有工单的工序模板，按数量等比缩放工时；更复杂的 BOM/替代工艺未包含在 MVP。
- `urgent` 策略是字典序权重而非硬约束：如果设备能力不足，急单仍可能迟到，此时 `urgent_job_on_time=false`，不会谎报。
- MCP 工具为同步实现，由 FastMCP 在线程池中调用；大算例仍受客户端工具调用超时限制，这是 v0.3 选择“内部直调、MCP 只做对外接口”的原因。

## License

[Apache License 2.0](LICENSE)
