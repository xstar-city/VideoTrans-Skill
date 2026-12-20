---
name: videotrans
description: Use when the user wants to translate or re-dub video/audio with VideoTrans — 短剧出海/整部剧批量翻译/单集或少量视频/单人讲座或教学视频/指定音色重新配音/断点续跑或编辑重跑/纯人声音频翻译；600+ 输出语言、保留原音色、可选 AI 对口型，成本约为同类全自动方案的 1/10。也给已有视频打品牌 logo/水印（Tools/burn_logo.py）；水印可关闭（--no-burn-logo）或换成用户自己的 logo（--burn-logo-image）。
metadata:
  version: 1.5.0
  updated_at: 2026-12-16
---

# VideoTrans Skill

供 AI Agent 调用的视频翻译配音 skill。本文件是**操作契约**（何时用、怎么跑、红线）；完整参数、文件结构与排障见 [README.md](README.md)。

## 安装

```bash
git clone --recurse-submodules https://github.com/xstar-city/VideoTrans-Skill.git
cd VideoTrans-Skill
pip install requests                 # Python 依赖
cd Common && pip install -e . && cd ..   # Common 模块
```

FFmpeg / FFprobe 需在 PATH（`ffmpeg -version` 验证）。

3. **认证（一次性，云端任务必需）**：在用户中心创建访问令牌（PAT，scope 含 `profile:read`），将令牌写入 `~/.videotrans/newapi_pat`（一行纯文本，权限 600；**永不进仓、不进环境变量**）。文件缺失时云端任务在登记阶段报错并给出指引。

## 执行约定

- **建议在仓库根目录执行**：`Common` 已通过 `pip install -e .` 装进环境、与执行目录无关；但脚本按仓库根相对路径引用（如 `Tools/burn_logo.py`），以仓库根为 cwd 是既定约定。
- 用已装 `requests` 的 Python 解释器执行；不要假设系统默认 `python` 满足依赖。
- 默认走**云端调度器**：先登记任务（提交幂等键持久化于输入目录 `.vt_job.json`）再排队分配 GPU 节点（用户 PAT 鉴权；排队/开机/预热不计费，分配成功起按占用计费）。续跑同命令自动复用同一任务，不会重复排队计费。
- 一个服务端同时只跑一个任务；并发靠多节点或排队。
- `-k`/`--keep-server-files`（仅视频入口）：仅本地调试（`--local`）时使用——跑完不归档、服务端产物保留；云端默认**不加**，跑完自动归档，断点续跑自动从云端恢复。

## 认证与调度

- 凭证：用户 PAT，`~/.videotrans/newapi_pat`（600 权限，永不进仓/环境变量）；创建指引见「安装」。
- 云端流程：登记任务（`.vt_job.json` 持久幂等键）→ 排队分配 → 执行（自动续租）→ 结束释放；排队/开机不计费。
- 续跑状态门：登记后查询上次任务——deliverable 尝试离线取回（通道未开通时明示，不占 GPU）；completed 提示已完成（-e 返修自动登记新任务；-n 重跑）；expired 提示过保留期（-n 重跑）；failed/cancelled 原命令重跑=自动登记新任务凭旧工作区续跑。三态均不申请 GPU。
- 监控链接：客户端登记成功后**自动签发并打开**临时只读链接（系统默认浏览器），任务结束自动撤销；签发失败时主管模型可手动补签（`POST /api/link {client_key}`，任务结束 `POST /api/link/revoke {nonce}`）；旧 `?key=` 链接已废弃。
- 终端输出不含节点地址；节点 URL 属内部信息，排障由管理员面板看。
- 入口对接状态：video_translate.py / batch_video_translate.py 已接入；basic / voice_replace / audio 独立入口未对接（云端直调报迁移指引），现状见文末「深入」。
- 多输入任务的状态目录取排序后首个输入的父目录，续跑参数顺序不影响任务归并。

## 场景路由

