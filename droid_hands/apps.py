from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional, Tuple


@dataclass(frozen=True)
class AppProfile:
    """
    Verified UI profile for an Android chat app on 1080x2340 MIUI.

    Only deterministic, low-variance selectors live here (input box placeholders,
    Doubao's voice->text switch `content-desc="文本输入"`, exact send-button labels,
    busy/completion markers, and empirical streaming wait timings).
    High-variance navigation (cold start, splash popups, mode tabs, album picking)
    is intentionally left to the Agent.
    """

    name: str
    package: Optional[str]
    display_name: str
    input_placeholders: Tuple[str, ...]
    send_descs: Tuple[str, ...]
    send_texts: Tuple[str, ...]
    busy_descs: Tuple[str, ...]
    busy_text_substrings: Tuple[str, ...]
    done_descs: Tuple[str, ...]
    done_texts: Tuple[str, ...]
    chrome_texts: Tuple[str, ...]
    home_greeting_markers: Tuple[str, ...]
    pre_input_switch_desc: Optional[str] = None
    forbidden_input_descs: Tuple[str, ...] = (
        "语音输入",
        "按住说话",
        "文本输入",
        "发送",
        "发送消息",
        "发送讯息",
        "取消",
        "停止",
        "停止生成",
        "添加附件",
        "拍照",
        "扫一扫",
        "打开侧边栏",
        "新建对话",
        "关闭自动语音朗读",
        "切换至语音",
        "切换至语音输入",
        "更多输入方式",
        "更多面板",
        "相机",
        "上传文件",
        "开启新对话",
        "开启新会话",
        "自动朗读",
        "开启语音播报",
        "朗读已打开",
        "导航按钮",
    )
    initial_sleep: float = 15.0
    poll_interval: float = 4.5
    timeout: float = 90.0
    tool_busy_pills: Tuple[str, ...] = (
        "分析任务",
        "执行代码",
        "生成文档",
        "生成文件",
        "规划任务",
        "调用工具",
    )


COMMON_TOOL_BUSY_PILLS: Tuple[str, ...] = (
    "分析任务",
    "执行代码",
    "生成文档",
    "生成文件",
    "规划任务",
    "调用工具",
)


COMMON_BUSY_DESCS: Tuple[str, ...] = (
    "取消",
    "停止",
    "停止生成",
    "停止回答",
    "暂停生成",
)

COMMON_BUSY_SUBSTRINGS: Tuple[str, ...] = (
    "正在绘制",
    "生成中",
    "正在思考",
    "思考中",
    "正在搜索",
    "搜索中",
    "正在联网搜索",
    "正在生成",
    "正在分析",
    "生成文档中",
    "生成文件中",
    "执行脚本中",
    "执行代码中",
    "正在执行",
    "理解用户需求",
)

COMMON_DONE_DESCS: Tuple[str, ...] = (
    "重新生成回答",
    "重新生成",
    "播放朗读",
    "收藏回答",
    "分享回答",
    "复制回答",
    "暂停朗读",
    "停止朗读",
)

COMMON_DONE_TEXTS: Tuple[str, ...] = (
    "重新生成",
    "重新回答",
)


