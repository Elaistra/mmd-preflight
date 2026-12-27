# mmd-preflight — MMD + Ray-MMD 渲前静态安检器

> Offline Static Preflight Checker for Native MikuMikuDance (PMM / EMM / PMX / VMD) & Ray-MMD Projects

一个**零第三方 Python 依赖**的离线静态检查工具。把原生 MMD 工程文件夹、`.pmm` 或 `.emm` 拖进去，不用打开 MMD 就能在几秒内扫出**贴图/FX 失效路径、MME 漏绑与 PMM/EMM 对象不一致、Ray-MMD 抗锯齿/阴影宏误配、舞台材质大面积默认 `material_2.0.fx`、PMX 准标准骨与日文表情缺失、VMD 前 30 帧未预热、音频开头静音与音画帧数漂移**等常见翻车点，并输出 `preflight_report.md` 与结构化 `preflight_report.json`。

## 解决什么痛点

做原生 MMD + Ray-MMD 渲染前，最折磨人的就是挂机渲了几小时才发现工程本身有暗伤：
- 换了文件夹或发给别人后，PMM / EMM / PMX / 文本 `.x` / `.fx` 里藏着失效的绝对或相对路径，贴图变白或模型黑块。
- 忘了改 `ray.conf` 里的 `AA_QUALITY`（开渲时还开着预览 `0`）、阴影或主光宏被条件编译分支盖掉。
- 舞台几十个材质槽全挂着原版默认 `material_2.0.fx` 没区分材质，或者 `ALBEDO_MAP_APPLY_SCALE` / 压光参数没配对。
- 模型缺少 `上半身2`、`グルーブ`、`左腕捩` 等 13 项常用准标准骨或 `まばたき` / `あいうえお` 日文表情导致动作/口型失效。
- VMD 动作在 `F0–29` 剧烈起跳没留物理预热帧，或者 BGM 开头藏了一段静音导致动作和音乐差拍。

## 检查范围一览

| 模块 | 离线检查内容 |
| --- | --- |
| **外部依赖路径** | 解析 PMM 0002 模型/附件/媒体字段、EMM 对象与通道、PMX 贴图表、文本 `.x` 贴图、FX 的 `#include` / `ResourceName` / `DefaultEffect`，逐项定位失效路径与行号 |
| **PMM / EMM 一致性** | 自动比对 PMM 与同名 EMM 里的 PMX 列表差异，兼容 UTF-8、CP932 / Shift-JIS、GBK、UTF-16 多种日文/中文编码 |
| **Ray-MMD 配置** | 沿当前工程实际引用的 Ray 入口展开条件宏，记录 `AA_QUALITY`、`SSAO_QUALITY`、`SSDO_QUALITY`、`SHADOW_QUALITY`、`MAIN_LIGHT_ENABLE` 等真实生效值与源码行号 |
| **舞台材质检查** | 统计 PMX 材质槽显式/继承覆盖率；当原版 `material_2.0.fx` 占比超过 80% 时在严格度 2/3 自动阻断，并提示检查材质分组、透明槽与贴图尺寸 |
| **PMX 模型与 VMD 动作** | 核查 13 项准标准骨与 9 项常用日文表情覆盖率；统计 VMD 骨骼/表情/镜头末帧时长，并检测 `F0–29` 是否存在无预热的剧烈位移/旋转 |
| **音频与音画对齐** | （可选，需本机 FFmpeg/FFprobe）读取 WAV/MP3/FLAC/OGG 采样率、时长、开头静音（`−50 dBFS` 连续 `≥20 ms`），并与 VMD / PMM 跨度比对 |
| **可选角色基线对账** | 传入 `--baseline-dir` 时，可跨工程比对同一模型在 Main / MaterialMap / OutlineMap / SSAOMap 等通道上的 EMM 绑定与 PMX 材质槽顺序差异 |

## 输出报告示例

运行后会生成可读的 `preflight_report.md` 和可供脚本消费的 `preflight_report.json`：

```markdown
# MMD + Ray 渲前静态安检

**🔴 阻断 4　🟡 警告 2　🟢 通过 1**　⚪ 记录 3

## 🔴 阻断（4）
- **失效路径** · `demo.emm` · main pmd1 L11 · 相对路径 · missing_shader.fx
- **预览 Ray 抗锯齿关闭** · `ray.conf` · demo.emm · AA 定义 L1；AA_QUALITY=0、SSAO_QUALITY=2、SHADOW_QUALITY=3

## 🟡 警告（2）
- **音频时长、采样率与起点** · `bgm.wav` · 2.250000 s，48,000 Hz，2 声道；开头静音 0.250042 s（−50 dBFS，连续 ≥20 ms）
```

