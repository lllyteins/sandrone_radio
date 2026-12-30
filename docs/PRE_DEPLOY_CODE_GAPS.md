# 第七频段 · NAS 真机部署前代码缺口与实施计划（PRE_DEPLOY_CODE_GAPS）

[设计入口](design/README.md) · [工程契约](ARCHITECTURE.md) · [里程碑路线图](ROADMAP.md) · [NAS 开工单](design/NAS-START.md) · [运维手册](OPERATIONS.md) · [Colab 手册](COLAB.md)

> **文档状态**：已按 `db556bb` 与 **GitHub Issue #1 复审记录 03–06** 同步更新。所有项目严格区分 **「已实现 / 离线验证 / 真机验收」** 三态，不把本地离线单测等同于真机上线验收。

---

## 1. 已具备条件与硬件/外部约束基线

| 维度 | 当前状态 | 对代码与部署的直接要求 |
| --- | --- | --- |
| **本地曲库** | 已就绪，位于 NAS `Music` 目录 | 以只读卷挂载到 `/music:ro`，通过 `library.py` 快照扫描入库与人工确认；**冷启先只起 `radio-web`，`radio-worker` 通过 `--profile worker` 显式启用**。 |
| **NAS 存储（纯机械硬盘 HDD）** | 无 SSD，全机械硬盘 | 继续使用 SQLite WAL（红线是禁止 SMB/NFS，不将全局 `synchronous=NORMAL` 当冷启前提）；扫描期采用 64 KB 流式解码、事务外探测、并行排空 stderr 与短事务提交快照。 |
| **编剧模型（DeepSeek API）** | 已就绪 | 已兼容 v3 字段、`{"slots":[...]}` 根结构与逐句 `line_fact_refs`；付费开启前须完成 `W1-4`（`script_failed` 全链路拦截 + 真实请求级预算持久化 + 批次复用）。 |
| **TTS 语音合成（Colab T4 + Han960 W8）** | 单卡 T4 日批实测 256 句 78.85s（~30–35×，见 Issue #1 Comment #6）；`render.py` / 私有权重包尚未合入主分支 | GPU 端绝不依赖交互式 `drive.mount()`；NAS 负责授权、单卡互斥、按固定权重 SHA 传输、具名停止与本机审批。`W4` 预留 Han960 provider 独立缓存键与工具镜像目标。 |
| **B 类包装音效** | 将用 Google AI（Gemini / Flow 等）生成 | 放入 NAS 独立只读卷 `/assets:ro`；渲染前须完成 `W2-1`（短底噪真循环 + 48 kHz 服务日总长配平）。 |
| **网易云 CLI（可选元信息）** | 等 Docker 拉起后安装并由主人登录 | 通过独立非 root Node sidecar（`--profile ncm`）预装/初始化 `@music163/ncm-cli@0.1.7`，绝不挂入 `radio-web`。 |

---

## 2. 进展总表（三态追踪：已实现 / 离线验证 / 真机验收）

