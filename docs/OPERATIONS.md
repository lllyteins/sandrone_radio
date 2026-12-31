# NAS 首次启动与日常运维手册（OPERATIONS）

[设计入口](design/README.md) · [NAS 逐关开工单](design/NAS-START.md) · [工程契约](ARCHITECTURE.md) · [曲库规范](LIBRARY.md) · [测试矩阵](TEST_MATRIX.md)

> **状态标注**：
> - 【现在能用】Docker Compose 编排、扫描、曲池预览/导入、24h 排程、fixture 编剧、TTS 离线导出/导入、48k 试听交叠混音、严格质检发布、回滚、安全 dry-run 清理、Range 接口。
> - 【需要主人资源】授权本地音乐文件（`/music:ro`）、私有台标/房间底噪（`/assets:ro`，当前 Compose 未预配通用 `/assets` 卷）、可选 DeepSeek API Key、获准的正式角色音色。
> - 【待目标真机实测】按 [`docs/design/NAS-START.md`](design/NAS-START.md) `N-02`–`N-08` 逐关验收目标 NAS（x86_64 / arm64）24 小时编码耗时、RSS 峰值、磁盘水位、备份恢复与反代 Range 吞吐。

---

## 1. 资源清单与目录挂载

SQLite WAL 与作业状态**必须放在 NAS 本地 SSD**（禁止放在 SMB/NFS 网络共享盘）；媒体与发布目录可放在 NAS 本机大盘，且 `staging` 必须与目标发布目录位于同一文件系统以保证原子改名。

提前创建绝对路径并确认容器实际 `RADIO_UID:RADIO_GID`（以下为示例路径，非实机探测结果）：

- `RADIO_HOST_MUSIC=/volume1/music-radio` → `/music:ro`（只读，合法可解码的真实录音）
- `RADIO_HOST_STATE=/volume1/radio/state` → `/state`（SQLite DB、作业租约、语音缓存）
- `RADIO_HOST_WORK=/volume1/radio/work` → `/work`（临时文件与 10 分钟样带）
- `RADIO_HOST_BROADCAST=/volume1/radio/broadcast` → `/broadcast`（不可变已发布版本，`radio-web` 只读挂载）
- `RADIO_HOST_EXCHANGE=/volume1/radio/exchange` → `/exchange`（TTS 任务包、回包收据与隔离区）
- 规划私有素材目录 `/assets:ro`：台标（如 `wood`）、可循环无口播房间底噪、获准常青片等；**当前 `docker-compose.yml` 尚未预配 `/assets` 卷，无资产时预检会明确阻断报错，切勿拿背景视频混合声重复铺底**。

所有音源、临时缓存、OAuth 凭证、账号、私钥、原始台本与成片均**不入 Git、不进 Docker 构建上下文**（见 `.gitignore` 与 `.dockerignore`）。

---

## 2. 容量与性能核算

- **AAC-LC 160 kbps 全天成品**：约 `1.728 GB / 天`
- **48 kHz 立体声中间 PCM**：32-bit float 约 `33.18 GB / 天`，16-bit 约 `16.59 GB / 天` —— 后端采用流式分块编码，严禁将全天 PCM 驻留内存或完整落盘
- **24 kHz 单声道 PCM16 语音缓存**：每 `2400 s` 口播约 `115.2 MB`
- 按留存天数、回滚版本、当前 staging、语音缓存、数据库备份及 **≥ 20% 磁盘余量**分别核算每块盘；请先在目标硬件实测 10 分钟、1 小时与全天耗时后再设定截止时间与留存天数，勿按开发机线性外推。
- 宿主机启用 NTP 校时，服务日时区固定 `Asia/Shanghai`。

---

## 3. 冷启验证（零密钥安全默认）