QWEN_PROFILE = AppProfile(
    name="qwen",
    package="com.aliyun.tongyi",
    display_name="千问",
    input_placeholders=(
        "发消息或按住说话...",
        "发消息或按住说话",
        "发消息...",
        "描述你想要的画面",
        "支持一句话改图，或输入文字生图",
        "输入文字生图",
        "输入PPT主题或要求...",
        "输入问题或直接发送",
        "请输入消息",
    ),
    send_descs=("发送消息", "发送"),
    send_texts=("发送", "生成"),
    busy_descs=COMMON_BUSY_DESCS,
    busy_text_substrings=COMMON_BUSY_SUBSTRINGS,
    done_descs=COMMON_DONE_DESCS,
    done_texts=COMMON_DONE_TEXTS,
    chrome_texts=(
        "思考研究",
        "工作助理",
        "AI生视频",
        "HappyWan首免",
        "AI生图",
        "打电话",
        "生活帮手",
        "新人福利",
        "领券",
        "拍题答疑",
        "AI帮我挑",
        "AI写作",
        "PPT创作",
        "录音纪要",
        "千问高考",
        "翻译",
        "文档阅读",
        "AI修图",
        "快速",
        "千问Go!",
        "内容由 Qwen-3.7 大模型生成",
        "千问",
        "内容由 AI 生成，请注意核实",
        "内容由 AI 生成",
    ),
    home_greeting_markers=(
        "我是千问",
        "嗨，我是千问，写文档、理思路、做规划",
        "为你答疑 办事 创作，随时找我聊天",
    ),
    initial_sleep=15.0,
    poll_interval=4.5,
    timeout=90.0,
)

DOUBAO_PROFILE = AppProfile(
    name="doubao",
    package="com.larus.nova",
    display_name="豆包",
    input_placeholders=(
        "发消息...",
        "发消息",
        "发消息或按住说话",
        "发消息或按住说话...",
        "发消息或输入 / 选择技能",
        "发消息或输入 / 选技能",
        "/ 选技能 @ 加资料",
        "/ 选技能",
        "向豆包提问",
        "输入消息...",
    ),
    # Doubao defaults to voice bar `按住说话`; exact `content-desc="文本输入"` switches to keyboard.
    # Never match fuzzy `"输入"` or it will hit `content-desc="语音输入"` at the same coordinates!
    pre_input_switch_desc="文本输入",
    send_descs=("发送", "发送消息"),
    send_texts=("发送",),
    busy_descs=COMMON_BUSY_DESCS,
    busy_text_substrings=COMMON_BUSY_SUBSTRINGS,
    done_descs=COMMON_DONE_DESCS,
    done_texts=COMMON_DONE_TEXTS,
    chrome_texts=(
        "按住说话",
        "内容由 AI 生成",
        "内容由豆包生成",
        "豆包工作",
        "工作任务",
        "选择项目",
        "技能",
        "插件",
        "深度思考",
        "AI 生成可能有误 注意核实",
        "AI 生成可能有误",
        "注意核实",
        "内容由 AI 生成，请仔细甄别",
        "豆包",
        "工作",
    ),
    home_greeting_markers=(
        "为你推荐",
    ),
    initial_sleep=20.0,
    poll_interval=5.0,
    timeout=110.0,
)

DEEPSEEK_PROFILE = AppProfile(
    name="deepseek",
    package="com.deepseek.chat",
    display_name="DeepSeek",
    input_placeholders=(
        "发消息或按住说话",
        "发消息或按住说话...",
        "给 DeepSeek 发送消息",
        "发消息...",
    ),
    send_descs=("发送", "发送消息"),
    send_texts=("发送",),
    busy_descs=COMMON_BUSY_DESCS,
    busy_text_substrings=COMMON_BUSY_SUBSTRINGS,
    done_descs=COMMON_DONE_DESCS,
    done_texts=COMMON_DONE_TEXTS,
    chrome_texts=(
        "深度思考",
        "智能搜索",
        "回答由 AI 生成，仅供参考",
        "内容由 AI 生成，请仔细甄别",
    ),
    home_greeting_markers=(
        "今天有什么可以帮到你？",
        "嗨！我是 DeepSeek",
        "嗨！今天想聊些什么？",
    ),
    initial_sleep=16.0,
    poll_interval=4.5,
    timeout=90.0,
)

