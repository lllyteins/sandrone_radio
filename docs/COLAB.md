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

## 5. Han960 W8 单卡 T4 日批实测基线与无交互提交规划（2026-12-30）

> **状态标注**：以下数据来自 2026-12-30 Colab T4 独立日批实测（见 Issue #1 Comment #6）；`render.py` 与私有权重包尚未合入主分支，当前仅在 `private_batch.py` 预留了 `resolve_model_settings()` 独立缓存键隔离（与旧 1.7B 严格隔离）。

- **T4 日批实测（256 句独立合成稿）**：成音 `2,386.16 s`（39 分 46 秒），脚本全流程耗时 `78.85 s`（启动/校验/加载/捕图 `11.35 s` + 主干 `37.82 s` + 声码器 `27.72 s` + 写盘 `1.96 s`），热推 `35.35×`、含冷启 `30.26×`，显存峰值 `6.31 GiB`。推荐固定主干 `64 → 16`、声码器 `4 / 1000 帧`。
- **必须保留的 T4 FP16 数值修正**：残差预测器第 3 层（索引 2）仅改运行时推理副本（`up_proj / 32`、残差流 `/ 8`、`RMSNorm eps / 64`，合并后 `down_proj × 4`），不裁剪激活、不改写 W8 归档文件；主干与残差须分别检查有限性与余弦阈值（`> 0.98`）。
- **无交互提交架构红线**：Colab T4 上 `drive.mount()` 无法保证无人值守（新运行时会触发 `ValueError: mount failed`）。生产链路须由 NAS 侧 `tts-runner` 容器持有凭据与私有归档缓存，经单实例锁 → `colab` CLI 申请具名 T4 → 传输脚本/固定 SHA 归档/文稿 → 执行推理 → 取回校验 → `finally` 停止具名实例；所有回包维持 `publishable=false`，仍须本机人工听审与审批。
- **独立工具容器验收**：通过 `docker compose --profile tts build tts-runner` 构建独立 `tts-runner` 目标（预装 `google-colab-cli==0.8.1`、`google-auth`、`numpy`/`scipy`/`soundfile`，移除 Web `:8713` 健康检查），先无登录验 `colab --help`、`python -c "import google.oauth2"` 与 `private_batch.py --help`，再单独完成 OAuth 授权。

