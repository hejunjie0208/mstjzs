"""校园美食推荐助手 - Streamlit 网页入口

只负责 UI（输入、按钮、展示）与状态管理，业务逻辑全部复用 core/。
必须通过 `streamlit run streamlit_app.py` 启动。
"""
import json
import os
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components

from core.ai_utils import (
    extract_profile, ai_pick, ask_about_recommendations, build_picks_context,
    AI_CONFIG_OK, CONFIG_ERROR_MSG,
)
from core.history_manager import record_action
from core.rules import hard_filter, score_food

# ---------- 三种反馈状态的统一文案 ----------
AI_ERROR_MSG = "⚠️ AI 助手暂时掉线，请检查网络后重试。"
EMPTY_RESULT_MSG = "🔍 没有找到符合条件的菜品，请尝试放宽预算或去掉忌口~"
FOLLOWUP_ERROR_MSG = "抱歉，本次生成失败，请重新提问。"

# 规则最高分低于该阈值时，说明规则没匹配好用户的刁钻需求，触发 AI 兜底
AI_FALLBACK_THRESHOLD = 40

# ---------- 启动时只做一次无副作用的数据加载 ----------
@st.cache_data 
def load_foods():
    path = Path(__file__).resolve().parent / "foods_V3.json"
    return json.loads(path.read_text(encoding="utf-8"))

# ---------- Session state 初始化 ----------
for key, default in [
    ("current_input", ""),          # 当前提交的有效输入文字
    ("current_forbid", []),         # 当前提交的忌口列表（用于判断条件是否被修改）
    ("excluded_ids", []),           # 已推荐过的菜品 id 列表
    ("last_picks", []),             # 最近一次展示的 3 个推荐
    ("last_filtered", []),          # 最近一次 hard_filter 结果
    ("last_profile", None),         # 最近一次抽取的画像
    ("cycle_notice", False),        # 换一批时是否发生循环（用于 toast）
    ("detail_food", None),          # 当前弹窗里的菜品 dict
    ("detail_reason", None),        # 当前弹窗里的推荐理由
    ("confirmed_food", None),       # 用户刚确认的菜品 dict（success 用，消耗后清空）
    ("selected_food", None),        # 用户确认“就这个了”的菜品，追问区的唯一开关
    ("condition_modified", False),  # 用户修改了输入但未重新点击开始推荐的标记
    ("followup_messages", []),      # 追问区的多轮历史 [{"role":..,"content":..}]
    ("picks_context_cache", []),    # 上次推荐菜品的精简 context（给追问用）
    ("focus_chat_input", False),    # 点击"就这个了"后置 True，触发 JS 聚焦 chat_input
    ("locked_food_id", None),       # 用户已"锁定"的菜品 id（就这个了），持久化到换推荐才清
    ("pending_followup", None),     # 刚提交、还没回答的追问（on_submit 写入，主流程消费一次）
]:
    if key not in st.session_state:
        st.session_state[key] = default


# ---------- 两个内部流水线函数（不改 core/）----------
def _diverse_top_k(scored_list, k=3):
    """多样性打散：按分数降序挑，优先覆盖不同的「品类大类」。

    scored_list 必须已按分数降序排好，元素形如 (food, score, reasons)。
    规则：
      1) 顺序往下找，某个品类大类已入选过就跳过，继续找别的大类；
      2) 大类凑不满 k 个时，再用剩下的高分菜直接补齐；
      3) 最终返回刚好 k 个（不足 k 个则返回全部）。
    """
    picked_idx = []
    seen_categories = set()
    for idx, (food, _, _) in enumerate(scored_list):
        if len(picked_idx) >= k:
            break
        category = food.get("品类大类") or food.get("品类") or "未分类"
        if category in seen_categories:
            continue
        seen_categories.add(category)
        picked_idx.append(idx)

    # 大类不够 → 用剩余高分菜补齐
    if len(picked_idx) < k:
        picked_set = set(picked_idx)
        for idx in range(len(scored_list)):
            if len(picked_idx) >= k:
                break
            if idx in picked_set:
                continue
            picked_idx.append(idx)

    return [scored_list[i] for i in picked_idx[:k]]


