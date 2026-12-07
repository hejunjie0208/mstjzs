"""大模型相关：客户端配置、调试打印、画像抽取（含恶意拦截）、AI 精选。

所有"跟大模型说话"的逻辑都集中在这里；app.py 只负责终端交互。
"""
import json
import os
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI

# ======================== 配置开关 ========================
VERBOSE = False  # True 时打印 [1][2][3][4] 中间过程；False 时只输出最终推荐
# =========================================================

# 读取项目根目录的 .env；已有环境变量优先
load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)

CONFIG_ERROR_MSG = "⚠️ 未配置大模型 API 密钥，请在本地配置 .env 或云端配置 Secrets"


def _resolve_config(name):
    """优先读取 Streamlit Secrets（云端），取不到再回退环境变量 / .env（本地）。"""
    try:
        import streamlit as st
        value = st.secrets[name]
        if value not in (None, ""):
            return str(value).strip()
    except Exception:
        # 本地没有 secrets.toml，或没有该 key，都会走到这里
        pass
    return os.environ.get(name, "").strip()


COURSE_API_KEY = _resolve_config("COURSE_API_KEY")
COURSE_BASE_URL = _resolve_config("COURSE_BASE_URL")
COURSE_MODEL = _resolve_config("COURSE_MODEL")

AI_CONFIG_OK = all((COURSE_API_KEY, COURSE_BASE_URL, COURSE_MODEL))

client = None
MODEL = COURSE_MODEL or None
if AI_CONFIG_OK:
    client = OpenAI(
        api_key=COURSE_API_KEY,
        base_url=COURSE_BASE_URL,
        timeout=30.0,
        max_retries=0,
    )


def vprint(*args, **kwargs):
    """VERBOSE=True 时才打印的调试函数"""
    if VERBOSE:
        print(*args, **kwargs)


def _slice_json(text, start_char, end_char):
    """从文本里截取 start_char 到最后一个 end_char，防 markdown 代码块包裹。
    截不到时抛出 ValueError，由调用方统一当解析失败处理。"""
    return text[text.index(start_char): text.rindex(end_char) + 1]


# ---------------- 第1步：AI 抽取饮食画像 ----------------
def extract_profile(user_text, raise_on_api_error=False):
    """把用户一句话发给 AI，抽取成结构化 JSON 画像。
    返回 dict 或 None（解析失败/恶意输入时）。

    raise_on_api_error=True 时，接口调用失败会抛出原始异常，
    便于网页端区分“AI 掉线”和“没听懂”。
    """
    if client is None:
        if raise_on_api_error:
            raise RuntimeError(CONFIG_ERROR_MSG)
        return None
    system_prompt = (
        "你是校园美食推荐助手的信息抽取模块。\n"
        "——如果用户输入明显与饮食无关、恶意、极端或不当内容（如吃人、毒药、"
        "暴力、违法等），直接返回 JSON：{\"恶意\": true}\n"
        "——如果是正常饮食相关询问，抽取饮食画像，字段：口味偏好[]、忌口[]、"
        "预算区间[lo,hi]、距离容忍、今日需求、用餐场景、天气。没提到的字段填 null 或空数组。\n"
        "口味偏好只能从这些值里选：辣、咸、酸、甜、鲜、清淡、香、麻。"
        "其他描述（如热乎、少油）放今日需求，不要放口味偏好。\n"
        "用餐场景只能从这些值里选：早餐、午餐、晚餐、夜宵。"
        "天气只能填 冷 或 热，没提到填 null。\n"
        "预算区间必须是两个整数 [lo,hi]，不能出现 null。"
        "若用户只说上限，下限填 0；只说下限，上限填 9999；完全没提填 null。\n"
        "只输出 JSON，不要解释。"
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_text},
    ]
    try:
        resp = client.chat.completions.create(
            model=MODEL, messages=messages, temperature=0.1,
        )
    except Exception as e:
        vprint(f"  [AI 抽取] 接口失败：{e}")
        if raise_on_api_error:
            raise
        return None

    try:
        text = resp.choices[0].message.content.strip()
        # 容错：截取第一个 { 到最后一个 }，防 markdown 代码块
        profile = json.loads(_slice_json(text, "{", "}"))
        # 恶意 / 无关输入 → 视为抽取失败，让上层重新提问
        if isinstance(profile, dict) and profile.get("恶意") is True:
            vprint("  [AI 抽取] 检测到恶意/无关输入")
            return None
        return profile
    except Exception as e:
        vprint(f"  [AI 抽取] 解析失败：{e}")
        return None


