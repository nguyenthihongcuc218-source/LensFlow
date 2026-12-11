# 自动化工作流

把「扫描素材 → 台词 → 分镜 + 匹配 → 质检 → BGM → 渲染 → 报告」串成一条可以无人值守运行的流水线。原有工作台完全保留，自动化只是在现有服务之上多加了一层编排。

## 三种用法

### 1. 网页：`http://127.0.0.1:8768/workflow`
工作台左下角有「⚡ 自动化工作流」入口。填素材目录和台词（多条用一行 `---` 分隔），点「开始自动出片」。任务列表每 3 秒刷新，可取消、重试、确认、看日志。

### 2. 命令行（不用开浏览器）
```powershell
.\workflow.ps1 run --root "D:\素材\A产品" --script 台词.txt --variants 3
.\workflow.ps1 run --root "D:\素材\A产品" --scripts-dir D:\台词\本周 --preflight warn
.\workflow.ps1 run --root "D:\素材\A产品" --reference-video D:\参考\爆款.mp4
.\workflow.ps1 run --config job.json
.\workflow.ps1 jobs
.\workflow.ps1 show <job_id>
.\workflow.ps1 retry <job_id>
.\workflow.ps1 approve <job_id>
```

### 3. 监听文件夹（适合批量 / 夜间跑）
双击 `watch_inbox.bat`，或在网页上点「开始监听」。往 `inbox\` 里丢：

| 投递物 | 含义 |
| --- | --- |
| `台词.txt` | 一条台词，其余用默认配置 |
| `任务.json` | 完整配置（只写想覆盖的字段即可） |
| `某文件夹\` | 里面多个 `.txt` 各一条台词，可放一个 `job.json` 覆盖配置 |

文件写完 3 秒内没再变化才会被领走（防止拷贝一半）。处理中的移到 `inbox\_processing`，结束后归档到 `_done` / `_failed`，旁边附 `*.result.json`。

想开机即监听：在 `configs/workflow_defaults.json` 里把 `watch.enabled` 设为 `true`，服务启动时自动开始；再配合 Windows「任务计划程序」开机运行 `start.bat` 即可。

## 默认配置 `configs/workflow_defaults.json`
所有入口共用。最常改的：

- `material_root`：默认素材目录（填了之后 txt 投递不用再写）
- `preflight`：质检策略
  - `review`（默认）有问题停下，状态变「等待确认」。去工作台改分镜，再点「已检查，继续渲染」，会读取你改过的分镜，不会重跑 LLM
  - `warn` 只记日志，照常出片
  - `block` 有问题直接失败
  - `skip` 不质检
- `min_match_ratio`：匹配率低于这个比例也算质检不过（默认 0.8）
- `bgm_root`：填了就每条成片自动选歌，并尽量不连续重复同一首
- `variants_per_script`：每条台词出几个版本
- `max_retries`：LLM / ASR / 扫描失败自动重试次数（指数退避，路径不存在这类错误不重试）

## 可靠性
- 任务存在 `data/workflow.db`（SQLite WAL），重启不丢；重启前正在跑的任务标记为「已中断」，可一键重试
- 重试时已出的成片会跳过，只补没完成的
- 单条成片渲染失败不影响同批其他成片
- 每个任务在输出目录写一份 `workflow_report.json`（配置、分镜、匹配率、质检问题、成片路径）

## API
| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/workflow/run` | 提交任务，body 同 `WorkflowConfig` |
| GET | `/api/workflow/jobs` | 任务列表 |
| GET | `/api/workflow/jobs/{id}` | 详情 + 日志 |
| POST | `/api/workflow/jobs/{id}/cancel` | 取消 |
| POST | `/api/workflow/jobs/{id}/retry` | 重试 |
| POST | `/api/workflow/jobs/{id}/approve` | 确认质检，继续渲染 |
| GET | `/api/workflow/defaults` | 默认配置 |
| GET/POST | `/api/workflow/watch`、`/watch/start`、`/watch/stop` | 监听文件夹 |

## 代码位置
- `backend/app/services/workflow.py`：流水线引擎、后台 worker
- `backend/app/services/workflow_store.py`：任务持久化
- `backend/app/services/watcher.py`：监听文件夹
- `backend/app/routers/workflow.py`：API
- `backend/app/cli.py`：命令行
- `apps/web/workflow.html`：网页
