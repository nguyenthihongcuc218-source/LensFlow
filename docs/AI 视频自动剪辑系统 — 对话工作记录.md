# AI 视频自动剪辑系统 — 对话工作记录

> 日期：2026-06-28 ~ 2026-06-29
> 项目：D:\AI_Video_Auto_Editor

---

## 目录

1. [项目认知](#1-项目认知)
2. [gemma4 本地模型测试 → 切回 DeepSeek](#2-gemma4-本地模型测试--切回-deepseek)
3. [视频效果优化：台词截断 + 匹配prompt + 渲染报告](#3-视频效果优化台词截断--匹配prompt--渲染报告)
4. [三大问题修复 + 升级 DeepSeek v4-pro](#4-三大问题修复--升级-deepseek-v4-pro)
5. [根因修复：amix 链式叠加导致音量指数衰减](#5-根因修复amix-链式叠加导致音量指数衰减)
6. [断句优化：LLM 直接返回按句断好的台词数组](#6-断句优化llm-直接返回按句断好的台词数组)
7. [切换到 deepseek-v4-flash](#7-切换到-deepseek-v4-flash)
8. [卡帧修复：stream_loop 循环改为 tpad 冻结最后一帧](#8-卡帧修复stream_loop-循环改为-tpad-冻结最后一帧)
9. [删除成片学习功能](#9-删除成片学习功能)
10. [素材目录改为点击选择文件夹](#10-素材目录改为点击选择文件夹)
11. [素材扫描速度优化：并行 ffprobe](#11-素材扫描速度优化并行-ffprobe)
12. [扫描进度反馈](#12-扫描进度反馈)
13. [测试 Ollama gemma-4-12B-agentic 模型](#13-测试-ollama-gemma-4-12b-agentic-模型)
14. [DeepSeek 60秒冲牙器带货视频](#14-deepseek-60秒冲牙器带货视频)
15. [关键修正：产品是洁牙器不是冲牙器](#15-关键修正产品是洁牙器不是冲牙器)
16. [VLM 画面打标：GLM-4.6V-Flash](#16-vlm-画面打标glm-46v-flash)
17. [切换到本地 VLM qwen2.5vl:7b](#17-切换到本地-vlm-qwen25vl7b)
18. [VLM 并发打标](#18-vlm-并发打标)

---

## 1. 项目认知

### 技术栈
- 后端: Python + FastAPI + SQLite + FFmpeg (ffmpeg 8.0.1)
- 前端: 原生 HTML/CSS/JS (SPA hash 路由，8+ 页面)
- AI: OpenAI 兼容协议统一适配层 (llm.py)，支持 DeepSeek/Qwen/Gemini 等
- TTS: edge-tts (免费) + openai 兼容
- ASR: whisper large-v3

### 核心业务流水线
```
素材侧: fs浏览 → materials扫描(ffprobe) → vision视觉打标 → embeddings建向量索引
脚本侧: 成片transcribe(ASR) / script(AI生成台词) → storyboard(分镜) → matcher(台词↔素材匹配)
输出侧: voice配音 + audio混音 + bgm选曲 → renderer(FFmpeg合成)
```

### 数据库表 (data/app.db, SQLite)
- materials: 素材(含 source_path/clip_start/clip_end, file_signature 缓存, vision_desc 画面描述)
- storyboards: 分镜方案 (data_json)
- renders: 渲染记录
- visual_mapping: 成片台词→画面标签映射(学习库)
- learn_tasks: 异步学习/打标/索引任务进度
- material_embeddings: 素材向量索引

---

## 2. gemma4 本地模型测试 → 切回 DeepSeek

用户想换本地 Ollama 模型，提供了 D:\model 下的 gemma4:latest (8B Q4_K_M)。
设置 OLLAMA_MODELS=D:\model 环境变量后 Ollama 可见4个模型。

**端到端测试结果**：gemma4 全线失败
- 产品名提取错误
- 台词泛化
- 无法输出JSON
- 回退标签匹配

已切回 DeepSeek-Chat。

---

## 3. 视频效果优化：台词截断 + 匹配prompt + 渲染报告

用户反馈"DeepSeek制作视频效果不好"。端到端测试发现3个问题并修复：

### 问题1：台词在词中间截断（storyboard.py）
- **根因**：distribute_script 用 `re.split(r"[。！？!?；;.\n，,、\s]+", text)` 切分时丢弃了标点符号，单元拼接后无标点，后续 _split_seg_line 找不到断句点只能硬切
- **表现**："洁|牙器"、"搞|定"、"现|在"等词被切断
- **修复**：改用 `re.findall(r'[^。！？!?；;.\n，,、\s]+[。！？!?；;.\n，,、\s]*', text)` 保留标点在单元末尾

### 问题2：matcher prompt 过于笼统（matcher.py）
- **根因**：prompt 用6条抽象原则，没有告诉 LLM 产品名和素材分类概览
- **修复**：prompt 加入产品名(title)、素材文件夹分类摘要、具体匹配示例

### 问题3：渲染报告缺少 duration 字段（renderer.py）
- **修复**：report 加 `"duration": total_duration`

### 修复后测试结果
- 台词完整不截断 ✓
- 11/11 段全部 LLM 匹配 ✓
- 渲染 24.9s，1080x1920，40.0s，11段 ✓

---

## 4. 三大问题修复 + 升级 DeepSeek v4-pro

用户反馈三个问题：①结尾重复画面 ②闪帧（相邻段同文件夹素材）③前半段没声音

### 修复1：素材去重（matcher.py）
- LLM 匹配路径：添加 `used_mat_ids` 全局去重
- 相邻文件夹去重：添加 `used_folders` 跟踪每文件夹最后使用的段号，相邻段同文件夹时自动替换
- 三条路径全部加了去重：llm_match_storyboard / _fallback_match / embedding 路径
- 测试结果：相邻重复从 5次 → 0次

### 修复2：配音前半段没声音（audio.py build_tts_track）
- **根因**：edge-tts 生成的音频时长可能超过分镜时长，amix 的 `duration=first` 导致长音频溢出覆盖后续段
- **修复**：测量每段 TTS 实际时长，超过分镜时长时自动加 `atempo` 加速对齐（最多1.8倍）

### 修复3：升级到 DeepSeek v4-pro
- DeepSeek API 可用模型：deepseek-v4-flash / deepseek-v4-pro
- v4-pro JSON 输出正常，台词质量更好
- matcher timeout 从 60s 提升到 120s

### 最终测试结果
- 9/9 段全部 LLM 匹配
- 相邻重复 0 次
- 文件夹分布均匀
- 渲染 24.3s，40.0s，1080x1920

---

## 5. 根因修复：amix 链式叠加导致音量指数衰减

用户反馈"还是没有声音"。ffprobe 显示有音频流但 mean_volume=-42.9dB（几乎静音）。

### 根因
`build_tts_track` 用链式 amix 逐段叠加：每叠加一段 TTS，amix 把两个输入做平均（除以2）。
9 段 TTS 叠加后，第一段的音量 = (1/2)^9 ≈ 0.002 = -54dB，完全听不到。

### 修复（audio.py build_tts_track）
- 从链式 amix（N 次 amix=inputs=2）改为单次 amix（amix=inputs=N+1, normalize=0）
- normalize=0 阻止 amix 按 input 数量做音量归一化
- 各段 TTS 用 adelay 定位到各自起始时间，互不重叠，单次 amix 合并即可

### 验证
- 修复前：mean_volume=-42.9dB, max_volume=-17.0dB（几乎静音）
- 修复后：mean_volume=-29.2dB, max_volume=-9.3dB（正常语音音量）

---

## 6. 断句优化：LLM 直接返回按句断好的台词数组

用户反馈"断句不是很好"。

### 改动
1. **main.py chat_create prompt**：从只返回 script 字符串改为同时返回 lines 数组（按语义断好的句子），每句5-15字，8-12句
2. **storyboard.py 新增 `storyboard_from_lines()`**：用 LLM 断好的句子直接生成分镜，每句一段，时长按字数比例分配（每句至少1.5秒），不再做二次切分
3. **main.py**：有 lines 时走 storyboard_from_lines，无 lines 时回退 rule_based_storyboard

### 效果对比
- 改前：distribute_script 按权重硬切 → "洁|牙器"、"搞|定" 词被切断
- 改后：LLM 返回语义完整的句子 → "你们一直问的洁牙器，今天安排！" / "冲牙的时候能看到细腻气泡水花，瞬间冲走牙缝残渣。"
- 7段全部语义完整，0次词中断

---

## 7. 切换到 deepseek-v4-flash

用户告知 deepseek-chat 将于 2026/07/24 弃用，要求切换到 deepseek-v4-flash。

- 配置改为 model=deepseek-v4-flash
- 测试结果：48.7s 生成，9段全部 LLM 匹配，音量 -29.2dB 正常
- 台词质量好，提到了水花、档位、小镜子，每句语义完整
- 无相邻重复，7种不同素材文件夹

---

## 8. 卡帧修复：stream_loop 循环改为 tpad 冻结最后一帧

用户反馈"画面结尾出现卡帧，有些动作没做完就被截断"。

### 根因
normalize_clip 用 `-stream_loop -1` 循环素材填满分镜时长。当素材 < 分镜时长时，素材从头循环播放，动作中途突然跳回开头，看起来像卡帧/闪回。

### 修复（renderer.py normalize_clip）
- 探测素材实际时长（ffprobe）
- 素材 >= 分镜时长：截取前 duration 秒（原有逻辑）
- 素材 < 分镜时长：播放完后用 `tpad=stop_mode=clone:stop_duration=剩余时长` 冻结最后一帧，不再循环

### 测试
- 段4 分镜5.6s 素材5.4s → 差0.2s 冻结最后一帧
- 8/8 段全部 LLM 匹配，渲染 21.7s，音量 -29.1dB 正常

---

## 9. 删除成片学习功能

用户要求删除没用的成片学习部分。

### 删除内容
- index.html: 删除侧栏"成片学习"按钮、成片学习弹窗(learnModal)、page-learn页面
- app.js: 删除 learnModal 弹窗开关绑定、learn 相关按钮事件绑定

### 保留内容
- 后端 learning.py / main.py 的 learn API 不删（matcher.py 仍依赖映射库）

---

## 10. 素材目录改为点击选择文件夹

### 改动
1. index.html: 素材目录输入框改为 readonly + cursor:pointer
2. app.js setupChat: 输入框点击事件弹出 filePicker（mode=folder），选择后自动填入路径并触发扫描
3. app.js chatScanMaterials: 去掉 `await autoAnalyzeAll()`（视觉打标不需要）

---

## 11. 素材扫描速度优化：并行 ffprobe

用户反馈共享盘网络路径扫描很慢。

### 改动
1. **materials.py scan()**: 串行 ffprobe → ThreadPoolExecutor 8 线程并行 ffprobe
   - Phase 1: 快速签名检查（只跑 os.stat），分出「跳过」和「需要探测」两组
   - Phase 2: 并行 ffprobe（I/O 密集型，GIL 不影响，8 线程 ~8 倍加速）
   - Phase 3: 串行写入 SQLite
2. **materials.py run_ffprobe()**: 添加 `-analyzeduration 1000000 -probesize 1000000`，减少网络读取量
3. **main.py scan_materials()**: 修复 share_root 未传递 bug

---

## 12. 扫描进度反馈

用户反馈扫描时一直显示"扫描中"，看不到进度。

### 改动
1. **materials.py**: 全局 `_scan_status` dict + `_scan_lock`，`get_scan_status()` 返回 {total, done, running, root}
2. **main.py**: 新增 `GET /api/materials/scan/status` 端点
3. **app.js chatScanMaterials**: 扫描前启动 setInterval(800ms) 轮询进度端点，更新进度条 + 文字
4. **index.html**: 新增扫描进度条 UI（scanProgressWrap / scanProgressFill / scanProgressText）
5. **styles.css**: 新增 .scan-progress-* 样式

---

## 13. 测试 Ollama gemma-4-12B-agentic 模型

用户要求用 `gemma-4-12B-agentic` 本地模型剪一条视频。

### 测试结果
- 12 段全匹配，渲染成功（40s, 15MB）
- **问题1：繁体中文输出** — 台词全是繁体
- **问题2：产品混淆** — 说了"柔性刷毛頭不傷齦"（电动牙刷概念），冲牙器没有刷毛
- **问题3：台词质量一般** — "看個爽" 不太适合带货口播
- 生成耗时：约 18s（vs DeepSeek 5-10s）

结论：gemma4-12B 效果不如 DeepSeek，切回。

---

## 14. DeepSeek 60秒冲牙器带货视频

用户要求用 DeepSeek 制作 1 分钟视频。

### 结果
- 模型：deepseek-v4-flash
- 生成耗时：71.4s（10段分镜）+ 81.2s（渲染）
- 输出：deepseek_60s.mp4（60s, 16MB）
- 10/10 全匹配
- 台词：牙缝残渣→冲牙器水压→三种档位→脉冲水流→气泡水花→机身小巧→水箱大→充电续航→粉丝优惠→链接抢购

---

## 15. 关键修正：产品是洁牙器不是冲牙器

用户澄清：**产品是洁牙器（超声波洁牙器，文案用"家用清牙器"）**，素材库里的"冲牙器"文件夹是对比产品。

用户反馈上一条视频两个问题：
1. 文案写的是冲牙器，产品应该是洁牙器
2. 素材匹配全错——大部分素材在"一整套展示/日期/IMG_xxxx.mov"路径下，文件夹名只有日期，LLM 无法判断画面内容

### 修正后重新生成（deepseek_60s_jieyaqi.mp4）
- 9段全匹配，素材路径有语义信息：
  - 软硬物真人展示(3段) — 痛点/便携/日常使用
  - 超声波水花效果(1段) — 高压水流
  - 超声波鹌鹑蛋效果(1段) — 气泡水花
  - 防水洁牙器(2段) — 档位调节/续航
  - 进直播间(1段) — CTA

### 素材匹配问题根因
- 少量语义文件夹（超声波水花效果、软硬物真人展示等）→ LLM 能匹配
- 大量日期文件夹（一整套展示/8.26/IMG_xxxx.mov）→ LLM 盲选
- **改进方向**：用 VLM 看视频画面打标签

---

## 16. VLM 画面打标：GLM-4.6V-Flash

用户要求用 VLM 看视频画面打标签，数据只存本地。

### 改动
1. **storage.py**: materials 表新增 `vision_desc` 字段，新增 `update_vision_desc()` 函数
2. **vision.py**: VLM prompt 改为同时返回 `desc`(画面描述) + `tags`
3. **main.py _run_vision_tag_task**: 打标结果保存 vision_desc 到数据库
4. **matcher.py _material_brief**: 素材描述加入 `画面: {vision_desc}`，LLM 匹配优先看画面描述
5. **matcher.py prompt**: 改为"优先看素材的画面描述"
6. **main.py chat_create**: system prompt 区分清牙器(超声波洁牙)vs冲牙器(水压冲牙缝)
7. **llm.py**: 新增 `ollama` provider handler（Ollama原生API，支持images字段传base64图片）
8. **configs**: vision 改为 GLM-4.6V-Flash（智谱免费VLM）

### GLM-4.6V-Flash 测试结果
- 免费模型，OpenAI兼容格式，支持 base64 图片输入
- 有429限流，需要重试
- 画面描述质量好：
  - "女性手持心形镜子与清牙器展示清洁工具使用"
  - "牙齿模型上手持工具清洁，白色物质飞溅"
  - "手持清牙器在洗手池下冲洗水流"
- 5个素材测试：4成功1失败（限流）

### 数据存储位置（全本地）
- vision_desc: 存入本地 SQLite `D:\AI_Video_Auto_Editor\data\app.db`
- 抽帧图片: `D:\AI_Video_Auto_Editor\work\frames\`
- 签名缓存: `D:\AI_Video_Auto_Editor\work\vision_cache.json`
- **共享盘文件只读，不写入任何数据**

---

## 17. 切换到本地 VLM qwen2.5vl:7b

GLM-4.6V-Flash 免费版限流太严重（5分钟只完成7个，429频繁），取消后改用本地模型。

### 改动
- vision 配置改为 `qwen2.5vl:7b`（Ollama 本地，provider=ollama）
- 修复 storage.py update_learn_task 缺少 cancel_flag 参数的 bug

### 性能对比
| | GLM-4.6V-Flash | qwen2.5vl:7b |
|---|---|---|
| 速度 | 30-60s/个（含限流重试） | 5-8s/个 |
| 5000个预计 | 50+小时 | 7-11小时 |
| 失败率 | 40%+（429限流） | 0% |
| 费用 | 免费 | 免费（本地） |

### qwen2.5vl 标签示例
"一位穿着黄色上衣的女性手持粉色心形物品，背景为绿色窗帘"

---

## 18. VLM 并发打标

单线程太慢（5-8s/个，5000个需7-11小时），改为4线程并发。

### 改动
1. **VisionTagRequest**: 新增 `concurrency` 字段（默认4，范围1-8）
2. **_run_vision_tag_task**: 串行 for 循环改为 ThreadPoolExecutor + as_completed
   - ffmpeg 抽帧（I/O密集）并行大幅加速
   - VLM 推理由 Ollama 内部排队，多请求在 flight 提高吞吐
   - threading.Lock 保护 done/failed/skipped 计数器
   - 取消时 executor.shutdown(cancel_futures=True)

### 性能对比
| | 单线程 | 4并发 |
|---|---|---|
| 速度 | 8个/分钟 | 48个/分钟 |
| 5000个预计 | ~10小时 | ~1.7小时 |
| 提速 | - | 6倍 |

### 6月份素材打标
用户要求只打6月份素材（1958个），4并发，预计约70分钟完成。

---

## 涉及文件清单

| 文件 | 主要改动 |
|---|---|
| `backend/app/services/materials.py` | 并行 ffprobe 扫描 + 进度跟踪 + ffprobe 参数优化 |
| `backend/app/services/matcher.py` | 素材去重 + prompt优化 + _material_brief 加入 vision_desc |
| `backend/app/services/audio.py` | amix 链式→单次 normalize=0 修复音量衰减 + atempo 加速对齐 |
| `backend/app/services/renderer.py` | stream_loop→tpad 冻结最后一帧 + report duration |
| `backend/app/services/storyboard.py` | distribute_script 保留标点 + storyboard_from_lines |
| `backend/app/services/vision.py` | VLM prompt 改为返回 desc+tags + 429重试逻辑 |
| `backend/app/services/llm.py` | 新增 ollama provider handler（支持images字段） |
| `backend/app/services/storage.py` | 新增 vision_desc 字段 + update_vision_desc + cancel_flag 修复 |
| `backend/app/main.py` | chat_create system prompt + 并发打标 + scan status 端点 |
| `apps/web/index.html` | 删除成片学习 + 素材目录点击选择 + 扫描进度条 UI |
| `apps/web/app.js` | 删除learn绑定 + filePicker + 扫描进度轮询 + chatScanMaterials优化 |
| `apps/web/styles.css` | 扫描进度条样式 |
| `configs/model_provider.local.json` | text: deepseek-v4-flash / vision: qwen2.5vl:7b |

---

## 产出视频

| 文件名 | 时长 | 说明 |
|---|---|---|
| `outputs/测试视频.mp4` | 40s | gemma-4-12B-agentic 本地模型生成（繁体台词，效果一般） |
| `outputs/deepseek_60s.mp4` | 60s | DeepSeek 60秒冲牙器带货（产品名错误） |
| `outputs/deepseek_60s_jieyaqi.mp4` | 60s | DeepSeek 60秒洁牙器带货（修正产品名后） |

---

## 19. 按《视频智能匹配剪辑软件框架》重构

### 核心改动

1. 新增台词画面需求层：每句生成 visual_query、required/preferred/avoid tags、景别和情绪。
2. 匹配改为两阶段：当前素材目录内结构化粗筛 Top 30，再交给文本模型精排。
3. 增加可解释评分：文件夹、视觉、语义、质量、时长、重复惩罚和人工反馈加权。
4. 视觉模型输出升级为 objects/actions/scene/shot_type/selling_points/avoid/confidence。
5. 长视频抽帧改为均匀覆盖完整时间轴。
6. 人工切换候选时，把接受和拒绝结果写入本地 match_feedback 表。
7. 建立 docs/product.md、architecture.md、matching-rules.md、material-tagging.md、decisions.md、todo.md、changelog.md 和 session-notes。

### 清理

- 删除无依赖的外部样例工程 temp_videoeditor、旧 migration-to-E 迁移草稿和旧编辑器 PRD。
- 删除测试脚本、重复旧文档、Python 缓存及调试成片。
- 保留 data/app.db、模型配置、上传素材、正式成片与运行中的 work 缓存。
