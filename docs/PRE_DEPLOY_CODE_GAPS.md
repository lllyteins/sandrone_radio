# 第七频段 · NAS 真机部署前代码缺口与实施清单（PRE_DEPLOY_CODE_GAPS）

[设计入口](design/README.md) · [工程契约](ARCHITECTURE.md) · [里程碑路线图](ROADMAP.md) · [NAS 开工单](design/NAS-START.md) · [运维手册](OPERATIONS.md)

> **文档状态**：基于基线 `779e356`（代码对照 `b3c1bb1`）梳理。用于记录在**外部资源与硬件条件均已明确**的前提下，代码仓库中仍欠缺、会直接阻断真机上线或正式开播的实现项，并作为后续按序开发与 `N-02`–`N-08` 真机验收的施工单。

---

## 1. 已具备条件与硬件约束基线

| 维度 | 当前状态 | 对代码与部署的直接要求 |
| --- | --- | --- |
| **本地曲库** | 已就绪，位于 NAS `Music` 目录 | 以只读卷挂载到 `/music:ro`，通过 `library.py` 快照扫描入库与人工确认。 |
| **NAS 存储（纯机械硬盘 HDD）** | 无 SSD，全机械硬盘 | **可以继续使用 SQLite WAL**（核心红线是禁止放在 SMB/NFS 网络共享盘，而非禁止本地 HDD）。需确保 `/state` 挂载在 NAS 本地文件系统，并在代码层补齐 HDD 友好的 WAL `PRAGMA` 调优与 `N-05` 真机编码速率实测。 |
| **编剧模型（DeepSeek API）** | 已就绪 | 需先对齐 `system_v3` JSON 契约与逐句 `factIds` 落库，再切换 `DEEPSEEK_PROVIDER=deepseek`（先小批实测）。 |
| **TTS 语音合成（Colab + Drive）** | 已确定走 Colab；脚本将更新 | 等主人推送更新后重新 `git fetch` 对齐；Docker/宿主侧需明确 `tools/tts/` 运行位置，并提供 Colab CLI 与 Drive OAuth 登录入口。 |
| **B 类包装音效** | 可用 Google AI（如 Gemini / Flow 等）生成 | 生成台标（`stinger`）、无口播房间底噪、常青无日期资产后放入 NAS 独立只读卷 `/assets:ro`；代码需支持统一资产清单解析。 |
| **网易云 CLI（可选元信息）** | 等 Docker 拉起后安装并由主人登录 | 当前运行镜像不含 Node，需补充独立非 root Node sidecar（绝不挂入 `radio-web`），安装 `@music163/ncm-cli@0.1.7` 交主人登录。 |

---

## 2. 代码缺口清单（按阻断优先级排序）

### P0 · 直接阻断真实 DeepSeek / 正式混音 / 真机部署

#### GAP-01 · `E-05` DeepSeek 编剧合同与逐句事实溯源未对齐
- **关联条款**：`E-05`、`M1-05`
- **代码定位**：
  - `server/deepseek_editor.py`：`ALLOWED_SLOT_KEYS`（L24）、`ALLOWED_LINE_KEYS`（L25）、`l_idx == 1` 事实引用落库（L827）
  - `server/prompts/system_v3.txt`
  - `.env.example`（默认 `DEEPSEEK_MODEL=deepseek-flash`）
- **当前问题**：
  1. `system_v3.txt` 要求输出 `transition`、逐句 `factIds` / `pauseAfterMs`、`requestedOverlapMs`、`storyThread`、`memoryDelta` 等字段，但 `deepseek_editor.py` 的白名单仍停留在旧结构，直接开启真实 DeepSeek API 会触发字段校验拒绝。
  2. 当前落库逻辑只在 `l_idx == 1` 时写入 `line_fact_refs`，导致多句口播无法实现真正的逐句溯源。
  3. 缺少“只重试坏 slot、超长拆批、请求摘要/用量/拒绝原因持久化与费用硬上限”的完整保护。
- **改造要求**：
  - 将提示词版本、请求/响应 schema、fixture、解析器与落库统一到 v3 契约；
  - 改为逐句读取 `line.factIds` 并校验该事实 ID 属于当前 slot 且解析到合法目标事件；
  - 补双行离线回归测试（第 1 句无事实闲聊、第 2 句引用特定曲目事实，验证第 1 句 0 条引用、第 2 句精确反查）；
  - 明确 `.env.example` / `docker-compose.yml` 中的 `DEEPSEEK_MODEL` 与预算上限配置。

#### GAP-02 · `E-07` 生产混音尚未接入统一 48 kHz 交叠内核 & B 类素材口径分裂
- **关联条款**：`E-07`、`M3-01`、`M3-02`
- **代码定位**：
  - `server/production_mixer.py`（L93、L194、L896 `build_and_publish_evergreen`）
  - `server/overlap_mixer.py`
  - `server/scheduler.py`（L484 `{"stinger": "wood"}`、L546 `{"intentionalRoomTone": True}`）
