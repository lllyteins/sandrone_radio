# NAS 真机部署、无人值守云端 TTS 与全量踩坑复盘（脱敏版）

[总设计入口](design/README.md) · [Colab TTS 手册](COLAB.md) · [日常运维手册](OPERATIONS.md) · [测试矩阵](TEST_MATRIX.md)

> 本文档记录 **Sandrone Radio（CH 0713）** 在群晖 NAS + DeepSeek + Colab T4（Han960 W8）实机落地的完整执行方案与全部真实踩坑复盘。所有个人账号、密钥、OAuth 令牌、内网 IP 与私有路径均已脱敏为占位符。

---

## 1. 整体拓扑与职责边界

```mermaid
flowchart LR
  subgraph NAS["群晖 NAS (<NAS_DEPLOY_ROOT>)"]
    WEB["radio-web (:8713)<br/>仅挂 /state + /broadcast:ro"]
    WORKER["radio-worker<br/>挂 /music:ro + /state + /broadcast<br/>编排 · DeepSeek · 48kHz 混音 · 发布"]
    TTS["tts-runner<br/>共享代理容器网络<br/>colab CLI + rclone 只读刷新令牌"]
    SECRETS["secrets/ (0600, 仅宿主机)<br/>deepseek_api_key · rclone_drive_ro.conf"]
  end

  subgraph CLOUD["云端按需计算（零常驻）"]
    DS["DeepSeek API<br/>(Editorial v4 编剧)"]
    GDRIVE["Google Drive<br/>(Han960-W8 权重归档, 不落 NAS)"]
    T4["Colab T4 (一次性会话)<br/>云端直拉权重 → 合成 → 仅回传 ~3MB WAV"]
  end

  SECRETS -.->|":ro 只读挂载"| WORKER
  SECRETS -.->|":ro 只读挂载"| TTS
  WORKER --> DS
  TTS -->|"仅传 1h 只读 Bearer Token + JSONL"| T4
  GDRIVE -->|"云端内网直拉 + SHA256 核验"| T4
  T4 -->|"回传 result.zip (~3MB)"| TTS
  TTS -->|"本地审批写入 voice_cache"| WORKER
  WORKER -->|"原子发布 day.m4a + manifest"| WEB
```

### 核心安全与存储约定

| 资产 / 凭证 | 存放位置 | 权限与隔离红线 |
| :--- | :--- | :--- |
| DeepSeek API Key | `<NAS_DEPLOY_ROOT>/secrets/deepseek_api_key` | `0600`，通过 `docker-compose.override.yml` 以 `:ro` 挂载，绝不入库 |
| 只读 Google Drive 刷新凭证 | `<NAS_DEPLOY_ROOT>/secrets/rclone_drive_ro.conf` | `0600`，限定 `scope = drive.readonly`，**永不上传至 Colab**；每次任务前在 NAS 临时目录刷新并仅下发 1 小时只读 `access_token` |
| Colab CLI OAuth 凭证 | `<NAS_DEPLOY_ROOT>/tts-home/` | `0700`，使用 `keyrings.alt.file.PlaintextKeyring` 持久化，仅 `tts-runner` 可见 |
| Han960 W8 权重包（~975 MB） | Google Drive `MyDrive/CH0713/Han960-W8/` | **不下载到 NAS 本地**，由 Colab T4 云端流式直拉并校验双 SHA-256（归档 SHA + 内部 `han.safetensors` SHA） |
| 私有曲库（FLAC/MP3） | `<NAS_MUSIC_DIR>` | 仅 `radio-worker` 以 `/music:ro` 只读挂载，`radio-web` 不可见 |

---

## 2. 端到端实机执行方案（Standard Runbook）

### 2.1 代码同步与镜像构建（Synology 无 `git` 兼容方案）

群晖默认 SSH 环境通常缺少 `git`，且 `rsync` daemon 路径受限。推荐用 `tar | ssh` 流式同步纯净源码（保留 NAS 本地的 `.env`、`docker-compose.override.yml`、`secrets/`）：