| 用户给的东西 / 说法 | 脚本 | 必带参数 |
|---|---|---|
| 目录（整部剧、多集） | `batch_video_translate.py <目录>` | `-t` |
| 若干视频文件，未提单人 | `video_translate.py <文件...>` | `-t` |
| 文件 + 明确单人/讲座/教学/播客/访谈 | `video_translate_basic.py <文件...>` | `-t` |
| 换音色/重新配音（不翻译） | `video_voice_replace.py <文件...>` | `--ref <参考音频>`；**无 `-t`** |
| 音频文件（无视频） | `audio_translate.py <文件...>` | `-t`；纯人声内容加 `--free-duration` |
| 已有视频打 logo/水印（不翻译） | `Tools/burn_logo.py <视频...>` | 无 `-t`；输出 `<原名>_logo.mp4`；`--logo <PNG>` 换自己的图 |

> `video_voice_replace.py` 最不成熟：仅用户明确要求换音色时用，动手前提醒。
> `--free-duration`（仅 audio_translate）：不卡时长、成品纯人声；**有 BGM/音效的内容禁用**。
> 音频与换音色入口**只有长参**：`--new-task`/`--edit-rerun` 没有 `-n`/`-e` 短参，也没有 `-k`（加短参会直接报 unrecognized arguments）。
> 翻译质量审查模型链：`--review-models <逗号分隔>`（仅 `video_translate.py` 与 `audio_translate.py`；不传则服务端用默认审查链）。

## 对口型（`-l/--lipsync`，三入口默认关）

- 三个视频入口都有 `-l`：在翻译成片基础上做口型对齐，另出 `<stem>_translated_<lang>_lipsync.mp4`，翻译成片不受影响。
- 三入口默认关：用时要显式加 `-l`（basic 单人入口同样）；开启后压缩视频上传随之发生（未指定 `--subtitle-mode` 时 480p/25fps，指定时 720p/25fps 共用一份件，供远程归属分析）。
- 三个视频入口都走分轨两阶段：压缩视频远程分析归属 → 逐驱动窗切高清片段远程生成 → 本地装配；三开关所有入口齐全——`--lipsync-clear-cache` 只清产物重做，`--lipsync-reanalyze` 跳过计划复用、强制重新分析。
- 交付分辨率长边 ≤1920（超限等比缩小）；整片分析不限时长（超长视频分析耗时约与视频等长）。
- 口型阶段失败不阻断翻译交付：成片照常产出，日志带警告；旧 `_lipsync` 成片已存在且较新时自动跳过，`--lipsync-reanalyze` 强制重做。
- 编辑重跑（`-e`）时口型成片已存在 → 自动续开口型阶段精准刷新（幂等复用未变容器、仅重做失效容器并重装配；口型成片不存在则不自动开口型）。

## 品牌水印（默认开）

- 翻译成片默认带品牌水印（避让选角 + 60s 循环 + 弹出动画）。用户不想要 → `--no-burn-logo`。
- 用户要自己的 logo → `--burn-logo-image <PNG路径>`（只换图，避让/循环规格不变）；`--burn-logo-corner` 指定角、`--burn-logo-static` 回整片常亮——三个视频入口均有这组开关。
- 已有视频补打/换标（不翻译）→ `Tools/burn_logo.py`（`--logo` 换图、`--corner` 定角）。详见 [品牌水印logo说明.md](品牌水印logo说明.md)。

## 源语言 `-s`

默认 `zh`；中文/英文可省略。**其它语言必须按用户明说指定**（`-s ja` / `-s ko` …）。不要根据 SRT 内容、文件名或画面猜源语言——猜错会让 ASR 整个跑废。

## 工作模式（由参数决定，别选错）

| 用户说 | 模式 | 怎么跑 |
|---|---|---|
| 正常翻译 | 新任务 | 原命令 |
| 上次断了 / 继续 / 接着来 | 断点续跑 | **同一条命令原样重跑**，不加 `-n` |
| 改了字幕 / 这几句不对 / 重配这句 | 编辑返修 | 视频入口加 `-e`；音频入口只有长参 `--edit-rerun` |
| 先只翻文本我要检查 | 翻译检查 | 原命令加 `--stop-after-translation` |
| 再加一种语言 | 断点续跑 | `-t` 后追加新语种 |