- **当前问题**：
  1. `overlap_mixer.py` 的 48 kHz 交叠试听内核与 `production_mixer.py` 的正式整日渲染尚未合一：正式渲染不会按 `overlap_intro_ms` 执行口播下压前奏入歌，也不消除 `music_only` 空洞。
  2. `scheduler.py` 在 B 类事件写入 `stinger` / `intentionalRoomTone`，但预检与资产解析口径尚未统一到 `/assets` 清单，且缺少“B 类素材确已发声”的解码验证。
  3. `build_and_publish_evergreen` 仍调用 90 秒演示生成器，不满足“无日期获准常青节目或诚实 `offline`”的产品底线。
- **改造要求**：
  - 抽取统一时间线编译器与 48 kHz 双声道分块混音内核，由试听与正式渲染共同调用（流式分块，不驻留整日 PCM）；
  - 严格实现 `audioStartSample = S - O` 与 `foregroundStartSample = S` 的双时间轴、首拍人声 `O=0` 保护、平滑回升包络与 `music_only` 消空洞；
  - 统一 B 类素材 ID → `/assets` 文件路径解析与预检，并验证最终解码 AAC 中 B 类事件能量与双频交叠；
  - 移除 `build_and_publish_evergreen` 对 90 秒演示音的依赖。

#### GAP-03 · `E-06` TTS 正式审批与用途校验闭环未完成
- **关联条款**：`E-06`、`M0-04`
- **代码定位**：`server/tts_exchange.py`（L392–L399、L502–L546）、`server/db.py`、`tools/tts/`
- **当前问题**：
  1. `tts_exchange.py` 目前仍依据回包 ZIP 内 `cues.json` 的 `publishable` 布尔值选择 `take_purpose`（`production` / `preview`），未能做到“正式资格仅由本机独立审核记录决定，绝不凭输入包自证”。
  2. 缺少本机批次/单条审核与撤销 CLI 及对应状态机回归。
  3. `tools/tts/` 脚本尚未纳入可与 NAS 联动的运行形态（当前 `Dockerfile` 仅打包了 `server/` 与 `dist/`）。
- **改造要求**：
  - 导出清单绑定预期 `purpose`，导入时严格比对清单用途，禁止用 ZIP 内 `publishable` 直接提权；
  - 增加本机独立审批与撤销记录（如 `approve-tts` / `revoke-tts`），未批准 take 永不可进入正式渲染；
  - 待主人更新仓库内 Colab 脚本并 `git fetch` 后，复核 `tools/tts/` 与 `server/tts_exchange.py` 的清单、收据与校验契约。

#### GAP-04 · Docker / Compose 部署配置缺口（`/assets`、Worker 变量、Colab/NCM 工具容器）
- **关联条款**：`E-03`、`E-06`、`E-08`、`N-02`
- **代码定位**：`docker-compose.yml`、`Dockerfile`、`.env.example`
- **当前问题**：
  1. `.env.example` 定义的 `RADIO_WORKER_POOL_ID` 与 `RADIO_WORKER_INTERVAL_SEC` 未透传到 `docker-compose.yml` 的 `radio-worker.environment`。
  2. `docker-compose.yml` 缺少 `/assets:ro`（存放 Google AI 生成的台标/房间底噪/常青素材）挂载卷与对应环境变量 `RADIO_ASSETS_DIR`。
  3. 缺少供主人登录后运行 `@music163/ncm-cli@0.1.7` 的独立非 root Node sidecar（可选 profile），以及运行 `tools/tts/`（Colab CLI + Drive OAuth）的独立容器或宿主安装脚本说明。
- **改造要求**：
  - 在 `docker-compose.yml` 透传 `RADIO_WORKER_POOL_ID`、`RADIO_WORKER_INTERVAL_SEC`、`RADIO_ASSETS_DIR`，新增 `/assets:ro` 挂载；
  - 通过 Docker Compose `profiles` 增加可选的 `ncm-cli`（Node 24 + `@music163/ncm-cli@0.1.7`，独立非 root volume 保存登录态，不接触 `radio-web`）与 `tts-runner`（含 `tools/tts/`、`google-colab-cli==0.8.1` 与独立凭证目录），方便容器拉起后直接发登录链接给主人授权。

---

### P1 · 阻断常驻自动调度（开启 `radio-worker` 前必须完成）

#### GAP-05 · `E-03` / `E-04` / `E-08` Worker 尚未切换新曲库快照、严格容量与检查点拆分
- **关联条款**：`E-03`、`E-04`、`E-08`、`M0-05`、`M1-02`、`M2-01`、`M3-03`
- **代码定位**：`server/worker.py`（L24、L170 及阶段流转）、`server/jobs.py`
- **当前问题**：
  1. `worker.py` 仍调用旧式 `scan_music_library` 而非 `library.py` 快照扫描，可能绕过空挂载保护与五维审批状态。
  2. `worker_tick` 调用 `generate_day_plan` 时未传 `strict_capacity=True`，与手动 CLI 准入不一致。
  3. 写稿（`draft → scripted`）与导出 TTS 包合并在同一步进入，写稿成功而导出失败时无法断点补导。
  4. 长任务（扫描、编剧、24h 渲染）缺少后台周期续租（heartbeat）以及失租后禁止写入业务行/改名/删 staging 的全路径围栏。
