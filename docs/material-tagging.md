# 素材标签规范

素材信息分四层保存：

1. 文件夹标签：目录与文件名推断。
2. 基础标签：时长、比例、分辨率、帧率和质量分。
3. AI 视觉标签：`objects / actions / scene / shot_type / selling_points / avoid / confidence`。
4. 人工标签：`human_tags / human_verified`，权重最高。

长视频关键帧必须均匀覆盖完整时间轴，不能只看开头。结构化视觉结果写入本地 SQLite，原始共享盘文件不写入任何数据。