def run_full_pipeline(user_text, foods, user_forbid=None):
    """完整走一遍四步流水线。

    返回 (status, picks, filtered, profile, error_msg)，status 取值：
      - "ok"       成功选出推荐
      - "empty"    过滤后 0 个菜
      - "ai_error" 大模型接口失败/超时
      - "invalid"  输入无法抽取成饮食画像（如无关/恶意内容）
    """
    try:
        # raise_on_api_error=True：接口失败时抛出异常，由这里统一转成 ai_error
        profile = extract_profile(user_text, raise_on_api_error=True)
    except Exception:
        return "ai_error", [], [], None, None
    if not profile:
        return "invalid", [], [], None, "没太听懂，能再说一遍吗？"
    filtered = hard_filter(foods, profile, user_text=user_text, user_forbid=user_forbid)
    if not filtered:
        return "empty", [], [], profile, None
    scored = [(f, *score_food(f, profile, user_text)) for f in filtered]
    scored.sort(key=lambda x: x[1], reverse=True)

    # ---------- AI 兜底：规则最高分偏低，说明死板规则没贴合用户需求 ----------
    if scored[0][1] < AI_FALLBACK_THRESHOLD:
        try:
            # 只把前 15 名交给大模型，并附带用户原话；ai_pick 内部只接受候选里的 id，防幻觉
            ai_picked = ai_pick([item[0] for item in scored[:15]], profile, user_text)
        except Exception:
            ai_picked = []

        if ai_picked:
            by_id = {f["id"]: (f, score, reasons) for f, score, reasons in scored}
            picks, seen_ids = [], set()
            for food, ai_reason in ai_picked:
                matched = by_id.get(food["id"])
                if not matched or food["id"] in seen_ids:
                    continue
                seen_ids.add(food["id"])
                real_food, score, reasons = matched
                merged_reasons = list(reasons)
                ai_line = f"🤖 AI 慧眼识珠：{ai_reason}"
                # 保留“最终得分”作为最后一条（前端会隐藏它），AI 理由插在它前面
                if merged_reasons and "最终得分" in merged_reasons[-1]:
                    merged_reasons.insert(len(merged_reasons) - 1, ai_line)
                else:
                    merged_reasons.append(ai_line)
                picks.append((real_food, score, merged_reasons))
                if len(picks) >= 3:
                    break
            if picks:
                return "ok", picks, filtered, profile, None

        # AI 报错 / 返回空 / id 全部不合法 → 降级回规则 Top3，保证程序不崩溃
        return "ok", _diverse_top_k(scored, 3), filtered, profile, None

    # 最高分足够高：走原本的规则 + 多样性打散，不调用大模型（省额度）
    picks = _diverse_top_k(scored, 3)
    return "ok", picks, filtered, profile, None

def pick_next_batch(filtered, profile, user_text, excluded_ids):
    """只挑没推过的菜，最多 3 个；全部推完返回空列表，绝不重复推荐。
    走纯本地规则打分（不调大模型），秒出结果。
    返回 (picks, 是否已推完)。"""
    if not filtered:
        return [], True
    excluded = set(excluded_ids)
    fresh = [f for f in filtered if f["id"] not in excluded]
    if not fresh:
        return [], True
    scored = [(f, *score_food(f, profile, user_text)) for f in fresh]
    scored.sort(key=lambda x: x[1], reverse=True)
    return _diverse_top_k(scored, 3), False

# ---------- UI 小工具（不动业务逻辑）----------
_FOOD_EMOJI_MAP = [
    ("饮", "🥤"), ("奶茶", "🧋"), ("咖啡", "☕"), ("水", "💧"),
    ("火锅", "🍲"), ("锅", "🍲"), ("汤", "🍲"),
    ("面", "🍜"), ("粉", "🍜"), ("拉面", "🍜"),
    ("饭", "🍚"), ("盖浇", "🍚"),
    ("饺", "🥟"), ("包子", "🥟"), ("馒头", "🥟"),
    ("烤", "🍢"), ("串", "🍢"),
    ("炸鸡", "🍗"), ("鸡", "🍗"),
    ("沙拉", "🥗"), ("菜", "🥗"),
    ("甜点", "🍰"), ("蛋糕", "🍰"), ("冰淇淋", "🍦"),
    ("鱼", "🐟"), ("海鲜", "🦐"),
    ("披萨", "🍕"), ("三明治", "🥪"), ("汉堡", "🍔"),
]

