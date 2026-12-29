# 第七频段 · 里程碑路线图与需求追踪（ROADMAP）

> **文档状态**：权威追踪表（CH0713-DELIVERY-09 起维护）。所有需求使用稳定 ID 关联代码、测试与当前状态；未实现的命令显式标注 `【计划】`。

## 里程碑总览

| 阶段 | 目标 | 当前状态 |
| --- | --- | --- |
| **M0** | 保护既有成果（08A–08E 回归基线、防覆盖、沙箱保护、租约围栏、审批隔离、前端竞态） | ✅ 已完成（离线回归全部通过） |
| **M1** | 纵向打通「一首歌 → 事实依据 → 口播与双向溯源报告」+ 随手加 20 首歌场景 | ✅ 已完成（离线集成回归 5/5 通过 + `m1-demo` 可复现） |
| **M2** | 从一首扩到一天（曲池容量预检、七时段大纲、严格/可重复策略、两日 24h dry-run 与午夜接续） | ✅ 已完成（离线集成回归 2/2 通过 + `pool-capacity`） |
| **M3** | 统一 48 kHz 混音内核接入生产路径（真正消费 overlap、B 资产、music_only 重排与严格发布阻断） | ⏳ 下一阶段（试听内核已就绪，生产全量统一待接） |
| **M4** | 真机 NAS / 双设备同步 / 真实授权服务（DeepSeek / Colab / NCM）端到端验收 | ⏳ 待真机环境 |

---

## 需求追踪矩阵

### M0 · 保护既有成果

| ID | 需求 | 代码位置 | 测试覆盖 | 状态 |
| --- | --- | --- | --- | --- |
| `M0-01` | 同 `(service_date, revision)` 禁止覆盖重排与级联删行 | `server/scheduler.py` (`RevisionImmutableError`, `allocate_next_revision`) | `tests_py/test_iter08e_regressions.py` | ✅ 已完成 |
| `M0-02` | 同路径替换音频退役旧版、清除前奏与审批继承 | `server/scanner.py` | `tests_py/test_iter08e_regressions.py` | ✅ 已完成 |
| `M0-03` | `cleanup_old_revisions` 默认 dry-run 且排除 `demo_sandbox`/`evergreen`/受保护版本 | `server/production_mixer.py` | `tests_py/test_stage_c_production.py`, `tests_py/test_iter08e_regressions.py` | ✅ 已完成 |
| `M0-04` | TTS `preview`/`production` 物理与缓存双隔离、拒绝凭 ZIP 自带 `publishable` 审批 | `server/tts_exchange.py`, `server/db.py` | `tests_py/test_iter08_p0_regressions.py`, `tools/tts/test_pipeline.py` | ✅ 已完成 |
| `M0-05` | 租约 `lease_epoch` 围栏与跨 tick `20:00→22:00` 持久状态推进 | `server/jobs.py`, `server/worker.py` | `tests_py/test_iter08_p0_regressions.py` | ✅ 已完成 |
| `M0-06` | 前端暂停回听字幕区间缓存、静音/休眠分离、慢请求序号、转屏保相位 | `src/LiveRadioApp.tsx`, `src/components/Stage.tsx` | `tests/iter08eFrontend.test.tsx` | ✅ 已完成 |

### M1 · 曲库纵向闭环（一首歌 → 事实依据 → 口播与溯源）