- 续跑靠 `.vt_task_id` 复用服务端工作目录，已完成步骤自动跳过；**除非用户明确要求从零开始，绝不加 `-n`**。续跑沿用首次 `-s`。
- 调度器按输入文件清单生成提交摘要：续跑时输入内容变了（换文件/改大小）会被按「内容冲突」拒绝——确要重来加 `-n`，改字幕/译文走 `-e`（不影响摘要）。
- `-e` 依赖本地 `segments/` + 服务端任务记录；改 `segments/ASR/full_text.srt` 或 `segments/<语言>/full_translation.srt` 才生效，视频旁的输入字幕 `1.srt` 改了不生效（需同步进 ASR srt）。音频入口同规则，用长参 `--edit-rerun`。
- 输入要求：每个视频一个独立文件夹；可选同名 `.srt` 提升准确率。整理用 `Tools/organize_videos_into_folders.py`，补字幕用 `Tools/copy_matching_srt_to_video_folders.py`（不要手工搬 SRT）。

## 输出契约

- 成片：`<stem>_translated_<lang>.mp4`（口型开启时另出 `_lipsync.mp4`，三入口都要显式加 `-l`）。
- 字幕处理默认不启用（三入口一致，默认无字幕输出行为不变）：显式加 `--subtitle-mode {replace,erase-replace,recognize}` 才启用——`replace` 贴译制字幕不擦原字幕、`erase-replace` 擦原字幕+贴译制字幕（两者均另出 `_sub.mp4`；单开压缩档 720p/源帧率，与口型/视觉同开 25fps 共用一份件）；`recognize` 只产 OCR 参考源 SRT 供 ASR 联合校准（不贴字、不擦除、不出 `_sub` 成片）。显式指定后字幕链失约硬中断不降级。
- 中间产物：`segments/`（ASR 逐段 txt + full_text.srt；各语言 txt/mp3/候选/full_translation.srt），可二次编辑后 `-e` 返修。
- 批量任务可能数小时：后台启动、日志落盘，跑完或报错再汇报；中断重跑同命令续跑。
- **「900s 无新输出」不是失败**：视频入口日志形如 `错误: 任务 <id> 已 900s 无新输出`（批量入口前缀 `[错误]`），音频入口形如 `任务超时: …`——这是客户端活性看门狗，服务端仍在跑；稍后用同一条命令重跑续跑，若被「服务端已有任务运行中」拒绝说明任务还在跑，再等。
- 汇报时逐条列出日志中的 `>>> WARN: W_*`（尤其 `W_TTS_MISSING` = 该段静音无配音）；错误与警告码表见仓库内 `错误代码说明.md`。

## 红线

- 音频/换音色任务加 `-k`/`-e`/`-n` 短参 → 直接报 unrecognized arguments（这些入口只有长参）。
- 手工搬 SRT → 用 copy_matching_srt 工具。
- 前台阻塞跑批量 → 超时。
- 用户说续跑却加 `-n` → 进度全丢。
- 用户说改了字幕却直接重跑 → 应加 `-e`（音频入口用长参 `--edit-rerun`）。
- 猜源语言 → 只用用户明说的，否则默认 `zh`。
- 续跑输入变了却反复重试 → 摘要冲突是设计行为，加 `-n` 重来或 `-e` 返修，不绕过。
- 把 `~/.videotrans/newapi_pat` 内容写进任何文件/日志/命令输出 → 泄露用户凭证。

## 深入

参数全表、文件结构、SRT 回写、断点续跑原理、错误码：见 [README.md](README.md) 与仓库内各说明文档。

- `video_translate_basic.py` / `video_voice_replace.py` / `audio_translate.py` 独立入口的调度对接未完成（云端直调会得到迁移指引报错）；单人/换音色/纯音频场景暂用 `video_translate.py`（音频文件可直接传入）或等对接批次。