def _food_emoji(name):
    for kw, emoji in _FOOD_EMOJI_MAP:
        if kw in name:
            return emoji
    return "🍽️"


@st.dialog("菜品详情")
def show_detail(food, score, reasons, foods):
    # ---- 菜品图片（居中，宽度 400px 上限）----
    image_path = Path(__file__).resolve().parent / "images" / f"{food['id']}.jpg"
    if image_path.exists():
        left_spacer, img_col, right_spacer = st.columns([1, 3, 1])
        with img_col:
            st.image(str(image_path), use_container_width=True, width=400)
    else:
        st.info("暂无图片")

    if food.get("推荐语"):
        st.markdown(
            f"<span style='font-family:SimSun,\"宋体\",serif;font-weight:bold;"
            f"font-size:18px;color:#5A3E1B;'>🍴 {food['推荐语']}</span>",
            unsafe_allow_html=True,
        )

    st.markdown(
        f"## {_food_emoji(food['名称'])} {food['名称']}　💰 ¥{food['价格']}"
        f" <span style='color:#FF6B35;font-size:22px;'>⭐ {score}分</span>",
        unsafe_allow_html=True,
    )
    display_reasons = reasons[:-1] if reasons and "最终得分" in reasons[-1] else reasons
    st.info("**推荐理由：**\n" + "  \n".join(f"• {r}" for r in display_reasons))
    st.divider()

    # 两列排布属性
    left, right = st.columns(2)
    attrs_left = [
        ("菜系", food.get("菜系")),
        ("品类", food.get("品类")),
        ("温度", food.get("温度")),
        ("辣度", food.get("辣度")),
    ]
    attrs_right = [
        ("口味", "、".join(food.get("口味", [])) or "—"),
        ("油腻度", food.get("油腻度")),
        ("距离", food.get("距离")),
        ("适宜场景", "、".join(food.get("适宜场景", [])) or "—"),
    ]
    with left:
        for k, v in attrs_left:
            st.write(f"**{k}：** {v or '—'}")
    with right:
        for k, v in attrs_right:
            st.write(f"**{k}：** {v or '—'}")

    # 健康标签 + 忌口
    if food.get("健康标签"):
        st.write(f"🏷️ **健康标签：** {'、'.join(food['健康标签'])}")
    if food.get("忌口标签"):
        st.write(f"⚠️ **注意：** {'、'.join(food['忌口标签'])}")

    # ---- 推荐搭配 ----
    pair_ids = food.get("推荐搭配") or []
    if pair_ids:
        pair_map = {f["id"]: f for f in foods}
        pairs = [pair_map[pid] for pid in pair_ids if pid in pair_map]
        if pairs:
            st.markdown(
                "<div style='border-top:1px solid #D9D0C1;margin:28px 0 18px 0;'></div>",
                unsafe_allow_html=True,
            )
            st.write("🍽️ **推荐搭配**")
            cols = st.columns(len(pairs), vertical_alignment="center")
            for col, p in zip(cols, pairs):
                with col:
                    p_img = Path(__file__).resolve().parent / "images" / f"{p['id']}.jpg"
                    if p_img.exists():
                        st.image(str(p_img), use_container_width=True)
                    st.markdown(
                        f"{_food_emoji(p['名称'])} {p['名称']}　💰 ¥{p['价格']}"
                    )

    st.divider()
    if st.button("✅ 就这个了", type="primary", use_container_width=True):
        record_action(food["id"], "confirm")
        st.session_state.confirmed_food = food
        st.session_state.selected_food = food            # 打开底部追问区
        st.session_state.locked_food_id = food["id"]   # 锁定当前菜，后续追问重点围绕它
        st.session_state.detail_food = None
        st.session_state.detail_reason = None
        st.session_state.focus_chat_input = True
        st.toast("✅ 已为您记下！请在下方框内继续问我，比如『配个饮料』", icon="🎉")
        st.rerun()


