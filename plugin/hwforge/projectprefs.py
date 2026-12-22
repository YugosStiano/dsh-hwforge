"""工程级（整体）偏好：器件库、工艺、电气约束等，存在 hw/hw.json 的 preferences 里。

与单元标注（unit.json）不同，这里描述的是**整个工程通用**的约定：
选哪个器件库、默认封装库、板材/工艺、全局电气约束、命名规范、供应链偏好。
"""

from __future__ import annotations

KINDS = {
    "library": "器件库",
    "footprint": "封装库",
    "process": "工艺/板材",
    "electrical": "电气约束",
    "naming": "命名规范",
    "supply": "供应链",
    "other": "其他",
}

PRESETS = {
    "library": [
        "只使用工程本地库（lib/ 目录）",
        "KiCad 官方库 + 私有库 ComponentDB",
        "优先国产替代料（立创/华秋可采）",
        "禁用未停产验证的料",
    ],
    "footprint": [
        "封装统一用官方库，不自行改焊盘",
        "功率器件用大焊盘 + 散热焊盘",
        "连接器只用已量产的封装",
    ],
    "process": [
        "2 层 1.6mm FR-4，喷锡",
        "4 层 1.6mm FR-4，沉金，阻抗控制",
        "6 层 1.6mm FR-4，沉金",
        "最小线宽 0.15mm / 间距 0.15mm",
    ],
    "electrical": [
        "默认间距 0.2mm，功率网络 0.3mm",
        "所有电源网络铺铜优先",
        "关键信号禁止跨分割",
    ],
    "naming": [
        "位号按功能分区编号（U1xx 电源 / U2xx MCU）",
        "网络名用全大写 + 下划线",
        "版本号 v<主>.<次> 写在丝印",
    ],
    "other": [
        "按公司内部规范执行",
        "见工程 README / 评审记录",
        "样品阶段先按最简方案",
    ],
    "supply": [
        "优先库存充足（>1000）的料",
        "避免只用一家的关键料",
        "成本优先，其次封装尺寸",
    ],
}

DEFAULT_KIND = "library"


def load(hw: dict) -> list[dict]:
    return list(hw.get("preferences") or [])


def save(hw: dict, items: list[dict]) -> None:
    hw["preferences"] = items


def new_item(kind: str, value: str) -> dict:
    return {"id": f"pp-{kind}-{abs(hash(value)) % 100000}", "kind": kind, "kindLabel": KINDS.get(kind, kind), "value": value}


def describe(item: dict) -> str:
    label = item.get("kindLabel") or KINDS.get(item.get("kind"), item.get("kind"))
    return f"{label}：{item.get('value', '')}"