1. 复制 `.env.example` 为 `.env` 并填写真实路径（默认 `DEEPSEEK_PROVIDER=fixture`、`RADIO_BIND_HOST=127.0.0.1`、`RADIO_PORT=8713`）。
   > **Compose 透传说明（对照 `b3c1bb1`）**：`.env.example` 中列出的 `RADIO_WORKER_POOL_ID` 与 `RADIO_WORKER_INTERVAL_SEC` 当前**尚未**透传到 `docker-compose.yml` 的 `radio-worker.environment`；上线启用常驻 worker 前须在 Compose 中显式传入并在容器内核对这两项。
2. 如需启用真实 DeepSeek，仅向 `radio-worker` 以只读方式挂载 `./secrets/deepseek_api_key:/run/secrets/deepseek_api_key:ro`（对 `radio-web` 不可见），并将 `DEEPSEEK_PROVIDER=deepseek`。
3. 校验并冷启 Web 服务：
   ```bash
   docker compose --env-file .env config --quiet
   docker compose --env-file .env build
   docker compose --env-file .env up -d radio-web
   curl -fsS http://127.0.0.1:8713/healthz
   curl -fsS http://127.0.0.1:8713/api/v1/now
   ```
   无已发布节目时 `/readyz` 返回 503、`/api/v1/now` 返回 `offline`，属于正常保护。
4. 一次性初始化请用 `docker compose run --rm --no-deps radio-worker python -m server.cli ...`，避免与常驻 worker 同时修改同一计划。
5. 主机反代（Nginx / Caddy）走 HTTPS 或家庭 VPN，**保留 `Range` 与 `If-Range`、关闭媒体动态 gzip 压缩、不缓存 404**，默认不向公网开放。

---

## 4. 曲库扫描与精选池导入

