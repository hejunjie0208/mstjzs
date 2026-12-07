"""本地规则：硬性过滤 + 打分。

只依赖标准库，不调用大模型，可以单独跑、单独测。

字段兼容说明：
  优先读取「品类大类」「菜系大类」；若某个菜品缺这两个字段（或旧版数据），
  自动回退到「品类」「菜系」以及名称/主要食材，保证两种数据都能正常工作。
  距离字段仍然可选：存在数字或“步行 N 分钟”时参与加分，不存在则跳过。
"""
import json
import re
from datetime import datetime
from pathlib import Path

# 代码启动（导入本模块）时取一次当前时间，作为自动场景的依据
_START_TIME = datetime.now()

_HISTORY_PATH = Path(__file__).resolve().parent.parent / "history.json"


def _load_history_weights():
    """读取 history.json，返回 {菜品id: 权重} 字典；文件缺失/为空/损坏时返回空表。"""
    try:
        data = json.loads(_HISTORY_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return data or {}


def get_time_scene(now=None):
    """按时间推断用餐场景：11:00-12:59 → 午餐，14:00-16:59 → 下午茶，其他时段返回 None。"""
    hour = (now or _START_TIME).hour
    if 11 <= hour < 13:
        return "午餐"
    if 14 <= hour < 17:
        return "下午茶"
    return None


def apply_time_scene(profile, now=None):
    """把时间推断出来的场景写进用户画像；不在上面两个时段则保持原样。"""
    scene = get_time_scene(now)
    if scene:
        profile["用餐场景"] = scene
    return profile


# ---- 通用：关键词是否处于否定语境（“不吃面”不算想吃面）----
_NO_PREFIXES = (
    "不吃", "不喝", "不要", "不想吃", "不想喝", "不想点", "不想来",
    "不太想吃", "不能吃", "不可以吃", "别吃", "别喝", "别点",
    "忌", "免", "没有", "不含",
)


def _negated(text, index):
    """关键词前面紧挨着否定词时，视为否定诉求。"""
    prefix = text[max(0, index - 4):index]
    return any(prefix.endswith(word) for word in _NO_PREFIXES)


def _mentions(text, word):
    """user_text 里是否正面提到某个词（排除“不吃/不要”等否定语境）。"""
    text = text or ""
    start = 0
    while True:
        index = text.find(word, start)
        if index == -1:
            return False
        if not _negated(text, index):
            return True
        start = index + len(word)


# ---- 明确食材识别：用户点名某样食材时，只保留含该食材的菜 ----
_INGREDIENT_TRIGGER = re.compile(
    r"(?:想吃|想喝|想来|吃点|喝点|来点|来份|来碗|来一个|要份|要碗|要个|给我来|有没有)"
    r"(?:点|些|个|份|碗|一份|一碗|一点|一杯|一只)?"
    r"([^，,。.！!？?、；;：\s]{1,12})"
)

# 出现这些词说明是“不要/不想”，不算明确想吃
_NEGATIVE_WORDS = ("不吃", "不喝", "不要", "别", "没有", "忌", "免", "少放")


def _extract_target_ingredient(user_text, foods):
    """从用户原话里识别“明确点名的食材”。

    只在“想吃X / 来点X / 有没有X”这类诉求片段里找，且片段必须命中菜品库里
    真实出现过的食材名（数据驱动，避免把“清淡”“便宜”当成食材）。
    找不到明确食材时返回 None。
    """
    if not user_text:
        return None
    vocab = set()
    for food in foods:
        for key in ("含食材", "主要食材"):
            for ing in food.get(key) or []:
                if ing:
                    vocab.add(ing)
    if not vocab:
        return None

    for match in _INGREDIENT_TRIGGER.finditer(user_text):
        segment = match.group(1)
        # 否定语境：不想吃 / 不要 / 别来，跳过
        if any(word in segment for word in _NEGATIVE_WORDS):
            continue
        if user_text[max(0, match.start() - 1):match.start()] in ("不", "别", "没"):
            continue
        hits = [ing for ing in vocab if ing in segment]
        if hits:
            return max(hits, key=len)
    return None


def _food_has_ingredient(food, target):
    """菜品是否真的含有该食材（只看含食材 / 主要食材，不做模糊联想）。"""
    ingredients = set(food.get("含食材") or []) | set(food.get("主要食材") or [])
    return target in ingredients


# ---- 品类大类：面 / 粉 / 米线 ----
_NOODLE_KEYS = ("米线", "粉", "面")

# 主要食材白名单：避免把“面粉 / 面包 / 面饼”误判成面食
_NOODLE_INGREDIENTS = {
    "面": {"面条", "挂面", "拉面", "意面", "苦荞面", "乌冬面", "刀削面", "面线"},
    "粉": {"米粉", "红薯粉", "河粉", "粉丝", "粉条", "凉粉", "藕粉"},
    "米线": {"米线"},
}

# 名字里带“面”但不是面食的（面包 / 面筋 / 面茶 …），不能放行
_NOT_NOODLE_NAME_PARTS = ("面包", "面筋", "面茶", "面饼", "面粉")


def _requested_noodle_keys(user_text):
    """用户原话里正面提到的面食关键词，如“想吃面” → ["面"]。"""
    return [key for key in _NOODLE_KEYS if _mentions(user_text, key)]


def _noodle_match(food, key):
    """菜品是否属于该关键词对应的面食品类（大类优先，缺失时看名称/主要食材）。"""
    # 1) 品类大类 / 品类
    for field in ("品类大类", "品类"):
        value = str(food.get(field) or "")
        if key not in value:
            continue
        # “面包 / 面筋 / 面茶”不是面食
        if key == "面" and any(part in value for part in _NOT_NOODLE_NAME_PARTS):
            continue
        return True
    # 2) 菜名（面条 / 拉面 / 酸辣粉 / 螺蛳粉 / 过桥米线 …）
    name = str(food.get("名称") or "")
    if key in name:
        if key != "面" or not any(part in name for part in _NOT_NOODLE_NAME_PARTS):
            return True
    # 3) 主要食材白名单
    whitelist = _NOODLE_INGREDIENTS.get(key, set())
    return any(ing in whitelist for ing in (food.get("主要食材") or []))


def _has_rice(food):
    """是否以米饭/糯米/大米为主料（面食诉求下必须坚决排除）。"""
    ingredients = set(food.get("主要食材") or []) | set(food.get("含食材") or [])
    return any(("米饭" in ing or "糯米" in ing or "大米" in ing) for ing in ingredients)


def _is_soup(food):
    """是否汤羹类：大类为“汤羹”或品类为“汤/汤类”。"""
    big = str(food.get("品类大类") or "")
    small = str(food.get("品类") or "")
    return "汤羹" in big or "汤" in big or "汤" in small


# ---- 明确菜系识别：用户点名某个菜系时，只保留该菜系的菜 ----
_CUISINE_BLACKLIST = {"小吃"}  # 这几个值不是菜系，避免误触发硬过滤

_CUISINE_ALIASES = {
    "西餐": ("西式", "西式快餐", "意式", "法式", "美式"),
    "川菜": ("川菜", "川渝"),
    "粤菜": ("粤菜", "粤式"),
    "东北菜": ("东北菜",),
    "日料": ("日式",),
    "日本菜": ("日式",),
    "韩餐": ("韩式",),
    "韩国菜": ("韩式",),
    "家常菜": ("中式家常",),
    "快餐": ("西式快餐",),
}


def _cuisine_values(food):
    """菜品身上的菜系标识集合（菜系大类 + 菜系）。"""
    return {
        value for value in (food.get("菜系大类"), food.get("菜系"))
        if value and value not in _CUISINE_BLACKLIST
    }


def _extract_target_cuisines(user_text, foods):
    """从用户原话里识别“明确点名的菜系”，返回允许的菜系集合；没有则返回空集。

    兼容三种说法：
      1) 菜系名原样出现：川渝 / 中式家常
      2) 用户多说了“菜”字：菜系“东北” ← 用户说“东北菜”
      3) 菜系自带“菜”字：菜系“广西菜” ← 用户说“广西”
    另外补充常见俗称（西餐 → 西式/意式，日料 → 日式）。
    """
    if not user_text:
        return set()
    vocab = set()
    for food in foods:
        vocab |= _cuisine_values(food)
    if not vocab:
        return set()

    allowed = set()
    # 俗称优先：用户说“西餐”，数据里叫“西式 / 意式”
    for alias, values in _CUISINE_ALIASES.items():
        index = user_text.find(alias)
        if index == -1 or _negated(user_text, index):
            continue
        allowed |= (set(values) & vocab)

    # 数据里真实存在的菜系名
    for cuisine in vocab:
        core = cuisine[:-1] if cuisine.endswith("菜") and len(cuisine) > 2 else cuisine
        for token in {cuisine, core, core + "菜"}:
            if not token:
                continue
            index = user_text.find(token)
            if index == -1 or _negated(user_text, index):
                continue
            allowed.add(cuisine)
            break
    return allowed


# ---- 不辣：用户明确说不吃辣时，只保留辣度为“不辣”的菜 ----
_NO_SPICY_PATTERNS = (
    "不吃辣", "不要辣", "不能吃辣", "不可以吃辣",
    "别放辣", "不放辣", "忌辣", "不辣",
)


def _no_spicy(user_text):
    text = user_text or ""
    return any(pattern in text for pattern in _NO_SPICY_PATTERNS)


# ---- 距离：兼容数字或“步行 8 分钟”这类文本，缺失时返回 None ----
def _walk_minutes(food):
    for key in ("步行分钟", "步行时间", "距离分钟", "距离"):
        value = food.get(key)
        if value is None:
            continue
        if isinstance(value, (int, float)):
            return float(value)
        text = str(value)
        match = re.search(r"\d+(?:\.\d+)?", text)
        if not match:
            continue
        # 纯数字，或带“分钟/分”的文本才可比较；纯米数不做换算
        if "分" in text or text.strip() == match.group(0):
            return float(match.group(0))
    return None


def hard_filter(foods, profile, user_text="", user_forbid=None):
    """明确食材 / 明确菜系 / 目标大类 → 忌口 → 预算 → 口味，逐条剔除。
    若对应字段为 null 或空，跳过该条件。

    user_text: 用户原话，用于识别明确诉求，可选。
      - 明确食材（如“想吃蜘蛛”）→ 只保留含该食材的菜；
      - 明确菜系（如“想吃东北菜 / 西餐”）→ 只保留该菜系的菜；
      - 面 / 粉 / 米线 → 只保留对应面食，绝不放行米饭；
      - 汤 → 只放行汤羹类（“汤面”按面食处理，不按汤过滤）。

    user_forbid: 用户手动输入的忌口列表（已按逗号切分、去空格），可选。
      匹配逻辑（任一命中即剔除）：
      - 用户词 精确出现在菜品的「含食材」里
      - 用户词 包含在 菜品的「忌口标签」里（如用户说"香菜"，菜品有"含香菜"）
      - 菜品的「忌口标签」包含 用户词（同上，双向覆盖）
    """
    result = []
    # 忌口可能为 null
    taboos = profile.get("忌口") or []
    # 预算可能为 null；AI 偶尔会把单边写成 [null, 14]，这里归一
    budget = profile.get("预算区间")
    if budget:
        lo, hi = budget[0], budget[1]
        lo = 0 if lo is None else lo      # 下限缺失 → 不设下限
        hi = 9999 if hi is None else hi   # 上限缺失 → 不设上限
        budget = [lo, hi]
    # 口味偏好可能为 null 或空
    taste_pref = profile.get("口味偏好") or []
    # 手动忌口（空列表或 None 时跳过）
    user_forbid = user_forbid or []

    # 明确诉求：食材 / 菜系 / 面食 / 汤 / 不辣
    target_ingredient = _extract_target_ingredient(user_text, foods)
    target_cuisines = _extract_target_cuisines(user_text, foods)
    noodle_keys = _requested_noodle_keys(user_text)
    # “汤面”属于面食诉求，优先级高于汤；只有单纯想喝汤时才做汤类过滤
    want_soup = _mentions(user_text, "汤") and not noodle_keys
    no_spicy = _no_spicy(user_text) or ("辣" in taboos)

    for food in foods:
        # ---- 明确食材优先 ----
        if target_ingredient and not _food_has_ingredient(food, target_ingredient):
            continue

        # ---- 明确菜系优先 ----
        if target_cuisines and not (_cuisine_values(food) & target_cuisines):
            continue

        # ---- 目标大类：面 / 粉 / 米线 ----
        if noodle_keys:
            if _has_rice(food):
                continue
            if not any(_noodle_match(food, key) for key in noodle_keys):
                continue

        # ---- 目标大类：汤 ----
        if want_soup and not _is_soup(food):
            continue

        # ---- 不辣 ----
        if no_spicy and (food.get("辣度") or "不辣") != "不辣":
            continue

        # ---- AI 提取的忌口 ----
        if taboos and (set(food.get("含食材") or []) & set(taboos)):
            continue

        # ---- 用户手动输入的忌口（双保险）----
        if user_forbid:
            in_ings = set(food.get("含食材") or [])
            in_tags = set(food.get("忌口标签") or [])
            skip = False
            for forbid_word in user_forbid:
                # 1) 精确命中含食材
                if forbid_word in in_ings:
                    skip = True
                    break
                # 2) 用户词 被 忌口标签 包含（用户 "香菜" → 标签 "含香菜"）
                if any(forbid_word in t for t in in_tags):
                    skip = True
                    break
                # 3) 忌口标签 被 用户词 包含（用户 "含香菜" → 标签 "香菜"，较少见但防一手）
                if any(t in forbid_word for t in in_tags):
                    skip = True
                    break
            if skip:
                continue

        # ---- 预算 ----
        if budget and not (budget[0] <= food["价格"] <= budget[1]):
            continue
        # ---- 口味 ----
        if taste_pref and not (set(food["口味"]) & set(taste_pref)):
            continue
        result.append(food)
    return result


def _cuisine_hit(food, user_text):
    """打分用：菜品菜系是否命中用户原话（含常见俗称）。"""
    if not user_text:
        return False
    values = _cuisine_values(food)
    if not values:
        return False

    for alias, aliases in _CUISINE_ALIASES.items():
        index = user_text.find(alias)
        if index != -1 and not _negated(user_text, index) and (values & set(aliases)):
            return True

    for cuisine in values:
        if cuisine in user_text:
            return True
        chars = [c for c in cuisine if c.strip()]
        if len(chars) >= 2 and all(c in user_text for c in chars):
            return True
    return False


def _big_cuisine_reason(food, user_text):
    """大类菜系模糊匹配，命中时返回加分理由，否则返回 None。

    为什么单独处理：
      「中餐-地方菜」「中餐-家常/融合」这类名称带有前缀/分隔符，
      精确匹配和逐字匹配都无法命中用户说的“中餐 / 家常”，
      所以这里直接按大类关键字判断。
    """
    if not user_text:
        return None
    big = str(food.get("菜系大类") or "")
    small = str(food.get("菜系") or "")

    # 家常更具体，优先于“中餐”大类
    if "家常" in user_text and ("家常" in big or "家常" in small):
        return "满足家常菜需求+50"
    if "中餐" in user_text and "中餐" in big:
        return "满足中餐大类需求+50"
    return None


def score_food(food, profile, user_text=""):
    """多维度全量打分，返回 (分数, 得分原因列表)。

    user_text 为用户原话：目标大类（面食）、场景、明确菜系、明确食材、
    距离、健康诉求都以原话为准，避免过度依赖 AI 抽取结果。
    """
    apply_time_scene(profile)  # 先把时间推断的场景写进画像
    score = 0
    reasons = []

    # ---- 提取菜品字段 ----
    health_tags = food.get("健康标签") or []
    flavors = food.get("口味") or []
    suitable = food.get("适宜场景") or []
    spiciness = food.get("辣度") or ""
    category = food.get("品类") or ""
    suitable_people = food.get("适合人群") or []
    eat_methods = food.get("就餐方式") or []
    main_ingredients = food.get("主要食材") or []

    # ---- 提取画像字段 ----
    weather = profile.get("天气")
    scene = profile.get("用餐场景")
    need = str(profile.get("今日需求") or "")

    user_text = user_text or ""
    # 原话 + AI 抽取的今日需求，合并后统一做关键词匹配
    text = user_text + " " + need

    # ============================================================
    # 保留原有：天气适配（冷→热食 +20，热→凉食 +20）
    # ============================================================
    if weather == "冷" and food["温度"] == "热":
        score += 20
        reasons.append("热食暖身+20")
    if weather == "热" and food["温度"] == "凉":
        score += 20
        reasons.append("凉食解暑+20")

    # ============================================================
    # 1. 场景匹配（早/中/晚餐等命中适宜场景 +8）
    #    场景来源：用户原话 + 画像（含时间推断）
    # ============================================================
    scenes = {s for s in ("早餐", "午餐", "晚餐", "夜宵", "下午茶") if s in user_text}
    if scene:
        scenes.add(scene)
    hit_scenes = scenes & set(suitable)
    if hit_scenes:
        score += 8
        reasons.append(f"适合{'/'.join(sorted(hit_scenes))}+8分")

    # ============================================================
    # 2. 便捷（最高+5）
    #    用户说“赶时间/带走”，且菜品支持外带/外卖：+5
    # ============================================================
    takeout_keywords = ("赶时间", "带走", "外带", "外卖", "打包")
    if any(m in ("外带", "外卖") for m in eat_methods) and \
       any(kw in text for kw in takeout_keywords):
        score += 5
        reasons.append("支持外带外卖+5分")

    # ============================================================
    # 3. 口味与情绪
    #    - 想吃辣/重口，且菜品中辣/重辣：+20
    #    - 想吃甜，且口味甜或品类为甜品/饮品：+20
    #    - 饿/顶饱/碳水，且品类为主食：+15
    #    - 鲜/好吃/美味/香，且口味含鲜：+10
    # ============================================================
    if any(kw in text for kw in ("辣", "重口")) and not _no_spicy(text) and \
       ("中辣" in spiciness or "重辣" in spiciness):
        score += 20
        reasons.append("满足辣味需求+20分")

    sweet_kw = ("甜", "甜品", "奶茶", "甜点", "蛋糕")
    if any(kw in text for kw in sweet_kw) and \
       ("甜" in flavors or category in ("甜品", "饮品")):
        score += 20
        reasons.append("满足甜品需求+20分")

    if any(kw in text for kw in ("饿", "顶饱", "碳水", "管饱", "能吃饱")) and \
       category == "主食":
        score += 15
        reasons.append("碳水饱腹+15分")

    if any(kw in text for kw in ("鲜", "好吃", "美味", "香")) and \
       "鲜" in flavors:
        score += 10
        reasons.append("口味鲜美+10分")

    # ============================================================
    # 4. 健康标签（仅用户原话提到 减肥/减脂/养生 时才加分，最多+12）
    #    低脂 +6，高蛋白 +6，封顶 12
    # ============================================================
    if any(kw in user_text for kw in ("减肥", "减脂", "养生")):
        health_bonus = 0
        hit_tags = []
        if "低脂" in health_tags:
            health_bonus += 6
            hit_tags.append("低脂")
        if "高蛋白" in health_tags:
            health_bonus += 6
            hit_tags.append("高蛋白")
        health_bonus = min(health_bonus, 12)
        if health_bonus:
            score += health_bonus
            reasons.append(f"{'、'.join(hit_tags)}符合健康需求+{health_bonus}分")

    # ============================================================
    # 5. 目标大类匹配：用户想吃面/粉/米线，菜品属对应大类 +35
    # ============================================================
    noodle_keys = _requested_noodle_keys(user_text)
    if noodle_keys and any(_noodle_match(food, key) for key in noodle_keys):
        score += 35
        reasons.append("匹配面食大类+35分")

    # ============================================================
    # 6. 菜系匹配 → +50
    #    先做大类模糊匹配（中餐 / 家常），再用原有精确/俗称逻辑兜底
    # ============================================================
    big_reason = _big_cuisine_reason(food, user_text)
    if big_reason:
        score += 50
        reasons.append(big_reason)
    elif _cuisine_hit(food, user_text):
        cuisine_name = food.get("菜系") or food.get("菜系大类") or ""
        score += 50
        reasons.append(f"满足{cuisine_name}菜系需求+50分")

    # ============================================================
    # 7. 明确食材狙击：用户原话点名主要食材 → +60（只加一次）
    # ============================================================
    for ing in main_ingredients:
        if ing and ing in user_text:
            score += 60
            reasons.append(f"食材「{ing}」精确匹配+60分")
            break

    # ============================================================
    # 8. 距离加分：步行 <=5 分钟 +5，<=10 分钟 +2
    #    兼容数字与“步行 8 分钟”文本；没有距离字段则跳过
    # ============================================================
    minutes = _walk_minutes(food)
    if minutes is not None:
        if minutes <= 5:
            score += 5
            reasons.append(f"步行{minutes:g}分钟+5分")
        elif minutes <= 10:
            score += 2
            reasons.append(f"步行{minutes:g}分钟+2分")

    # ============================================================
    # 9. 历史偏好分（封顶 +5，避免盖过大类菜系的 +50）
    # ============================================================
    weights = _load_history_weights()
    weight = min(weights.get(food["id"], 0), 5)
    if weight:
        score += weight
        reasons.append(f"符合您的历史偏好 +{weight}")

    # 最后一条固定带上最终得分，方便直接打印/查看
    reasons.append(f"最终得分{score}分")
    return score, reasons
