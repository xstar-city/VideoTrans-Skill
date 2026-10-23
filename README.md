![封面](resourses/封面.jpg)

# VideoTrans 客户端

**一行命令，将视频翻译成 600+ 种语言。**

```bash
python video_translate.py 视频1.mp4 视频2.mp4 -t en hi --server <ServerIP>
```

**两个维度的批量处理：**

| 维度 | 说明 | 示例 |
|------|------|------|
| 🎬 多个视频 | 同时指定多个视频文件，服务端批量处理 | `"1.mp4" "2.mp4"` |
| 🌍 多个语种 | 一次生成多种语言版本 | `-t en hi ja` |

> 📌 **输入**支持中文、英语及多种中国方言（[完整列表](#3-支持的语种)）　|　**输出**支持 **600+** 种语言（[完整列表](#3-支持的语种)）

---

## 市场背景

国内短剧市场已超 500 亿但红海内卷，**海外市场正迎爆发前夜**（2026 年 Google 预计达 60 亿美元）。当前美国占据海外半壁江山，但真正的高速增量在新兴市场——**拉美（+69%）、中东（+52%）、印度（+48%）** 增速领跑。幻星之城 AI 翻译精准锚定这三大高潜新兴市场，详见 https://globaldrama.xstar.city/

## 竞品对比

目前业内有三类解决方案：

| 方案 | 代表产品 | 痛点 |
|------|----------|------|
| 人工配音 | 传统配音工作室 | 2025 年中国上线 3.3 万部微短剧，仅将 600 部精品翻译 100 种语言，总成本高达 **2.6 亿元** |
| AI 配音 + 人工剪辑 | 科大讯飞 SoundView | 依赖人工剪辑师对齐音频和音色，成本仅降低一半左右 |
| AI 全自动 | HeyGen、火山引擎 | 无法翻译重叠说话；短时音色容易搞错说话人；未能分离歌声导致配音奇怪 |

### xStar 的核心优势

**1. 成本优势 —— 竞品的 1/10**

单部短剧翻译成本仅为全自动竞品的 **1/10** 左右。核心原因是极致的模型压缩：超过 200G 的十几个模型，压缩到一个可扩展的服务端节点上；单个节点只需 **24G 显存**的 4090 或 3090 即可运行。

**2. 效果优势 —— 行业唯一**

xStar 是目前市面上**唯一**能同时解决以下难题的方案：

- **重叠说话翻译**：多人同时说话翻译成其他语言，对齐各自音频和音色（目前支持2人，可识别绝大部分短重叠）
- **短声纹识别（< 2s）**：声学特征在极短时间内提取的嵌入向量不够稳健是行业难题，xStar 通过专属多模态模型精准定位说话人身份，避免配音人错误
- **歌唱（非音乐）重叠对话翻译**：背景音乐和人声的分离相对容易，但**唱歌的人声与正常说话重叠**时难度较大——歌声和语音同属人声频段，传统分离模型无法区分"有人在说话"和"有人在唱歌"，导致歌声被误当作对话送入 ASR，产生乱码翻译并错误配音。

---

## 快速开始

### 1. 翻译视频

```bash
# 单个视频 → 英语
python video_translate.py "1.mp4" -t en --server <ServerIP>

# 多个视频 + 多个语种
python video_translate.py "1.mp4" "2.mp4" -t en hi ja --server <ServerIP>

# 源视频为其他语言（非中文/英文），必须用 -s 指定源语言代码
python video_translate.py "1.mp4" -s ja -t en --server <ServerIP>   # 日语视频翻译成英语
python video_translate.py "1.mp4" -s ko -t zh --server <ServerIP>   # 韩语视频翻译成中文
```

> ⚠️ **源语言参数 `-s`**：默认值为 `zh`（中文），中文和英文视频可不指定。**如果源视频是其他语言（日语、韩语、法语等），必须用 `-s` 指定源语言代码**，否则 ASR 会按中文识别，导致识别失败或乱码。支持的语言代码见 [支持的语种](#3-支持的语种)。

### 2. 翻译音频

```bash
python audio_translate.py "1.mp3" -t en --server <ServerIP>
```

### 3. 批量视频翻译

```bash
python batch_video_translate.py "E:\短剧\《逐玉》" -t en --server <ServerIP>
```

**用法与 `video_translate.py` 基本一致**，区别是传入的不是视频文件，而是**目录**——每个视频独立目录的上级目录即可。脚本会递归扫描，自动找到所有视频。

脚本自动：递归扫描目录 → 校验独立目录/目录名唯一 → 跳过已翻译视频 → 所有视频单次流水线完成。

> 💡 **批量模式 vs 逐个串行模式的核心差异：避免模型重复加载卸载**
>
> 翻译流水线涉及约 15 个 AI 模型（人声分离、ASR、TTS、说话人识别等），每个模型加载到 GPU 需要数十秒到数分钟。
>
> - **逐个串行**：每个视频独立走完整流水线，模型加载后用完即卸。翻译 60 个视频 = 15 个模型 × 60 次 = **900 次加载卸载**，大量时间浪费在模型反复搬运上。
> - **批量模式**：所有视频的相同阶段集中处理，每个模型只需加载 **1 次**，处理完全部视频的该阶段后再卸载。翻译 60 个视频 = **15 次加载卸载**，速度提升显著。

---

## 示例效果

执行翻译命令后，每个视频旁边会生成翻译结果和中间文件：

```
逐玉/
├── 1.mp4                       ← 原始视频
├── 1.mp3                       ← 提取的音频
├── 1_vocals_denoised.mp3       ← 分离出的人声（经降噪）
├── 1_others_denoised.mp3       ← 分离出的背景音（经降噪）
├── 1_translated_en.mp4         ← 英文翻译视频
└── segments/                   ← 所有中间文件
    ├── ASR/                    ← 语音识别结果（逐段 txt + full_text.srt 全文字幕）
    ├── non_speech_vocal_events/ ← 检测到的非语言人声事件（笑声、唱歌等，可试听/删除误判）
    │   ├── 非语音事件报告.md      事件检测报告（类型/时间/置信度/处理方式）
    │   ├── 2.360.mp3             事件切片音频（文件名 = 起始秒数）
    │   └── ...
    ├── asr_residual_noise/     ← ASR 未识别区间的背景噪音片段（写字、摩擦等）
    │   ├── 11.058.mp3            噪音片段音频（文件名 = 起始秒数）
    │   └── ...
    └── English/                ← 英文翻译中间文件
        ├── 0.000.txt          ← 逐段翻译文本
        ├── 0.000.mp3          ← 逐段合成音频
        ├── 0.000/             ← 该片段的候选音频，可人工试听替换
        │   ├── 0.000_1.mp3
        │   ├── 0.000_2.mp3
        │   └── candidates.csv ← 候选文本、音色相似度、时长信息
        ├── combined.mp3       ← 合并后的完整人声
        ├── final.mp3          ← 最终输出音轨
        ├── full_translation.srt ← 完整翻译字幕（翻译完成后自动生成）
        └── translation_guidelines.txt ← 翻译指南（翻译风格/术语要求，可编辑后重跑）
```

`segments/` 目录下包含 ASR 识别文本、逐段翻译文本、合成音频和可下载候选音频等丰富的中间文件，可用于校对和二次编辑。完整结构说明见 [输出文件结构说明.md](输出文件结构说明.md)。

自动选优先把**幻觉嫌疑候选降位**（疑似 TTS 念错/脑补），再按**综合质量分（文本相似度 50% + 音色相似度 30% + 音质分 20%，回听差异扣分）**排序，同分按**少拉伸（时长差）**兜底，选出正式音频。候选数据（含实测发音单元数、时长比等）记录在候选目录的 `candidates.csv` 中。选优规则与各数据项的作用详见 [音频候选与自动选优说明.md](音频候选与自动选优说明.md)。所有合格候选音频也会开放给客户端下载，人工听感更好的候选可以手动替换正式片段音频。

### ASR 候选重选（`--asr-reselect`，默认开启）

所有段翻译完成后，默认执行一次 ASR 候选重选做二次验证（回听比对只作打分信息，不作筛选条件）：

1. **批量 ASR 识别**：用更大的 ASR 模型（与 ASR 阶段相同的引擎）批量识别每个候选音频
2. **回听召回率评估**：将 ASR 识别结果与 TTS 目标文本对比，计算译文被完整读出的比例（召回率）——TTS 偶发丢读漏字时，丢字候选召回率显著下降
3. **重选打分**：回听结果（判定 FAIL、召回率不足）只扣分不淘汰，与文本相似度、音色相似度、音质分一起排序；疑似幻觉的候选先降位
4. **断点续跑**：每段目录写 `.asr_reselect_done` 标记，重跑时跳过已完成的段

```bash
# 关闭 ASR 候选重选（省去批量识别耗时，仅用已有指标选优）
python video_translate.py "1.mp4" -t en --server <ServerIP> --no-asr-reselect
```

> ⚠️ 默认开启会增加 ASR 批量识别耗时。对翻译完整性有要求的场景建议保持开启（可拦截 TTS 丢读漏字）。音色替换（`video_voice_replace.py`）同样支持此参数。

## SRT 字幕文件

整个流程中共有三类 SRT 字幕文件，来源和用途各不相同：

| 类型 | 位置 | 来源 | 用途 |
|------|------|------|------|
| **输入字幕** | 视频/音频旁的同名文件（如 `1.srt`） | 用户提供（可选） | 与 ASR 识别结果交叉校准，提高识别与断句准确性（见[字幕ASR综合校准说明.md](字幕ASR综合校准说明.md)） |
| **ASR 字幕** | `segments/ASR/full_text.srt` | 系统生成 | 原语言全文识别结果，用于检查识别质量；可编辑后 `--edit-rerun` 回写，只重跑受影响部分 |
| **翻译字幕** | `segments/{语言}/full_translation.srt`，每种目标语言一份（如 `segments/English/full_translation.srt`） | 系统生成 | 翻译完成后自动生成（无论是否启用 `--stop-after-translation`），用于人工检查和返修；可编辑后 `--edit-rerun` 回写，只重跑受影响部分 |

三者的关系：**输入字幕**（如有）参与校准生成 **ASR 字幕**，ASR 字幕经翻译生成各语言的 **翻译字幕**。后两类都是人工检查和返修的入口——编辑后通过 `--edit-rerun` 只重跑受影响的段落，无需重新执行整个流程（详见 [客户端编辑重跑模式](#客户端编辑重跑模式)）。

---
![成本优势](resourses/成本优势.jpg)

## 架构设计

![架构图](resourses/服务端客户端.svg)

VideoTrans 采用 **客户端-服务端** 分离架构：

- **客户端**：纯命令行脚本，只负责发送请求和本地 ffmpeg 操作，零业务逻辑
- **服务端**：承载全部 AI 推理（ASR、翻译、TTS、人声分离等），部署在 GPU 机器上

一个客户端可以通过 `--server` 参数指定不同的服务端地址，理论上**支持无上限的横向扩展**——多台 GPU 机器各运行一个服务端，客户端按需分发任务即可。

> ⚠️ 由于 GPU 资源有限，**一个服务端同时只能运行一个客户端提交的任务**，不支持并行。如果需要同时处理多个任务，请部署多个服务端节点，分别用不同的 `--server` 地址提交。

### 服务端监控面板

服务端启动后，浏览器访问 `http://<ServerIP>:8000/` 即可打开任务监控面板，查看当前正在运行的任务、历史任务状态等。

### 服务端 API 文档

服务端基于 FastAPI 构建，访问 `http://<ServerIP>:8000/docs` 可查看完整的 REST API 文档（Swagger UI），包括任务提交、取消、文件上传/下载等接口。

### 成本优势

单部短剧的翻译成本约为竞品的 **十分之一**，核心原因是极致的模型压缩：

- 超过 200G 的十几个模型，压缩到一个可扩展的服务端节点上
- 单个节点只需 **24G 显存**的 4090 或 3090 即可运行
- 硬件成本低，翻译成本自然低

### 批量调度与断点续跑

极致压缩带来了复杂的模型调度需求。模型加载/卸载耗时可观，为了减少频繁切换，服务端会尽量把**所有视频、所有语言**的相同阶段（如同一种 ASR 模型、同一种 TTS 模型）集中处理完毕，再切换到下一个模型。这正是前面提到的"两个批量维度"（多视频 × 多语言）的设计初衷。

这种调度策略意味着任务运行顺序可能与用户直觉不同，中途退出后无法简单从断点顺序接续，因此**断点续跑**功能尤为关键——详见 [批量翻译断点续跑说明.md](批量翻译断点续跑说明.md)。

---

## 输入要求

### 1. 每个视频一个独立文件夹

确保翻译中间文件不会互相覆盖：

```
✅ 正确：
短剧/逐玉/
├── 1/  └── 1.mp4
├── 2/  └── 2.mp4

❌ 错误：
短剧/
├── 逐玉_1.mp4   ← 不同视频混在同一目录
├── 逐玉_2.mp4
```

> 💡 可运行 `Tools/organize_videos_into_folders.py` 自动整理视频到独立目录。

### 2. 同名 SRT 字幕文件（可选但建议）

在视频旁放同名 SRT 文件，可提高翻译准确性。没有则系统自动生成。

```
1/
├── 1.mp4    ← 视频
└── 1.srt    ← 同名字幕（可选）
```

> 💡 可运行 `Tools/copy_matching_srt_to_video_folders.py` 批量复制 SRT 到对应视频目录。

> 💡 VideoTrans 会综合 ASR 和 SRT 两种来源进行交叉校准，比单一来源更准确。详见 [字幕ASR综合校准说明.md](字幕ASR综合校准说明.md)。

### 3. 支持的语种

**输入语种（源语言）**：中文、26 种中国方言及 28 种外语

**外语**：

| 代码 | 语言 | | 代码 | 语言 |
|------|------|-|------|------|
| `ar` | Arabic | | `it` | Italian |
| `cs` | Czech | | `ja` | Japanese |
| `da` | Danish | | `ko` | Korean |
| `de` | German | | `mk` | Macedonian |
| `el` | Greek | | `ms` | Malay |
| `en` | English | | `nl` | Dutch |
| `es` | Spanish | | `pl` | Polish |
| `fa` | Persian | | `pt` | Portuguese |
| `fi` | Finnish | | `ro` | Romanian |
| `fil` | Filipino | | `ru` | Russian |
| `fr` | French | | `sv` | Swedish |
| `hi` | Hindi | | `th` | Thai |
| `hu` | Hungarian | | `tr` | Turkish |
| `id` | Indonesian | | `vi` | Vietnamese |

**中文及方言**：

| 代码 | 语言 | | 代码 | 语言 |
|------|------|-|------|------|
| `zh` | 中文 | | `liaoning` | 辽宁话 |
| `anhui` | 安徽话 | | `minnan` | 闽南语 |
| `cantonese` | 粤语 | | `ningxia` | 宁夏话 |
| `cantonese-gd` | 粤语（广东） | | `shaanxi` | 陕西话 |
| `cantonese-hk` | 粤语（香港） | | `shandong` | 山东话 |
| `dongbei` | 东北话 | | `shanghai` | 上海话 |
| `fujian` | 福建话 | | `shanxi` | 山西话 |
| `gansu` | 甘肃话 | | `sichuan` | 四川话 |
| `guizhou` | 贵州话 | | `tianjin` | 天津话 |
| `hebei` | 河北话 | | `wu` | 吴语 |
| `henan` | 河南话 | | `yue` | 粤语 |
| `hubei` | 湖北话 | | `yunnan` | 云南话 |
| `hunan` | 湖南话 | | `zhejiang` | 浙江话 |
| `jiangxi` | 江西话 | | | |

> `zh-cn`、`zh-tw` 为 `zh` 的别名。完整列表见 [asr_languages.py](https://github.com/xstar-city/VideoTrans-Common/blob/main/src/Common/asr_languages.py)

**输出语种（目标语言）**：支持 600+ 种语言

| 代码 | 语言 | | 代码 | 语言 |
|------|------|-|------|------|
| `en` | English | | `hi` | Hindi |
| `ja` | Japanese | | `ko` | Korean |
| `es` | Spanish | | `fr` | French |
| `de` | German | | `ar` | Arabic |
| `pt` | Portuguese | | `ru` | Russian |
| `it` | Italian | | `th` | Thai |
| `vi` | Vietnamese | | `id` | Indonesian |
| `pl` | Polish | | `nl` | Dutch |
| `tr` | Turkish | | `el` | Greek |
| `sv` | Swedish | | `he` | Hebrew |
| `cs` | Czech | | `ro` | Romanian |
| `hu` | Hungarian | | `fi` | Finnish |
| `uk` | Ukrainian | | `ms` | Malay |
| `bn` | Bengali | | `ta` | Tamil |

> 完整列表见 [tts_languages.py](https://github.com/xstar-city/VideoTrans-Common/blob/main/src/Common/tts_languages.py)

---

## 翻译命令详解

### 视频翻译

提供两种模式：**基本模式**（单人场景）和**高级模式**（多人/复杂场景）。两者均默认启用 TTS 时长感知翻译，区别在于 ASR 切分精度和非语言检测。

#### 基本模式 `video_translate_basic.py`

适合单人讲座、教学视频、播客等单人主讲场景，预置精简参数，命令更简洁：

```bash
python video_translate_basic.py "1.mp4" -t en --server <ServerIP>
```

预置设置（与高级模式的差异）：
- ASR 模式：basic（ASR 自带说话人切分，不做二次精细切分）
- 非语言人声/唱歌检测：关闭（单人场景默认不需要）
- 视觉 diarization：不提供（单人视频无需视觉辅助说话人切分）

其余参数（翻译模式 `tts_aware`、翻译模型列表、降噪级别等）与高级模式一致，也可通过命令行覆盖。支持 `-n` / `--new-task`（强制重跑）和 `--stop-after-translation`（翻译后暂停检查）。

#### 高级模式 `video_translate.py`

支持精细控制，默认启用 TTS 时长感知翻译和精确说话人切分：

```bash
# 默认高级参数
python video_translate.py "1.mp4" -t en --server <ServerIP>

```

**常用高级参数：**

| 参数 | 说明 | 默认值 |
|------|------|--------|
| `-t` / `--target` | 目标语言代码（可指定多个，空格分隔），如 `-t en` 或 `-t en hi`。代码见[支持的语种](#3-支持的语种) | `en` |
| `-s` / `--source` | 源语言代码。中文和英文视频可不指定；**其他语言（日语、韩语、法语等）必须指定**，否则 ASR 按中文识别导致失败。代码见[支持的语种](#3-支持的语种) | `zh` |
| `--separate` / `--no-separate` | 是否启用人声分离（去背景音）。默认开启；传 `--no-separate` 关闭。 | 启用 |
| `--detect-nonverbal-and-singing` / `--no-detect-nonverbal-and-singing` | 检测「非语言人声」（笑/咳/喷嚏/掌声/叹息）与「唱歌」段，从 vocals 分流到背景音轨道以保留在最终输出中。这些虽是人声但无需翻译，适用于短剧、电影等场景。默认开启；传 `--no-detect-nonverbal-and-singing` 关闭。 | 启用 |
| `--denoise` | 降噪级别：`none` / `normal` / `aggressive` | `aggressive` |
| `--extract-residual-noise` / `--no-extract-residual-noise` | 提取 ASR 未识别区间的背景噪音片段（写字、摩擦、开门等），在最终混音时叠加到背景音轨道。需要启用人声分离。默认开启；传 `--no-extract-residual-noise` 关闭。 | 启用 |
| `--asr-mode` | ASR 模式：`basic` / `precise`。`precise` 会执行二次说话人切分，生成校准日志（详见[二次说话人切分校准日志说明](二次说话人切分校准日志说明.md)） | `precise` |
| `-v` / `--enable-visual-diarization` / `--no-enable-visual-diarization` | 是否启用视觉辅助说话人切分（视觉 diarization）。默认关闭，关闭时本地抽 mp3 上传服务端（带宽友好）；开启时直接上传完整 mp4，由服务端结合人脸跟踪/嘴部运动等视觉信号辅助说话人切分。 | 关闭 |
| `--translation-models` | 翻译模型（逗号分隔）。各模型翻译质量对比见 [大语言模型翻译测评报告](resourses/2026年最新大语言模型翻译测评报告：中文_英语到印地语.md) | 自动选择 |
| `--extra-translation-guideline` | 额外翻译指南文件路径 | 无 |
| `--tts-aware-max-retries` | TTS 感知翻译自适应重试次数 | 10 |
| `--tts-aware-min-candidate-count` | 每个片段至少保留的合格候选音频数量（1-10，服务端自动限制范围） | 3 |
| `--asr-reselect` | 翻译完成后执行 ASR 候选重选：用更大 ASR 模型批量识别所有候选音频，回听比对结果（判定 FAIL / 召回率不足）只扣分不淘汰，与文本相似度、音色相似度、音质分一起排序（幻觉嫌疑候选先降位）。默认开启；传 `--no-asr-reselect` 关闭（省去批量识别耗时）。 | 开启 |
| `--final-lufs` | 最终音频 `final.mp3` 的整体响度目标，单位 LUFS（EBU R128 / ATSC A/85 广播电视响度标准，数值越接近 0 越响）。控制视频合成后的最终音量：服务端在最终混音后把整条音频归一化到此响度。`-24` 为广播电视标准响度；要更响可调到 `-18`，要更轻可调到 `-30`。 | `-24` |
| `--stop-after-translation` | 翻译完成后停止流水线，跳过 TTS / 音频合并 / 最终混音。翻译完成后始终生成 `full_translation.srt` 字幕文件（无论是否启用此参数）。核心用途：翻译文本后人工介入检查，核查字幕内容和翻译指南，确认无误后再继续后续流程。 | 关闭 |
| `-e` / `--edit-rerun` | 编辑重跑模式：检测本地编辑（改 ASR / 改翻译 / 替换合成音频 / 删语种 / 删 mp3 / 删 txt），上传修改的文件并删除服务端对应的下游产物，服务端跳过 ASR 直接从翻译开始，只重跑受影响部分。要求服务端已有该任务的运行记录（详见[客户端编辑重跑模式](#客户端编辑重跑模式)）。 | 关闭 |
| `-n` / `--new-task` | 强制从零开始：删除本地已翻译视频、`segments` 目录和 `.vt_task_id` 文件，在服务端创建全新任务。用于需要完全重跑的场景。 | 关闭 |
| `-k` / `--keep-server-files` | 调试用：跑完后不归档、不删除服务端任务目录，方便检查中间产物。 | 关闭 |

#### 翻译模型列表（`--translation-models`）

客户端是开源的，默认使用的模型列表在 `video_translate.py` 的 `DEFAULT_MODELS` 变量中定义：

```python
# 对外客户端/video_translate.py
# qwen3.8-flash 出现两次是有意设计：占两个 fallback 槽位，获得两次独立采样机会
DEFAULT_MODELS = ['qwen3.8-flash', 'qwen3.8-flash', 'gemini-3.5-flash-lite', 'gpt-5.6-luna', 'deepseek-v4-pro', 'doubao-seed-2-1-turbo', 'qwen3.8-max', 'gpt-5.6-terra', 'gemini-3.6-flash']
```

翻译时会**按顺序依次尝试**列表中的模型，因此：

- **模型可以重复**：同一模型出现多次表示它占用多个槽位——首次失败（服务出错或译文验证不通过）后，用**同一个模型再采样一次**（LLM 输出具有随机性，重试可能给出不同译文）。例如上例中 `qwen3.8-flash` 写了两次，即首个槽位失败后还有一次同模型重试机会。这是有意设计，不是笔误，请勿去重。
- **顺序兜底保证鲁棒性**：如果某个模型服务出错或不可访问，会自动跳到列表中的下一个模型继续翻译，不会因为单个模型故障导致整个流程中断。
- **自定义方式**：既可以在命令行通过 `--translation-models modelA,modelB` 临时指定，也可以直接修改 `DEFAULT_MODELS` 变量调整默认值。

各模型的翻译质量对比见 [大语言模型翻译测评报告](resourses/2026年最新大语言模型翻译测评报告：中文_英语到印地语.md)。

#### TTS 时长感知翻译与时长匹配

不同语言语速差异大，翻译后语音时长往往与原文不一致。为了保证视频画面不被拉伸、背景音轨不漂移，本系统要求**每段 TTS 合成音频的时长严格等于原段时长**，时长贴合的责任全部收敛到 TTS 段自身，依次有三层兜底：

| 层 | 手段 | 何时触发 |
|---|------|---------|
| 第 1 层 | LLM 调整翻译措辞 | 试合成 → 测时长 → 超范围则让 LLM 改写措辞重译，默认重试 10 次（`--tts-aware-max-retries`） |
| 第 2 层 | 模型重合成（仅支持 `duration` 参数的 TTS） | 第 1 层无法消化时，用带 duration 参数喂回模型直接生成等长音频 |
| 第 3 层 | 信号级时长拉伸 + 声学编辑 | 兜底：翻译与合成全部完成后，统一对每个候选做时长对齐（优先声学编辑保持听感，失败则严格拉伸到目标时长） |

第 3 层在翻译/合成完成后的统一后处理阶段执行，**落盘即严格等长**，不留误差。

> 💡 视频画面和背景音轨不再做任何拉伸，因此音频段必须严格等长，没有"允许误差"的概念。如对 LLM 重译次数有特殊要求可调 `--tts-aware-max-retries`。

**TTS 时长感知翻译的调优参数：**

| 参数 | 说明 | 默认值 |
|------|------|--------|
| `--tts-aware-min-candidate-count` | 每个片段至少保留的合格候选音频数量。值越大候选越多、选优质量越高，但 TTS 合成次数也越多、耗时越长。服务端自动限制在 1-10 范围 | 3 |

> 💡 时长准入窗（相对窗 = [pref − 0.2, pref + 0.2]，短句另有绝对差放宽）由服务端参数决定，客户端不暴露。

### 音频翻译 `audio_translate.py`

仅翻译音频文件，不涉及视频处理：

```bash
python audio_translate.py "1.mp3" -t en --server <ServerIP>
python audio_translate.py "1.mp3" "2.mp3" -t en hi --server <ServerIP>
```

### 批量视频翻译 `batch_video_translate.py`

批量翻译目录下的所有视频（如整部短剧的多个片段）：

```bash
python batch_video_translate.py "E:\短剧\《逐玉》" -t en --server <ServerIP>
```

**用法与 `video_translate.py` 基本一致**，区别是传入的不是视频文件，而是**目录**--每个视频独立目录的上级目录即可。脚本会递归扫描，自动找到所有视频，校验独立目录/目录名唯一性，跳过已翻译的视频。

**核心优势：避免模型重复加载卸载**

翻译流水线涉及约 15 个 AI 模型（人声分离、ASR、TTS、说话人识别等），每个模型加载到 GPU 需要数十秒到数分钟。批量模式下，服务端会把所有视频的相同阶段集中处理（如先用同一种 ASR 模型识别完全部视频，再切换到下一种模型），每个模型只需加载卸载 1 次：

| 模式 | 60 个视频的模型加载次数 | 说明 |
|------|----------------------|------|
| 逐个串行 | 15 模型 × 60 视频 = **900 次** | 每个视频独立走完整流水线，模型反复加载卸载 |
| 批量模式 | **15 次** | 每个模型加载 1 次处理完全部视频再卸载 |

> ⚠️ 由于模型集中调度，任务运行顺序可能与直觉不同。批量翻译任务可能运行数小时，中途退出后重新执行同样命令即可续跑--已完成的步骤会自动跳过。详见 [批量翻译断点续跑说明.md](批量翻译断点续跑说明.md)。

---

## 客户端编辑重跑模式

翻译完成后，如果对 ASR 文本或翻译结果不满意，可以在本地编辑后**只重跑受影响的部分**，无需重新执行耗时的 ASR 流程。

### 用法

```bash
# 视频翻译
python video_translate.py "1.mp4" -t en --server <ServerIP> --edit-rerun

# 音频翻译
python audio_translate.py "1.mp3" -t en hi --server <ServerIP> --edit-rerun
```

### 前置条件

- 服务端已有该任务的运行记录（`.vt_task_id` 对应的任务存在且已完成 ASR 阶段）
- 客户端本地已通过正常翻译下载过 `segments/` 目录结构

### 编辑场景

启动后，客户端会逐一对比本地与服务端的文件内容/存在性，检测到以下编辑后自动处理：

**术语说明：**

| 简称 | 完整路径 | 说明 |
|------|----------|------|
| ASR 文本 | `segments/ASR/{stem}.txt` | 原声音频的语音识别结果。格式：第一行=ASR 文本，第二行=音频时长秒数（三位小数） |
| ASR 字幕 | `segments/ASR/full_text.srt` | ASR 全文字幕（SRT 格式，含时间戳）。编辑后 `--edit-rerun` 只覆盖文本（保留原始时长/断句），SRT 优先于 txt 独立修改 |
| 翻译文本 | `segments/{lang}/{stem}.txt` | ASR 文本翻译到目标语言后的文本 |
| 合成音频 mp3 | `segments/{lang}/{stem}.mp3` | 基于翻译文本 TTS 合成的目标语言音频 |
| 翻译候选 md | `segments/{lang}/{stem}.md` | 翻译过程中保存的候选/调试信息 |
| 翻译字幕 | `segments/{lang}/full_translation.srt` | 完整翻译字幕文件（`--stop-after-translation` 模式生成，可人工编辑后 `--edit-rerun` 回写 txt） |
| 翻译指南 | `segments/{lang}/translation_guidelines.txt` | 翻译指南文件（修改后 `--edit-rerun` 会删除所有翻译产物强制重新翻译） |
| 非语音片段 | `segments/non_speech_vocal_events/{clip}.mp3` | 检测到的笑声、咳嗽、唱歌等非语言人声事件切片。最终混音时叠加到背景音轨；删除误判片段后 `--edit-rerun` 会从背景音中移除 |

| 场景 | 操作方式 | 客户端检测 | 自动执行 |
|------|----------|-----------|---------|
| **改 ASR 字幕** | 编辑 `segments/ASR/full_text.srt` | 下载服务端 SRT 对比，内容不一致 | 解析 SRT 只将文本写回对应 txt（保留原始时长，不修改断句）并上传；删除所有语言目录下同 stem 的 翻译文本 + 合成音频 mp3 + 翻译候选 md + 候选目录；忽略 txt 的独立修改 |
| **改 ASR 文本** | 编辑 `segments/ASR/{stem}.txt` | 下载服务端 ASR 文本逐字对比，内容不一致 | 上传新 ASR 文本；删除所有语言目录下同 stem 的 翻译文本 + 合成音频 mp3 + 翻译候选 md + 候选目录 |
| | | | 若时长行（第二行）也变更：额外删除 `segments/{stem}.mp3` + 各语言目录下 `{stem}.mp3` + md + 候选目录，服务端重新切分 |
| **新增 ASR 文本** | 在 `segments/ASR/` 下新建 `{stem}.txt` | 客户端有但服务端没有 | 校验两行格式 + 时长 > 0.3s → 上传 txt；服务端自动从人声音频切分 mp3 |
| **改翻译文本** | 编辑 `segments/{lang}/{stem}.txt` | 下载服务端翻译文本逐字对比，内容不一致 | 上传新翻译文本；删除该语言目录下同 stem 的 合成音频 mp3 + 翻译候选 md + 候选目录 |
| **替换合成音频** | 用候选/外部音频替换 `segments/{lang}/{stem}.mp3` | 对比本地与服务端文件大小，大小不一致则判定修改（大小相同则比 MD5 哈希） | 上传新 MP3；删除 combined.mp3 + final.mp3 触发重新合成 |
| **删语种** | 删除本地语言目录（如 `English/`） | 本地目录不存在 | 删除服务端对应语言目录 |
| **删某句合成音频** | 删除 `segments/{lang}/{stem}.mp3` | 本地合成音频 mp3 缺失 | 删除服务端对应 合成音频 mp3 + 翻译候选 md + 候选目录 |
| **删某句翻译文本** | 删除 `segments/{lang}/{stem}.txt` | 本地翻译文本缺失 | 删除服务端对应 翻译文本 + 合成音频 mp3 + 翻译候选 md + 候选目录 |
| **改翻译字幕** | 编辑 `segments/{lang}/full_translation.srt` | 下载服务端 SRT 对比，内容不一致 | 上传 SRT；解析 SRT 将文本写回对应 txt 并上传；**逐句比对文本，仅文本有变更的句子才删除对应 TTS 产物**；删除 combined/final；忽略 txt 的独立修改 |
| **改翻译指南** | 编辑 `segments/{lang}/translation_guidelines.txt` | 下载服务端指南对比，内容不一致 | 上传新指南；删除该语言目录下所有翻译 txt + TTS 产物 + combined/final，强制重新翻译 |
| **删非语音片段** | 删除 `segments/non_speech_vocal_events/{clip}.mp3` | 本地片段缺失，服务端仍存在 | 删除服务端对应片段；删除所有语言的 final.mp3 触发重新混音（该片段不再叠加到背景音） |

#### SRT 回写 txt 规则

ASR 字幕（`full_text.srt`）和翻译字幕（`full_translation.srt`）共用同一套 SRT 回写机制。编辑后 `--edit-rerun` 时，客户端会解析 SRT 中每条字幕的**开始时间**，与已有 `{stem}.txt` 文件名（stem 为起始秒数）进行匹配，将字幕文本写回对应 txt：

| 步骤 | 说明 |
|------|------|
| **时间匹配** | 取 SRT 每条字幕的开始时间（秒），在已有 txt 文件中寻找**时间差最小**的 stem，允许误差 **300ms**（字幕编辑软件可能微调时间戳，此容差用于兜底） |
| **匹配成功** | 将 SRT 文本写入对应 `{stem}.txt` 并上传服务端；删除下游产物（ASR SRT：所有语言的翻译+TTS；翻译 SRT：该语言的 TTS 产物）；删除 combined/final 触发重新合成 |
| **匹配失败** | 打印 `[跳过]` 警告并忽略该条字幕，不写回任何 txt |
| **文本未变** | 若 SRT 解析出的文本与现有 txt 内容完全一致，跳过该句（不重复上传/删除） |
| **只改文本** | SRT 回写**只覆盖文本**，不修改断句/时长。ASR txt 的时长行（第二行）保持原值；字幕编辑软件对时间戳的微调会被忽略 |
| **txt 独立修改** | 当 SRT 被修改时，txt 的独立修改会被**忽略**——以 SRT 内容为准，防止 SRT 与 txt 不一致 |

> 💡 匹配基于开始时间而非序号，因此即使 SRT 中增删了条目导致序号变化，只要时间戳对得上就能正确回写。

处理完成后，服务端跳过整个 ASR 流程（人声分离、语音识别、残差合并），**直接从翻译步骤开始**，仅重跑受影响的部分。

新增/修改 ASR 文本时，服务端会在翻译前执行「音频修复」步骤：扫描 ASR txt 对应的 mp3，缺失则从人声音频切分（含响度兜底），并更新 `final-asr-result.json`。时长变更的检测和旧 mp3 删除由客户端负责（对比本地与服务端 txt 的第二行时长，服务端旧 txt 可能没有第二行，此时只要客户端有时长行就视为变更）。

#### 手动拆句示例

针对视觉+声纹都无法切开的句子（极少数情况：声纹很接近、两人说话连成一片、中间无人脸切换），可以手动拆分：

假设原句 `62.300.txt` 文本 "ABCD"，时长 5.000s：

1. 修改 `62.300.txt`：第一行改为 "AB"，第二行改为 `2.500`
2. 新建 `64.800.txt`：第一行 "CD"，第二行 `2.500`
3. 运行 `--edit-rerun`

客户端自动上传修改和新增的 txt，删除旧 mp3；服务端自动切分两段新 mp3，更新 JSON，然后翻译受影响段落。

### 自动删除已翻译视频

编辑重跑模式下，会自动删除本地已翻译的目标语言视频（如 `1_translated_en.mp4`），否则已存在的视频会触发跳过检查导致任务不被执行。仅删除本次命令 `-t` 指定的目标语言视频，未指定的语言不受影响。

### 时间同步检查

启动时会自动检查客户端与服务端系统时间差异：
- 差异 > 5 秒：打印警告
- 差异 > 60 秒：打印强烈警告，建议同步系统时间

> 时间差异仅影响断点续跑的缓存判断，不影响编辑重跑的正确性（编辑检测基于文本内容对比，不依赖时间）。

### 示例工作流

```
# 1. 首次翻译
python video_translate.py "1.mp4" -t en --server 192.168.1.100

# 2. 翻译完成后，编辑本地 ASR 字幕修正识别错误
#    编辑 1/segments/ASR/full_text.srt（推荐，批量编辑更方便）
#    或编辑 1/segments/ASR/0.000.txt 逐段修改

# 3. 编辑重跑——只重新翻译受影响的段落
python video_translate.py "1.mp4" -t en --server 192.168.1.100 --edit-rerun
```

### 翻译检查工作流（`--stop-after-translation`）

翻译完成后人工介入检查翻译质量，确认后再继续 TTS 合成：

```
# 1. 仅翻译，跳过 TTS / 音频合并 / 最终混音，生成 full_translation.srt
python video_translate.py "1.mp4" -t en --server 192.168.1.100 --stop-after-translation

# 2. 人工检查 segments/English/full_translation.srt 字幕内容
#    如需修改翻译，直接编辑 SRT 文件（编辑重跑会自动解析 SRT 回写 txt）
#    如需调整翻译风格，编辑 segments/English/translation_guidelines.txt 翻译指南

# 3. 编辑重跑——用修改后的 SRT/指南重新翻译，然后继续完整流程
python video_translate.py "1.mp4" -t en --server 192.168.1.100 --edit-rerun

# 4. 如翻译无需修改，直接运行完整流程（跳过翻译，从 TTS 开始）
python video_translate.py "1.mp4" -t en --server 192.168.1.100
```

> 💡 编辑重跑模式与断点续跑兼容。如果编辑重跑过程中途中断，再次执行同样的 `--edit-rerun` 命令即可续跑。

### 删除误判非语音片段

检测到的非语言人声事件（笑声、咳嗽、唱歌等）偶尔会误判。翻译完成后可在本地试听 `segments/non_speech_vocal_events/` 目录下的 mp3 片段，删除误判后编辑重跑即可从背景音中移除：

```
# 1. 首次翻译
python video_translate.py "1.mp4" -t en --server 192.168.1.100

# 2. 试听 segments/non_speech_vocal_events/ 下的片段
#    发现 25.290.mp3 是误判（实际是正常说话）
#    删除该 mp3 文件

# 3. 编辑重跑--服务端删除该片段并重新混音
python video_translate.py "1.mp4" -t en --server 192.168.1.100 --edit-rerun
```

编辑重跑会删除服务端对应的片段文件，并删除所有语言的 `final.mp3` 触发重新混音。重新混音时该片段不再叠加到背景音轨道。

---

## 依赖安装

### 1. Python 环境

```bash
pip install requests
```

### 2. FFmpeg

FFmpeg 是必需的外部工具，需在 PATH 中可用：

```bash
# 验证安装
ffmpeg -version
ffprobe -version
```

### 3. Common 模块

```bash
git clone --recurse-submodules https://github.com/xstar-city/VideoTrans-Client.git
cd VideoTrans-Client
cd Common && pip install -e . && cd ..
```

详见 [Common/README.md](https://github.com/xstar-city/VideoTrans-Common/blob/main/README.md)

---

## 常见问题

**Q: 翻译中断了怎么办？**  
A: 重新运行同样的命令即可续跑。已完成的步骤（ASR、翻译、TTS 等）会自动跳过。详见 [批量翻译断点续跑说明.md](批量翻译断点续跑说明.md)。

**Q: 任务失败显示错误代码怎么办？**  
A: 错误代码是流水线失败时的简要分类，帮助您快速定位问题。完整错误代码列表及处理建议见 [错误代码说明.md](错误代码说明.md)。所有错误退出后都可以重跑命令续跑。

**Q: 如何强制从零开始？**  
A: 删除视频目录下的 `.vt_task_id` 文件，或运行时加 `--new-task` 参数。

**Q: 视频不在独立目录怎么办？**  
A: 运行 `Tools/organize_videos_into_folders.py` 自动整理。

**Q: 支持哪些视频格式？**  
A: mp4、mov、mkv、avi、webm、m4v。非 mp4 格式会自动转换。

**Q: 服务端连接不上？**  
A: 检查 `--server` 参数是否正确，确认服务端已启动且端口可达。