# ---------- 页面结构 ----------
st.set_page_config(page_title="校园美食推荐助手", page_icon="🍽️")

# 云端未配置 Secrets、本地也没有 .env 时，友好提示而不是崩溃
if not AI_CONFIG_OK:
    st.error(CONFIG_ERROR_MSG)
    st.stop()

st.markdown("""
<style>
    /* 整体背景换成暖暖的米黄色 */
    .stApp {
        background-color: #FFF8E7;
    }
    /* 输入框背景稍微加深一点 */
    .stTextArea textarea,
    .stTextInput input {
        background-color: #F3EAD3 !important;
        resize: none !important;
    }
    /* 侧边栏也跟上，保持一致 */
    section[data-testid="stSidebar"] {
        background-color: #FFF5E1;
    }
    /* 主按钮：实心红，最醒目 */
    div[data-testid="stButton"] button[data-testid="stBaseButton-primary"],
    div[data-testid="stFormSubmitButton"] button[data-testid="stBaseButton-primary"] {
        background-color: #E6392F !important;
        border: 1px solid #E6392F !important;
        color: #FFFFFF !important;
        font-weight: 700 !important;
    }
    div[data-testid="stButton"] button[data-testid="stBaseButton-primary"]:hover,
    div[data-testid="stFormSubmitButton"] button[data-testid="stBaseButton-primary"]:hover {
        background-color: #C92C23 !important;
        border-color: #C92C23 !important;
    }
    /* 次按钮：线框浅色，弱化视觉 */
    div[data-testid="stButton"] button[data-testid="stBaseButton-secondary"] {
        background-color: transparent !important;
        border: 1.5px solid #D8C7A8 !important;
        color: #8A6D4B !important;
        font-weight: 500 !important;
    }
    div[data-testid="stButton"] button[data-testid="stBaseButton-secondary"]:hover {
        border-color: #B99A6B !important;
        color: #6B5237 !important;
    }
    /* 灰色分割线 */
    hr {
        border-color: #D9D0C1 !important;
    }
    /* 追问区：白色卡片，与米黄背景拉开层次 */
    .st-key-followup_panel {
        background-color: #FFFFFF;
        border: 1px solid #E5E7EB;
        border-radius: 12px;
        padding: 20px;
    }
    /* 开启新话题：白底 + 蓝色边框文字，融入白色卡片 */
    .st-key-reset_topic_btn div[data-testid="stButton"] button[data-testid="stBaseButton-secondary"] {
        background-color: #FFFFFF !important;
        border: 1px solid #3B82F6 !important;
        color: #3B82F6 !important;
        font-weight: 600 !important;
        font-size: 14px !important;
        white-space: nowrap !important;
        padding-left: 10px !important;
        padding-right: 10px !important;
    }
    .st-key-reset_topic_btn div[data-testid="stButton"] button[data-testid="stBaseButton-secondary"]:hover {
        background-color: #EFF6FF !important;
        border-color: #2563EB !important;
        color: #2563EB !important;
    }
</style>
""", unsafe_allow_html=True)

st.title("🍽️ 校园美食推荐助手")
st.caption("说一句今天的情况，AI 帮你挑好吃的")

foods = load_foods()

# 输入区（不再包在 st.form 里：只有控件触发 rerun，才能实时感知“条件已修改”）
# 主输入框
user_text = st.text_area(
    "今天怎么样？",
    placeholder="比如：我想吃辣的，预算20，要有肉",
    label_visibility="collapsed",
    height=100,
    key="user_text_input",
)

# 手动忌口输入框（单行）
forbid_text = st.text_input(
    "🚫 有什么忌口吗？（用逗号分隔，如：香菜,牛肉）",
    placeholder="有什么忌口的吗？（如：香菜,牛肉）",
    label_visibility="collapsed",
    key="forbid_input",
)

# 开始推荐按钮
start_clicked = st.button("🍽️ 开始推荐", type="primary", use_container_width=True)

# 解析忌口文本
user_forbid = [w.strip() for w in forbid_text.replace("，", ",").split(",") if w.strip()]