# ---------------- 第4步：AI 精选 3 个 ----------------
def ai_pick(top5, profile, user_text):
    """把 Top5 + 画像 + 用户原话 发给 AI，挑 3 个并给一句话理由。
    返回 [(food, 理由)] 列表；失败返回空列表。"""
    candidates = [
        {"id": f["id"], "名称": f["名称"], "价格": f["价格"],
         "口味": f.get("口味", []), "温度": f.get("温度"),
         "油腻度": f.get("油腻度"), "品类": f.get("品类"),
         "菜系": f.get("菜系"), "品类大类": f.get("品类大类"),
         "推荐语": f.get("推荐语") or ""}
        for f in top5
    ]
    user_content = json.dumps(
        {"用户原话": user_text, "饮食画像": profile, "候选菜品": candidates},
        ensure_ascii=False,
    )
    messages = [
        {"role": "system", "content": (
            "你是校园美食推荐助手。根据用户的饮食画像、今日需求和天气，"
            "从候选菜品中挑最合适的 3 个，每个给一句话理由。"
            "候选菜品的『推荐语』字段是菜品的亮点描述，请参考它，结合用户画像，"
            "用一两句话写出为什么推荐给该用户。"
            "【硬性要求】理由必须严格不超过15个汉字，写多了直接不合格。"
            "只输出 JSON 数组，不要多余解释，格式：[{\"id\":\"...\",\"理由\":\"...\"}]"
        )},
        {"role": "user", "content": user_content},
    ]
    try:
        resp = client.chat.completions.create(
            model=MODEL, messages=messages, temperature=0.3,
        )
        text = resp.choices[0].message.content.strip()
        picks = json.loads(_slice_json(text, "[", "]"))
        by_id = {f["id"]: f for f in top5}
        result = []
        for p in picks:
            fid = p["id"]
            if fid in by_id:  # 只接受 Top5 里的 id，防幻觉
                # 理由截断到15字，防 AI 不听话
                reason = p["理由"][:15]
                result.append((by_id[fid], reason))
        return result
    except Exception as e:
        vprint(f"  [AI 精选] 失败：{e}")
        return []


# ---------------- 第5步：追问 / 多轮对话 ----------------
def ask_about_recommendations(prev_user_text, picks_context, follow_up,
                              history=None, locked_food=None):
    """把上一轮用户输入 + 上一轮推荐菜品 + 本轮追问 + 可选历史 发给大模型。
    返回自然语言回答 str；失败返回 None。

    picks_context: [{id, 名称, 价格, 口味, 辣度, 温度, 品类, 推荐语, 主要食材}, ...]
    history: [(role, content), ...] 最近几轮历史，可选。
    locked_food: dict 或 None —— 用户已"就这个了"锁定的那道菜；非 None 时 prompt 切换为专项模式。
    """
    if client is None:
        return None
    if locked_food:
        system_prompt = (
            "你是校园美食助手的专属菜品顾问。用户已经从推荐列表里锁定了一道菜，"
            "后续所有追问都应优先围绕这道锁定的菜品来回答，其它推荐菜品仅作为次要参考，"
            "不得喧宾夺主。\n"
            "回答语气要像专项服务专员，自然、口语化，每次不超过 120 字。\n"
            "如果用户的问题明显偏离锁定菜品，礼貌提醒：我们目前优先聊您锁定的这道菜哦~"
        )
    else:
        system_prompt = (
            "你是校园美食推荐助手。用户已经拿到 3 个菜品推荐，现在围绕这些菜进行追问。"
            "请结合用户最初的需求、三个菜品的信息和本次追问，用自然、口语化的中文回答，"
            "每次回答不超过 120 字。如果问题与这三个菜无关或不适合回答，请温和引导。"
        )

    context = {
        "用户最初的需求": prev_user_text,
        "本轮追问": follow_up,
        "当前推荐的菜品": picks_context,
    }
    if locked_food:
        context["用户锁定的菜品（重点围绕它回答）"] = locked_food

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
    ]
    # 把历史插在中间（system 和当前 user 之间），保留上下文连贯性
    if history:
        prev = []
        for role, content in history:
            if role in ("user", "assistant"):
                prev.append({"role": role, "content": content})
        # 历史插在 system 和当前 user 之间
        messages = [messages[0]] + prev + [messages[1]]
    try:
        resp = client.chat.completions.create(
            model=MODEL, messages=messages, temperature=0.7,
        )
        return resp.choices[0].message.content.strip()
    except Exception as e:
        vprint(f"  [AI 追问] 失败：{e}")
        return None


def build_picks_context(picks):
    """把 run_full_pipeline 返回的 picks 列表精简成 ask_about_recommendations 需要的 context 格式。"""
    out = []
    for food, score, reasons in picks:
        out.append({
            "id": food["id"],
            "名称": food["名称"],
            "价格": food["价格"],
            "口味": food.get("口味", []),
            "辣度": food.get("辣度"),
            "温度": food.get("温度"),
            "品类": food.get("品类"),
            "推荐语": food.get("推荐语") or "",
            "主要食材": food.get("主要食材", []),
        })
    return out
