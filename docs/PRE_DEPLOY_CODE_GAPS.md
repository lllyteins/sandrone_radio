# 第七频段 · NAS 真机部署前代码缺口与实施计划（PRE_DEPLOY_CODE_GAPS）

[设计入口](design/README.md) · [工程契约](ARCHITECTURE.md) · [里程碑路线图](ROADMAP.md) · [NAS 开工单](design/NAS-START.md) · [运维手册](OPERATIONS.md)

> **文档状态**：已按 `97dc2c3`（Delivery 11）与 **GitHub Issue #1**（两轮离线复审记录）同步更新。本文档既是剩余部署阻断项的权威追踪表，也是按子任务（`T1`–`T7`）逐项修复、回归、合并至 `main` 的实施计划。

---

## 1. 已具备条件与硬件约束基线

| 维度 | 当前状态 | 对代码与部署的直接要求 |
| --- | --- | --- |
| **本地曲库** | 已就绪，位于 NAS `Music` 目录 | 以只读卷挂载到 `/music:ro`，通过 `library.py` 快照扫描入库与人工确认；**冷启先只起 `radio-web`，`radio-worker` 显式启用**。 |
| **NAS 存储（纯机械硬盘 HDD）** | 无 SSD，全机械硬盘 | **继续使用 SQLite WAL**（红线是禁止 SMB/NFS，而非本地 HDD）。**不将全局 `synchronous=NORMAL` 当冷启前提**（保障审批与发布记录断电持久性）；优先修复 `library.py` 扫描期的**整轨 PCM 驻留内存**与**写事务过长**（流式计数、事务外探测、短事务提交快照）。 |
| **编剧模型（DeepSeek API）** | 已就绪 | 第 11 轮已兼容 v3 字段与逐句 `line_fact_refs`；接入前须先完成 `R4`（补全提示词 `{"slots":[...]}` 根结构与校验失败降级阻断）。 |
| **TTS 语音合成（Colab + Drive）** | 已合入 `tools/tts/private_batch.py` 与本机审批表 | 移除“等待脚本推送”项；剩余需统一普通 `import-tts` 与渲染预检对 `tts_reviews` 本机有效审批的判定（`T4`）。 |
| **B 类包装音效** | 将用 Google AI（Gemini / Flow 等）生成 | 放入 NAS 独立只读卷 `/assets:ro`；无需等正式音效即可先用合成测试音频完成 `R5` 统一混音与解码断言。 |
| **网易云 CLI（可选元信息）** | 等 Docker 拉起后安装并由主人登录 | 通过 Compose `profiles` 提供独立非 root Node sidecar（绝不挂入 `radio-web`），安装 `@music163/ncm-cli@0.1.7`。 |

---

## 2. 第 11 轮（`97dc2c3`）已完成项

- [x] **私有 TTS 批处理与本机审批表**：`tools/tts/private_batch.py`、`tools/tts/test_private_batch.py`、`tts_reviews` / `tts_review_wavs` / `tts_review_revocations` 及 `revoke_tts_review`。
- [x] **v3 字段兼容与逐句溯源**：`server/deepseek_editor.py` 已识别 v3 新字段并支持逐句 `line_fact_refs` 落库。
- [x] **Worker 初步接入与 Compose 基础透传**：`server/worker.py` 已调用 `scan_library_snapshot` 并拆分 `script` / `export_tts` 检查点；`docker-compose.yml` 已透传 `RADIO_WORKER_POOL_ID`、`RADIO_WORKER_INTERVAL_SEC`。

---

## 3. Issue #1 剩余阻断项与分步实施计划（`T1`–`T7`）

每完成一个子任务：补齐离线回归测试 → 全量通过 → 更新本清单勾选状态 → 合并至 `main` 并推送。

### T1 · 修复 R1（曲库迁移）+ R2（部分缺失/未挂载）+ HDD 流式扫描与短事务
- **状态**：`[x] 已完成`（回归：`tests_py/test_issue1_r1_r2_library.py`）
- **关联**：Issue #1 `R1`、`R2`；HDD 扫描优化
- **代码定位**：
  - `server/library.py`（L261–287 整轨 PCM 读取、L777–804 写 `tracks` 触发 `REPLACE` 级联删除、L834–847 缺失分支）
  - `server/scheduler.py`（L139–161 排播查询仍读 `tracks.playable`）
  - `server/worker.py`（L173–205 扫描 `aborted_*` 后未中止下游）
