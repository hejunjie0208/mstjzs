"""用户历史反馈记录模块

负责读写 history.json，结构形如：{"D001": 5, "D002": 1}。
外部只调用 record_action(food_id, action_type) 即可，不用关心文件存在性。
"""
import json
from pathlib import Path

# history.json 位置：项目根目录（core/ 的上一级）
_HISTORY_PATH = Path(__file__).resolve().parent.parent / "history.json"

# 不同动作加的权重分
_ACTION_WEIGHT = {
    "view": 1,       # 点击"看看详情"
    "confirm": 5,    # 点击"就这个了"
}


def _load_history():
    """读取历史字典；文件不存在或 JSON 非法时返回空 dict。"""
    if not _HISTORY_PATH.exists():
        return {}
    try:
        data = json.loads(_HISTORY_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        return data
    except (json.JSONDecodeError, OSError):
        return {}


def _save_history(data):
    """把字典写回 history.json，自动创建文件。"""
    _HISTORY_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def record_action(food_id: str, action_type: str) -> int:
    """记录一次用户反馈，返回该菜品的最新总分。

    :param food_id: 菜品 id，如 "D001"
    :param action_type: "view" 或 "confirm"，其他值不加也不减
    :return: 更新后的总分
    """
    history = _load_history()
    delta = _ACTION_WEIGHT.get(action_type, 0)
    history[food_id] = history.get(food_id, 0) + delta
    _save_history(history)
    return history[food_id]


def get_score(food_id: str) -> int:
    """查询某个菜品的当前权重分（不存在返回 0）。"""
    history = _load_history()
    return history.get(food_id, 0)


def get_all_scores() -> dict:
    """返回完整历史字典（拷贝，外部改不动内部状态）。"""
    return dict(_load_history())