```bash
COPYFILE_DISABLE=1 tar --exclude='.git' --exclude='node_modules' --exclude='.venv' \
  --exclude='dist' --exclude='runtime' --exclude='.env' \
  --exclude='docker-compose.override.yml' --exclude='secrets' \
  -czf - . | ssh <NAS_USER>@<NAS_HOST> 'tar -xzf - -C <NAS_DEPLOY_ROOT>/repo'

ssh <NAS_USER>@<NAS_HOST> 'cd <NAS_DEPLOY_ROOT>/repo && \
  export PATH=/usr/local/bin:/usr/bin:/bin:$PATH && \
  docker compose build radio-web radio-worker && \
  docker compose --profile tts build tts-runner && \
  docker compose up -d radio-web && \
  docker compose --profile tts up -d tts-runner'
```

### 2.2 NAS 本地 `docker-compose.override.yml` 参考（不入库）

```yaml
services:
  radio-web:
    environment:
      DEEPSEEK_API_KEY_FILE: /run/secrets/deepseek_api_key
    volumes:
      - <NAS_DEPLOY_ROOT>/secrets/deepseek_api_key:/run/secrets/deepseek_api_key:ro
  radio-worker:
    environment:
      DEEPSEEK_API_KEY_FILE: /run/secrets/deepseek_api_key
    volumes:
      - <NAS_DEPLOY_ROOT>/secrets/deepseek_api_key:/run/secrets/deepseek_api_key:ro
  tts-runner:
    network_mode: "container:<PROXY_CONTAINER_NAME>"
    environment:
      HTTP_PROXY: http://127.0.0.1:7890
      HTTPS_PROXY: http://127.0.0.1:7890
      NO_PROXY: localhost,127.0.0.1
      RADIO_DRIVE_RCLONE_CONF: /run/secrets/rclone_drive_ro.conf
      RADIO_DRIVE_RCLONE_REMOTE: gdrive-ro
    volumes:
      - <NAS_DEPLOY_ROOT>/secrets/rclone_drive_ro.conf:/run/secrets/rclone_drive_ro.conf:ro
```

### 2.3 一次性配置只读 Drive 凭证（彻底告别手动 `colab drivemount`）

仅需在首次部署时由主人完成**一次**浏览器只读 OAuth 授权，后续每日无人值守批处理均零弹窗：

```bash
# 1. 在具备浏览器的主机（或通过 SSH 端口转发 53682）生成最小权限只读令牌：
rclone authorize "drive" \
  "eyJzY29wZSI6ImRyaXZlLnJlYWRvbmx5In0"   # {"scope":"drive.readonly"}

# 2. 将输出的 token JSON 写入 NAS 私有目录（0600，绝不入库）：
cat > <NAS_DEPLOY_ROOT>/secrets/rclone_drive_ro.conf << 'EOF'
[gdrive-ro]
type = drive
scope = drive.readonly
token = <PASTE_RCLONE_TOKEN_JSON>
EOF
chmod 600 <NAS_DEPLOY_ROOT>/secrets/rclone_drive_ro.conf

# 3. 零载荷自检（验证只读刷新 + 解析云端权重元数据，0 MB 下载）：
docker exec sandrone-radio-tts-runner python3 -c "
from tools.tts.han960 import drive_token as dt
tok, src = dt.mint_short_lived_drive_token()
meta = dt.resolve_drive_file(tok, drive_path='CH0713/Han960-W8/Han960-<short_sha>.zip')
print('OK:', src, meta)
"
```

### 2.4 单日 / 试听生产流水线（全链命令）

1. **曲库安全窗口与专用床轨**：
   - 人声曲目强制标记 `is_vocal=1, intro_safe_ms=0, safe_outro_ms=0, safety_reviewed=1`（确保 0 次压人声）。
   - 纯器乐曲目核验后设置 `intro_safe_ms` / `safe_outro_ms`（如 `5500 ms` / `5000 ms`）。
   - 准备独立于当日曲库的纯器乐循环床轨 WAV（48 kHz 立体声），通过 `register_music_bed(...)` 注册到 `music_beds` 表（`approved=1, is_vocal=0`）。