| 编号 | 内容摘要 | 已实现 | 离线验证 | 真机验收 |
| --- | --- | --- | --- | --- |
| **T1–T7（首轮）** | 基础 R1–R6 + T4 本机审批 + T7 昨日离线回听与 Compose profile 分离（`b520bea`..`db556bb`） | ✅ | ✅（66 passed） | ⏳ 待 NAS |
| **W1-1（P0）** | 普通日期 `resolve_holiday_tag_for_date` 按真实 `calendar_facts` schema 查询并延后至已发布检查之后 | ✅ | ✅ | ⏳ |
| **W1-2（P0/P1）** | 快照库隔离失效旧 `trk-*` 行、同池副本策略顺序无关合并、非空骤降保护 `aborted_drop_guard`、FFmpeg 并行排空 stderr 与截止超时 | ✅ | ✅ | ⏳ |
| **W1-3（P1）** | 7 时段 127 非空子集容量瓶颈分析与 `allow_recording_repeat` 有界重复 | ✅ | ✅ | ⏳ |
| **W1-4（P0）** | `script_failed` 阻断 Worker 完成与手工导出绕过、真实请求级 token/次数预算预留、成功批次摘要复用与失败槽定向重试 | ✅ | ✅ | ⏳ |
| **W2-1（P0）** | `_decode_b_asset_pcm` 真循环修复 + TTS 到齐后 48 kHz 统一时间线服务日配平（补合规备曲/循环短尾/超长重排）+ 预检→渲染→严格发布全链路测试 | ✅ | ✅ | ⏳ |
| **W2-2（P0）** | `revoke_tts_review` 跨日级联失效（`validated`/`rendering`/`ready`）+ 成品冻结审批依赖 + `publish_revision` 切指针前二次复核 + 撤销后重审不卡死 | ✅ | ✅ | ⏳ |
| **W3-1（P0）** | 渲染切换同短事务验租（含 `lease_until > now` 与 `rowcount==1`）、失租立即中止 tick、发布校验租约、staging/installed/ready 三阶段恢复（修 rename 后 COMMIT 失败死卡） | ✅ | ✅ | ⏳ |
| **W3-2（P1）** | `heartbeat_job`/`complete_job`/`fail_job` 增加有效期校验（禁止过期租约复活）+ `LeaseRenewer` 覆盖扫描/编剧/发布 QC | ✅ | ✅ | ⏳ |
| **W4-1（P1）** | 独立 `tts-runner` / `ncm-cli` Docker target（预装依赖、去除 Web `:8713/healthz`、明确 `PYTHONPATH` 与只读私有 profile 挂载）+ Han960 provider 配置/缓存键接口预留 | ✅ | ✅ | ✅（NAS ARM64 构建启动与 CLI/Python 依赖实测通过） |
| **W4-2（收口）** | 全量后端 + 前端 + TTS 回归与文档回填（供 Issue #1 逐项复验） | ✅ | ✅ | ⏳ |
| **E-v4（Comment #7）** | Editorial v4：`plan_day_v4.txt`、`system_v4.txt`、`examples/day_v4.json`、真可听邻接、`editorialBrief`/`requires` 依赖降级、`storyThread`/`memoryDelta` 记忆投影与缓存重放、`pauseAfterMs` 落库与 48 kHz 混音消费、完整批次缓存键 | ✅ | ✅（53 passed） | ✅（NAS 真实 DeepSeek `deepseek-flash` 试播通过） |
| **Han960 OneShot（Comment #8）** | `tools/tts/han960/` 11 个官方校验文件（SHA-256 `86b06cc8...`）、多语种自动补行、`worker.py`/`multi.py`/`submit.py`/`job.py` + `tts-runner` 无头 `keyrings.alt` 持久化 | ✅ | ✅ | ✅（Colab T4 实测 11 句 / 48.24s、自动补 35 行、自动释放） |
| **N-02（NAS 冷启）** | NAS（UGREEN ARM64 / HDD）部署 `radio-web`（`:8713`），`/healthz` 200、`/readyz` 503、`/api/v1/now` `offline` | ✅ | ✅ | ✅（2026-12-30 真机实测通过） |
| **N-03/04 试听里程碑** | NAS 真实曲库只读扫描（385 文件 → 380 去重录音 / 13.01h / 0 损坏，零自动放行）、`ncm-cli` 实名登录、32.36 分钟 48 kHz AAC-LC 试听流混音与 Web 206 流式上线（`:8713`） | ✅ | ✅ | ✅（2026-12-31 深夜试听版上线；全天 24h 正式版待 B 类音效与曲池审定） |

---

## 3. 分 Wave 详细施工清单

### Wave 1A · W1-1 + W1-2（普通日期入口、曲库迁移隔离与扫描加固）
- **W1-1（`server/worker.py`）**：
  - `resolve_holiday_tag_for_date` 改查真实表结构 `id, content, date_start, date_end`（`date_start <= ? AND date_end >= ?`），将 `id` 映射到曲池 `holiday_tags`；仅在确认目标日尚未发布后调用。
  - 回归：普通日（`2027-01-02`/`2027-06-01`）无事实、有效/过期事实、跨年、已发布日重入。
