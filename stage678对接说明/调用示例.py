# -*- coding: utf-8 -*-
"""stage678 最小串接示例：可直接照抄到主系统里改造使用。

运行前提：已 pip install openpyxl，且能 import 到 stage678 包。
"""

import sys
from pathlib import Path

# 本示例放在子文件夹里直接运行时，把上一级（含 stage678 包的目录）加入搜索
# 路径；若 stage678 已正常安装，这一步不会产生影响。
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from stage678.recipe_runner import run_recipe  # noqa: E402


def audit(xlsx_path: str, recipe: dict) -> float | None:
    """按 recipe 从原始单元格独立重算。

    成功返回重算值；无法自动重算返回 None（此时应交视觉模型/人工）。
    """
    result = run_recipe(xlsx_path, recipe)

    if result["status"] != "ok":
        # 常见 reason：no_matching_rows / column_not_found /
        # ambiguous_region / recipe_unverifiable 等
        print("无法自动重算，原因：", result["reason"])
        return None

    print("重算值：", result["value"])
    print("溯源单元格：", result["used_cells"])
    print("来源工作表：", result["sheet"])
    return result["value"]


# ---- 下面是一份可直接运行的演示（用包内自带夹具，不依赖外部数据集）----
if __name__ == "__main__":
    from stage678.tests.make_fixtures import build_all

    fixture_dir = build_all()  # 生成并返回夹具目录
    demo_xlsx = Path(fixture_dir) / "figure1.xlsx"

    # 实际使用时 recipe 来自题目自带数据，这里给出与夹具等价的结构：
    # 取 Figure1 表里、类别为 T30 的“实验组 (%)”，应得 60.0
    demo_recipe = {
        "sheet": "Figure1",
        "column": "实验组 (%)",
        # 反引号包裹列名可兼容非英文/含空格的表头
        "row_filter": "`类别` == 'T30'",
        "aggregate": "direct",
        "derived_columns": [],
        "normalization": {"type": "none", "reference": None},
    }

    value = audit(str(demo_xlsx), demo_recipe)
    print("演示结果：", value)
