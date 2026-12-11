# 系统架构

```text
用户界面 / 对话
        ↓
台词拆句 → 结构化画面需求
        ↓
素材目录隔离 → 文件夹规则粗筛 Top 30 → LLM 精排
        ↓                         ↑
可解释 Top 3 候选 ← 人工确认反馈 ┘
        ↓
剪辑计划 → FFmpeg / TTS / 字幕 / BGM → 成片
```

## 当前模块映射

- 对话与 API：`backend/app/main.py`
- 文档沉淀：`services/documentation.py`
- 素材扫描：`services/materials.py`
- 台词画面需求：`services/line_requirements.py`
- 匹配评分：`services/matching_scoring.py`
- 候选选择与去重：`services/matcher.py`
- 分镜时间线：`services/storyboard.py`
- 渲染：`renderer.py`、`audio.py`、`voice.py`
- 本地数据与反馈：`services/storage.py`、`data/app.db`

当前生产链只配置文本 LLM、ASR 和 TTS。历史视觉描述继续作为已有素材元数据读取，但不再调用视觉模型或 Embedding 模型。

现阶段保留已有目录，避免为形式上的目录一致性破坏稳定渲染链。后续模块边界稳定后，再做物理目录迁移。