# 换一批按钮
retry_clicked = st.button("🔄 换一批", use_container_width=True)

# ---- 条件变更检测：输入框 / 忌口框改了但还没点开始推荐 ----
typed_text = (user_text or "").strip()
changed = bool(st.session_state.current_input) and (
    typed_text != st.session_state.current_input
    or user_forbid != st.session_state.current_forbid
)
if not start_clicked:
    st.session_state.condition_modified = changed
    if changed:
        # 立刻隐藏旧卡片，并切断旧追问，避免旧结果误导用户
        st.session_state.last_picks = []
        st.session_state.selected_food = None
        st.session_state.picks_context_cache = []
        st.session_state.followup_messages = []
        st.session_state.locked_food_id = None
        st.session_state.pending_followup = None

# ---- 开始推荐分支 ----
if start_clicked:
    stripped = (user_text or "").strip()
    if not stripped:
        st.warning("请输入点什么再开始推荐~")
    else:
        st.session_state.condition_modified = False
        condition_changed = (
            stripped != st.session_state.current_input
            or user_forbid != st.session_state.current_forbid
        )
        st.session_state.current_forbid = user_forbid
        if condition_changed:
            st.session_state.current_input = stripped
            st.session_state.excluded_ids = []
            # 立刻清空上一轮的所有结果，避免等待 AI 时页面残留旧推荐
            st.session_state.last_picks = []
            st.session_state.last_filtered = []
            st.session_state.last_profile = None
            st.session_state.picks_context_cache = []
            st.session_state.followup_messages = []
            st.session_state.locked_food_id = None
            st.session_state.pending_followup = None
            st.session_state.confirmed_food = None
            st.session_state.selected_food = None
            st.session_state.focus_chat_input = False
            st.session_state.detail_food = None
            st.session_state.detail_reason = None
        pool = [f for f in foods if f["id"] not in st.session_state.excluded_ids]
        if not pool:
            st.info("符合条件的菜都推完啦，换个词再问问我吧！")
            st.session_state.last_picks = []
            st.session_state.selected_food = None
            st.session_state.picks_context_cache = []
        else:
            with st.spinner("AI 正在为你挑选…"):
                try:
                    status, picks, filtered, profile, msg = run_full_pipeline(
                        stripped, pool, user_forbid=user_forbid
                    )
                except Exception:
                    status, picks, filtered, profile, msg = "ai_error", [], [], None, None

            if status == "ai_error":
                st.error(AI_ERROR_MSG)
                st.session_state.last_picks = []
                st.session_state.last_filtered = []
                st.session_state.last_profile = None
                st.session_state.selected_food = None
                st.session_state.picks_context_cache = []
            elif status == "invalid":
                st.warning(msg)
                st.session_state.last_picks = []
                st.session_state.selected_food = None
                st.session_state.picks_context_cache = []
            elif status == "empty":
                st.warning(EMPTY_RESULT_MSG)
                st.session_state.last_picks = []
                st.session_state.last_filtered = []
                st.session_state.last_profile = None
                st.session_state.selected_food = None
                st.session_state.picks_context_cache = []
            else:
                st.session_state.last_picks = picks
                st.session_state.last_filtered = filtered
                st.session_state.last_profile = profile
                st.session_state.picks_context_cache = build_picks_context(picks)
                # 新一轮推荐：彻底切断上一轮的追问上下文
                st.session_state.selected_food = None
                st.session_state.followup_messages = []
                st.session_state.locked_food_id = None
                st.session_state.pending_followup = None
                st.session_state.focus_chat_input = False
                st.session_state.confirmed_food = None
                for food, _, _ in picks:
                    if food["id"] not in st.session_state.excluded_ids:
                        st.session_state.excluded_ids.append(food["id"])