2. **排曲 + Editorial v4 编剧**：在 `radio-worker` 执行 `ensure_editorial_sheet` + `generate_scripts_for_day_plan`（`deepseek-chat`），生成通过校验且 `degraded=0` 的日播计划（`status='scripted'`）。
3. **无交互云端 Han960 T4 合成**：
   - 通过 `tools/tts/private_batch.py`（`provider=han960-w8`、`mode="drive"`）执行 `stage` → `submit --allow-cloud` → `collect` → `approve`。
   - `submit.py` 在 `finally` 中必执行 `colab stop -s <session>` 并通过 `colab status` 确认 `No active sessions`。
4. **48 kHz 混音渲染 + 声学质检 + 原子发布**：
   - 必须在 **`radio-worker`**（挂载 `/music:ro`）中运行 `preflight_production_plan` 与 `render_plan_streaming_m4a`（输出 `day.m4a`、`manifest.json`、`cues.json`、`checksums.json`）。
   - 运行 `detect_unexpected_silences` 与 H2 指标审计（`duration(V ∩ union(M)) / duration(V)`、人声 0 叠音、真峰值 `<= -1.0 dBTP`）。
   - 通过 `publish_revision(...)` 原子切换 `published_days`（自动把上一版本归档至 `published_history`，支持秒级回滚）。

---

## 3. 真实踩坑全记录与根因修复

