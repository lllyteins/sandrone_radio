# 第七频段 · 系统架构与决策记录（ARCHITECTURE）

> **文档状态**：权威入口（CH0713-DELIVERY-09 起长期维护）。

## 1. 端到端数据流

```text
[/music:ro 本地音频 + 同名 LRC + 边车]
        │  只读发现 + 内容哈希 + 48kHz 解码/响度分析
        ▼
[scan_runs → library_snapshots → source_files → recording_versions]
        │  可选离线/只读 NCM 匹配 + 人工审核 + 曲池快照
        ▼
[external_matches / fact_records / owner_overrides / pools]
        │  08:00 容量预检 + 七时段确定性选曲（防覆盖不可变 revision）
        ▼
[day_plans → plan_events + event_music_links]
        │  09:00 事实作用域绑定 + 分批编剧（DeepSeek / fixture）
        ▼
[plan_lines + line_fact_refs]
        │  TTS 导出包 → 离线/远程批量合成 → NAS 校验与独立批准
        ▼
[voice_takes (preview / production 物理与逻辑双隔离)]
        │  20:00 统一 48kHz 采样时间线编译 + 分块流式混音 + 解码 QC
        ▼
[broadcast/<YYYY-MM-DD>/<rev>/ (mix.m4a + manifest.json + cues.json)]
        │  22:00 独立预检 + 原子切换 published_days（次日 00:00 生效）
        ▼
[FastAPI 只读 Range 服务 → React 校时播放器（live / replay / offline）]
```

## 2. 数据库持久化原则（SQLite 本地持久卷）

- 唯一主库位于 `config.db_path`（默认 `/state/radio.sqlite3`），启用 `PRAGMA journal_mode=WAL`、`PRAGMA foreign_keys=ON`、`PRAGMA busy_timeout=5000`。
- **绝不把活库放在 SMB/NFS 网络共享盘**；音频母带、封面缓存与大文件不塞进 SQLite，库内仅存索引、关系、审批、稿件、任务、历史与不可变文件引用。
- 禁止在长事务内等待磁盘扫描、FFmpeg 解码或 HTTP 请求。
- 升级通过 `schema_version` 与幂等迁移脚本（`_ensure_column` + 建表）完成，备份采用 SQLite online backup + 同版本资产清单。

### 关键关系模型（M1 新增并向后兼容旧表）

1. **曲库四层分离**：
   - `scan_runs` / `library_snapshots`：扫描暂存与活动快照指针，避免空挂载/中断污染活动库。
   - `source_files`：`(root_id, rel_path, size_bytes, mtime_ns, file_sha, availability, recording_version_id)`。
   - `recording_versions`：不可变内容版本 `(id, content_sha, work_key, duration_samples_48k, sample_rate, channels, loudness_lufs, true_peak_dbtp, lra_lu, source_tags_json, lrc_sha, lrc_credits_json, analysis_version, analysis_state, owner_approval, intro_safe_ms, first_vocal_ms, first_vocal_confirmed, playout_eligibility, reason_codes_json)`。
   - `external_matches` / `fact_records` / `owner_overrides`：外部匹配候选与人工锁定、带作用域与证据编号的不可变事实卡、独立于原始证据的人工修订。
2. **节目与事实溯源链**：
   - `day_plans` 冻结 `library_snapshot_id`、`pool_snapshot_id`、`facts_version`、`policy_version`；同 `(service_date, revision)` 禁止破坏性覆盖，输入变化须分配新 revision（如 `r002`）。
   - `event_music_links(speech_event_id, music_event_id, role, position)`：严格关联同日版口播与曲目（`previous` / `next` / `topic`），支持一麦多曲、同曲早晚不同串词、纯闲聊、无口播连曲。
   - `line_fact_refs(line_id, fact_version_id, target_music_event_id, scope_kind)`：每句台词指向不可变事实版本与具体证据，不靠歌名相似度猜关系。

## 3. 日版状态机与故障恢复

```text
draft ──(script)──▶ scripted ──(tts export/import)──▶ preview_voiced / voiced
                                                           │
                                              (独立本机审批 + preflight)
                                                           ▼
                                                       validated
                                                           │
                                                 (20:00 统一内核渲染)
                                                           ▼
                                                         ready
                                                           │
                                             (22:00 独立全量 QC + 原子切换)
                                                           ▼
                                                       published
```

- **租约围栏（Lease Fencing）**：`jobs` 表使用 `lease_owner` + 单调递增 `lease_epoch` 原子条件更新；长任务运行期间独立续租并刷新心跳，失租旧实例对产物目录、状态和指针的写入全部拒绝。
- **独立 Staging 与安全清理**：每次渲染写入 `.staging-<service_date>-<rev>-<run_id>`；`cleanup_old_revisions` 默认 `dry_run=True`，严格只枚举符合 `^\d{4}-\d{2}-\d{2}$` 且含 `manifest.json` 的过期正式日版，二次读取数据库保护集，永不触碰 `demo_sandbox`、`evergreen`、活动/回滚/待播版本与未知目录。

## 4. 关键架构决策记录（ADR）

- **ADR-01（音频来源）**：主人本地提供音频文件，网易云仅作可选只读元信息补全；本地资格由可解码性、主人审批与曲池决定，不受平台下架影响。
- **ADR-02（统一 48 kHz 采样时间线）**：全系统以 48 kHz 64 位整数采样、左闭右开 `[start, end)` 为唯一时间坐标；区分 `audioStartSample`（实际发声/跳转点）与 `foregroundStartSample`（UI 切卡点）。
- **ADR-03（预览与生产双隔离）**：`preview` 与 `production` 在物理目录、缓存键与审批状态上严格隔离；ZIP 内自带的 `publishable` 布尔值绝不作为正式批准依据。
- **ADR-04（单进程 SQLite + 单实例 Worker）**：面向家庭私用单机部署，避免引入 Redis/K8s/分布式队列带来的运维复杂度。