- **改造内容**：
  1. **R1 显式幂等迁移**：旧 `trk-*` 在首次 `scan_library_snapshot` 时按同内容匹配显式迁移至 `rv-*`（同步迁移 `pool_members` 的禁播/收藏/权重/时段、多池与历史关联），禁止 `INSERT OR REPLACE` 触发外键级联清空；重复运行幂等；同路径换内容严禁继承批准；未获准曲目不会自动变可播。
  2. **R2 文件状态聚合与扫描中止阻断**：
     - 按录音聚合所有剩余可用 `source_files`：有副本自动切到可用副本，全部缺失/损坏时从 `approvedEligibleCount`、容量测算、排播与预检中一致排除；恢复同内容文件后自动对齐并保留原有审批。
     - `worker.py` 遇到 `aborted_*`（未挂载/空根/骤降）时保留旧快照、将本次生产任务记为可重试并**立刻中止本次新节目生产**（绝不继续 `plan`/`script`/`export_tts`），同时不影响已发布广播。
  3. **HDD 流式探测与短事务**：`library.py` 音频解码统计改为分块流式计数（不把整轨 PCM 驻留内存），文件哈希/FFprobe/LRC 解析全部放在 SQLite 事务之外，仅在提交快照时短事务落库。
- **验收回归**：旧 `trk-*` 多池/禁播/收藏/权重/历史迁移 + 幂等重跑 + 同路径换内容不继承 + 部分缺失/副本切换/恢复对齐 + 未挂载 `aborted_unmounted` 中止下游。

### T2 · 修复 R3（严格容量按时段硬校验与默认严格配置）
- **状态**：`[x] 已完成`（回归：`tests_py/test_issue1_r3_strict_capacity.py`）
- **关联**：Issue #1 `R3`
- **代码定位**：`server/scheduler.py`（L386–418 冷却放宽、L690–710 容量分析）、`server/worker.py`、`docker-compose.yml`、`.env.example`
- **改造内容**：
  1. `analyze_pool_capacity` 与 `generate_day_plan` 共用同一时段匹配逻辑，按各时段真实目标时长与冷却规则核算，不再仅以“每时段 ≥ 1 小时”放行。
  2. 严格模式下禁止用反复循环同一批录音冒充容量充足（排播后做硬约束复核，不满足则明确报错并列出缺口时段与秒数）；允许有界重复需显式配置。
  3. 生产 `worker` 默认开启严格容量（`RADIO_WORKER_STRICT_CAPACITY=true`），并在 `docker-compose.yml` 与 `.env.example` 透传可配置。
- **验收回归**：复现 Issue #1 的 15 首 `late_night` 场景，确认 `strict_capacity=True` 明确拒排并报告 `late_night` 缺口。

### T3 · 修复 R4（v3 批次根结构提示词与校验失败降级阻断）
- **状态**：`[x] 已完成`（回归：`tests_py/test_issue1_r4_editor_gates.py`）
- **关联**：Issue #1 `R4`
- **代码定位**：`server/prompts/system_v3.txt`、`server/deepseek_editor.py`（L222–236、L739–770）、`server/tts_exchange.py`（L48–79）
- **改造内容**：
  1. 在 `server/prompts/system_v3.txt` 明确写出批次根结构 `{"slots":[...]}`、每个 `slotId` 恰好出现一次及标准 JSON 示例。
  2. 在 `deepseek_editor.py` 明确区分“模型主动返回 `music_only`”、“缓存全命中”与“结构/事实校验失败导致的降级”，持久化失败原因、请求用量与预算上限检查。
  3. 校验失败达到阈值时将日版标记为失败/需人工介入（暂停下游导出，绝不可因 `packs=0` 自动推进为 `validated`），同时确保合法的纯音乐计划（主动 `music_only` 或预算 0）不被误拦。
- **验收回归**：离线构造单对象错误根结构响应，验证不误入 `validated`；验证合法纯音乐计划与标准 `{"slots":[...]}` 正常通过。

### T4 · 统一 TTS 本机审批资格判定
- **状态**：`[x] 已完成`（回归：`tests_py/test_issue1_t4_tts_approval.py`）
- **关联**：Issue #1 复审记录 02（已完成与待核对）
- **代码定位**：`server/tts_exchange.py`（L392–408）、`server/production_mixer.py`（L218–240）
- **改造内容**：
  1. 统一普通 `import-tts` 与 `private_batch.py` 的正式资格判定：外来 ZIP 只能入候选/预览，正式可播资格必须以本机 `tts_reviews`（且未在 `tts_review_revocations` 中撤销）和对应音频摘要为准。
  2. `preflight_production_plan` 校验每条待渲染语音在 `tts_reviews` 中具备有效未撤销审批且磁盘 WAV 摘要一致。
- **验收回归**：覆盖“候选未审拒渲 → 本机审批后可渲 → 跨日缓存复用 → 撤销审批后拒渲且跨日不可复用”。

