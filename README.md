# 第七频段 · Sandrone Radio（CH 0713）

**至冬·炉边工坊** — 家庭局域网中文非官方同人电台（虚构短波 `SW 7.130 MHz`）。

- `/` 追随当前服务日（`Asia/Shanghai`）预编排主带，不是随点随播的音乐库；未发布可播日版时显示「电台暂未开播」（`offline`）属于正常安全保护。
- `/demo` 为独立界面预演路由（90 秒《第四只茶杯》、一小时编排、曲库筛选与 Web Speech 调试），绝不伪装成正式直播。
- `python -m server.cli build-audition-10m` 在 `work/audition/` 下产出 10 分钟 48 kHz 立体声交叠信号测试样带，不会使首页 `/` 自动开播。
- 浏览器背景 30s 视频是可独立静音的「房间」，不是节目主带，也不充当节目时钟。

---

## 数据流与架构

```text
授权本地录音 + 主人歌单偏好
  → 曲池与七时段确定性编排（server/scheduler.py）
  → 本地事实卡 + DeepSeek 编辑（默认 fixture 离线桩，server/deepseek_editor.py）
  → TTS 任务包导出（server/tts_exchange.py）→ 独立批量合成（tools/tts/）
  → NAS 严格校验、缓存隔离与独立批准 → 48 kHz 统一采样时间线混音（server/production_mixer.py）
  → 全日时长/响度/静音质检与原子发布 → FastAPI Range 服务（server/app.py）+ React 校时播放器（src/LiveRadioApp.tsx）
```

NAS 侧只需 CPU 与 FFmpeg，不需要常驻 CUDA / GPU。

---

## 目录说明

| 路径 | 职责与当前状态 |
| --- | --- |
| `src/` | React + TypeScript + Vite 前端（`/` 正式电台、`/demo` 独立预演、Stage/PanelShell/LiveReceiver）【现在能用】 |
| `server/` | Python 3.12 + FastAPI + SQLite WAL 后端、扫描、排程、编剧、TTS 交换、48k 混音、Worker 与 CLI【现在能用】 |
| `public/radio/` | `firelight-30-v1` 横竖屏 30s H.264 24fps 视频与真实第 0 帧 WebP 海报【现在能用，默认静音待人工听审】 |
| `tools/tts/` | 单 GPU 批量合成、Drive 断点直传、NAS 调度与离线契约测试（仅合成测试音色预览）【已写原型，真实 Drive/Colab CLI 待真机授权联调】 |
| `integrations/ncm/` | `@music163/ncm-cli@0.1.7` 只读歌单元数据适配器（不下载、不推流）【已写原型，待本机授权联调】 |
| `tools/review/` | 独立离线审查探针（仅用于隔离临时 SQLite 库）【现在能用】 |
| `scripts/` | `verify_stage_media.py` 媒体编码/帧数/解码完整性校验脚本【现在能用】 |
| `tests/` / `tests_py/` | Vitest 前端回归测试（34 项）与 pytest 后端回归测试【现在能用】 |
| `docs/` | 运维、网易云、Colab、舞台媒体与测试矩阵文档【现在能用】 |

---

## 最短可跑路径（Linux / macOS）

环境要求：**Node 24.15+**（遵循 `package.json` `engines`）、**Python 3.12**、**FFmpeg / ffprobe**。

```bash
# 1. 前端依赖、单测与构建
npm ci
npm test
npm run build

# 2. 后端虚拟环境与单测
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pytest -q tests_py/

# 3. TTS 离线契约测试（使用真实服务端 importer，零密钥、零 GPU）
RADIO_SERVER_ROOT="$PWD" python tools/tts/test_pipeline.py

# 4. 舞台媒体完整探测与解码校验（public/radio 与 dist/radio）
python scripts/verify_stage_media.py
```

### 本地快速启动与试听（隔离测试目录）

```bash
# 使用独立快速测试目录，绝不继承任何生产 RADIO_*_DIR 覆盖项
export RADIO_RUNTIME_DIR="$PWD/runtime/quickstart"
export DEEPSEEK_PROVIDER=fixture

# 生成 10 分钟 48 kHz 立体声交叠信号样带（按输出的 mixM4a 路径试听）
python -m server.cli build-audition-10m

# 启动 FastAPI 服务（提供 dist 静态页、/demo、/api/v1/* 与 Range 媒体）
python -m uvicorn server.app:app --host 127.0.0.1 --port 8713
```

启动后可访问：
- `http://127.0.0.1:8713/demo`（独立预演与 30s 画面声音试听）
- `http://127.0.0.1:8713/healthz`、`http://127.0.0.1:8713/readyz`、`http://127.0.0.1:8713/api/v1/now`

> 请勿把单独的 `vite` 开发服务器当成完整后端；`/api/v1/*` 与 `/media/*` 由 FastAPI 提供。

---

## 文档导航

- [NAS 首次部署与日常运维手册](docs/OPERATIONS.md)
- [网易云 CLI 只读曲库适配说明](docs/NCM.md)
- [Colab 离线批量 TTS 与 Drive 交接手册](docs/COLAB.md)
- [舞台媒体规格与 Mac 系统试读指南](docs/MEDIA_STAGE_GUIDE.md)
- [测试矩阵与未验项清单](docs/TEST_MATRIX.md)
- [贡献与安全边界](CONTRIBUTING.md) · [变更记录](CHANGELOG.md) · [许可与素材权利声明](LICENSE)
