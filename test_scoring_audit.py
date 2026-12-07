"""打分审计：校验 core.rules 在最新数据结构（菜系大类 / 品类大类）下的行为。

不调用大模型，直接跑：python test_scoring_audit.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.rules import hard_filter, score_food, _has_rice, _noodle_match

FOODS_PATH = Path(__file__).resolve().parent / "foods_V3.json"


def make_profile(**overrides):
    """构造一份最小可用画像，避免测试依赖 AI 抽取结果。"""
    profile = {
        "口味偏好": [], "忌口": [], "预算区间": None,
        "距离容忍": None, "今日需求": "", "用餐场景": None, "天气": None,
    }
    profile.update(overrides)
    return profile


def find_food(foods, predicate, desc):
    for food in foods:
        if predicate(food):
            return food
    raise AssertionError(f"菜品库里找不到{desc}")


def main():
    foods = json.loads(FOODS_PATH.read_text(encoding="utf-8"))
    print(f"✅ 菜品库加载完成，共 {len(foods)} 道\n")

    # ---------- 1. 数据完整性：最新字段必须齐全 ----------
    print("【1】数据结构校验")
    required = ("id", "名称", "价格", "口味", "辣度", "温度", "品类", "品类大类", "菜系大类")
    non_empty = ("id", "名称", "价格", "辣度", "温度", "品类", "品类大类", "菜系大类")
    for food in foods:
        for key in required:
            assert key in food, f"{food.get('id', '?')} 缺少字段 {key}"
        for key in non_empty:
            assert food[key] not in (None, "", []), f"{food.get('id', '?')} 的字段 {key} 为空"
    print(f"  ✅ {len(foods)} 道菜均包含 id/名称/价格/口味/辣度/温度/品类/品类大类/菜系大类")

    # ---------- 2. 菜系大类模糊匹配：中餐 ----------
    print("\n【2】菜系大类匹配（中餐 +50）")
    cn_food = find_food(foods, lambda f: "中餐" in f["菜系大类"], "菜系大类含「中餐」的菜")
    score, reasons = score_food(cn_food, make_profile(), "想吃中餐")
    assert score >= 50, f"{cn_food['名称']} 得分异常：{score}"
    assert any("中餐大类需求+50" in r for r in reasons), reasons
    assert reasons[-1] == f"最终得分{score}分", reasons
    print(f"  ✅ {cn_food['名称']}（{cn_food['菜系大类']}）→ {score} 分")

    # ---------- 3. 菜系大类模糊匹配：家常 ----------
    print("\n【3】菜系大类匹配（家常 +50）")
    home_food = find_food(foods, lambda f: "家常" in f["菜系大类"], "菜系大类含「家常」的菜")
    score, reasons = score_food(home_food, make_profile(), "想吃家常菜")
    assert score >= 50, f"{home_food['名称']} 得分异常：{score}"
    assert any("满足家常菜需求+50" in r for r in reasons), reasons
    print(f"  ✅ {home_food['名称']}（{home_food['菜系大类']}）→ {score} 分")

    # ---------- 4. 品类大类：面食过滤与加分 ----------
    print("\n【4】品类大类匹配（面食）")
    kept = hard_filter(foods, make_profile(), user_text="想吃面")
    assert kept, "想吃面过滤后不应为空"
    assert not any(_has_rice(f) for f in kept), "面食结果里不应出现米饭类"
    assert all(_noodle_match(f, "面") for f in kept), "面食结果里出现了非面食"
    noodle_scored = [(f, *score_food(f, make_profile(), "想吃面")) for f in kept]
    assert any(any("匹配面食大类+35分" in r for r in reasons) for _, _, reasons in noodle_scored)
    top_score = max(score for _, score, _ in noodle_scored)
    assert top_score >= 35, f"面食最高分异常：{top_score}"
    print(f"  ✅ 通过 {len(kept)} 道面食，均无米饭，最高 {top_score} 分")

    # ---------- 5. 品类大类：汤羹过滤 ----------
    print("\n【5】品类大类匹配（汤羹）")
    soups = hard_filter(foods, make_profile(), user_text="想喝汤")
    assert soups, "想喝汤过滤后不应为空"
    assert all(
        "汤" in (f.get("品类大类") or "") or "汤" in (f.get("品类") or "")
        for f in soups
    ), "汤类结果里出现了非汤羹菜品"
    print(f"  ✅ 通过 {len(soups)} 道汤羹类")

    # ---------- 6. 菜系硬过滤 + 菜系加分 ----------
    print("\n【6】明确菜系过滤（川菜 +50）")
    sichuan = hard_filter(foods, make_profile(), user_text="想吃川菜")
    assert sichuan, "想吃川菜过滤后不应为空"
    assert all(f.get("菜系") == "川菜" for f in sichuan), "川菜结果里出现了其他菜系"
    sichuan_scored = [(f, *score_food(f, make_profile(), "想吃川菜")) for f in sichuan]
    assert all(
        any("满足川菜菜系需求+50分" in r for r in reasons)
        for _, _, reasons in sichuan_scored
    ), "川菜匹配未按要求加 50 分"
    print(f"  ✅ 通过 {len(sichuan)} 道川菜，均命中「满足川菜菜系需求+50分」")

    # ---------- 7. 预算 / 不辣硬过滤 ----------
    print("\n【7】预算与不辣硬过滤")
    budget_kept = hard_filter(foods, make_profile(预算区间=[0, 15]), user_text="")
    assert budget_kept and all(f["价格"] <= 15 for f in budget_kept), "预算过滤失效"
    no_spicy_kept = hard_filter(foods, make_profile(), user_text="不吃辣")
    assert no_spicy_kept and all(f["辣度"] == "不辣" for f in no_spicy_kept), "不辣过滤失效"
    print(f"  ✅ 预算 ≤15 元：{len(budget_kept)} 道；不辣：{len(no_spicy_kept)} 道")

    # ---------- 8. 天气打分 ----------
    print("\n【8】天气打分（冷 → 热食 +20）")
    hot_food = find_food(foods, lambda f: f["温度"] == "热", "温度为「热」的菜")
    score, reasons = score_food(hot_food, make_profile(天气="冷"), "")
    assert score >= 20, f"{hot_food['名称']} 天气加分异常：{score}"
    assert any("热食暖身+20" in r for r in reasons), reasons
    print(f"  ✅ {hot_food['名称']} → {score} 分，命中「热食暖身+20」")

    # ---------- 9. 排序单调性 ----------
    print("\n【9】打分排序单调性")
    scored = sorted(
        [(f, *score_food(f, make_profile(), "想吃川菜")) for f in sichuan],
        key=lambda x: x[1], reverse=True,
    )
    assert all(scored[i][1] >= scored[i + 1][1] for i in range(len(scored) - 1)), "排序不是降序"
    print(f"  ✅ Top3：{[f['名称'] for f, _, _ in scored[:3]]}")

    print("\n🎉 打分审计全部通过！")


if __name__ == "__main__":
    main()
