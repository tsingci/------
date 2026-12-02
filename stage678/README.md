# stage678 接口文档（任务 6 / 7 / 8）

张汉东负责的三个任务，自包含实现，只依赖 `openpyxl` 和 Python 标准库，
可整体拷贝到其他工程中使用。曹维宏的 CLI 主系统通过**命令行 + JSON 文件**
即可完成对接，无需关心内部实现。

## 任务对应关系

| 任务                  | 模块                   | 职责                                               |
| ------------------- | -------------------- | ------------------------------------------------ |
| 6. AI 协助整理 XLSX     | `excel_organizer.py` | 识别表头/类别列/数值列/单位，拆分多表格，提取原始数值生成标准 CSV，记录来源工作表与单元格 |
| 7. 匹配图表与标准数据        | `chart_matcher.py`   | 依据标题、类别、系列、单位对候选区域打分，单候选自动采用，多候选交用户确认            |
| 8. 对齐数据并计算准确率       | `scoring.py`         | 按类别+系列对齐，按允许误差判定正确/错误/待复核，输出准确率与逐点证据             |
| 8 的溯源基础：按 recipe 重算 | `recipe_runner.py`   | 不靠标准值，直接从原始单元格按 recipe 的筛选/派生/聚合独立重算，全程给出溯源单元格   |
| 接口格式转换              | `convert_format.py`  | 把各种异形 JSON 统一成标准输入格式，也支持反向转换                     |

## 目录结构

```
stage678/
├── common.py            # 共享工具：标签归一化、数字/单位解析、A1 坐标
├── excel_organizer.py   # 任务 6
├── chart_matcher.py     # 任务 7
├── scoring.py           # 任务 8
├── recipe_runner.py     # 按 recipe 从原始单元格独立重算（任务 8 溯源）
├── convert_format.py    # 格式转换脚本
├── cli.py               # 统一命令行入口
└── tests/
    ├── make_fixtures.py # 生成测试夹具（XLSX/JSON）
    └── test_pipeline.py # 端到端测试
```

## 标准 JSON 格式

### 1. 图表读数输入 `chartaudit.chart_reading`

视觉大模型的读图结果经 `convert_format` 转换后得到。读不清的点
`status` 标 `unknown`、`value` 为 `null`，不猜值。

```json
{
  "format": "chartaudit.chart_reading",
  "version": 1,
  "chart": {
    "title": "图1 各组准确率",
    "chart_type": "bar",
    "unit": "%",
    "axis_name": "准确率",
    "subfigure": "1A"
  },
  "points": [
    {"category": "T30", "series": "实验组", "value": 60.2, "status": "ok"},
    {"category": "T60", "series": "对照组", "value": null, "status": "unknown"}
  ]
}
```

### 2. 任务 6 输出 `chartaudit.organize_result`

单区域自动整理，状态为 `ready`；多个候选区域时状态为
`need_user_choice`，等待外部传入 `selected_region_id`。

```json
{
  "format": "chartaudit.organize_result",
  "version": 1,
  "source_file": "figure1.xlsx",
  "status": "ready",
  "region_count": 1,
  "selected_region_id": "r1",
  "regions": [
    {
      "region_id": "r1",
      "sheet": "Figure1",
      "range": "A1:C4",
      "layout": "wide",
      "category_col": "A",
      "series_cols": ["B", "C"],
      "unit": "%",
      "confidence": 0.95,
      "anchors": ["识别为宽表……", "表头单位识别为「%s」"]
    }
  ],
  "records": [
    {
      "category": "T30",
      "series": "实验组",
      "value": 60.0,
      "unit": "%",
      "source_sheet": "Figure1",
      "source_cell": "B2",
      "status": "ok"
    }
  ],
  "standard_csv": "figure1_standard.csv"
}
```

标准 CSV 字段（utf-8-sig，Excel 直接打开不乱码）：

```
类别, 系列, 数值, 单位, 来源工作表, 原单元格, 状态
```

公式单元格读不到缓存计算结果时，`status` 为 `pending_review`、
`value` 为空，绝不补值。

### 3. 任务 7 输出 `chartaudit.mapping`

```json
{
  "format": "chartaudit.mapping",
  "version": 1,
  "status": "auto_selected",
  "selected_region_id": "r1",
  "candidates": [
    {"region_id": "r1", "score": 0.85, "evidence": ["单位一致：%", "类别集合重合度 1.00"]}
  ],
  "point_keys": [
    {"category": "T30", "series": "实验组", "key": "t30||实验组"}
  ],
  "policy": "图表读数独立保存，匹配过程只读不写，标准值不进入读图输入"
}
```

`status` 取值：`auto_selected`（自动）、`user_selected`（人工指定）、
`need_user_choice`（候选接近，需用户确认）。

### 4. 任务 8 输出 `chartaudit.scored`

允许误差规则：

\[
\text{允许误差} = \max(\text{绝对误差}, \text{相对误差} \times |\text{标准值}|)
\]

一个点同时满足类别正确、系列正确、数值误差在允许范围内才算正确。

```json
{
  "format": "chartaudit.scored",
  "version": 1,
  "selected_region_id": "r1",
  "summary": {
    "total_points": 6,
    "comparable_points": 5,
    "correct": 4,
    "incorrect": 1,
    "review": 1,
    "accuracy": 0.8,
    "accuracy_strict": 0.6667,
    "coverage": 0.8333,
    "tolerance": {"abs": 0.0, "rel": 0.05}
  },
  "point_results": [
    {
      "category": "T30",
      "series": "实验组",
      "chart_value": 60.2,
      "standard_value": 60.0,
      "abs_error": 0.2,
      "allowed_error": 3.0,
      "result": "correct",
      "source_sheet": "Figure1",
      "source_cell": "B2",
      "reason": "误差 0.2 在允许误差 3 内"
    }
  ]
}
```