| ID | 需求 | 代码位置 | 测试覆盖 | 状态 |
| --- | --- | --- | --- | --- |
| `M1-01` | 四层曲库表（`scan_runs`/`library_snapshots`/`source_files`/`recording_versions`）与关系表（`event_music_links`/`line_fact_refs`/`external_matches`/`fact_records`/`owner_overrides`） | `server/db.py`, `server/library.py` | `tests_py/test_m1_library_vertical.py` | ✅ 已完成 |
| `M1-02` | 只读扫描快照保护（空挂载/中断保留旧快照、同内容改名保留校对、同路径换音退役旧版、20 文件批量分类） | `server/library.py` | `tests_py/test_m1_library_vertical.py` | ✅ 已完成 |
| `M1-03` | 音频标签读取 + LRC 逐行 JSON/普通歌词署名解析 +「纯音乐与人声冲突」安全拦截 | `server/library.py` | `tests_py/test_m1_library_vertical.py` | ✅ 已完成 |
| `M1-04` | 可选 NCM 离线 fixture 补全、多证据打分、高置信自动关联 vs `needs_review` 人工锁定/拒绝 | `server/library.py`, `integrations/ncm/ncm_reader.py` | `tests_py/test_m1_library_vertical.py` | ✅ 已完成 |
| `M1-05` | 严格按 `recording_version_id`/`work_key`/`album` 绑定事实卡，修复 `deepseek_editor.py` 同艺人串题问题 | `server/deepseek_editor.py`, `server/prompts/system_v3.txt` | `tests_py/test_m1_library_vertical.py` | ✅ 已完成 |
| `M1-06` | `library-inspect` 双向溯源（录音↔日版/文案、台词↔证据）+ `m1-demo` 一键本地闭环命令 | `server/library.py`, `server/cli.py` | `tests_py/test_m1_library_vertical.py` | ✅ 已完成 |

### M2 · 全天容量预检与两日 24h Dry-Run

| ID | 需求 | 代码位置 | 测试覆盖 | 状态 |
| --- | --- | --- | --- | --- |
| `M2-01` | 曲池容量测算（唯一可用总时长、最短循环、重复率、缺口秒数、受限时段）与严格模式阻断 | `server/scheduler.py`, `server/cli.py` (`pool-capacity`) | `tests_py/test_m2_capacity_and_24h.py` | ✅ 已完成 |
| `M2-02` | 两日 24h 合成元数据 dry-run、七时段分布、三级冷却、跨午夜不重复、节日与预算为 0 校验 | `server/scheduler.py` | `tests_py/test_m2_capacity_and_24h.py` | ✅ 已完成 |
| `M2-03` | D 日新增曲目默认进入 D+2；显式新建 `D+1/r002` 影响面预览而不覆盖 `r001` | `server/scheduler.py` (`preview_r002_impact`) | `tests_py/test_m2_capacity_and_24h.py` | ✅ 已完成 |

### M3 · 统一 48 kHz 生产混音与严格发布

| ID | 需求 | 代码位置 | 测试覆盖 | 状态 |
| --- | --- | --- | --- | --- |
| `M3-01` | 生产渲染路径全面改用统一 48 kHz 分轨/交叠内核（消费 `overlap_intro_ms`、真实 B 素材、`music_only` 消除空洞） | `server/production_mixer.py`, `server/overlap_mixer.py` | `tests_py/test_iter07_gates_and_overlap.py`（试听已过，生产全量待接） | ⏳ 下一阶段 |
| `M3-02` | 移除 `build_and_publish_evergreen` 对 90 秒演示音的调用，改用获准常青资产或明确 `offline` | `server/production_mixer.py` | `tests_py/test_iter08_p0_regressions.py` | ⏳ 下一阶段 |
| `M3-03` | 分离写稿与导出状态检查点，补全 `worker.py` 写稿后导出失败的断点续导 | `server/worker.py` | `【计划】tests_py/test_m3_worker_checkpoints.py` | ⏳ 下一阶段 |

### M4 · 真机与外部服务验收

| ID | 需求 | 说明 | 状态 |
| --- | --- | --- | --- |
| `M4-01` | 真实 NAS（x86_64 / arm64）24h 混音与反代 Range 压测 | 见 `docs/OPERATIONS.md` | ⏳ 待真机 |
| `M4-02` | 真机双设备同步、Safari/iOS 锁屏与 30s 房间声人耳听审 | 见 `docs/MEDIA_STAGE_GUIDE.md` | ⏳ 待真机 |
| `M4-03` | 真实授权 DeepSeek / Colab Drive / NCM CLI 联调与获准声线审批 | 见 `docs/COLAB.md`, `docs/NCM.md` | ⏳ 待真机 |