- **改造要求**：
  - 切换 `worker.py` 消费 `library.py` 活动快照与获准曲池，开启 `strict_capacity=True`；
  - 拆分 `draft → scripted` 与 `scripted → awaiting_voice` 两个独立检查点；
  - 为长任务补齐独立续租与失租阻断回归测试（两位执行者交接、重启只补导、严格容量一致）。

#### GAP-06 · 纯机械硬盘（HDD）上的 SQLite WAL 调优
- **关联条款**：`E-02`、`N-02`
- **代码定位**：`server/db.py`（L377–L379）
- **当前问题**：
  - 当前 `connect_db` 仅设置了 `journal_mode=WAL`、`busy_timeout=5000`、`foreign_keys=ON`，未显式设置 `synchronous=NORMAL`（WAL 默认 `FULL` 在机械硬盘上每次提交都会额外 `fsync`，增加随机寻道延迟）。
- **改造要求**：
  - 在 `server/db.py` 中增加 `PRAGMA synchronous=NORMAL;`、将 `busy_timeout` 调整为 `10000`（并可按需设置 `PRAGMA temp_store=MEMORY;`），同时保留本地卷检测提示（绝不放在 SMB/NFS）。
  - 在 `N-05` 真机实测 HDD 上 24h 流式编码速度与 I/O 占用，若速度低于 `12×` 则通过提前 `worker` 渲染时间窗解决，无需替换 SQLite。

---

### P2 · 边缘场景与运维易用性补齐

#### GAP-07 · `E-09` 今日无主带或仅常青时的昨日回听独立解析
- **关联条款**：`P-02`、`E-09`、`M0-06`
- **代码定位**：`server/app.py`、`src/LiveRadioApp.tsx`
- **当前问题**：
  - 当今天处于 `offline` 或 `evergreen` 时，已钉住昨日 `day/rev` 进行回听的客户端请求 `/api/v1/schedule` 与 `/api/v1/cues` 仍过度依赖当前发布日状态，需支持按用户钉住的合法历史日版独立解析（已过期则返回明确到期提示）。

#### GAP-08 · `E-04` / `E-05` 重排影响预览 CLI 封装与跨段记忆依赖图重验
- **关联条款**：`P-04`、`E-04`、`E-05`、`M2-03`
- **代码定位**：`server/cli.py`、`server/scheduler.py`、`server/deepseek_editor.py`
- **当前问题**：
  - `preview_r002_impact` 已在 `scheduler.py` 实现并通过单测，但尚未封装为 `server.cli` 子命令；
  - 换曲或删改前序事件时，对后续跨段回收故事（`storyThread`）的依赖图重验待补齐。

---

## 3. 容器拉起后需要主人亲自完成的授权与交接项

等上述 Docker 配置就绪并在 NAS 拉起容器后，需要主人交互式完成以下 4 项（均不在仓库保存任何凭据）：

1. **DeepSeek API Key**：写入 NAS 本地 `./secrets/deepseek_api_key`（权限 `0600`），仅只读挂载给 `radio-worker`。
2. **Google Colab CLI 登录**：在 `tts-runner` 容器/宿主执行 `colab` 登录，获取 OAuth 链接交给主人浏览器完成授权。
3. **Google Drive OAuth 登录**：配置 `drive.file` 最小权限 OAuth（`RADIO_DRIVE_CREDENTIALS`，权限 `0600`，仅留 NAS 侧，绝不上 GPU）。
4. **网易云 CLI 登录（可选）**：在独立 `ncm-cli` sidecar 中执行 `ncm-cli login`，由主人完成扫码/账号登录与歌单 ID 配置。

---

## 4. 建议实施顺序

1. **Wave 1（立即执行，解锁 DeepSeek + NAS 冷启）**：`GAP-01`（`E-05` 编剧合同与逐句溯源）+ `GAP-06`（HDD SQLite WAL 调优）+ `GAP-04`（Compose `/assets:ro`、Worker 变量与可选 `ncm-cli`/`tts-runner` sidecar）。
2. **Wave 2（同步等待主人更新 Colab 脚本后 `git fetch`）**：`GAP-02`（`M3` 统一 48 kHz 生产混音、B 类素材校验与移除常青 90s 演示音）+ `GAP-03`（`E-06` TTS 本机独立审批与脚本契约对齐）。
3. **Wave 3（常驻接管前）**：`GAP-05`（Worker 新快照、严格容量、写稿/导出检查点与全程续租）+ `GAP-07` / `GAP-08`，随后按 [`docs/design/NAS-START.md`](design/NAS-START.md) 逐关完成 `N-02`–`N-08` 实机放行。