**两个准确率口径：**

- `accuracy`（文档口径）= 正确数 ÷ 可比较点总数；读不清、无法对齐、
  来源不确定的点列为待复核，不计正确；
- `accuracy_strict`（参考口径）= 正确数 ÷ 全部点数，待复核计入分母；
- `coverage` 反映可比较点占比，避免高准确率建立在少量样本上。

## 命令行用法

在仓库根目录（`ChartAudit/`）下执行：

```powershell
# 任务 6：整理 XLSX（多候选时加 --region r2）
python -m stage678.cli organize data.xlsx --out outputs/run1
python -m stage678.cli organize data.xlsx --out outputs/run1 --region r2

# 任务 7：匹配图表与标准区域
python -m stage678.cli match reading.json outputs/run1/organize.json --out outputs/run1

# 任务 8：对齐评分（自定义允许误差）
python -m stage678.cli score reading.json outputs/run1/organize.json `
    outputs/run1/mapping.json --out outputs/run1 --rel-tol 0.05 --abs-tol 0

# 一条命令自动串 6 -> 7 -> 8
python -m stage678.cli run reading.json data.xlsx --out outputs/run1

# 按 recipe 从原始单元格独立重算（主系统串接入口）
python -m stage678.cli recipe data.xlsx recipe.json --out result.json

# 接口格式转换（含反向转换）
python -m stage678.cli convert raw.json reading.json
python -m stage678.cli convert reading.json bars.json --reverse
```

需要人工确认时进程返回码为 `1` 并打印候选清单，正常完成返回 `0`，
主系统可直接用返回码判断是否需要用户介入。

## 按 recipe 独立重算（主系统串接核心）

`recipe` 子命令是给主系统用的最直接接口：主系统拿到题目自带的 recipe
（含目标文件、工作表、列、行筛选、派生列、聚合方式），把它存成 JSON
传入，本模块完全不看标准答案，只从原始单元格独立重算并给出溯源。

支持的 recipe 语义：

- **列引用**：实际表头名、`Unnamed: N`、反引号、列字母，模拟 pandas 的
  空表头命名与重复列 `.1/.2` 后缀；
- **row_filter**：`==` / `!=` / `<=` / `>=` / `<` / `>`、`is [not] null`、
  `in [列表]`、多条件 `and` / `&`，允许周围带自然语言说明（自动跳过
  `then` / `filter` 等连接词）；`header=数字` 用于指定表头所在行；
- **derived_columns**：四则运算、括号、`==` 与 `|` 布尔、`regex_extract`，
  派生列可递归引用前面定义的其他派生列，表达式走 AST 白名单安全求值；
- **aggregate**：`direct` / `mean` / `sum` / `count` / `median` / `log10` /
  `neg_log10` / `proportion`。`count` 对文本列（如基因名）同样计数。

输出 JSON：

```json
{
  "status": "ok",
  "value": 33.0,
  "value_text": "33",
  "aggregate": "direct",
  "matched_rows": 1,
  "used_cells": ["I7"],
  "sheet": "S5"
}
```

规则无法解析（自然语言筛选、找不到列/工作表、无匹配行等）时
`status` 为 `needs_ai` 并给出 `reason`，返回码 `1`，交视觉模型处理，
不硬猜、不模糊配对。

### 独立复现校验（自动部分零错误）

若 recipe 自带 `computed_value`（预期值），重算完成后还会做一次对账：
只有从原始单元格独立算出的结果（或其 ×100，兼容小数/百分比两种口径）
能在 5% 容差内复现 `computed_value`，才返回 `ok`；对不上说明这条 recipe
的查找指令（列/工作表/筛选）与预期值脱节，返回 `needs_ai`
（`recipe_unverifiable`），绝不自信地给出无法复现的数值。预期值只用于
验收、不参与任何取值计算，因此不破坏"独立重算、不被答案污染"。

全量 bar 真实数据（293 个可统计源文件，另跳过 .xls/缺失 130 个）：

- 自动成功 177 个（60.4%），**数值错误 0 个**；
- 需 AI 116 个（39.6%），其中 4 个为 `recipe_unverifiable`——recipe 的
  字段指向与预期值脱节，需结合图表人工复核，重算器不硬猜。

## 格式转换脚本（组长要求）

不同模块字段名不一致时无需改主流程，用转换脚本统一即可。内置字段别名：

- 类别：`category / x / label / class / 类别 / 分组`
- 系列：`series / legend / name / 系列 / 图例`
- 数值：`value / y / val / number / 数值 / 读数`
- 单位：`unit / 单位`

支持三种输入形态：点列表（`bars/data/points`）、分类+系列嵌套数组
（`categories + series[].data`）、单个点对象。自定义别名用 `--config`
传入 JSON，例如：

```json
{"category": ["qun"], "series": ["zu"], "value": ["shu"]}
```

## 设计原则

1. **AI 不决定数值。** 结构识别可由 AI 辅助，但所有数值由代码直接从
   单元格复制，公式无结果一律待复核。
2. **读数独立，不被污染。** 图表读数先独立保存，匹配/评分过程只读不写，
   标准值永远不进入读图环节，防止准确率虚高。
3. **不强行配对。** 类别/系列对不上、证据不足或候选接近时保留待复核，
   不凭数值接近就配对。
4. **全程可追溯。** 每个点都能从图表读数追到来源工作表与具体单元格。

## 运行测试

```powershell
# 生成夹具并跑全部端到端测试
python -m stage678.tests.make_fixtures
python -m stage678.tests.test_pipeline
```