新曲库快照工作流（`library-scan` / `library-summary` / `matches-review --recording-id` / `library-approve` / `pool-capacity`）见 [`docs/LIBRARY.md`](LIBRARY.md) 与 [`docs/design/NAS-START.md`](design/NAS-START.md#n-03--少量录音验证入库与加歌)。可选 CSV 曲池偏好导入命令如下：

```bash
# 1. 快照扫描只读曲库
docker compose run --rm --no-deps radio-worker python -m server.cli library-scan --music-dir /music --root-id default

# 2. 先只读预览元数据导入（核对 matched > 0、unmatched_paths、row_errors）
docker compose run --rm --no-deps radio-worker python -m server.cli import-pool \
  --pool default --file /exchange/pool_meta.csv

# 3. 确认无误后再应用（导入偏好不得绕过录音审批）
docker compose run --rm --no-deps radio-worker python -m server.cli import-pool \
  --pool default --file /exchange/pool_meta.csv --apply
```

- **从零准备 `/exchange/pool_meta.csv`**：
  1. 先运行扫描生成曲库记录，所有 `rel_path` 必须与 `/music` 下的相对路径完全一致（区分大小写，禁止前导 `/` 或 `..`）。
  2. 脱敏样例（表头与格式以 [`docs/sample_pool_metadata.csv`](sample_pool_metadata.csv) 为准；`allowed_dayparts` 格内用逗号分隔且整格加双引号，`energy` 为 `0`–`1` 浮点数）：
     ```csv
     rel_path,weight,banned,favorite,allowed_dayparts,holiday_tags,mood,is_vocal,energy,bpm,source_work,intro_safe_ms
     classical/satie_gymnopedie_1.flac,1.2,false,true,"evening,night,late_night","",calm,false,0.35,72,"Gymnopedies",3500
     piano/vocal_ballad_01.flac,1.0,false,false,"afternoon,evening","",warm,true,0.65,84,"Original",0
     ```
  3. 关键字段约束：`allowed_dayparts` 仅接受 7 档合法值（`dawn/morning/noon/afternoon/evening/night/late_night`，拼错会按行报错拒绝而不放宽）；人声曲目（`is_vocal=true`）或未实测前奏的曲目务必将 `intro_safe_ms` 设为 `0`；同一路径若替换成不同内容的录音，重扫会自动退役旧记录并要求对新录音重新审核。
- `worker` **绝不自动扩充人工精选池**（`auto_expand_pool=False`）。
- **切勿在生产库运行 `init-demo` 或 `build-demo-broadcast`**（这两个命令已强制隔离至 `demo_sandbox/`，不会修改生产库，也不可作为生产开播手段）。

---

## 5. 每日生产流程与自动调度

按服务日 `<D>`（如 `2026-12-30`）与修订号 `<R>`（如 `r001`）。**注意**：`pool-capacity` 是只读容量预检；`plan` 会实际写入冻结日版，**不是 dry-run**。

```bash
# 0. 先做只读容量预检
docker compose run --rm --no-deps radio-worker python -m server.cli pool-capacity --pool default --budget-sec 2400

# 1. 排程（严格容量检查）→ 写稿 → 导出 TTS 包（以预览或生产用途明确区分）
docker compose run --rm --no-deps radio-worker python -m server.cli plan --date <D> --rev <R> --pool default --strict-capacity --budget-sec 2400
docker compose run --rm --no-deps radio-worker python -m server.cli script --date <D> --rev <R>
docker compose run --rm --no-deps radio-worker python -m server.cli export-tts --date <D> --rev <R> --voice-version <V> --reference-id <REF_SHA> --purpose production

# 2. 从 Colab/独立合成取回 ZIP 后严格校验导入（正式发布须加 --require-publishable）
docker compose run --rm --no-deps radio-worker python -m server.cli import-tts --job-id <JOB_ID> --zip /exchange/incoming/<FILE>.zip --require-publishable

# 3. 流式渲染 48kHz 成品 → 严格全日质检并原子发布
docker compose run --rm --no-deps radio-worker python -m server.cli render --date <D> --rev <R>
docker compose run --rm --no-deps radio-worker python -m server.cli publish --date <D> --rev <R>
```

> 同日同一 `revision` 一旦创建即不可变：输入未变时重跑 `plan` 返回只读原计划；曲池或预算变更时必须分配新修订号（如 `r002`），绝不覆盖或级联删除旧版本的已录台词。

确认首次闭环与 [`docs/design/NAS-START.md`](design/NAS-START.md) `N-02`–`N-08` 逐关验收无误后，再启动常驻调度器：
```bash
docker compose --env-file .env up -d radio-worker
docker compose exec radio-worker python -m server.cli jobs
docker compose exec radio-worker python -m server.cli status
```

默认日间节点（按持久状态机推进，支持重启与跨 tick 续跑）：前一日 `08:00` 排程 → `09:00` 写稿导出 → `18:00` 验声检查 → `20:00`（仅 `validated`）渲染 → `22:00`（仅 `ready`）质检预发布 → 次日 `00:00` 自动换日。

---

## 6. 三条独立验收路径与运维恢复

### 路径 A · 离线试听样带（合成信号验证，不上线）
- 命令：`docker compose run --rm --no-deps radio-worker python -m server.cli build-audition-10m`
- 预期：在 `/work/audition/audition-10m/` 生成 `mix.m4a`（48 kHz 双声道、600s）、`mix_decisions.json`（含 `audioStartSample` 与 `foregroundStartSample`）及解码 AAC 双频检出；**首页 `/` 此时仍为 `offline` 属正常**。
- 失败处理：检查 FFmpeg 编解码器与 `/work` 磁盘空间，不触碰生产库。

### 路径 B · 首次正式发布（单日端到端）
- 按第 4–5 节完成 `scan → import-pool --apply → plan → script → export-tts → import-tts --require-publishable → render → publish`。
- 预期：`/api/v1/now` 返回 `mode: "live"`；`curl -i -H 'Range: bytes=0-15' "http://127.0.0.1:8713/media/<D>/<R>/day.m4a"` 返回 `206 Partial Content`、16 字节、`Accept-Ranges: bytes`、`Content-Range` 与 `ETag`。
- 失败处理：预检或全日质检失败不会切换 `published_days` 指针，查看报错列表（缺曲、未批准 take、B 资产缺失或时长不符）修复后新建 `r002` 重试。

### 路径 C · 次日定时接续（`radio-worker` 自动跨日）
- 启动 `radio-worker`，观察前一日 08/09/18/20/22 节点及次日 00:00 换日。
- 预期：20:00 `validated → ready`，22:00 独立 tick `ready → published`，次日 00:00 无缝切至新日主带。
- 失败处理：若 20:00 前仍缺正式配音，渲染会被严格阻断（绝不误播预览/静音），次日 00:00 自动退回已批准的 `evergreen` 或明确显示 `offline`。

### 备份、严格回滚与安全清理
- **SQLite 热备份**（WAL 安全）：
  ```bash
  sqlite3 /volume1/radio/state/radio.sqlite3 ".backup '/volume1/radio/state/backup_$(date +%Y%m%d).sqlite3'"
  ```
- **严格回滚**（与正式发布执行等价的全日 QC）：
  ```bash
  docker compose exec radio-worker python -m server.cli rollback --date <D>
  ```
- **安全清理**（仅枚举 `YYYY-MM-DD` 正式日目录下含 `manifest.json` 的版本，自动排除 `demo_sandbox`、`evergreen`、未知目录、`.staging-*`、在播、回滚历史与 `ready`/`rendering`；默认只预览）：
  ```bash
  docker compose exec radio-worker python -m server.cli cleanup
  # 人工核对 candidates 列表后再加 --confirm 执行删除
  docker compose exec radio-worker python -m server.cli cleanup --confirm
  ```

---

## 6. Issue #2 新增配置开关、向后兼容与故障恢复（A–G）

- **默认开启的能力与安全降级**：
  - **首屏零旧草稿 SVG（A）**：生产构建默认彻底不渲染 `.stage-svg`；仅用于开发调试时通过 URL `?debugSvg=1` 开启。
  - **8 区间节奏调度（B）**：默认启用 `RhythmConfig`（全天预算硬上限 `2400s`，按未来区间保底防早间透支）；所有参数编入 `day_plans.input_hash`，老冻结版保持不可变。
  - **每日策划单（C）**：Worker 与 CLI 在填词前自动执行 `ensure_editorial_sheet`，复用 `day_plans.summary_json["editorialSheet"]`（同输入零重复计费）；策划接口异常时自动记录 `degradedReason` 并退回无故事线的核实听点模式。
  - **48 kHz 剪辑式混音与底乐（D/E）**：缺 `requestedOverlapMs` 或 `transition=clean` 一律严格按 `0` 处理；缺获准底乐时退回 `dry` 并记录 `no_approved_bed`（稿件承诺配乐在播时阻断）；`room_tone` 补时默认上限 `2000 ms`，严禁违背时段/冷却复播补时。旧 manifest 缺 `audioStartMs`/`mixWindows` 时前端自动退回单轨显示。
  - **Han960 批量配音（F）**：默认仍保留 `RADIO_TTS_PROVIDER=qwen-1.7b` 兼容；切换生产日批须显式配置 `RADIO_TTS_PROVIDER=han960-w8` 及 `RADIO_TTS_PROFILE=<主人私有路径>`（未配置或未知 provider 立即报错，不静默回退）。
- **失败恢复与原子回滚（G）**：
  - 编剧出现任何未过检槽时计划进入 `script_failed`（阻断 TTS 导出与预检），通过 `python -m server.cli retry-failed-slots --date <D> --rev <R>` 仅重跑受影响槽及下游依赖（保留已配音与已缓存健康槽）。
  - 发布回滚执行 `rollback_service_date(..., expected_current_revision=..., target_revision=...)`：先在写事务外校验目标成品与全部声线本地审批（阻断回滚到已撤销声线），再在短事务内以 CAS 原子切换指针并按成音 `manifest.events` 同步播放历史。