### T5 · 修复 R5（统一 48 kHz 交叠混音内核、`music_only` 消空槽、B 素材混入与常青清理）
- **状态**：`[x] 已完成`（回归：`tests_py/test_issue1_r5_unified_mixer.py`）
- **关联**：Issue #1 `R5`、`M3-01`、`M3-02`
- **代码定位**：`server/production_mixer.py`（L93、L189–197、L439–487、L896）、`server/overlap_mixer.py`、`server/scheduler.py`
- **改造内容**：
  1. 统一时间线重排：`music_only`（主动无口播）消除空槽并重算后续事件时码、字幕与换日边界，不补静音。
  2. B 类素材（`stinger` / `intentionalRoomTone`）预检与渲染共用同一解析器（支持 `/assets` 目录映射与显式路径），实际解码并混入输出音频流。
  3. 正式流式渲染接入与试听一致的 48 kHz 双声道交叠/淡入内核（消费 `overlap_intro_ms`、首拍人声保护、`audioStartSample = S - O` 与 `foregroundStartSample = S` 双时间轴）。
  4. 移除 `build_and_publish_evergreen` 对 90 秒演示音的调用，改用获准无日期常青资产或明确返回 `offline`。
- **验收回归**：53 秒短测与多频测试信号解码 AAC 断言——验证无 `-55 dB / 2.5 s` 异常静音、B 素材实际发声、交叠区间双频同时检出、首拍主唱无压声、不放宽静音 QC。

### T6 · 修复 R6（渲染全阶段失败恢复、长任务独立续租与租约代次保护）
- **状态**：`[x] 已完成`（回归：`tests_py/test_issue1_r6_render_recovery.py`）
- **关联**：Issue #1 `R6`、`M0-05`、`M3-03`
- **代码定位**：`server/production_mixer.py`（L385–439、L509–595）、`server/worker.py`（L274–301）、`server/jobs.py`
- **改造内容**：
  1. 覆盖 FFmpeg `Popen` 启动、编码过程、解码探测、清单/checksums 写入、目录原子切换与 DB 提交各阶段异常，确保失败时 `day_plans.status` 回退/标记为可恢复状态，后续 worker tick 可自动重试而不永久卡死在 `rendering`。
  2. 启动恢复时按租约、staging/成品目录产物与数据库状态对账：目录已就位且校验完整但未提交 `ready` 时复核后补提交，绝不覆盖已发布版本。
  3. 为长任务（扫描/渲染）增加独立后台续租线程，所有业务状态更新、目录改名、staging 清理与最终提交前核对 `owner` 与 `lease_epoch`（过期执行者被严格拒绝）。
- **验收回归**：注入 `Popen` `OSError`、编码后探测失败、清单写入失败、目录已就位未提交、过期租约执行者尝试提交/清理 5 类故障并验证恢复。

### T7 · 补齐 Docker/Compose（`/assets:ro`、严格容量、可选 `ncm-cli` / `tts-runner`）与收口回归
- **状态**：`[x] 已完成`（回归：`tests_py/test_issue1_t7_yesterday_replay_and_compose.py` + 全量后端/前端回归）
- **关联**：Issue #1 冷启建议、`GAP-04`、`GAP-07`（昨日离线回听独立解析）
- **代码定位**：`docker-compose.yml`、`.env.example`、`server/app.py`、`docs/PRE_DEPLOY_CODE_GAPS.md`、`docs/ROADMAP.md`
- **改造内容**：
  1. `docker-compose.yml` 默认以 `radio-web` 冷启友好方式配置（`radio-worker` 通过 profile 显式启用或清晰标注），透传 `RADIO_WORKER_STRICT_CAPACITY`、`RADIO_ASSETS_DIR` 并挂载 `/assets:ro`；通过 `profiles` 增加可选 `ncm-cli`（独立非 root Node sidecar）与 `tts-runner` 方便主人登录后授权。
  2. 补齐今日 `offline`/`evergreen` 时对用户钉住的昨日合法日版独立解析（`/schedule` 与 `/cues`）及回归测试。
  3. 跑通全量后端 `pytest`、前端 `vitest` + `typecheck` + `build`、`tools/tts/` 全部测试与 `docker compose config` 校验，更新本文档与 `docs/ROADMAP.md`。

---

## 4. 容器拉起后需要主人亲自完成的授权项

1. **DeepSeek API Key**：写入 NAS `./secrets/deepseek_api_key`（`0600`），仅只读挂载给 `radio-worker`。
2. **Google Colab CLI & Drive OAuth**：在 `tts-runner` 中完成登录与 `drive.file` 授权（凭据仅留 NAS 侧 `0600`）。
3. **私有参考音色 Profile**：在仓库外私有目录（`0700`/`0600`）配置参考 WAV、SHA256 与权利记录。
4. **网易云 CLI（可选）**：在独立 `ncm-cli` sidecar 中完成登录与歌单 ID 配置。