| # | 踩坑现象 | 根因分析 | 已落地的修复 / 避坑方案 |
| :--- | :--- | :--- | :--- |
| **1** | 群晖 SSH 同步报 `git: command not found`、`rsync` exit 3 | Synology 默认非交互 SSH PATH 无 git，且 rsync 模块权限受限 | 改用 `COPYFILE_DISABLE=1 tar --exclude=... \| ssh ... tar -xzf -`，同步时排除 `.env` / `docker-compose.override.yml` / `secrets` |
| **2** | `tts-runner` 内 `colab` 登录或连 Google API 超时 | NAS 直连无法访问 Google 端点 | 通过 `docker-compose.override.yml` 令 `tts-runner` 复用代理容器网络（`network_mode: "container:<PROXY>"`）并注入 `HTTP_PROXY`/`HTTPS_PROXY=http://127.0.0.1:7890` |
| **3** | 每次新开 Colab T4 执行 `colab drivemount` 都弹浏览器授权，且超 120s 报 `HTTP 400 / ValueError: mount failed` | `colab drivemount` 绑定单台临时 GPU VM 的 ephemeral 凭证，无法跨 VM 复用，天然不适合定时无人值守 | 新增 **方案一（`tools/tts/han960/drive_token.py` + `submit.py --drive-path`）**：NAS 存只读 `rclone` 刷新凭证，每次仅下发 1 小时只读 Bearer token 给 T4 直拉 Drive API v3，并在 `finally` 中立即销毁临时令牌 |
| **4** | `docker compose up -d --build radio-web` 后 `radio-worker` 报 `ImportError` | `radio-web` 与 `radio-worker` 在 Compose 中为独立镜像 tag，只 build web 不会刷新 worker 镜像 | 发布时统一执行 `docker compose build radio-web radio-worker` |
| **5** | 在 `radio-web` 中跑 `preflight` 报 `Track file missing on disk` | 按安全隔离设计，仅 `radio-worker` 挂载 `/music:ro`，`radio-web` 故意不挂载私有曲库 | 所有 `preflight` 与 `render_plan_streaming_m4a` 均通过 `docker compose run --rm -T radio-worker ...` 执行 |
| **6** | 32.75 分钟混音在 NAS 上耗时 444s（~7.4 分钟） | `requirements.txt` 未包含 `numpy`，`production_mixer.py` 回退到纯 Python stdlib `array('f')` 逐样本累加 | 将 `numpy>=2.0.0,<3.0.0` 加入 `requirements.txt`（`runtime` 镜像直接走 C 向量化快路径，内存仍保持 ~100 MiB 稳态） |
| **7** | 单遍动态 `loudnorm=I=-16:TP=-1.2:LRA=11` 后，实测 `true_peak` 偶发 `+0.69 dBTP` | 单遍流式动态 `loudnorm` + AAC-LC 有损编码会引入瞬态样本间过冲 | 滤镜链升级为 `loudnorm=I=-16:TP=-1.5:LRA=11,alimiter=limit=-1.8dB:attack=5:release=50:level=disabled,aresample=48000`，强制真峰值锁在 `-1.0 dBTP` 以内 |
| **8** | 短时试听（`allow_short_test=True`）编译后报 `short by 44.20s; no_room_tone_asset` | 真实 TTS 语音落盘并叠加 `intro/outro` 压歌后，真实编译时长短于排曲阶段估算值，触发 E2 严格时长守卫 | 24 小时正式日播依靠同池合规曲目配平（`room_tone <= 2s`）；短时定制试听在语音落盘后先以 `compile_timeline_clips` 校准 `total_duration_samples_48k` 再渲染 |
| **9** | 机械硬盘 NAS 无 SSD 时的 SQLite 性能与安全担心 | SQLite WAL 严禁放在 SMB/NFS 网络盘，但群晖本地 ext4/btrfs 机械硬盘单机低并发完全可承载，且本架构将音频渲染流式写入 `/work` 并原子落盘 `/broadcast`，数据库只在低频元数据/状态机写入 | `/state/radio.sqlite3` 放本地卷（非 SMB/NFS），开启 WAL + `synchronous=NORMAL` + `busy_timeout`，实机 33 分钟渲染与并发 HTTP 播放零锁表 |
| **10** | Playwright 验证线上主页时 `wait_until="networkidle"` 超时 | 实时电台页会持续预缓冲音频并轮询 `/api/v1/now`，网络不会完全空闲 | 真机页面校验使用 `wait_until="domcontentloaded"` 配合短等待，再检查 `.stage-svg` 命中数为 `0`、`<link rel="preload">` 生效及控制台 `0` 报错 |
| **11** | `colab exec` 参数报错 `Got unexpected extra argument(s)` | `google-colab-cli 0.8.1` 的 `colab exec` 不接受位置代码字符串，必须传 `-f <script_path>` | 统一使用 `colab exec -s <session> -f <local_script.py> --timeout 600`（`submit.py` 已内置） |
| **12** | `docker compose --profile tts build tts-runner` 卡在 `deb.debian.org` 拉取 `rclone` 索引 | Docker build 阶段不共享代理容器的 `127.0.0.1:7890` 回环代理，国内直连 Debian 官方源易超时 | `Dockerfile` 的 `tts-runner` 阶段新增可选构建参数 `ARG APT_MIRROR=""` 与 `ARG PIP_INDEX_URL=""`（默认走上游官方源）；国内 NAS 构建时传入 `--build-arg APT_MIRROR=mirrors.tuna.tsinghua.edu.cn` 即可秒级完成 |
| **13** | 线上 `r002-aud30` 真机实测性能基线（2026-12-31） | 供后续容量估算参考 | Han960 W8 T4：`setup 38.19s + AR 8.86s + decode 3.95s + write 0.27s = 51.27s` 产出 `63.2s` 有效音频（13 条 WAV，回传 `2.9 MB`）；混音总长 `32:45`（`39.8 MB` M4A），口播有乐覆盖率 `67.03%`，人声叠音 `0` 次 |

---

## 4. 故障排查速查

- **检查是否有遗留 Colab GPU 会话**（防配额泄漏）：
  ```bash
  docker exec sandrone-radio-tts-runner colab status
  # 预期输出：[colab] No active sessions.
  ```
- **一键回滚到上一已发布版本**（无需重渲）：
  ```bash
  docker compose run --rm -T radio-worker python -m server.cli rollback --date <YYYY-MM-DD>
  ```
- **确认线上健康与 HTTP Range 分段流媒体**：
  ```bash
  curl -fsS http://127.0.0.1:8713/readyz
  curl -fsSI -H "Range: bytes=0-1023" http://127.0.0.1:8713/media/<YYYY-MM-DD>/<REV>/day.m4a
  ```
