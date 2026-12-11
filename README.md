# 镜流 LensFlow · AI 短视频自动剪辑工作台

> 展示页：https://nguyenthihongcuc218-source.github.io/LensFlow/

![镜流工作台](https://nguyenthihongcuc218-source.github.io/LensFlow/assets/story.jpg)

这是一个本地短视频自动剪辑系统，用来把“素材库、台词脚本、分镜结构、自动匹配、视频导出”串成一条可测试的生产流程。

## 启动方式

双击启动：

```text
D:\AI_Video_Auto_Editor\start.bat
```

也可以用 PowerShell 启动：

```powershell
cd D:\AI_Video_Auto_Editor
.\start.ps1
```

启动后打开：

```text
http://127.0.0.1:8768/app
```

## 自动化工作流（新）

不想一步步点？三种无人值守的方式：

- 网页：`http://127.0.0.1:8768/workflow`，填素材目录和台词，一键出片
- 命令行：`.\workflow.ps1 run --root "D:\素材\A产品" --script 台词.txt --variants 3`
- 监听文件夹：双击 `watch_inbox.bat`，把台词 `.txt` 丢进 `inbox\` 自动出片

质检不过会停下等你确认，任务重启不丢。详见 [`docs/workflow.md`](docs/workflow.md)。

## 当前能力

- 只读扫描本地或共享盘素材库
- 文件夹、基础参数、历史描述和人工确认四层素材信息
- 将每句台词转换为结构化画面需求
- 在本次选择的素材目录内按文件夹规则粗筛 Top 30，再由文本 LLM 精排
- 每句输出带分数与理由的多个候选镜头
- 人工改选自动写入本地反馈库
- 参考成片 ASR 时间线、分镜编辑和剪映草稿导出
- Edge TTS 配音、字幕、BGM 混音和 FFmpeg 成片导出
- 重要对话自动沉淀到 `docs/session-notes`

## 当前版本说明

当前采用“文件夹规则主导、文本 LLM 精排、半自动推荐优先”的路线。生产链只保留文本 LLM、ASR 和 TTS 三个必要引擎。产品范围见
[`docs/product.md`](docs/product.md)，架构和匹配规则见
[`docs/architecture.md`](docs/architecture.md) 与
[`docs/matching-rules.md`](docs/matching-rules.md)。