KIMI_PROFILE = AppProfile(
    name="kimi",
    package="com.moonshot.kimichat",
    display_name="Kimi",
    input_placeholders=(
        "尽管问，带图也行",
        "尽管问...",
        "随时发消息…",
        "随时发消息...",
        "随时发消息",
        "发消息...",
        "输入消息...",
    ),
    # Kimi uses Traditional Chinese `发送讯息` in content-desc!
    send_descs=("发送讯息", "发送", "发送消息"),
    send_texts=("发送", "发送讯息"),
    busy_descs=COMMON_BUSY_DESCS,
    busy_text_substrings=COMMON_BUSY_SUBSTRINGS,
    done_descs=COMMON_DONE_DESCS + ("read_aloud", "评价回答"),
    done_texts=COMMON_DONE_TEXTS,
    chrome_texts=(
        "快速",
        "进阶",
        "升级订阅",
        "新建项目",
        "3D Make",
        "PPT",
        "集群",
        "思考已完成",
        "内容由 AI 生成",
    ),
    home_greeting_markers=(
        "今天要和 Kimi 一起做点什么",
    ),
    initial_sleep=14.0,
    poll_interval=4.0,
    timeout=90.0,
)

GENERIC_PROFILE = AppProfile(
    name="generic",
    package=None,
    display_name="Generic Chat App",
    input_placeholders=tuple(
        dict.fromkeys(
            QWEN_PROFILE.input_placeholders
            + DOUBAO_PROFILE.input_placeholders
            + DEEPSEEK_PROFILE.input_placeholders
            + KIMI_PROFILE.input_placeholders
            + ("请输入...", "请输入内容", "说点什么...", "Ask anything", "Message")
        )
    ),
    pre_input_switch_desc="文本输入",
    send_descs=("发送消息", "发送", "发送讯息"),
    send_texts=("发送", "生成", "发送讯息"),
    busy_descs=COMMON_BUSY_DESCS,
    busy_text_substrings=COMMON_BUSY_SUBSTRINGS,
    done_descs=tuple(dict.fromkeys(COMMON_DONE_DESCS + KIMI_PROFILE.done_descs)),
    done_texts=COMMON_DONE_TEXTS,
    chrome_texts=tuple(
        dict.fromkeys(
            QWEN_PROFILE.chrome_texts
            + DOUBAO_PROFILE.chrome_texts
            + DEEPSEEK_PROFILE.chrome_texts
            + KIMI_PROFILE.chrome_texts
        )
    ),
    home_greeting_markers=tuple(
        dict.fromkeys(
            QWEN_PROFILE.home_greeting_markers
            + DOUBAO_PROFILE.home_greeting_markers
            + DEEPSEEK_PROFILE.home_greeting_markers
            + KIMI_PROFILE.home_greeting_markers
        )
    ),
    initial_sleep=15.0,
    poll_interval=4.5,
    timeout=90.0,
)


PROFILES_BY_NAME: Dict[str, AppProfile] = {
    "qwen": QWEN_PROFILE,
    "doubao": DOUBAO_PROFILE,
    "deepseek": DEEPSEEK_PROFILE,
    "kimi": KIMI_PROFILE,
    "generic": GENERIC_PROFILE,
}

PROFILES_BY_PACKAGE: Dict[str, AppProfile] = {
    p.package: p for p in PROFILES_BY_NAME.values() if p.package
}


def resolve_profile(app: str = "auto", foreground_package: Optional[str] = None) -> AppProfile:
    """
    Resolve an AppProfile by explicit name (`qwen`/`doubao`/`deepseek`/`kimi`/`generic`),
    package name, or `"auto"` detection from the live foreground package.
    """
    key = (app or "auto").strip().lower()
    if key == "auto":
        if foreground_package and foreground_package in PROFILES_BY_PACKAGE:
            return PROFILES_BY_PACKAGE[foreground_package]
        return GENERIC_PROFILE
    if key in PROFILES_BY_NAME:
        return PROFILES_BY_NAME[key]
    if app in PROFILES_BY_PACKAGE:
        return PROFILES_BY_PACKAGE[app]
    raise ValueError(
        f"Unknown app profile {app!r}. Choose one of: auto, {', '.join(PROFILES_BY_NAME)}."
    )