- **W1-2（`server/library.py`、`server/scheduler.py`、`server/production_mixer.py`）**：
  - **隔离失效旧行**：若库中已存在任意 `library_snapshots`（已启用快照的生产库），`_load_pool_candidates` 与 `preflight_production_plan` 不再放行 `rv.id IS NULL` 的遗留 `trk-*` 行；扫描 Case B（已有 SHA 路径）也同步清理/迁移指向同一 `content_hash` 的残留旧 `trk-*` 行。
  - **确定性副本策略合并**：`_migrate_legacy_track_row` 对同池同 `content_hash` 的多条旧 `pool_members` 先全部收集再按确定规则汇总：`banned = max(...)`（禁播优先）、`favorite = max(...)`、`weight = max(...)`、多个非空 `allowed_dayparts` 取交集（不自动扩大权限，冲突则记入原因码待复核），与文件遍历顺序完全无关。
  - **骤降保护（`aborted_drop_guard`）**：非首次扫描时若发现文件数相比活跃快照下降超过可配置阈值（默认 `drop_ratio >= 0.5` 且绝对减少 `>= 10` 首，支持 `allow_large_drop=True` 显式确认），中止并保留旧快照。
  - **FFmpeg 探测防死锁**：`probe_audio_metadata` 用独立后台线程并行排空 `stderr`（上限 8 KB），并按整体截止时间（如 60s）强制 kill 回收卡死子进程。

### Wave 1B · W1-3 + W1-4（127 子集容量瓶颈与编剧预算/门禁）
- **W1-3（`server/scheduler.py`）**：
  - `analyze_pool_capacity` 枚举 7 个时段的全部 $2^7 - 1 = 127$ 个非空子集 $S$，计算子集所需总音乐秒数与允许在 $S$ 中任一时段播放的去重录音并集总秒数；任一子集不足则标记 `strictFeasible=False`、输出 `bottleneckSubset` 与真实 `recommendedAdditionalSec`/`recommendedAdditionalTracks` 下界。
  - `allow_recording_repeat=True` 增加显式有界参数 `max_repeats_per_recording`（默认 2）与最小重复间隔 `min_repeat_gap_ms`（默认 4 小时），并在超限时拒绝（或显式传 `allow_unbounded_demo_repeat=True` 仅限 demo）。
- **W1-4（`server/deepseek_editor.py`、`server/worker.py`、`server/tts_exchange.py`）**：
  - `ScriptGenerationReport` 新增 `plan_status`、`blocked_by_failure_gate`、`api_requests_count`、`token_usage`、`failure_reasons`；
  - `worker.py` 在 `rep.blocked_by_failure_gate` 或 `plan_status == 'script_failed'` 时调用 `fail_job` 并返回 `script_failed:...`（绝不标 `completed` 或返回 `scripted`）；
  - `tts_exchange.py` `export_tts_packages` 在开头即检查 `day_plans.status == 'script_failed'`，直接抛 `ValueError` 拒绝导出（无论是否有残留有效行）；
  - 请求级预算与批次缓存：每次真实 provider 调用（含重试/拆批）都计入 `api_requests_count` 与 `max_requests` 硬上限（发前预留，超预算不发下一请求）；已成功通过校验的批次按 `(service_date, revision, batch_input_hash)` 持久化至 SQLite，重启或定向重试失败槽时直接复用成功批而不重复付费。

### Wave 2 · W2-1 + W2-2（48 kHz 服务日配平、短底噪循环与跨日撤销）
- **W2-1（`server/production_mixer.py`）**：
  - `_decode_b_asset_pcm` 改用 `_decode_full_pcm_s16le_48k_stereo` 读取原始真实解码长度，再按 `loop_if_short=True` 真正循环拼接到目标样本数（非循环素材过短则明确拒绝，不再提前补零）。
  - 在正式渲染编码前新增统一时间线编译与服务日配平阶段 `compile_balanced_timeline`：按实测 WAV 长度、逐句 `pauseAfterMs` 与实际交叠重算总样本；若总长 < 服务日目标样本，从该日版曲池自动补入未违反冷却的合规备用曲，剩余短尾用可循环 `room_tone` 精准补齐至 `expected_samples`；若总长 > 目标样本，优先缩减尾部可裁剪包装/重排末曲，无法配平则明确阻断；
  - 编码完成后先校验实测时长与 `manifest.json` 均满足服务日容差，通过后才允许提交 `ready`。
