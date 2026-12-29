# 第七频段 · Sandrone Radio（CH 0713）

**至冬·炉边工坊** — 家庭私用中文非官方同人电台（虚构短波 `SW 7.130 MHz`）。

- **已拍板路线**：主人本地提供有权使用的音频文件，网易云仅作为可选的只读元信息补全来源。先确认可用曲库与容量，再按事实约束编排与写词。
- `/` 追随当前服务日（`Asia/Shanghai`）预编排主带，不是点歌网站；未发布可播日版时显示「电台暂未开播」（`offline`）属于正常保护。
- `/demo` 为独立界面预演路由（90 秒《第四只茶杯》、一小时编排、曲库筛选、Web Speech 调试与 30s 画面原声试听），绝不伪装成正式直播。
- 浏览器背景 30s 视频是可独立静音的「房间」，不是节目主带，也不充当节目时钟。

---

## 当前能力边界（以代码与测试为准）

| 状态分类 | 具体能力 |
| --- | --- |
| **现在能离线跑** | React/Vite 前端（`/` + `/demo` + 37 项 Vitest 回归）；Python 3.12 + FastAPI + SQLite WAL 后端与只读 Range 媒体服务；`m1-demo` 纵向闭环（合成带标签音频 + LRC + 脱敏 NCM 匹配 + 事实绑定编剧 + 双向溯源报告）；`pool-capacity` 曲池容量测算与两日 24h 合成排期 dry-run；10 分钟 48 kHz 双声道交叠信号样带（`build-audition-10m`）；`verify_stage_media.py` 舞台媒体完整探测校验。 |
| **代码已实现但仅替身验证** | `tools/tts/` 批量合成、Drive 断点直传与 NAS 调度器（离线替身 + 真实服务端 importer 8/8 通过）；`integrations/ncm/ncm_reader.py` 只读适配器（假执行器单测通过）；`server/deepseek_editor.py`（默认 `fixture` 离线桩）。 |
| **后续真机验证** | 真实 NAS（x86_64 / arm64）24 小时编码与反代 Range 压测；真机双设备校时同步与 Safari/iOS 30s 房间声听审；真实授权的 DeepSeek API、Colab/Drive 端到端回传、本机 `ncm-cli` 同步与获准角色音色审批。 |
| **尚未实现（已列路线图）** | `M3-01` 生产整日渲染完全切换至统一 48 kHz 交叠混音内核（当前试听内核已验，生产全量接入在下一阶段）；`M3-02` 移除 `evergreen` 对 90s 演示音的调用；`M3-03` Worker 写稿与导出检查点拆分；简洁的主人曲库管理页（当前全通过私有 CLI 操作）。 |

---

## 最短可跑路径（Linux / macOS，零账号、零 NAS、零 GPU）

环境要求：**Node 24.15+**（见 `package.json` `engines`）、**Python 3.12**、**FFmpeg / ffprobe**。

```bash
# 1. 前端依赖、单测与构建
npm ci
npm run typecheck && npm test && npm run build

# 2. 后端虚拟环境与全套回归（含 M0 / M1 / M2）
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pytest -v tests_py/

# 3. M1 纵向闭环一键样例（自生成小音频+标签+LRC+离线NCM匹配+事实绑定口播+双向溯源）
python -m server.cli m1-demo --work-dir runtime/m1-demo

# 4. TTS 离线契约测试（使用真实服务端 importer）与舞台媒体探测
RADIO_SERVER_ROOT="$PWD" python tools/tts/test_pipeline.py
python scripts/verify_stage_media.py
```

---

## 权威文档导航（每主题唯一入口）

- **总设计入口与维护约定**：[`docs/design/README.md`](docs/design/README.md)
- **NAS 开工与逐关验收单（`N-01`–`N-08`）**：[`docs/design/NAS-START.md`](docs/design/NAS-START.md)
- **产品设计与体验边界（`P-01`–`P-07`）**：[`docs/PRODUCT.md`](docs/PRODUCT.md)
- **工程契约、SQLite 与状态机（`E-01`–`E-10`）**：[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
- **曲库与主人工作流**：[`docs/LIBRARY.md`](docs/LIBRARY.md)（只读快照、标签/LRC/NCM 匹配、五维状态、随手加 20 首歌流程）
- **节目风格与编剧合同**：[`docs/EDITORIAL.md`](docs/EDITORIAL.md)（七时段、System Prompt、事实作用域绑定与反模板约束）
- **里程碑与需求追踪**：[`docs/ROADMAP.md`](docs/ROADMAP.md)（`M0`–`M4` 稳定 ID、缺口与下一步）
- **专项操作与验收手册**：
  - [NAS 部署与日常运维手册](docs/OPERATIONS.md)
  - [网易云 CLI 只读适配说明](docs/NCM.md)
  - [Colab 离线批量 TTS 与 Drive 交接手册](docs/COLAB.md)
  - [舞台媒体规格与 Mac 系统试读指南](docs/MEDIA_STAGE_GUIDE.md)
  - [测试矩阵与未验项清单](docs/TEST_MATRIX.md)
  - [贡献与安全边界](CONTRIBUTING.md) · [变更记录](CHANGELOG.md) · [许可与素材权利声明](LICENSE)
