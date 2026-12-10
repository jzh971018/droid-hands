# `droid-hands`

> **Agent as the brain, deterministic code as the hands.**  
> 面向 AI Agent 的省 Token Android 真机自动化执行层：自动对话、零 Token 流式完成检测、无损纯净截图、纯净全流程录屏。

---

## 核心理念：Code vs. Agent 职责边界

让大模型 Agent 直接一步步敲 `adb` 并反复拉取 45KB+ `uiautomator` XML 树既慢又极耗上下文 Token；但把冷启动、弹窗、模式切换全部写死在代码里又会频繁因 App 改版而失败。`droid-hands` 采用**混合协同分层**：

| 归属 | 负责动作 | 原因 |
| --- | --- | --- |
| **Python 代码 (`droid-hands`)** | 1. **Wireless ADB 自动发现与双 transport 去重**：基于 `ro.serialno` 识别同机 `IP:port` / `_adb-tls-connect._tcp` 并强制 `-s <SERIAL>`；macOS 下 `adb mdns services` 缓存为空时自动回退原生 `dns-sd` Bonjour 重连<br>2. **端侧 `droid-ui-agent.dex` (v2) 常驻守护与零切输入法**：支持持久守护复用与 `dex_sha` 校验、原生 `isShowingHintText()` 精准空输入判断、`ACTION_SET_TEXT` 零切输入法直写（不支持时回退 `ADBKeyboard` 并强制在 `try ... finally` 与信号拦截中恢复默认输入法）<br>3. **零 Token 流式与生图完成检测**：静默首等 + 低频事件/节点轮询，同时支持文本底栏完成 (`wait`) 与图片创作生成/渲染完成态 (`wait --media`)，识别工具态忙碌胶囊（`分析任务`/`执行代码`）、多轮生图锚定当前提问气泡防止旧图位移误判提前完成、长提问折叠屏自动下滑探底、生图失败卡即时中止 (`MEDIA_GENERATION_FAILED`)，并过滤多轮历史标记、长 Prompt 回显、内嵌工具卡与前台漂移/小窗<br>4. **安全传图、无损纯净截图与大图提取**：`attach_image_session` 通过系统 `MediaStore + ACTION_SEND` 精准传入单张底图（永不打开系统相册）并自动清理；`capture_clean` 自动收起软键盘/裁剪黑条；`scroll_composer_to_top` / `frame_long_prompt_sent_bubble` 自动对齐超长 Prompt 首行；`capture_image_result` 支持全屏预览截图及原图无水印提取（自动逐项开启去水印开关、确认一次性合规提示弹窗并在非会员拦截时安全退回）<br>5. **纯净全流程录屏与长回答平滑展示**：支持宿主机 `scrcpy` 实时 H.264 硬件录屏（自动回退手机内置 `/system/bin/screenrecord`），严格在输入法恢复后、点发送前起录（0 软键盘、0 输入法黑条），回答完毕自动平滑零末速滚动浏览至底栏后收尾，并通过 `ffprobe` 校验 MP4 完整性<br>6. **可配置安全弹窗治理与红线拦截**：自动关闭冷启动营销遮罩（如千问 `HappyWan 正式上线` 弹层，带安全/输入区护栏），遇到 Android 系统定位权限框时默认选择「仅在使用中允许」（严格仅限定位权限、绝不碰通讯录/相册/相机/麦克风或始终允许，且支持关闭）；遇到支付/扣费页、生成额度/会员墙 (`QUOTA_OR_MEMBERSHIP_REQUIRED`)、登录/验证码/人机校验、系统或 App 内置相册选择器、通知栏、豆包个人侧边栏时立即中止 | 这些环节高度确定且在 Agent 侧手动轮询会浪费数万 Token。 |
| **Agent 动态决策** | 1. 组合唤醒、拉起 App、处理开屏广告/更新弹窗/系统权限框<br>2. 开启新对话、清理残留草稿、关闭侧边栏<br>3. 切换模式与面板（如千问 `快速` / `AI生图` / `PPT创作`、DeepSeek `深度思考`、Kimi `快速`）<br>4. 收到退出码 `2`（`needs_agent` / `timeout`）或 `3`（`blocked`）时，基于返回的约 25 节点精简 `ui_digest`（省 ~90% Token）与 `readiness` 调整后重试 | 高变动、多分支的 UI 导航交给 Agent 动态适应；代码绝不盲点兜底坐标。 |

---

## 环境要求

