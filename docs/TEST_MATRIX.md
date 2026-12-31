# 测试矩阵与未验项清单（TEST_MATRIX）

[设计入口](design/README.md) · [NAS 开工单](design/NAS-START.md) · [里程碑路线图](ROADMAP.md)

## 当前离线验证矩阵（Issue #2 A–H 完整离线回归）

| 模块 | 覆盖内容 | 执行命令 | 环境状态 |
| --- | --- | --- | --- |
| Issue #2 A 首屏零闪屏 | 冷启 10 次（竖/横屏 + 延迟）、404/503 降级、`prefers-reduced-motion`、快速旋屏，0 帧旧草稿 SVG | `.venv/bin/python scripts/test_stage_first_paint.py` | 【离线通过 · 真实 Chromium】 |
| Issue #2 B 节奏调度 21 日矩阵 | 8 连续区间、机会与事件分离、未来区间保底、123s/180s/240s×7 天跨日验证、20% 闭麦有界补位、3 连拒稿、长曲/0预算/1曲/空池 | `DEEPSEEK_PROVIDER=fixture .venv/bin/python -m pytest -q tests_py/test_issue2_b_rhythm_scheduler.py` | 【离线通过】 |
| Issue #2 C 日策划与顺序缓存 | 真实 Worker 走 `ensure_editorial_sheet`、同批依赖拆批（`batch_size=1/2/6`）、消除未来记忆倒灌、完整缓存键与冻结换模型保护 | `DEEPSEEK_PROVIDER=fixture .venv/bin/python -m pytest -q tests_py/test_issue2_c_editorial_sheet_and_order.py` | 【离线通过】 |
| Issue #2 D 48 kHz 铺底/前后奏混音 | D2 四例 + 压尾 + 16s 持续底乐零抽动 + 稳态压低误差 ≤2 dB + 干声隔离 ≥35 dB + 安全窗/底乐负例 | `DEEPSEEK_PROVIDER=fixture .venv/bin/python -m pytest -q tests_py/test_issue2_d_mixer_clips.py` | 【离线通过 · 解码 48k PCM 频谱实测】 |
| Issue #2 E 合规配平与双轨 UI | 36s 不合规拒播 vs 合规配平、`room_tone` ≤2s 上限、`/now` 与 `/schedule` 统一白名单、短环防空轮询、`3999/4000/5999/6000/11999 ms` 组件断言 | `npm test && DEEPSEEK_PROVIDER=fixture .venv/bin/python -m pytest -q tests_py/test_issue2_e_timeline_and_api.py` | 【离线通过】 |
| Issue #2 F Han960 日批原生接入 | `provider=han960-w8`、101 行多语去重 → 100 唯一任务、真 `job.verify`、本地审批、缓存命中 0 提交 + 全量负例与停卡失败处理 | `PYTHONPATH="$PWD" RADIO_SERVER_ROOT="$PWD" .venv/bin/python -m pytest -q tests_py/test_issue2_f_han960_batch.py` | 【离线通过 · 合成 WAV + mock transport】 |
| Issue #2 G 生产可靠性与回滚 | 原子回滚（CAS + 撤销声线阻断）、`assess_script_readiness` 统一 fail-closed、`retry_failed_slots`、3 项遗留失败回归修复 | `DEEPSEEK_PROVIDER=fixture .venv/bin/python -m pytest -q tests_py/test_issue2_g_reliability.py` | 【离线通过】 |
| Issue #2 H 一键离线端到端联测 | 合成池 → 日策划/编剧 → Han960 批处理与本地审批 → 48k 剪辑混音 → 严格 QC 发布 → HTTP Range 206 → 原子回滚 | `DEEPSEEK_PROVIDER=fixture PYTHONPATH="$PWD" .venv/bin/python -m pytest -q tests_py/test_issue2_h_e2e_chain.py` | 【离线通过】 |
| 前端类型检查、全套单测与构建 | TypeScript 严格检查、8 文件 41 项 Vitest 单测、Vite 生产构建（含方向 `<link rel="preload">` 注入） | `npm run typecheck && npm test && npm run build` | 【离线通过】 |
| 后端全套回归 | 全量 `tests_py/` 回归 | `DEEPSEEK_PROVIDER=fixture PYTHONPATH="$PWD" .venv/bin/python -m pytest -q tests_py/` | 【离线通过】 |
| 旧 TTS 契约与私有批处理兼容 | `test_pipeline.py` (8 项) + `test_private_batch.py` (9 项) | `PYTHONPATH="$PWD" RADIO_SERVER_ROOT="$PWD" .venv/bin/python tools/tts/test_pipeline.py && PYTHONPATH="$PWD" RADIO_SERVER_ROOT="$PWD" .venv/bin/python tools/tts/test_private_batch.py` | 【离线通过】 |
| 舞台媒体完整性 | `public/radio/` 与 `dist/radio/` 尺寸、24fps、720 帧、30.000s、48k AAC 及全解码校验 | `.venv/bin/python scripts/verify_stage_media.py` | 【离线通过 · FFmpeg 实测】 |
| Docker Compose 配置 | 零密钥冷启配置语法校验 | `docker compose --env-file .env.example config --quiet` | 【离线通过 · 配置校验】 |

---

## 明确未验项（需获主人授权后于私有 NAS/真机执行）

1. **新版 32 分钟试听导演单（H1/H2）**：需主人确认后消耗 DeepSeek API 与 Colab T4 配额，使用已核准曲目安全窗及专用器乐底乐生成独立候选试听带（不覆盖当前线上指针），交由主人耳机/手机外放人工听审确认。
2. **真实全天影子生产与压测（H4）**：先核对已获准曲库时长与七时段容量缺口，在隔离影子 revision 上实测 NAS 24h 墙钟、RSS 峰值、临时空间、跨零点与隔离回滚演练。
3. **Han960 真机多语小批与日批（F4）**：获准后于 NAS `tts-runner` 实跑并分项记录排卡/初始化/传输/加载/AR/声码器/回传/释放耗时与配额消耗。
