# 测试矩阵与未验项清单（TEST_MATRIX）

[设计入口](design/README.md) · [NAS 开工单](design/NAS-START.md) · [里程碑路线图](ROADMAP.md)

## 当前离线验证矩阵（对照基线 `b3c1bb1`）

| 模块 | 覆盖内容 | 执行命令 | 环境状态 |
| --- | --- | --- | --- |
| N-01 快速复核子集 | M1 纵向闭环（5 项）+ M2 容量与两日 24h 合成 dry-run（2 项）+ `m1-demo`（3 录音 / 2 自动匹配 / 1 在线孤项 / 2 发言槽 4 句） | `.venv/bin/python -m pytest -q tests_py/test_m1_library_vertical.py tests_py/test_m2_capacity_and_24h.py && .venv/bin/python -m server.cli m1-demo --work-dir "$LAB/demo"` | 【已通过 · 离线合成 + 外部复核确认】 |
| 前端单测与回归 | 时间轴、Web Speech、面板状态保留、被动缩屏 `inert`、刷新静音门禁、绝对截止睡眠定时、转屏相位与唤醒重试（7 文件 37 项） | `npm test` | 【已通过 · 离线 jsdom】 |
| 前端类型与生产构建 | TypeScript 严格检查 + Vite 打包 | `npm run typecheck && npm run build` | 【已通过 · 离线】 |
| 后端全套回归 | M0/M1/M2 全套（含只读曲库、四层快照、LRC 冲突、严格事实绑定、容量预检、租约 epoch、20:00→22:00 跨 tick 发布、3 秒短片拦截、TTS 隔离、48k 交叠试听） | `.venv/bin/python -m pytest -v tests_py/` | 【已通过 · 离线（局部单测不等同生产闭环，缺口见 `ROADMAP.md`）】 |
| TTS 批量管道契约（预览） | 双包幂等、缺收据、损坏包、错日、308 续传、上传失败不发收据、会话释放、真实服务端 importer（8 项） | `PYTHONPATH="$PWD" RADIO_SERVER_ROOT="$PWD" .venv/bin/python tools/tts/test_pipeline.py` | 【已通过 · 离线替身 + 真实 importer】 |
| 私有语音批处理与本机审批 | 101 行双包去重（100 take）、32k→24k 参考重采样、本地 review SHA 审批、缓存篡改/旧稿/过期会话清理（9 项） | `PYTHONPATH="$PWD" .venv/bin/python tools/tts/test_private_batch.py` | 【已通过 · 合成 PCM + 真实 SQLite/ZIP】 |
| Delivery 11 审批/Worker/E-05 回归 | 拒绝外来 preview ZIP 自授 `publishable=true`、`revoke_tts_review` 撤销、`worker` 断点续导与 `E-05` 双行逐句事实归属（3 项） | `.venv/bin/python -m pytest -v tests_py/test_iter11_approval_worker_e05.py` | 【已通过 · 离线】 |
| 舞台媒体完整性 | `public/radio/` 与 `dist/radio/` 尺寸、24fps、720 帧、30.000s、48k AAC 及全解码校验 | `.venv/bin/python scripts/verify_stage_media.py` | 【已通过 · FFmpeg 实测】 |
| 10 分钟 48k 交叠样带 | 600s 48kHz 双声道、响度/真峰、最终解码 AAC 双频检出 | `.venv/bin/python -m server.cli build-audition-10m` | 【已通过 · 合成信号】 |
| Docker Compose 配置 | 零密钥冷启配置语法校验 | `docker compose --env-file .env.example config --quiet` | 【已通过 · 配置校验】 |

---

## 实机验收与外部复核记录（按 `N-08` 脱敏模板追加）

```text
2026-12-29 / b3c1bb1 / N-01（外部最小子集复核）/ PASS（仅子集）
开发机离线环境 / 合成音频 + 脱敏离线 fixture（无 NAS、无云服务、无真实歌曲）
执行 test_m1_library_vertical.py + test_m2_capacity_and_24h.py 与 m1-demo；
实际结果：7 项测试通过；m1-demo 产出 3 唯一可用录音、2 自动匹配、1 仅本地、1 仅平台、2 发言槽共 4 句；
未验项：未覆盖全量 tests_py、前端测试、真实联网匹配、真实 DeepSeek、真实合成、24h 全天渲染与 N-02..N-08。
```

---

## 明确未验项（需后续代码补齐或目标真机/主人授权后按 `N-02`–`N-08` 验收）

1. **代码层未闭环项（见 [`ROADMAP.md`](ROADMAP.md) 与 [`ARCHITECTURE.md`](ARCHITECTURE.md)）**：`E-03` worker 接入 `library.py` 快照；`E-05` `deepseek_editor.py` 对齐 `system_v3` 字段与逐句 `factIds`；`E-06` `tts_exchange.py` 清单用途校验与独立审批/撤销；`E-07` 生产渲染统一 48 kHz 交叠内核与移除 `evergreen` 90s 演示音；`E-08` worker 写稿/导出拆分、长任务全程续租与 Compose 透传 `RADIO_WORKER_POOL_ID`/`RADIO_WORKER_INTERVAL_SEC`。
2. **真实 NAS 硬件（x86_64 / arm64，`N-02`/`N-05`/`N-07`）**：24 小时全天连续编码墙钟耗时（目标 ≥12×）、RSS 内存峰值、磁盘水位、备份恢复演练与宿主机反代 Range 吞吐。
3. **真机浏览器与扬声器（`N-06`）**：双设备直播位置差（≤2s）、iOS/macOS Safari 下 30s MP4 原生 `loop` 跨界无缝度、横竖屏旋转、锁屏与人耳听审随画房间声。
4. **外部授权服务与正式声线（`N-04`/`N-08`）**：真实 DeepSeek API、NAS 端 `google-colab-cli==0.8.1` + Drive `drive.file` 实传与清理器、本机 `@music163/ncm-cli@0.1.7` 同步，以及获准正式角色声线的独立听审与本机审批。