- **W2-2（`server/tts_exchange.py`、`server/production_mixer.py`）**：
  - `revoke_tts_review` 在清除 `plan_lines.take_id` **之前**，查询所有引用这些 `take_id` 的未发布 `(service_date, revision)`（状态为 `validated`/`rendering`/`ready`），原子将其状态回退为 `awaiting_voice`、作废其 `render` job 为 `failed`（原因 `tts_review_revoked`），并标记/清理未发布的 `ready` 目录，防止旧成品被 22:00 发布；
  - 渲染时在 `manifest.json` 冻结写入 `voiceDependencies`（每个用到的 `lineId`/`takeId`/`cacheKey`/`wavSha`/`reviewRun`）；`publish_revision` 在切换 `published_days` 前二次校验所有 `voiceDependencies` 在 DB 中仍具备有效未撤销审批且 WAV SHA 一致。

### Wave 3 · W3-1 + W3-2（并发租约切换、三阶段恢复与全链路续租）
- **W3-1（`server/jobs.py`、`server/production_mixer.py`、`server/worker.py`）**：
  - 在 `day_plans` / `summary_json` 中区分三阶段（`staging` → `installed_pending_ready` → `ready`）：`rename` 成功后若 `ready` 的 DB COMMIT 失败，异常处理不误把状态退回 `validated`，重启后对账发现目录已就位、输入摘要与审批依赖匹配且严格 QC 通过时直接补登记 `ready`；
  - 提交 `ready` 前在同一短写事务中复核 `jobs` 表的 `owner`、`lease_epoch`、`lease_until > now`，条件更新 `day_plans` 并检查 `rowcount == 1`；
  - `worker_tick` 任一步捕获 `LeaseLostError` 时立即 `return` 终止本轮，绝不继续执行后续 `publish`；`publish_revision` 同样支持传入 `lease_job` 并在切换指针事务内复核租约。
- **W3-2（`server/jobs.py`、`server/worker.py`）**：
  - `heartbeat_job`、`complete_job`、`fail_job` 的 SQL 条件全部补充 `AND lease_until > ?`（过期租约绝不可靠心跳复活，只能由新 epoch 接管）；
  - `worker_tick` 的 `scan_and_plan`、`script`、`publish` 步骤同样包裹 `LeaseRenewer`。

### Wave 4 · W4-1 + W4-2（独立工具容器、Han960 接口预留与收口）
- **W4-1（`Dockerfile`、`docker-compose.yml`、`tools/tts/private_batch.py`、`docs/COLAB.md`）**：
  - `Dockerfile` 拆分 `runtime`（Web/Worker）与 `tts-runner` target（预装 `google-auth`、`google-colab-cli==0.8.1`、`numpy`/`scipy`/`soundfile`，`PYTHONPATH=/app`，`HEALTHCHECK NONE`），`ncm-cli` 提供独立可重复构建 target（预装 `@music163/ncm-cli@0.1.7`）；
  - 在 `tools/tts/private_batch.py` 与 `server/tts_exchange.py` 中预留 Han960 provider 配置字段（`provider`、`weightsSha256`、`inferenceVersion`、`tokenizerMapVersion`、`samplingParams` 纳入缓存键；默认维持现有契约，不伪造未合入的私有权重）；更新 `docs/COLAB.md` 纳入 Comment #6 T4 实测基线与无交互提交架构。
- **W4-2**：跑通全量后端 + TTS + 前端回归，更新本文档三态记录并整理回填 Issue #1 的 commit 与测试证据清单。
