# 网易云音乐 CLI 只读适配说明（NCM）

[设计入口](design/README.md) · [曲库规范](LIBRARY.md) · [工程契约 (E-03)](ARCHITECTURE.md#e-03--从加歌到可选曲) · [NAS 验收 (N-03/N-04)](design/NAS-START.md#n-03--少量录音验证入库与加歌)

> **状态标注**：
> - 【已写原型，离线测试通过】[`integrations/ncm/ncm_reader.py`](../integrations/ncm/ncm_reader.py)（含 `ask`、`lists`、`get_playlist` 及完整性/去重/变动检测）。
> - 【需要主人本机授权联调】`@music163/ncm-cli@0.1.7` 扫码登录、真实歌单同步、本机 Orpheus / Linux `mpv` 试听。
> - **核心边界**：网易云 CLI 仅作为**曲库元数据入口**（与可选的本机终端播放器），**不是浏览器音频服务器，不下载音频、不转推流、不绕过版权限制**。

---

## 1. 安装与授权（独立非 root 环境）

- 官方包为 **`@music163/ncm-cli@0.1.7`**（无 scope 的 `ncm-cli` 是无关包）。
- 当前 Python runtime 镜像不含 Node；建议在主人 Mac 或独立 Node sidecar 中运行，持有独立的非 root `HOME`，**绝不将 OAuth 配置挂入 `radio-web`**。
- 安装与登录：
  ```bash
  npm install -g @music163/ncm-cli@0.1.7
  ncm-cli --version
  ncm-cli login --background
  ncm-cli login --check
  ```
  切勿在聊天中粘贴凭证或将个人会话文件放入任务包/仓库。

---

## 2. 能力模型与实测接口特征（0.1.7）

四项独立能力分别判断，不互相推导：
- `caps.canReadMetadata`：读取歌单列表、详情与曲目（本机登录态已实证可用）
- `caps.canStartLocalPlayer`：本机调用 `orpheus`（Mac 客户端）或 `mpv`（Linux）起播/暂停（Mac Orpheus 已实证）
- `caps.canObservePosition`：精确读取播放进度（Mac Orpheus 下 `ncm-cli state` 不支持，**禁止伪造进度**）
- `caps.canRenderOnNas`：NAS 离线混音与网页分发（**不能由 CLI 直接获得**，仅限主人持有合法本地录音的文件）

实测注意事项（已编码至 `integrations/ncm/ncm_reader.py`）：
1. 未登录时 `ncm-cli playlist tracks --help` 仍可能返回退出码 0 和顶层帮助，不能只看退出码，必须校验 JSON 解析与 `code == 200`。
2. `playlist tracks` 的 `data` 字段**直接是数组**（不是 `data.records` 或 `data.songs`）；跨页采集前后须重读 `playlist get` 比对 `trackCount` 与 `trackUpdateTime`，发生变动则放弃本次同步、保留上一份快照。
3. 曲目 `id` 与 `originalId` 统一按字符串保存；`duration` 单位为毫秒；注意 CLI 字段拼写为 `freeTrailFlag`。仅当 `visible === true && playFlag === true && freeTrailFlag === false` 时标记 `localPlayerCandidate=True`，所有曲目默认 `nasStatus="metadata_only"`，需人工确认本地录音绑定后方可进入 NAS 离线混音。

---

## 3. 未来 Linux 实时/滚动 HLS 方向（仅设计，当前维持 M4A + Range 基线）

若未来获得合法音源与场景分发许可，可沿用同一套 48 kHz 采样时间线编译器，由 NAS 滚动预渲染未来 15–30 分钟连续音频并切分为 4–6 秒 HLS/fMP4（保留跨块压前奏包络与 `PROGRAM-DATE-TIME` 对齐字幕），但本阶段保持按日 M4A + Range 为稳定基线。

### 独立无桌面 Linux 传输链路实测事实（仅合成信号验证）
- **环境**：Linux x86_64 无桌面环境，`mpv 0.29.1` → 私有 `PulseAudio 12.2 null-sink` → `FFmpeg` → 仅经 SSH 隧道访问的 HTTP。
- **验证内容**：使用自制 `440 Hz / 997 Hz` 双音合成测试源，由 3 台 Mac 客户端同时解码 `48 kHz` 双声道 `160 kbps` MP3 流并检出双频能量。
- **明确边界**：该实验**仅证明自制测试源、无头播放接口与私有传输链路可行**；**不代表**网易云账号实播、转播分发授权或生产并发容量上限。
