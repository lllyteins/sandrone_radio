# 第七频段 · 里程碑路线图与需求追踪（ROADMAP）

[设计入口](design/README.md) · [产品设计](PRODUCT.md) · [工程契约](ARCHITECTURE.md) · [NAS 验收](design/NAS-START.md) · [测试矩阵](TEST_MATRIX.md)

> **文档状态**：权威追踪表（CH0713-DELIVERY-10 按 `b3c1bb1` 复核校正）。所有需求使用稳定 ID 关联 `P-*` / `E-*` / `N-*` 章节、代码与测试证据；**局部单测通过不等于生产闭环**，已明确标出 `E-03` / `E-05` / `E-06` / `E-07` / `E-08` 剩余缺口。未实现命令显式标 `【计划】`。

## 里程碑总览

| 阶段 | 关联设计章节 | 目标与当前状态 |
| --- | --- | --- |
| **M0** | `P-07`, `E-02`, `E-06`, `E-08`, `E-09` | 保护既有成果：已有防覆盖、替换退役、清理保护、租约 epoch、前端 08E 回归。**注意**：`M0-04`/`M0-05` 局部单测通过不等于生产闭环（仍待补齐 `tts_exchange.py` 清单用途/独立审批回归与 `worker.py` 长任务全程续租/业务状态禁写）。 |
| **M1** | `P-04`, `P-06`, `E-02`, `E-03`, `E-05` | 纵向打通「一首歌 → 事实依据 → 口播与双向溯源」：离线 5 项集成回归与 `m1-demo` 已通过。**剩余缺口**：`E-03` `worker.py` 尚未切换至 `library.py` 快照；`E-05` `system_v3` 契约（`ALLOWED_SLOT_KEYS`/`ALLOWED_LINE_KEYS` 与逐句 `factIds`）尚未与真实模型解析器对齐。 |
| **M2** | `P-05`, `E-04`, `E-08` | 从一首扩到一天：`pool-capacity`、`plan --strict-capacity`、两日 24h 合成 dry-run 与 `preview_r002_impact` 已通过离线回归。**剩余缺口**：`E-08` `worker_tick` 尚未传 `strict_capacity=True`，跨段记忆依赖图重验待补。 |
| **M3** | `P-06`, `E-06`, `E-07`, `E-08` | 统一 48 kHz 生产混音与严格发布：10 分钟交叠试听内核已验，但**生产整日渲染仍未接入统一内核**，`evergreen` 仍调用 90s 演示音，`worker` 写稿与导出检查点未拆分。 |
| **M4** | `P-02`, `P-03`, `E-09`, `E-10`, `N-02`–`N-08` | 真机 NAS（x86_64/arm64）、双设备校时同步、Safari/iOS 舞台听审、备份恢复演练与真实外部集成（DeepSeek/Colab/NCM）逐关验收。 |

---

## 需求追踪矩阵

### M0 · 保护既有成果

