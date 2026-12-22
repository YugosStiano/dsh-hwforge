---
name: hardware-design-sop
description: 7-step hardware design SOP for this KiCad 10 workspace: requirements → solution/selection/BOM/block diagram → project memory → unit schematic annotation → review/stackup → layout → unit routing → whole-board routing and copper pour, with the hw/ file contract, prompt templates, and review gates.
---

# 硬件设计 7 步 SOP

工程事实源是工程根的 `hw/` 目录，不是聊天记录。每次动手前先 `hw_project_status` 看现状；
写记忆用 `hw_memory_write`，标注单元用 `hw_unit_update`，要 KiCad 侧动手就 `hw_task_create`。

## 文件约定

| 路径 | 内容 |
|---|---|
| `hw/hw.json` | 工程状态：流程步、单元列表、绑定会话、板参数 |
| `hw/memory/00-requirements.md` | 需求（功能/电气/环境/约束） |
| `hw/memory/01-solution.md` | 总体方案、电源树、接口、风险 |
| `hw/memory/02-selection.md` | 选型（位号/型号/关键参数/封装/备选/理由） |
| `hw/memory/03-bom.json` | BOM（`hwforge/bom@1`） |
| `hw/memory/04-block-diagram.md` | 框图（Mermaid/ASCII） |
| `hw/memory/05-review-log.md` | 评审记录 |
| `hw/units/<ID>_<name>/unit.json` | 单元标注：关键信号、环路、电源脚、提示词版本 |
| `hw/units/<ID>_<name>/prompt.md` | 单元提示词（版本化） |
| `hw/pcb/layout.json` | 区域、走线指引、铺铜 |
| `hw/tasks/req-*.json` | 任务（信箱） |
| `hw/events/*.jsonl` | 审计流水 |

## 七步

### 1 需求 → 方案 / 选型 / BOM / 框图
- 输入：用户需求（一段话也可）。
- 动作：先写 `00-requirements.md`（把模糊处列成待确认问题，不要自己编），再写 `01`、`02`、`03`、`04`。
- 门禁：电源树闭合（每路轨有源/有负载/有电流预算）；每个关键器件有选型理由与备选；
  BOM 位号与框图单元一致。**方案未经用户确认，不进入原理图。**

### 2 工程记忆 + 顶层原理图 + 单元 sheet
- 动作：`hw_project_create`（建 hw/ 与顶层 `.kicad_sch`）；按框图把单元写进 `hw.json.units`。
- 门禁：KiCad 能打开顶层原理图；单元 id 与框图、BOM 对齐。

### 3 单元原理图标注（关键信号 / 环路 / 电源）
- 动作：对每个单元用 `hw_unit_update` 写 `nets`、`criticalSignals`（path + treatment + 约束）、
  `loops`（闭环路径 + 处理）、`powerPins`（引脚 + 处理），并升 `promptVersion`。
- 门禁：ERC 0 error；每个单元至少标注 1 条关键信号与 1 个环路。

### 4 评审 / 叠层
- 动作：写 `05-review-log.md`；确定层数/叠层（2 层：sig-gnd；4 层：sig-gnd-pwr-sig）与网类规则
  （电源线宽、差分对、间距）。
- 门禁：评审意见全部有结论或明确遗留。

### 5 布局
- 动作：`hw/pcb/layout.json` 写 `regions`（区域 → 单元 + 颜色 + 约束）；`hw_task_create` 发 `pcb.layout`。
- 门禁：关键约束满足（输入电容贴 VIN/GND、功率环路最小、连接器靠边、晶振靠近 MCU 且下方无走线）。

### 6 单元布线
- 动作：`guides` 写走线指引（网络/层/线宽/优先级/折点）；任务类型 `pcb.route.unit`。
- 门禁：单元内全部网络连通，DRC 该区域内 0 违规。

### 7 整体布线 / 铺铜
- 动作：跨单元网络、铺铜（`pours`）、`pcb.route.board` + `pcb.pour`；最后 `hw_drc`。
- 门禁：全板 DRC 0 error、无未连接项，人工签字记入 `05-review-log.md`。

## 提示词模板（写进 `prompt.md`）

```
# <单元ID> <名称> 提示词 v<N>

## 边界
本单元只改 <sheet 文件>；不动其他 sheet；不改位号。

## 关键器件
<ref> <value> <role>；外围：<...>

## 关键信号
- <net>：<from> → <to>；处理：<treatment>；约束：<width/length/diff>

## 环路
- <环路名>：<路径>；处理：<treatment>

## 电源
- <ref>.<pin> <net>：<处理>

## 布局约束
## 布线约束
## 验收
ERC 0 error；<其他>
```

## 常见错误（评审必查）

1. 去耦电容离电源脚远、回流路径被割裂。
2. 功率环路面积大（输入电容 → 开关管 → 电感 → 输出电容）。
3. 晶振下方走线/铺铜；负载电容不对称。
4. 复位/BOOT 无上拉或滤波；EN 分压计算错。
5. 差分对不等长、不并行走、跨分割。
6. 电源线宽按电流不足（1 A ≈ 1 mm 外层铜厚 1 oz，按温升复核）。
7. 连接器/安装孔与板框干涉；丝印压焊盘。
8. 网络名靠自动生成（`Net-(U2-8)`）导致评审不可读 —— 关键网络必须显式命名。

## 与 KiCad 的边界

- 原理图无实时 API：改 `.kicad_sch` 后只能提示用户在 eeschema 里重载。
- PCB 走 IPC 插件：任务下发后由插件应用并 `commit`（可一次撤销）。
- 所有写文件操作先备份到 `hw/backup/`，失败不覆盖旧文件。
