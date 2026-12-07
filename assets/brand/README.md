# VideoTrans 品牌 logo 资产

设计定稿：星焰 V · B1（对称点阵 V + Quicksand Bold「ideoTrans」），2026-11-14 拍板。

| 文件 | 用途 |
|------|------|
| `videotrans_logo_white_shadow.png` | **管线默认**。白标 + 深色细描边（≈1.6px@40px 高）+ 柔和投影，深浅画面都可读 |
| `videotrans_logo_white.png` | 纯白透明底，深色画面用 |
| `videotrans_logo_black.png` | 纯黑（#14161C）透明底，浅色画面用 |
| `videotrans_glyph.svg` | 星阵 V 纯图形母版（自包含 SVG，48×46 viewBox） |

- 母版尺寸 6156×1204（透明底），管线按视频高度缩放，无需其他尺寸
- 水印规格：默认角 auto（抽帧检测四角避让选位，**对角优先**：无占用选 tr 为品牌默认位/回退位，有占用优先选占用角的对角，如 tl 台标 → 对角 br）；logo 高 = 5.5% 视频高（1080p≈60px，round 59.4 取 59），折算宽超视频宽 25% 时等比缩小封顶，水平边距 4% 宽、垂直边距 3.5% 高（按角取右/左、上/下）
- 字体 Quicksand Bold（OFL 开源）；V 墨高 ≈ 1.48× 大写高
- 再生成脚本（Pillow + Quicksand.ttf）：
  `D:\Code\VideoStudio\.superpowers\brainstorm\138457-1794624842\assets\render_logo.py`
