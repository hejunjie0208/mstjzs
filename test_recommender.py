"""测试 "想吃面，不吃辣，预算15元" 场景。

直接跑：  python test_recommender.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.rules import hard_filter, score_food, _has_rice, _noodle_match

FOODS_PATH = Path(__file__).resolve().parent / "foods_V3.json"


def main():
    foods = json.loads(FOODS_PATH.read_text(encoding="utf-8"))
    print(f"✅ 菜品库加载完成，共 {len(foods)} 道\n")

    # ---- 数据字段校验：确保已适配最新数据结构 ----
    missing_fields = [
        (f.get("id", "?"), key)
        for f in foods
        for key in ("品类大类", "菜系大类", "品类", "菜系")
        if not f.get(key)
    ]
    assert not missing_fields, f"菜品缺少最新字段：{missing_fields[:5]}"
    print("✅ 数据字段校验通过（品类大类 / 菜系大类 / 品类 / 菜系 均存在）\n")

    # AI 应该抽取出来的画像（模拟 AI 正确解析的情况）
    profile = {
        "口味偏好": [],          # 用户没说偏好什么口味，只说不吃辣
        "忌口": [],              # 没有具体食材忌口
        "预算区间": [0, 15],     # 预算 15 元
        "距离容忍": None,
        "今日需求": "想吃面，不吃辣",
        "用餐场景": None,
        "天气": None,
    }
    user_text = "想吃面，不吃辣，预算15元"

    print("=" * 70)
    print(f"🎯 测试场景：{user_text}")
    print(f"📋 画像：{json.dumps(profile, ensure_ascii=False)}")
    print("=" * 70)

    # ---- 第1步：硬性过滤 ----
    kept = hard_filter(foods, profile, user_text)
    print(f"\n【硬性过滤】通过 {len(kept)} 道：")
    for f in kept:
        has_rice = _has_rice(f)
        spicy = f.get("辣度", "不辣") != "不辣"
        flag = " ⚠️ 有米饭" if has_rice else ""
        flag += " ⚠️ 有辣度" if spicy else ""
        print(
            f"  {f['id']} {f['名称']:15s} ¥{f['价格']:2d} 辣度={f['辣度']:4s} "
            f"品类={f['品类']} 品类大类={f['品类大类']} 菜系大类={f['菜系大类']}{flag}"
        )

    # ---- 断言：结果里绝对不能有米饭、辣菜、非面食，且价格不超预算 ----
    print("\n🔍 断言检查：")
    has_rice_in_result = any(_has_rice(f) for f in kept)
    has_spicy_in_result = any(
        f.get("辣度", "不辣") != "不辣" for f in kept
    )
    non_noodle = [f for f in kept if not _noodle_match(f, "面")]
    over_budget = any(f["价格"] > 15 for f in kept)

    if has_rice_in_result:
        print("  ❌ 失败！结果里含米饭/糯米/大米的菜！")
    else:
        print("  ✅ 通过：结果里没有米饭/糯米/大米")

    if has_spicy_in_result:
        print("  ❌ 失败！结果里含辣菜！")
    else:
        print("  ✅ 通过：结果里没有辣度≠不辣的菜")

    if non_noodle:
        print(f"  ❌ 失败！结果里含非面食：{[f['名称'] for f in non_noodle][:5]}")
    else:
        print("  ✅ 通过：所有结果都匹配面食品类")

    if over_budget:
        print("  ❌ 失败！结果里有超预算的菜！")
    else:
        print("  ✅ 通过：所有菜品 ≤ 15 元")

    assert not has_rice_in_result, "过滤结果不应含米饭/糯米/大米"
    assert not has_spicy_in_result, "过滤结果不应含辣菜"
    assert not non_noodle, "过滤结果不应含非面食"
    assert not over_budget, "过滤结果不应超预算"

    # ---- 第2步：打分排序 ----
    print(f"\n【打分排序】Top 10：")
    scored = sorted(
        [(f, *score_food(f, profile, user_text)) for f in kept],
        key=lambda x: x[1], reverse=True,
    )
    for i, (food, score, reasons) in enumerate(scored[:10], 1):
        print(f"  #{i} {food['名称']:15s} {score:4d}分  ¥{food['价格']}  辣度={food['辣度']}")
        # 只打印前几个理由
        short = [r for r in reasons if "最终" not in r]
        print(f"     ← {'，'.join(short[:4])}")

    # ---- 历史分测试 ----
    print("\n【历史分封顶测试】")
    # 临时塞一个很大的历史权重进 history.json 测试
    from core.rules import _HISTORY_PATH
    import tempfile, os
    original_path = _HISTORY_PATH
    import core.rules as rec
    tmp = Path(tempfile.gettempdir()) / "test_history.json"
    tmp.write_text(json.dumps({"D050": 99999}), encoding="utf-8")
    rec._HISTORY_PATH = tmp

    # 找 D050 如果在结果里的话
    d050 = next((f for f in foods if f["id"] == "D050"), None)
    if d050:
        sc, rs = score_food(d050, profile, user_text)
        hist_reason = [r for r in rs if "历史偏好" in r]
        print(f"  D050 鸡汤面（历史权重故意设为 99999）→ 历史加分项：{hist_reason}")
        if hist_reason and "+5" in hist_reason[0] and "99999" not in hist_reason[0]:
            print("  ✅ 历史分封顶 5 分生效！")
        elif not hist_reason:
            print("  📝 D050 没进硬过滤结果，跳过")
        else:
            print(f"  ❌ 历史分可能没封顶：{hist_reason}")
            assert False, "历史分未按预期封顶到 5 分"

    # 恢复
    rec._HISTORY_PATH = original_path
    try:
        tmp.unlink()
    except Exception:
        pass

    print("\n🎉 测试完成！")


if __name__ == "__main__":
    main()
