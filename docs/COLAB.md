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
RADIO_SERVER_ROOT="$PWD" python tools/tts/test_pipeline.py
# 若有本地实测归档，可附加 RADIO_LAB_ZIP=/path/to/lab.zip
```

### NAS 侧提交与幂等取回（需先完成 Colab CLI 与 Drive OAuth 授权）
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