| ID | 关联设计 | 需求与当前闭环状态 | 代码位置 | 测试证据 | 状态 |
| --- | --- | --- | --- | --- | --- |
| `M0-01` | `E-02`, `E-04` | 同 `(service_date, revision)` 禁止覆盖重排与级联删行 | `server/scheduler.py` (`RevisionImmutableError`, `allocate_next_revision`) | `tests_py/test_iter08e_regressions.py` | ✅ 离线回归通过 |
| `M0-02` | `E-03` | 同路径替换音频退役旧版、清除前奏与审批继承 | `server/scanner.py`, `server/library.py` | `tests_py/test_iter08e_regressions.py`, `tests_py/test_m1_library_vertical.py` | ✅ 离线回归通过 |
| `M0-03` | `E-08`, `N-07` | `cleanup_old_revisions` 默认 dry-run 且排除 `demo_sandbox`/`evergreen`/受保护版本 | `server/production_mixer.py` | `tests_py/test_stage_c_production.py`, `tests_py/test_iter08e_regressions.py` | ✅ 离线回归通过 |
| `M0-04` | `E-06` | TTS `preview`/`production` 物理与缓存双隔离、拒绝外来 preview ZIP 自授 `publishable=true`、`tts_reviews`/`tts_review_wavs`/`tts_review_revocations` 统一迁移、`private_batch.py` 本机独立审批与 `revoke_tts_review` 撤销闭环。 | `server/tts_exchange.py`, `server/db.py`, `tools/tts/private_batch.py` | `tools/tts/test_pipeline.py` (8/8), `tools/tts/test_private_batch.py` (9/9), `tests_py/test_iter11_approval_worker_e05.py` | ✅ 离线闭环通过（真机 Colab/Drive 待 N-04） |
| `M0-05` | `E-08` | 租约 `lease_epoch` 围栏、跨 tick `20:00→22:00` 持久状态推进、`worker.py` 写稿与导出检查点拆分、Compose 透传 `RADIO_WORKER_POOL_ID`/`RADIO_WORKER_INTERVAL_SEC`。**剩余缺口**：超长渲染期间的后台独立续租线程与崩溃后跨进程锁演练待补。 | `server/jobs.py`, `server/worker.py`, `docker-compose.yml` | `tests_py/test_iter08_p0_regressions.py`, `tests_py/test_iter11_approval_worker_e05.py` | ⚠️ 离线核心闭环 / 长任务后台续租待补 |
| `M0-06` | `P-02`, `P-03`, `E-09` | 前端暂停回听字幕区间缓存、静音/休眠分离、慢请求序号、转屏保相位。**缺口**：今天无主带/仅常青时的昨日回听独立解析待补。 | `src/LiveRadioApp.tsx`, `src/components/Stage.tsx` | `tests/iter08eFrontend.test.tsx` | ✅ 离线回归通过（昨日离线回听待补） |

### M1 · 曲库纵向闭环（一首歌 → 事实依据 → 口播与溯源）

| ID | 关联设计 | 需求与当前闭环状态 | 代码位置 | 测试证据 | 状态 |
| --- | --- | --- | --- | --- | --- |
| `M1-01` | `E-02` | 四层曲库表（`scan_runs`/`library_snapshots`/`source_files`/`recording_versions`）与关系表（`event_music_links`/`line_fact_refs`/`external_matches`/`fact_records`/`owner_overrides`） | `server/db.py`, `server/library.py` | `tests_py/test_m1_library_vertical.py` | ✅ 离线通过 |
| `M1-02` | `P-04`, `E-03` | 只读扫描快照保护（空挂载/中断保旧快照、同内容改名保校对、同路径换音退役旧版、20 文件批量分类），已接入 `worker.py` | `server/library.py`, `server/worker.py` | `tests_py/test_m1_library_vertical.py`, `tests_py/test_iter11_approval_worker_e05.py` | ✅ 离线通过 |
| `M1-03` | `E-03` | 音频标签读取 + LRC 逐行 JSON/普通歌词署名解析 +「纯音乐与人声冲突」安全拦截 | `server/library.py` | `tests_py/test_m1_library_vertical.py` | ✅ 离线通过 |
| `M1-04` | `E-03`, `N-03` | 可选 NCM 离线 fixture 补全、多证据打分、高置信自动关联 vs `needs_review` 人工锁定/拒绝 | `server/library.py`, `integrations/ncm/ncm_reader.py` | `tests_py/test_m1_library_vertical.py` | ✅ 离线通过（真机 CLI 待 N-04） |
| `M1-05` | `P-06`, `E-05` | 严格按 `recording_version_id`/`work_key`/`album` 绑定事实卡，已对齐 `system_v3` `ALLOWED_SLOT_KEYS`/`ALLOWED_LINE_KEYS` 与逐句 `line_fact_refs` 归属（双行回归已验）。 | `server/deepseek_editor.py`, `server/prompts/system_v3.txt` | `tests_py/test_m1_library_vertical.py`, `tests_py/test_iter11_approval_worker_e05.py` | ✅ 离线通过（真实 DeepSeek 待 N-04） |
| `M1-06` | `P-07`, `E-02`, `N-01` | `library-inspect` 双向溯源（录音↔日版/文案、台词↔证据）+ `m1-demo` 一键本地闭环 | `server/library.py`, `server/cli.py` | `tests_py/test_m1_library_vertical.py` + `m1-demo` | ✅ 离线通过 |