# ---- 换一批分支 ----
if retry_clicked:
    if st.session_state.condition_modified:
        st.warning("条件已修改，请先点击【开始推荐】再换一批。")
    elif not st.session_state.last_filtered or not st.session_state.last_profile:
        st.warning("请先输入需求点击开始推荐，然后再换哦！")
    else:
        with st.spinner("AI 再挑一批…"):
            picks, exhausted = pick_next_batch(
                st.session_state.last_filtered,
                st.session_state.last_profile,
                st.session_state.current_input,
                st.session_state.excluded_ids,
            )
        if picks:
            st.session_state.last_picks = picks
            st.session_state.picks_context_cache = build_picks_context(picks)
            # 换一批：彻底切断上一轮的追问上下文
            st.session_state.selected_food = None
            st.session_state.followup_messages = []
            st.session_state.locked_food_id = None
            st.session_state.pending_followup = None
            st.session_state.focus_chat_input = False
            st.session_state.confirmed_food = None
            for food, _, _ in picks:
                if food["id"] not in st.session_state.excluded_ids:
                    st.session_state.excluded_ids.append(food["id"])
            st.session_state.cycle_notice = False
        else:
            st.session_state.cycle_notice = exhausted

# ---- 条件已修改提示（旧卡片已隐藏，提示重新推荐）----
if st.session_state.condition_modified:
    st.info("💡 条件已修改，请重新点击【开始推荐】")

# ---- 展示区 ----
if st.session_state.last_picks:
    st.subheader("今日推荐")
    for i, (food, score, reasons) in enumerate(st.session_state.last_picks, 1):
        with st.container(border=True):
            st.markdown(
                f"<div style='font-size:22px;font-weight:800;color:#3E2A14;line-height:1.4;'>"
                f"{i}. {_food_emoji(food['名称'])} {food['名称']}"
                f"<span style='font-size:18px;font-weight:700;color:#7A5C34;'>　¥{food['价格']}</span>"
                f"<span style='font-size:18px;font-weight:800;color:#FF6B35;'>　⭐ {score}分</span>"
                f"</div>",
                unsafe_allow_html=True,
            )
            if food.get("推荐语"):
                st.markdown(
                    f"<span style='font-family:SimSun,\"宋体\",serif;font-weight:bold;"
                    f"font-size:16px;color:#5A3E1B;'>🍴 {food['推荐语']}</span>",
                    unsafe_allow_html=True,
                )
            col1, col2 = st.columns([1, 2], vertical_alignment="center")
            image_path = str(Path(__file__).resolve().parent / "images" / f"{food['id']}.jpg")
            with col1:
                if os.path.exists(image_path):
                    st.image(image_path, use_container_width=True)
                else:
                    st.info("暂无图片")
            with col2:
                display_reasons = reasons[:-1] if reasons and "最终得分" in reasons[-1] else reasons
                reason_text = "  \n".join(f"• {r}" for r in display_reasons)
                st.info(reason_text)
            _, left_b, right_b, _ = st.columns([1, 2, 2, 1], vertical_alignment="center")
            with left_b:
                if st.button("🔎 查看详情", key=f"detail_{food['id']}", use_container_width=True):
                    record_action(food["id"], "view")
                    st.session_state.detail_food = food
                    st.session_state.detail_reason = reasons
                    show_detail(food, score, reasons, foods)
            with right_b:
                if st.button("✅ 就这个了", key=f"confirm_{food['id']}", type="primary", use_container_width=True):
                    record_action(food["id"], "confirm")
                    st.session_state.confirmed_food = food
                    st.session_state.selected_food = food             # 打开底部追问区
                    st.session_state.locked_food_id = food["id"]   # 锁定当前菜，后续追问重点围绕它
                    st.session_state.detail_food = None
                    st.session_state.detail_reason = None
                    st.session_state.focus_chat_input = True
                    st.toast("✅ 已为您记下！请在下方框内继续问我，比如『配个饮料』", icon="🎉")
                    st.rerun()