## 环境要求与安装

- **Python 3.12+**（纯标准库，**无需 `pip install` 任何第三方包**）
- **可选**：音频检查功能需要本机已安装 `ffmpeg` / `ffprobe`（加入系统 `PATH`，或通过环境变量 `FFMPEG_BIN` / `FFPROBE_BIN` 指定）；未安装时不影响 PMM/EMM/PMX/VMD/Ray 检查。

```bash
git clone https://github.com/Elaistra/mmd-preflight.git
cd mmd-preflight
```

## 快速上手

### 1. Windows 直接拖拽

把一个 MMD 项目文件夹、`.pmm` 或 `.emm` 文件拖到 `mmd_preflight_drop.cmd`。窗口会保留检查结果和报告路径，按任意键关闭。默认报告写到项目同级的 `_preflight/` 目录。终端和自动化脚本继续用 `mmd_preflight.cmd`，不会等待按键。两个启动器和 `mmd_preflight.py` 请放在同一目录。

如果路径里有 `%NAME%` 这类字样，`cmd.exe` 可能先把它替换成环境变量值。请在 PowerShell 中直接运行 `python .\mmd_preflight.py '.\%NAME%\场景.pmm'`。

默认位置只更新同一目标未改动的成对报告。Markdown 末尾的生成标记用于核对整份 JSON，即使只在 JSON 里加了备注也会保留。遇到其他工程、缺件、手改稿、没有标记的旧版报告或正在写入的位置，工具会在 `_preflight/` 里另选带路径摘要的子目录。多份工程同时检查也会各自占用独立位置。实际路径见终端最后两行。

显式指定 `--out` 会直接更新指定目录里的同名报告，输出必须位于工程与基线目录之外。需要并行运行时请为不同任务指定不同的 `--out`，或使用默认位置。

### 2. 命令行运行

```bash
# 检查整个 MMD 工程目录（默认严格度级别 2）
python mmd_preflight.py "./my_mmd_project"

# 指定单个 PMM/EMM 文件、严格度级别与输出目录
python mmd_preflight.py "./my_mmd_project/scene_final.pmm" --gate 3 --out "./preflight_out"

# 只检查当前场景及其同名配对文件引用的素材，忽略未引用的备用动作和音频
python mmd_preflight.py "./my_mmd_project/scene_final.pmm" --referenced-only

# 可选：指定角色封版基线目录，跨工程比对 EMM 通道与材质槽差异
python mmd_preflight.py "./my_mmd_project" --baseline-dir "./character_baselines"
```

默认检查会纳入项目中的独立 VMD 和音频，检查目录时还会查看未引用的 PMX。加上 `--referenced-only` 后，单文件模式只查同名 PMM/EMM 及其引用，跳过项目递归扫描。目录模式仍查目录中的所有场景，包括归档的 PMM/EMM，每条音频只与同场景明确引用的动作比较。只想查当前版本时，请指定具体的 PMM 或 EMM。

引用失效仍会报告。未保留独立文件路径的动作、未引用的音频与备用模型不在该模式的检查范围内，不能据此确认它们可用。报告会标明检查范围，JSON 中可查看 `referenced_only` 和每个场景的 `audio`、`vmd` 路径。

### 退出码

Windows 下可将 `PREFLIGHT_PYTHON` 设为指定 Python 解释器的完整路径。启动脚本会返回与 Python 命令相同的退出码。

- `0`：无阻断项（可能含需人工复核的警告）
- `1`：存在阻断项（如失效路径、终渲级 `AA_QUALITY=0`、舞台超 80% 裸挂默认材质等）
- `2`：参数或执行错误

## 覆盖边界说明

本工具只做**离线静态文件解析**，不启动 MMD 渲染进程。贴图烘焙假光、穿模极值、接地悬空、透明排序、镜头观感与音画卡点手感仍需在 MMD 内预览或通过成片复核。

## 维护说明

个人自用顺手整理的小工具，业余随缘维护，不保证及时回复 Issue，欢迎直接提 PR 一起改进。基于 [MIT License](LICENSE) 开源。