- Python `>= 3.9`，依赖 `Pillow`
- 宿主机已安装 Google Android `platform-tools`（`adb`）；如需免 `/sdcard` 实时 H.264 录屏与视频校验，推荐可选安装 `scrcpy` 与 `ffprobe`（未安装 `scrcpy` 时自动回退手机原生 `/system/bin/screenrecord`）
- Android 真机已开启调试权限（MIUI 需开启「USB 调试（安全设置）」以允许模拟点击/输入），推荐已安装并启用 [ADBKeyboard](https://github.com/senzhk/ADBKeyBoard)（`com.android.adbkeyboard/.AdbIME`）用于 UTF-8 中文输入

---

## 安装

```bash
git clone https://github.com/jzh971018/droid-hands.git
cd droid-hands
pip install -e .
```

安装后可直接使用全局命令 `droid-hands`（或免安装以 `python3 -m droid_hands` 运行）。

---

## CLI 快速用法（统一 JSON 输出）

### 1. 推荐 Agent 协同工作流（导航 + 自动对话 + 多页纯净截图）

```bash
# 1) 唤醒设备并拉起目标 App，单次返回 foreground / readiness / 精简 ui_digest
droid-hands act --launch qwen --wake

# 2) 按需切模式或新建对话（--tap-label 自动同时匹配 text 与 content-desc）
droid-hands act --tap-label 快速 --y-max 240
droid-hands act --tap-desc 新建对话

# 3) 代码接管：输入发送 -> 立即恢复默认输入法 -> 零 Token 等待完成 -> 回顶无跳段多页纯净截图
#    附加 --record-out 可同步录制从点击发送到长回答平滑滚到底部的纯净 MP4
droid-hands chat \
  --app qwen \
  --prompt-file prompt.txt \
  --scroll-to-top \
  --scroll-pages 3 \
  --record-out ./reply_demo.mp4 \
  --out ./reply_clean.png
```

### 2. 原子子命令（适合复杂面板交互后拆分调用）

```bash
# 查看已连接/可自动重连的设备
droid-hands devices

# 输出精简 ~25 节点 UI 摘要与输入区就绪态（替代拉取完整 XML）
droid-hands inspect --wake

# 仅输入文本并校验落地（不点发送，适合 AI 生图等需先选模型的面板）
droid-hands send --app qwen --prompt "极简纯白底黑线涂色线稿" --no-click-send

# 独立执行零 Token 流式完成等待（加 --media 等待图片生成并渲染完成）
droid-hands wait --app qwen --initial-sleep 15 --poll-interval 4.5 --timeout 90
droid-hands wait --app qwen --media --timeout 120

# 提取生成大图的全屏纯净预览与无水印原图，并自动返回聊天页
droid-hands media-capture --app qwen --preview-out ./preview.png --original-out ./orig.png

# 截屏并自动纯净裁剪（或离线裁剪已有截图）
droid-hands shot --out ./page_clean.png --mode auto
droid-hands shot --crop-file raw.png --out clean.png --mode auto

# 独立纯净录屏（固定时长，或自动平滑滚动长回答到底部后结束）
droid-hands record --out ./demo.mp4 --seconds 15
droid-hands record --out ./long_reply.mp4 --seconds 60 --scroll-to-bottom --app qwen
```

### CLI 退出码约定

| 退出码 | 含义 |
| --- | --- |
| `0` | 成功（`ok: true`） |
| `2` | 需要 Agent 介入调整或超时（`status: "needs_agent" \| "timeout"`，附 `reason`、`readiness` 与精简 `ui_digest`） |
| `3` | 触发安全/隐私红线中止（`status: "blocked"`：支付页、登录/验证码、相册选择器、通知栏、豆包个人侧边栏） |
| `1` | 参数错误或宿主机 ADB 不可用 |

---

## 内置适配应用

内置已实测 UI Profile（支持 `--app auto` 自动按前台包名识别，其他聊天 App 自动降级为 `generic` 模式）：

- **千问 (`qwen` / `com.aliyun.tongyi`)**：支持主对话、`AI生图` / `PPT创作` 子面板及队列额度墙识别
- **豆包 (`doubao` / `com.larus.nova`)**：自动执行精确 `content-desc="文本输入"` 切换（避免误触 `语音输入`），并拦截主聊天页左上角易误触的个人侧边栏
- **DeepSeek (`deepseek` / `com.deepseek.chat`)**：自动从 Jetpack Compose 父容器继承 `深度思考` / `智能搜索` 的 `checked`/`clickable` 状态
- **Kimi (`kimi` / `com.moonshot.kimichat`)**：兼容繁体 `发送讯息`、过滤 `思考已完成` 徽标与队列拥堵弹窗识别

---

## Python API 示例

```python
from pathlib import Path
from droid_hands import AdbClient, auto_chat

adb = AdbClient.connect()  # 自动去重 Wireless ADB 多 transport 并绑定 -s <SERIAL>
result = auto_chat(
    adb=adb,
    prompt="用三句话解释什么是睡眠周期",
    out_path=Path("./clean_reply.png"),
    record_out_path=Path("./clean_reply.mp4"),  # 可选：同步产出纯净录屏（自动滚到底部）
    app="auto",       # 自动按前台包名匹配 qwen / doubao / deepseek / kimi / generic
    crop_mode="auto", # 自动识别普通页 (1080x2222) 与 ADBKeyboard 黑条页 (1080x2126)
)
if not result.ok:
    # result.status in ("needs_agent", "blocked", "timeout")
    # 交由 Agent 根据 result.reason 和 result.ui_digest 调整页面后重试
    print(result.to_dict())
```

---

## 开发与测试

```bash
python3 -m unittest discover -s tests -t . -v
```

当前包含 **161 项离线单元测试**（含 1 项依赖本机 `ffprobe` 的可选校验），覆盖端侧 `droid-ui-agent.dex` (v2) 常驻代理（`UiAutomation` 活树、`OnAccessibilityEvent` 事件等待、`isShowingHintText` 占位态、`ACTION_SET_TEXT` 零切输入法与自动回退、`deflate1` 零误差截屏与 CRC32 去重、`InputManager` 零末速拖拽、断链 3s 搜狗自愈看门狗）、安全 `MediaStore` 底图传入 (`attach_image_session`)、生图完成检测 (`wait_for_media_completion`)、超长 Prompt 首行对齐 (`scroll_composer_to_top` / `frame_long_prompt_sent_bubble`)、全屏大图预览与原图拉取 (`capture_image_result`)、额度/会员墙识别、纯净录屏与长回答平滑滚到底部（`ScrcpyRecorder` / `ScreenRecorder` / `AutoRecorder`、`ffprobe` 校验）、本地 ADB `127.0.0.1:5037` 持久 Socket 通信与 Bonjour 重连、批次级输入法异常/信号强制恢复、及全量 CLI 子命令。

---

## License

[MIT](LICENSE)
