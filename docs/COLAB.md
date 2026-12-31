# Colab 离线批量 TTS 与 Google Drive 交接手册（COLAB）

[设计入口](design/README.md) · [工程契约 (E-06)](ARCHITECTURE.md#e-06--tts云端交换与本地审批) · [NAS 验收 (N-04)](design/NAS-START.md#n-04--编排审稿试音和资源释放) · [测试矩阵](TEST_MATRIX.md)

> **状态标注**：
> - 【已写原型，离线测试 8/8 通过】[`tools/tts/tts_batch.py`](../tools/tts/tts_batch.py)、[`tools/tts/run_colab.py`](../tools/tts/run_colab.py)、[`tools/tts/drive_put.py`](../tools/tts/drive_put.py)、[`tools/tts/nas_batch.py`](../tools/tts/nas_batch.py)、[`tools/tts/test_pipeline.py`](../tools/tts/test_pipeline.py)。
> - 【仅限预览测试音色】当前脚本固定使用 Qwen 官方预置日语合成参考 `Ono_Anna`（`SHA256: cb0d3243da20d449b0f56162d16d483913243049c94502b92da9346fcf641451`），所有回包强制 `publishable=false`，**不可仅修改布尔值上线生产**。
> - 【待真机授权联调】NAS 端 `google-colab-cli==0.8.1` OAuth、Drive API `drive.file` 实传与断线续传、宿主独立超时清理器。

---

## 1. 安全与配额边界

- 一个服务日、一个 revision、一次 `runId`、同一时间只开**单张 T4**（`.single-gpu.lock` 互斥锁保护）。
- **零长期令牌上 GPU**：Drive OAuth 凭证（`RADIO_DRIVE_CREDENTIALS`，权限 `0600`，建议 `drive.file` 范围）仅保留在 NAS 侧；NAS 预先为每包和最终 `_SUCCESS.json` 生成独立可续传 `PUT` 会话 URI，临时传入 GPU `task.json`，不写入 `expected.json` 或任何日志。
- `finally` 必须执行 `colab stop -s <本次唯一名>`（禁止 `stop --all`），并辅以宿主独立超时检查以防 NAS 进程被强杀。
- 消费级 Colab 不保证 SLA；无卡或超预算时延期或降级，禁止保活、多开或自动升卡。

---

## 2. T4 实测吞吐与推荐分批策略（2026-12-29 基准）

基于单卡 T4（PyTorch 2.14.1+cu130、FP16、SDPA、x-vector only、Qwen3-TTS-12Hz-1.7B-Base）：
- 短句（4 句循环）：`batch=8` 约 `2.96×`、`batch=16` 约 `5.90×`、`batch=64` 约 `17.7–18.25×`（峰值预留 13.7 GiB 触发 85% 保护停止加压）。
- 长句阶梯：25 字 `batch=16` 约 `5.31×`；42 字 `batch=8` 约 `2.90×`；76 字 `batch=4/8` 约 `1.60× / 3.12×`。
- **保守采用策略**：先以 `batch=8` 起步；稳定后 ≤25 字可开 `16`，26–45 字 `8`，46–76 字 `4–8`，>76 字先语义拆句；OOM 自动对半拆批；每包上限 100 条 ≠ `batch=100`。

---

## 3. 离线运行与提交/取回命令

### 离线契约验证（零凭证、零 GPU）
```bash
PYTHONPATH="$PWD" RADIO_SERVER_ROOT="$PWD" .venv/bin/python tools/tts/test_pipeline.py
PYTHONPATH="$PWD" .venv/bin/python tools/tts/test_private_batch.py
PYTHONPATH="$PWD" .venv/bin/python tools/tts/private_batch.py --help
# 若有本地实测归档，可附加 RADIO_LAB_ZIP=/path/to/lab.zip
```
> 离线验证需在 `.venv` 中安装 `numpy`、`scipy`、`soundfile`（用于 32 kHz → 24 kHz 参考音重采样单测）。

### 路径 A · Stock Lab 预览入口（`nas_batch.py`）
```bash
# 1. 在隔离库导出本次预览包（切勿通配历史包）
python -m server.cli export-tts --date <D> --rev <R> \
  --voice-version ch0713-ono-anna-test-v1 --reference-id <REF_SHA> --purpose preview

# 2. 单卡提交（自动释放会话）
python tools/tts/nas_batch.py submit /exchange/runs \
  --ref /path/to/test-reference-ja.wav --batch 8 \
  --packs /exchange/outgoing/<JOB_ID_1> /exchange/outgoing/<JOB_ID_2>

# 3. 独立幂等取回与校验（产出 verified-preview/，绝不自动发布）
python tools/tts/nas_batch.py receive /exchange/runs/<RUN_ID>
```

---

## 4. 私有参考语音批处理与本机独立审批（`private_batch.py` · 将来在主人端执行）

- 旧 `nas_batch.py` 入口只认原合成测试参考并产出 `preview`。私有参考路径由 [`tools/tts/private_batch.py`](../tools/tts/private_batch.py) 承担：云端回包始终为 `publishable=false`，**不调用旧 `import-tts`，不修改回包布尔值，也不直接调用 `render`/`publish`**；只有主人本机核对并执行 `approve` 后才写入 `voice_takes` / `tts_reviews` / `tts_review_wavs` 并将日版推进至 `validated`。
- 私有配置文件存放在仓库以外的主人私有目录（目录 `0700`、文件 `0600`），模板默认关闭且**不是有效授权**。源 WAV 须为 3–12 秒、单声道 PCM16、24 或 32 kHz（上传前自动剥除附加元数据并另算传输摘要；32 kHz 在模型加载前一次性重采样至 24 kHz）：

```json
{
  "voiceVersion": "private-owner-v1",
  "wav": "/private/voice/reference.wav",
  "referenceId": "REPLACE_WITH_LOCAL_SHA256",
  "rightsId": "REPLACE_WITH_OWNER_RECORD",
  "validThrough": "2000-01-01",
  "enabled": false,
  "allowColab": false
}
```

- **逐步执行（禁止整段串成自动批准脚本）**：
  ```bash
  tts() { PYTHONPATH="$PWD" python tools/tts/private_batch.py "$@"; }

  # 1. 导出生产任务包并锁定活跃 run（无待合成行时直接跳过 GPU）
  tts stage --profile "$PROFILE" --date "$D" --rev "$R" --batch 4

  # 2. 明确开启云处理并提交单卡 T4（不发送本地路径、rightsId 或长期 OAuth）
  tts submit --profile "$PROFILE" --run "$RUN" --allow-cloud

  # 3. 确认会话释放后独立收件，产出 verified-candidate/ 与 review SHA（不写 DB）
  tts collect --profile "$PROFILE" --run "$RUN"

  # 4. 人工逐包听审通过后，由受限本机身份提交核对后的 review SHA 授予审批
  tts approve --profile "$PROFILE" --run "$RUN" --reviewer "$REVIEWER" --review-sha "$REVIEW_SHA"
  ```
- **失败处理、遗留会话清理与撤销**：
  - 同一 `exchange/runs` 单卡互斥；`expected.json` 已存在时拒绝重复提交；下载中断只重跑 `collect`；新建替代 run 须在 `stage` 加 `--replace-run "$OLD_RUN"`，旧结果自动失效。
  - 宿主异常退出后，独立巡检器可用一次性命令 `tts expire --run "$RUN"` 仅停止超过 95 分钟的同名遗留会话（严禁 `stop --all`）。
  - 审批撤销统一经 [`revoke_tts_review`](../server/tts_exchange.py) 写入 `tts_review_revocations`，将对应 `voice_takes` 与 `plan_lines` 置为不可播并将未发布日版退回 `awaiting_voice`。

---

## 5. Han960 W8 单卡 T4 原生接入与完整日批运行手册（Issue #2 F）

> **状态标注**：
> - 【离线通过】[`tools/tts/han960_adapter.py`](../tools/tts/han960_adapter.py)、[`tools/tts/private_batch.py`](../tools/tts/private_batch.py)（`provider=han960-w8`）、[`server/worker.py`](../server/worker.py)（`RADIO_TTS_PROVIDER=han960-w8`）及 [`tests_py/test_issue2_f_han960_batch.py`](../tests_py/test_issue2_f_han960_batch.py) 已离线全通（101 行多语去重 → 100 唯一任务 → `job.verify` → 本地审批 → `preflight` + 全量负例）。
> - 【私有环境待获准复验】单卡 T4 真实多语混合小批及完整日批需获主人明确批准后在 NAS `tts-runner` 中执行，本文档所有命令不自动消耗云端 GPU 配额。

### 5.1 私有 Profile 模板（二选一互斥模式）

存放于仓库外主人目录（目录 `0700`、文件 `0600`）。**必须二选一**：稳定日批使用 `archivePath + archiveSha256`（可选 `baseWeightsPath`），首次重建才使用 `wav`（`--ref`）；**禁止同时填写两者**。`weightsSha256` 是内部 `han.safetensors` 的 SHA-256（验模型身份），`archiveSha256` 是打包归档 ZIP 的 SHA-256（验传输完整性），两者严格区分。

```json
{
  "provider": "han960-w8",
  "voiceVersion": "private-han960-v1",
  "referenceId": "REPLACE_WITH_64_HEX_REF_SHA256",
  "weightsSha256": "REPLACE_WITH_64_HEX_HAN_SAFETENSORS_SHA256",
  "archivePath": "/private/han960/Han960-pack.zip",
  "archiveSha256": "REPLACE_WITH_64_HEX_ARCHIVE_SHA256",
  "baseWeightsPath": "/private/han960/model.safetensors",
  "tokenizerMapVersion": "han960-vocab-16200-v1",
  "inferenceVersion": "han960-t4-fp16-scaled-v1",
  "rightsId": "REPLACE_WITH_OWNER_RIGHTS_RECORD",
  "validThrough": "2027-12-31",
  "enabled": false,
  "allowColab": false
}
```

### 5.2 从真实 Worker 到预检的端到端运行命令（仓库根目录执行）

```bash
tts() { PYTHONPATH="$PWD" .venv/bin/python tools/tts/private_batch.py "$@"; }

# 0. 可选：由 Worker 在排曲与编剧完成后直接按 Han960 路径 stage（不会先导旧 1.7B 包）
RADIO_TTS_PROVIDER=han960-w8 RADIO_TTS_PROFILE="$PROFILE" \
  .venv/bin/python -m server.cli worker-tick --date "$D" --rev "$R"

# 1. Dry-run / Stage：合并当日缺失句、按 (scriptHash + 语种 + 分句 + 权重 + t4.json) 查本地已批缓存、
#    同日去重并输出 UTF-8 无 BOM 的 {id,lang,text} JSONL（>1024 行自动切块）；100% 命中时返回零任务并跳过 GPU。
RUN="$(tts stage --profile "$PROFILE" --date "$D" --rev "$R")"
echo "staged run: $RUN"
# 输出：exchange/runs/<RUN>/pending.json + chunk-001.jsonl（不含本地路径与 rightsId）
# 重复调用：若已有活跃 run 会拒绝重开；如需放弃旧 run 须显式 --replace-run "$OLD_RUN"

# 2. 受控提交（仅私有授权环境；需同时满足 profile.allowColab=true 且显式 --allow-cloud）：
#    内部以互斥参数调用 tools/tts/han960/submit.py，单卡互斥锁保护，finally 释放具名 T4 会话。
tts submit --profile "$PROFILE" --run "$RUN" --allow-cloud
# 独立底层验证语法对照（不用于直接写库）：
#   python tools/tts/han960/submit.py "$ROWS" "$DEST" --archive "$PACK" --sha256 "$PACK_SHA" --base "$PUBLIC_BASE"
#   或 python tools/tts/han960/submit.py "$ROWS" "$DEST" --ref "$APPROVED_REFERENCE"
#   python tools/tts/han960/job.py "$DEST/result.zip" "$ROWS"

# 3. 异常重启对账（先对账再决定是否收件或清理会话，绝不因重试盲开第二张卡）
tts reconcile --run "$RUN"

# 4. 独立幂等收件：暂存 .part → 调用 tools/tts/han960/job.verify（独立校验 base REV、weightsSha256、
#    publishable=false、24k 单声道 PCM16、1920 帧对齐）→ 重组子句 WAV → 输出 verified-candidate/ 与 REVIEW_SHA。
#    此步不写 voice_takes、不改 publishable。
tts collect --profile "$PROFILE" --run "$RUN"

# 5. 人工试听 verified-candidate/assembled/*.wav 确认音色、外文原名与切句后，提交核对后的 REVIEW_SHA 本地批准：
#    原子写入 production cache、voice_takes、tts_review_wavs、tts_reviews，回填全部 plan_lines 至 validated（不发布）。
tts approve --profile "$PROFILE" --run "$RUN" --reviewer "$REVIEWER" --review-sha "$REVIEW_SHA"

# 6. 正式混音预检（只读）：确认脚本、音频、本地审批全部通过后，再按需进入渲染与发布审批。
.venv/bin/python -m server.cli preflight --date "$D" --rev "$R"
```

### 5.3 T4 实测基线与数值修正说明

- **T4 日批实测（256 句独立合成稿）**：成音 `2,386.16 s`（39 分 46 秒），脚本全流程耗时 `78.85 s`（启动/校验/加载/捕图 `11.35 s` + 主干 `37.82 s` + 声码器 `27.72 s` + 写盘 `1.96 s`），显存峰值 `6.31 GiB`；默认配置读取自 [`tools/tts/han960/t4.json`](../tools/tts/han960/t4.json)（主干 `64 → 16`，声码器 `chosen_decode=[4, 1000]`）。注：`audio_s / total_s` 仅代表引擎吞吐，不等同含排卡/上传/下载/释放的端到端 Colab 配额耗时。
- **T4 FP16 数值修正**：保留在 [`tools/tts/han960/render.py`](../tools/tts/han960/render.py) 运行时副本内（残差预测器索引 2 层缩放，不改写权重包）。
- **无交互与会话释放红线**：`submit.py` 按 12 MiB 分块传输，绝不依赖无人值守 `drive.mount()`；若 `colab stop` 失败，保留 `session.txt` 并置 `state=cleanup_required`，`reconcile` 返回 `cleanup_session_first` 阻断后续收件与新卡申请，直至确认释放。
- **独立工具容器验收**：通过 `docker compose --profile tts build tts-runner` 构建独立 `tts-runner` 目标（预装 `google-colab-cli==0.8.1`、`rclone`、`keyrings.alt`、`google-auth`、`numpy`/`scipy`/`soundfile`），先无登录验 `colab --help` 与 `private_batch.py --help`，再单独完成 OAuth 授权。

### 5.4 方案一：权重纯留云端 + NAS 只读令牌无人值守拉取（`mode = "drive"`）

当主人希望 **NAS 本地完全不存放 975 MB 模型归档、且每日定时批处理无需人工点击 `colab drivemount` 弹窗** 时，可使用 `tools/tts/han960/drive_token.py` 与 `submit.py --drive-path` / `--drive-file-id`（`han960_adapter.py` 中对应 `mode="drive"`）：

1. **最小权限与零长期令牌上云**：
   - NAS 侧仅存放一条 `scope = drive.readonly` 的只读 OAuth 刷新配置（`secrets/rclone_drive_ro.conf`，权限 `0600`，以 `:ro` 只读挂载进 `tts-runner` 的 `/run/secrets/rclone_drive_ro.conf`，绝不入库）。
   - 每次提交前，NAS 侧将只读配置复制到 `0700` 临时目录刷新并仅提取**短期（约 60 分钟）`access_token`**，通过 Drive API v3 解析目标 `file_id`（0 MB 载荷下载），**长效 `refresh_token` 永不离开 NAS**。
   - 仅将短期 Bearer token 写入临时 `/content/.drive_pull.json`（`0600`），Colab T4 经 Google 云端内网流式拉取 `voice.zip` 并实时核验 `SHA-256 == archiveSha256`，随后在 `finally` 中**立即删除 `.drive_pull.json`**，再启动 `worker.py`。
2. **私有 Profile 模板（与 `archivePath` / `wav` 三选一互斥）**：
   ```json
   {
     "provider": "han960-w8",
     "voiceVersion": "private-han960-v1",
     "referenceId": "REPLACE_WITH_64_HEX_REF_SHA256",
     "weightsSha256": "REPLACE_WITH_64_HEX_HAN_SAFETENSORS_SHA256",
     "drivePath": "CH0713/Han960-W8/Han960-<short_sha>.zip",
     "archiveSha256": "REPLACE_WITH_64_HEX_ARCHIVE_SHA256",
     "rightsId": "REPLACE_WITH_OWNER_RIGHTS_RECORD",
     "validThrough": "2027-12-31",
     "enabled": true,
     "allowColab": true
   }
   ```
3. **底层验证命令**：
   ```bash
   python tools/tts/han960/submit.py "$ROWS" "$DEST" \
     --drive-path "CH0713/Han960-W8/Han960-<short_sha>.zip" \
     --sha256 "$ARCHIVE_SHA256" \
     --weights-sha256 "$WEIGHTS_SHA256"
   ```
   完整 NAS 实机部署、代理配置与避坑记录见 [`docs/NAS_DEPLOYMENT_AND_PITFALLS.md`](NAS_DEPLOYMENT_AND_PITFALLS.md)。