# ---------- 追问 / 多轮对话区（只在点击“就这个了”之后出现）----------
# 这一段必须在“今日推荐” for 循环完全结束之后，且不能嵌在 last_picks 分支里面，
# 否则换一批时容易把推荐卡片错误地渲染进底部白色追问卡片。
selected_food = st.session_state.selected_food
if selected_food and st.session_state.picks_context_cache:
    st.divider()

    # 提交时只把问题放进队列；真正的请求由下方卡片消费一次。
    # 不读 chat_input 的返回值，避免服务端 rerun 时又拿到上一轮的旧值而重复请求 AI。
    def _queue_followup() -> None:
        raw = st.session_state.get("followup_chat")
        text = raw.strip() if isinstance(raw, str) else ""
        if text:
            st.session_state.pending_followup = text

    st.chat_input(
        "想要搭配菜品吗？或者问问别的…",
        key="followup_chat",
        on_submit=_queue_followup,
    )

    with st.container(key="followup_panel"):
        head_col, reset_col = st.columns([3, 1], vertical_alignment="center")
        with head_col:
            st.subheader("💬 追问一下")
            st.caption("围绕这 3 个推荐继续问，比如：哪个热量低？帮我配个喝的？")
        with reset_col:
            if st.button(
                "🔄 开启新话题",
                key="reset_topic_btn",
                use_container_width=True,
                help="清空对话历史，保留今日推荐菜品",
            ):
                # 对话历史变量：followup_messages；另有待回答队列与聚焦提示一并清空
                st.session_state.followup_messages = []
                st.session_state.pending_followup = None
                st.session_state.focus_chat_input = False
                st.rerun()

        # 用户刚点击"就这个了"，在聊天框上方加一句绿色提示
        if st.session_state.get("focus_chat_input"):
            st.success("✅ 已确认，请在下方输入框继续追问我~")
            st.session_state.focus_chat_input = False

        # 历史消息渲染（每次 rerun 都从 session_state 重新画）
        for msg in st.session_state.followup_messages:
            with st.chat_message(msg["role"]):
                st.markdown(msg["content"])

        # 消费本次待回答的追问：取出后立刻清空，保证只请求一次、不再 rerun
        pending = st.session_state.get("pending_followup")
        if pending:
            st.session_state.pending_followup = None
            st.session_state.followup_messages.append({"role": "user", "content": pending})
            with st.chat_message("user"):
                st.markdown(pending)

            history_tuples = [
                (m["role"], m["content"])
                for m in st.session_state.followup_messages[:-1]
            ]
            with st.spinner("AI 思考中…"):
                # 找出锁定的菜品（如果有），告诉 AI 重点围绕它回答
                locked_food = None
                _lid = st.session_state.get("locked_food_id")
                if _lid:
                    for _f in st.session_state.picks_context_cache:
                        if _f["id"] == _lid:
                            locked_food = _f
                            break
                try:
                    answer = ask_about_recommendations(
                        prev_user_text=st.session_state.current_input,
                        picks_context=st.session_state.picks_context_cache,
                        follow_up=pending,
                        history=history_tuples[-6:],
                        locked_food=locked_food,
                    )
                except Exception:
                    answer = None

            answer_text = answer or FOLLOWUP_ERROR_MSG
            st.session_state.followup_messages.append({"role": "assistant", "content": answer_text})
            with st.chat_message("assistant"):
                st.markdown(answer_text)
elif st.session_state.last_picks:
    # 换了一批但还没点“就这个了”：底部保持干净，只留一句引导
    st.caption("想要搭配菜品吗？先点上方「✅ 就这个了」，再继续问我～")

# ---- 换一批 toast ----
if st.session_state.cycle_notice:
    st.toast("符合条件的菜都推完啦，换个词再问问我吧！", icon="⚠️")
    st.session_state.cycle_notice = False

# ---- 用户确认 success ----
if st.session_state.confirmed_food:
    f = st.session_state.confirmed_food
    st.success(f"太棒了！已为您记下「{f['名称']}」（¥{f['价格']}），下次优先推荐 ✨")
    st.session_state.confirmed_food = None

