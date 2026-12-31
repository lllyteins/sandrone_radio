<div align="center">

# 第七频段 · Sandrone Radio (`CH 0713`)

**至冬 · 炉边工坊** — 家庭私用 24/7 中文线性同人电台（虚构短波 `SW 7.130 MHz`）

[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Node 24+](https://img.shields.io/badge/Node-24.15+-339933?style=flat-square&logo=nodedotjs&logoColor=white)](https://nodejs.org/)
[![FastAPI + SQLite WAL](https://img.shields.io/badge/Backend-FastAPI_%2B_SQLite_WAL-009688?style=flat-square&logo=fastapi&logoColor=white)](docs/ARCHITECTURE.md)
[![React + Vite](https://img.shields.io/badge/Frontend-React_%2B_Vite-61DAFB?style=flat-square&logo=react&logoColor=black)](src/)
[![48kHz AAC-LC](https://img.shields.io/badge/Audio-48kHz_AAC--LC_-16_LUFS-D97706?style=flat-square)](server/production_mixer.py)
[![Editorial v4](https://img.shields.io/badge/Editorial-v4_Contract-7C3AED?style=flat-square)](docs/EDITORIAL.md)
[![Han960 W8](https://img.shields.io/badge/TTS-Han960_OneShot_T4-EA580C?style=flat-square)](tools/tts/han960/)

<br />

<img src="docs/media/preview.gif" alt="Sandrone Radio CH 0713 Live Web Player" width="880" />

<sub>实时短波时钟（UTC+8）· 炉边工坊环境窗 · 48 kHz 单流电台主带 · 节目单与回听抽屉</sub>

</div>

---

## 项目定位

**第七频段（CH 0713）** 是一套面向家庭 NAS 自托管的 **线性陪伴式电台系统**，而非点歌网站：

- **统一时间轴广播**：`/` 路由严格追随当日 `Asia/Shanghai` 预编排单流主带（`day.m4a` + `manifest.json` + `cues.json`），支持多端毫秒级同步与 `HTTP 206` 字节范围流式回听；无可用已发布日版时自动降级保护（昨日回听 / `offline`）。
- **声画分离设计**：前端 30 秒炉边工坊视频仅作为可独立静音的「房间环境」，绝不充当节目时钟，也不干扰主音频轨。
- **独立预演沙箱**：`/demo` 提供 90 秒界面预演与交互调试，与正式播出数据完全物理隔离。
- **素材与版权边界**：所有曲目均来自主人本地有权使用的只读音频库（`/music:ro`）；仓库**不包含**任何受版权保护的音频、私人音色权重、API 密钥或账号凭据。

---

## 核心工程特性

| 模块 | 设计要点 | 关键实现 |
| --- | --- | --- |
| **只读曲库快照** | 64 KB 流式探测、SHA-256 去重、LRC 人声入口冲突检测、`aborted_drop_guard` 骤降保护，绝不自动放行待审曲目 | [`server/library.py`](server/library.py) |
| **七时段排期器** | 127 非空子集容量瓶颈分析、录音/作品/艺人冷却、可审计的有界重复守卫与冻结安全前奏窗（`overlap_intro_ms`） | [`server/scheduler.py`](server/scheduler.py) |
| **Editorial v4 编剧引擎** | 「先排歌，再定编辑单，最后分窗填词」；程序硬保证真可听邻接、`requires` 依赖自动降级、`storyThread`/`memoryDelta` 记忆重放与请求级预算缓存 | [`server/deepseek_editor.py`](server/deepseek_editor.py) · [`system_v4.txt`](server/prompts/system_v4.txt) |
| **Han960 OneShot TTS** | 单卡 Colab T4 无交互批推、T4 FP16 残差缩放修正、多语种（中/日/英/韩）按需补齐缺失词元行；云端回包恒定 `publishable=false`，须本机听审审批后方可渲染 | [`tools/tts/han960/`](tools/tts/han960/) · [`server/tts_exchange.py`](server/tts_exchange.py) |
| **48 kHz 统一混音内核** | 消费每句 `pause_after_ms`、主唱首拍保护与平滑压低/回升（S-curve）、`-16 LUFS` 响度归一化、`+faststart` 与三阶段崩溃恢复 / 租约防脑裂 | [`server/production_mixer.py`](server/production_mixer.py) · [`server/jobs.py`](server/jobs.py) |
| **安全隔离部署** | `radio-web`（只读播出）、`radio-worker`（按 `--profile worker` 启用）、`tts-runner`（`--profile tts`）、`ncm-cli`（`--profile ncm`）四目标容器隔离 | [`Dockerfile`](Dockerfile) · [`docker-compose.yml`](docker-compose.yml) |

---

## 系统架构与流水线

```mermaid
flowchart LR
    M["NAS 本地曲库 (/music:ro)"] --> S["只读快照扫描\nSQLite WAL + LRC"]
    N["可选元信息 (ncm-cli)"] -.只读补全.-> S
    S --> P["七时段确定性排期\n127 子集容量与冷却"]
    P --> E["Editorial v4 编剧\nDeepSeek + 事实绑定"]
    E --> T["Colab T4 批推\nHan960 OneShot"]
    T --> R["本机人工听审审批\ntts_reviews + WAV SHA"]
    R --> X["48 kHz 统一混音\nloudnorm + faststart"]
    A["B 类包装音效 (/assets:ro)"] --> X
    X --> W["FastAPI 媒体服务\nHTTP 206 Range"]
    W --> U["React / Vite 炉边播放器\n多端时钟同步 + 实时字幕"]
```

---

## 验证状态矩阵（三态诚实追踪）

| 能力维度 | 离线单测 / 契约验证 | NAS 真机实测（ARM64 + HDD） | 说明 |
| --- | :---: | :---: | --- |
| **前端播放与交互（`/` + `/demo`）** | ✅ 37 passed (Vitest) | ✅ 实测通过 | 实时时钟、字幕轨、节目单抽屉、`206` 回听已验 |
| **后端核心、租约恢复与 Editorial v4** | ✅ 53 passed (Pytest) | ✅ 实测通过 | 已接入真实 DeepSeek `deepseek-flash` 并通过严格校验 |
| **真实曲库只读快照扫描** | ✅ 通过 | ✅ 实测通过 | 385 音频文件 → 380 去重录音（13.01h / 0 损坏，零自动放行） |
| **Colab T4 · Han960 OneShot 多语种** | ✅ 11 文件 SHA 核验 | ✅ 实测通过 | 单卡 T4 一次性合成 11 句（48.24s，自动补 35 缺行，自动释放） |
| **48 kHz 统一混音与在线流式播出** | ✅ 通过 | ✅ 32 分钟试听版在线 | `day.m4a`（48 kHz AAC-LC 160k）实测 `206 Partial Content` |
| **全天 24 小时无人值守自动轮转** | ✅ 离线模拟通过 | ⏳ 待收口 | 尚待补齐 B 类包装音效、审定全天曲池及双日跨零点联播验收 |

> 详细分阶段进度与验收项见 [`docs/PRE_DEPLOY_CODE_GAPS.md`](docs/PRE_DEPLOY_CODE_GAPS.md) 与 [`docs/design/NAS-START.md`](docs/design/NAS-START.md)。

---

## 快速开始

### 1. 本地零依赖离线验证（无需账号、NAS 或 GPU）

环境要求：**Node 24.15+**、**Python 3.12+**、**FFmpeg / ffprobe**。

```bash
# 前端：类型检查、单测与构建
npm ci
npm run typecheck && npm test && npm run build

# 后端：虚拟环境与全量回归测试（含 Editorial v4、Wave 1–4、TTS 契约）
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt numpy scipy soundfile
python -m pytest -q tests_py/test_editorial_v4.py tests_py/test_wave*.py tests_py/test_issue1_*.py tools/tts/test_pipeline.py tools/tts/test_private_batch.py

# 一键运行 M1 纵向闭环样例（零真实曲库，自生成合成音频与双向溯源报告）
python -m server.cli m1-demo --work-dir runtime/m1-demo
```

### 2. NAS Docker Compose 分阶段部署

```bash
# 冷启只读 Web 播出端（默认 8713 端口，未发布日版时安全返回 offline）
docker compose --env-file .env up -d --build radio-web

# 按需启用独立工具容器（绝不与 Web 混用凭据）
docker compose --env-file .env --profile tts up -d --build tts-runner
docker compose --env-file .env --profile ncm up -d --build ncm-cli

# 一次性只读曲库扫描（不自动放行）
docker compose --env-file .env --profile worker run --rm --no-deps radio-worker \
  python -m server.cli library-scan --music-dir /music --root-id default
```

---

## 权威文档导航

| 文档 | 内容说明 |
| --- | --- |
| [`docs/design/README.md`](docs/design/README.md) | 总设计入口与文档维护约定 |
| [`docs/PRODUCT.md`](docs/PRODUCT.md) | 产品设计与体验边界（`P-01`–`P-07`） |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | 工程契约、SQLite 表结构与状态机（`E-01`–`E-10`） |
| [`docs/EDITORIAL.md`](docs/EDITORIAL.md) | 七时段风格、Editorial v4 编剧合同与事实绑定 |
| [`docs/LIBRARY.md`](docs/LIBRARY.md) | 只读曲库快照、LRC/NCM 匹配与五维审核工作流 |
| [`docs/COLAB.md`](docs/COLAB.md) | Colab T4 Han960 W8 离线批量 TTS 与本机审批手册 |
| [`docs/OPERATIONS.md`](docs/OPERATIONS.md) | NAS 部署、备份、清理与日常运维手册 |
| [`docs/NAS_DEPLOYMENT_AND_PITFALLS.md`](docs/NAS_DEPLOYMENT_AND_PITFALLS.md) | NAS 真机实操方案、无人值守云端 TTS 鉴权与全量踩坑记录（脱敏版） |
| [`docs/design/NAS-START.md`](docs/design/NAS-START.md) | NAS 真机开工与逐关验收清单（`N-01`–`N-08`） |
| [`docs/PRE_DEPLOY_CODE_GAPS.md`](docs/PRE_DEPLOY_CODE_GAPS.md) | 真机部署前代码缺口与三态验收追踪 |
| [`docs/NCM.md`](docs/NCM.md) · [`docs/ROADMAP.md`](docs/ROADMAP.md) · [`docs/TEST_MATRIX.md`](docs/TEST_MATRIX.md) | 网易云只读适配、里程碑路线图与测试矩阵 |

---

<div align="center">

<sub>非官方同人工程项目 · 仅限家庭私用 · <a href="CONTRIBUTING.md">贡献与安全边界</a> · <a href="CHANGELOG.md">变更记录</a> · <a href="LICENSE">许可声明</a></sub>

</div>
