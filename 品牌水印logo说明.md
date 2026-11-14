# 品牌水印 logo 说明

翻译成片默认在**右上角**打品牌水印。水印在客户端合成阶段（Step 3 音轨替换）叠加，服务端不处理视频。本文说明资产、规格、开关用法与行为细节。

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

- **logo 高度** = 3.7% × 视频高度（最小 24px，四舍五入取整）
- **上边距** = 3.5% × 视频高度（trunc 向下取整）
- **右边距** = 4% × 视频宽度（trunc 向下取整）

例：1920×1080 视频的 logo 高约 40px（round 39.96）、上边距 37px（trunc 37.8）、右边距 76px（trunc 76.8）。

> PNG 图自带约 3% logo 高度的透明内边距，实际视觉边距略大于上述参数值。

## 开关用法

默认开启，无需任何参数。三个翻译入口均支持 `--no-burn-logo` 关闭：

```bash
python video_translate.py "1.mp4" -t en --no-burn-logo        # 完整模式
python video_translate_basic.py "1.mp4" -t en --no-burn-logo  # 基本模式
python batch_video_translate.py "E:\短剧\《逐玉》" -t en --no-burn-logo  # 批量模式
```

## 行为说明

- **只在翻译管线打标**：`video_translate.py` / `video_translate_basic.py` / `batch_video_translate.py` 的成片带水印；`video_voice_replace.py`（配音替换）不打标。
- **打标触发视频重编码**：叠加水印无法走 `-c:v copy` 直拷，视频流必须重编码——有 GPU 时用 `h264_nvenc`（p5 / cq 19），无 GPU 时用 `libx264`（medium / crf 18），合成耗时会明显长于不打标。音频处理与打标无关。
- **旧成片不会自动补打**：已合成的翻译视频不带水印也不会被自动重打；只有音频更新（如响度调整、编辑重跑重新混音）触发重新合成时，新成片才带水印。需要给全部成片补水印时，用 `--new-task` 强制从头重跑。