### M2 · 全天容量预检与两日 24h Dry-Run

| ID | 关联设计 | 需求与当前闭环状态 | 代码位置 | 测试证据 | 状态 |
| --- | --- | --- | --- | --- | --- |
| `M2-01` | `P-05`, `E-04`, `N-03` | 曲池容量测算（唯一可用总时长、最短循环、重复率、缺口秒数、7 时段覆盖）与 `plan --strict-capacity` / `worker_tick(strict_capacity=...)` 阻断 | `server/scheduler.py`, `server/worker.py`, `server/cli.py` | `tests_py/test_m2_capacity_and_24h.py` | ✅ 离线通过 |
| `M2-02` | `P-05`, `E-04` | 两日 24h 合成元数据 dry-run、七时段分布、三级冷却、跨午夜不重复、节日与预算为 0 校验 | `server/scheduler.py` | `tests_py/test_m2_capacity_and_24h.py` | ✅ 离线合成通过 |
| `M2-03` | `P-04`, `E-04` | D 日新增曲目默认进入 D+2；显式 `preview_r002_impact` 影响面预览而不覆盖 `r001` | `server/scheduler.py` | `tests_py/test_m2_capacity_and_24h.py` | ✅ 离线通过（CLI 封装待补） |

### M3 · 统一 48 kHz 生产混音与严格发布（音效素材暂缓，不阻塞内核统一）

| ID | 关联设计 | 需求与缺口 | 代码位置 | 测试证据 | 状态 |
| --- | --- | --- | --- | --- | --- |
| `M3-01` | `P-06`, `E-07`, `N-05` | 生产渲染路径全面改用统一 48 kHz 分轨/交叠内核（消费 `overlap_intro_ms`、真实 B 素材解析与发声验证、`music_only` 消空洞） | `server/production_mixer.py`, `server/overlap_mixer.py`, `server/scheduler.py` | `tests_py/test_iter07_gates_and_overlap.py`（仅试听已过，生产未统一） | ⏳ 待实现 |
| `M3-02` | `P-02`, `E-07` | 移除 `build_and_publish_evergreen` 对 90 秒演示音的调用，改用获准无日期常青资产或明确 `offline` | `server/production_mixer.py` | `tests_py/test_iter08_p0_regressions.py` | ⏳ 待实现 |
| `M3-03` | `E-08`, `N-07` | 已完成写稿/导出检查点拆分与 Compose 透传；剩余超长任务后台续租与跨进程崩溃恢复演练 | `server/worker.py`, `server/jobs.py`, `docker-compose.yml` | `tests_py/test_iter11_approval_worker_e05.py` | ⚠️ 部分完成 |

### M4 · 真机与外部服务验收（按 `N-02`–`N-08` 逐关放行）

| ID | 关联设计 | 验收内容 | 参考手册 | 状态 |
| --- | --- | --- | --- | --- |
| `M4-01` | `E-07`, `E-10`, `N-02`, `N-05`, `N-07` | 真实 NAS（x86_64 / arm64）构建、卷与反代、24h 混音速度（≥12×）与备份恢复演练 | `docs/design/NAS-START.md`, `docs/OPERATIONS.md` | ⏳ 待真机 |
| `M4-02` | `P-02`, `P-03`, `E-09`, `N-06` | 双设备校时直播（差 ≤2s）、回听、跨午夜、Safari/iOS 锁屏与 30s 房间声听审 | `docs/design/NAS-START.md`, `docs/MEDIA_STAGE_GUIDE.md` | ⏳ 待真机 |
| `M4-03` | `E-03`, `E-05`, `E-06`, `N-04`, `N-08` | 真实授权 DeepSeek / Colab Drive / NCM CLI 联调、获准声线审批与常驻 worker 接管 | `docs/COLAB.md`, `docs/NCM.md`, `docs/design/NAS-START.md` | ⏳ 待真机 |
