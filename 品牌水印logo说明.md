# 品牌水印 logo 说明

翻译成片默认打品牌水印：**智能避让选角 + 60s 循环 + 弹出动画**。水印在客户端合成阶段（Step 3 音轨替换）叠加，服务端不处理视频。本文说明资产、规格、开关用法与行为细节。

## 品牌资产

资产位于 `对外客户端/assets/brand/`：

| 文件 | 用途 |
|------|------|
| `videotrans_logo_white_shadow.png` | **默认水印图**：透明底白标 + 描边 + 投影（6156×1204） |
| `videotrans_logo_white.png` | 纯白标（备用） |
| `videotrans_logo_black.png` | 纯黑标（备用） |
| `videotrans_glyph.svg` | 图形符号源文件 |

水印图路径由 `video_translate.py` 的 `BRAND_LOGO_PATH` 常量指定；资产缺失时打印一次警告并跳过打标，不阻断合成。

## 规格公式

水印尺寸与位置随视频分辨率按比例计算，合成时取整到像素：

- **logo 高度** = 5.5% × 视频高度（最小 24px，四舍五入取整）
- **水平边距**（靠右角用右边距、靠左角用左边距）= 4% × 视频宽度（trunc 向下取整）
- **垂直边距**（靠上角用上边距、靠下角用下边距）= 3.5% × 视频高度（trunc 向下取整）
- **默认角** = `auto`：抽帧检测四角占用自动避让（先问视觉模型选最空角，未配网关或失败回退抽帧统计检测；对角优先，见下「默认水印行为」）

例：1920×1080 视频在 tr 角的 logo 高 59px（round 59.4 ≈ 60px）、上边距 37px（trunc 37.8）、右边距 76px（trunc 76.8）。

> PNG 图自带约 3% logo 高度的透明内边距，实际视觉边距略大于上述参数值。

## 默认水印行为

叠加节奏按周期循环（周期 = 常亮 60 + 淡出 1×2 + 熄灭 2 = **64 秒**）：

```
每周期起点弹出 0.4s（30% → 117.5% → 100% 过冲回落）→ 常亮 60s → 淡出 1s → 熄灭 2s → 淡入 1s → 下一周期
```

避让检测双层、视觉优先：视觉模型（默认 qwen3.8-omni-flash，备选 glm-5.3-flash）看 4 帧低清抽帧选「最空、不遮挡标题/人脸/字幕/台标」的角；网关经 NEWAPI_BASE_URL/NEWAPI_API_KEY 配置，未配置或调用/解析失败自动回退统计检测；视觉所选角统计检出常驻台标（占比>0.012）且非最空角时按统计对角优先改判（视觉已选最空角则保留）。统计检测（共享实现 `Common/video_utils/logo_overlay.py`，mux 管线与 Tools 工具同源）：在时长 12/38/64/88% 四个时点抽帧，逐像素「时序不变 ∧ 有字形边缘」判疑似台标，角区（宽 30% × 高 24%）内占比超阈值判该角被占用。选角规则（**对角优先**，默认位 2026-11-20 拍板）：无占用选 br（品牌默认位）；有占用按 score 从大到小遍历占用角、对角空闲即选定（如 tl 台标 → 对角 br）；对角全占回退优先级 [br, bl, tr, tl] 首个空角；四角全占回退占用最低角（最空角）。原视频自带台标（如第三方素材的频道标）时水印自动换角，不叠上去；检测异常或依赖缺失时回退品牌默认位 br，不阻断合成。

## 网关配置（视觉选角）

视觉选角的网关凭据放在客户端根目录 `.env`：`NEWAPI_BASE_URL` 与 `NEWAPI_API_KEY`。入口层（`video_translate.py` 模块级、`Tools/burn_logo.py` 的 main）经 `client_env.load_client_env()` 自动注入；真实环境变量优先于 .env（临时覆盖/CI 场景），`.env` 已被 .gitignore 排除、不入库。注入仅对「运行时读取」的环境变量生效（如上述两个网关变量）；import 期求值的键（`VT_SCHEDULER_URL` / `VT_SCHEDULER_TOKEN`，`remote_client` 模块级常量）不适用，勿写入 .env 期待生效。

## 开关用法

默认开启，无需任何参数。三个翻译入口均支持：

```bash
python video_translate.py "1.mp4" -t en --no-burn-logo          # 完整模式：关闭水印
python video_translate_basic.py "1.mp4" -t en --no-burn-logo    # 基本模式
python batch_video_translate.py "E:\短剧\《逐玉》" -t en --no-burn-logo  # 批量模式
```

## 行为说明

- **只在翻译管线打标**：`video_translate.py` / `video_translate_basic.py` / `batch_video_translate.py` 的成片带水印；`video_voice_replace.py`（配音替换）不打标。
- **打标触发视频重编码**：叠加水印无法走 `-c:v copy` 直拷，视频流必须重编码——有 GPU 时用 `h264_nvenc`（p5 / cq 19），无 GPU 时用 `libx264`（medium / crf 18），合成耗时会明显长于不打标（避让检测含视觉模型调用与统计抽帧，每视频一次、按视频缓存）。音频处理与打标无关。
- **旧成片不会自动补打**：已合成的翻译视频不带水印也不会被自动重打；只有音频更新（如响度调整、编辑重跑重新混音）触发重新合成时，新成片才带水印。需要给全部成片补水印时，用 `--new-task` 强制从头重跑。
- **已有成品视频补打**：用 `Tools/burn_logo.py`（独立 CLI，同一水印实现，详见[用法说明](Tools/用法说明burn_logo.md)）。