# ---------- 快捷输入：Enter 提交 / Ctrl+Enter、Shift+Enter 换行 ----------
# 注入到页面最底部；用 300ms 轮询给 Streamlit 动态重渲染出来的输入框补绑事件。
# 注意：Streamlit 的 text_area 只在“失去焦点”或“Ctrl+Enter”时才把值提交给后端，
# 输入框没有真正获得焦点时 blur() 是空操作 → 后端拿到的还是空字符串。
# 所以 Enter 时先同步受控组件值，再补一次合成的 Ctrl+Enter 走 Streamlit 自己的提交路径，
# 最后才点击“开始推荐”，保证提交的是用户刚输入的内容。
components.html(
    """
    <script>
    (function () {
      const win = window.parent;
      const doc = win.document;

      // 精准查找“开始推荐”按钮并点击；按钮暂时被禁用时短暂重试
      function clickStart(retry) {
        const buttons = doc.querySelectorAll('button');
        for (const btn of buttons) {
          const text = (btn.innerText || btn.textContent || '').replace(/\\s+/g, '');
          if (text.indexOf('开始推荐') !== -1 && !btn.disabled) {
            btn.click();
            return true;
          }
        }
        if ((retry || 0) > 0) {
          setTimeout(function () { clickStart(retry - 1); }, 150);
        }
        return false;
      }

      // 用原生 setter 写值 + 派发 input/change，让 React 受控组件同步到最新值
      function setNativeValue(el, value) {
        try {
          const proto = el.tagName === 'TEXTAREA'
            ? win.HTMLTextAreaElement.prototype
            : win.HTMLInputElement.prototype;
          const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
          setter.call(el, value);
          el.dispatchEvent(new win.Event('input', { bubbles: true }));
          el.dispatchEvent(new win.Event('change', { bubbles: true }));
        } catch (err) {}
      }

      // 把输入框当前显示的内容同步进 Streamlit 的受控组件状态
      function syncValue(el) {
        setNativeValue(el, el.value);
        // 已经聚焦时，失焦会触发 Streamlit 的 onBlur 提交
        try { el.blur(); } catch (err) {}
      }

      // 在光标处插入换行（Streamlit 原生会把 Ctrl+Enter 当成提交，这里改成真正的换行）
      function insertNewline(el) {
        const start = el.selectionStart === null ? el.value.length : el.selectionStart;
        const end = el.selectionEnd === null ? el.value.length : el.selectionEnd;
        setNativeValue(el, el.value.slice(0, start) + '\\n' + el.value.slice(end));
        try { el.selectionStart = el.selectionEnd = start + 1; } catch (err) {}
      }

      // 再补一次合成的 Ctrl+Enter，让 Streamlit 走它自带的提交逻辑
      //（输入框没被聚焦过时，只有这条路径能把值交给后端）
      function commitByStreamlit(el) {
        try {
          const evt = new win.KeyboardEvent('keydown', {
            key: 'Enter', code: 'Enter', keyCode: 13, which: 13,
            ctrlKey: true, bubbles: true, cancelable: true
          });
          evt.__enterSubmitCommit = true;   // 标记：放行给 Streamlit，不要被本脚本拦截
          el.dispatchEvent(evt);
        } catch (err) {}
      }

      function handleEnter(el) {
        syncValue(el);
        setTimeout(function () { commitByStreamlit(el); }, 120);
        setTimeout(function () { clickStart(8); }, 380);
      }

      function bind(el) {
        if (!el || el.dataset.enterSubmitBound === '1') return;
        el.dataset.enterSubmitBound = '1';
        el.addEventListener('keydown', function (e) {
          if (e.__enterSubmitCommit) return;               // 本脚本自己派发的提交事件
          if (e.key !== 'Enter') return;
          // 中文输入法正在选词时，不拦截回车
          if (e.isComposing || e.keyCode === 229) return;
          const isTextArea = el.tagName === 'TEXTAREA';
          // Ctrl / Cmd + Enter：多行框里插入换行（不让 Streamlit 当成提交）
          if (isTextArea && (e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey) {
            e.preventDefault();
            e.stopPropagation();
            insertNewline(el);
            return;
          }
          // Shift + Enter：交给浏览器原生换行
          if (e.ctrlKey || e.shiftKey || e.altKey || e.metaKey) return;
          e.preventDefault();
          handleEnter(el);
        });
      }

      function scan() {
        doc.querySelectorAll('div[data-testid="stTextArea"] textarea')
          .forEach(function (el) { bind(el); });
        doc.querySelectorAll('div[data-testid="stTextInput"] input')
          .forEach(function (el) { bind(el); });
      }

      scan();
      setInterval(scan, 300);
    })();
    </script>
    """,
    height=0,
)

