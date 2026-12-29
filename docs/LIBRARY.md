# 第七频段 · 曲库、元信息与主人工作流规范（LIBRARY）

[设计入口](design/README.md) · [产品设计 (P-04)](PRODUCT.md#p-04--主人加歌正常情况不填表) · [工程契约 (E-03)](ARCHITECTURE.md#e-03--从加歌到可选曲) · [NAS 验收 (N-03)](design/NAS-START.md#n-03--少量录音验证入库与加歌)

> **文档状态**：权威曲库专项入口（CH0713-DELIVERY-09 起长期维护，与 `ARCHITECTURE.md` `E-03` 互链）。

## 1. 只读发现与快照机制

- **支持格式**：MP3、FLAC、WAV、M4A、OGG（以 FFmpeg/ffprobe 实际能完整解码音频流为准；内嵌封面视频流不计为音轨）。
- **严格只读**：永不回写原音频、标签、封面或边车文件；路径仅存私有 SQLite 索引。
- **快照安全保护（`scan_runs` → `library_snapshots`）**：
  - 扫描先写入 `scan_runs` 暂存，仅当遍历完整且无异常（未挂载、空目录误报、数量骤降或中途中断）才切换 `active_snapshot`。
  - 挂载丢失或空根告警时保留上一份活动快照并输出明确原因，绝不将全表批量标为 `missing`。
  - 首次空库启动属于正常的 `awaiting_library` 待准备状态。
- **事件区分**：文件缺失、同内容移动/改名（保留人工校对与审批）、同路径内容替换 A→B（退役旧版本 A 保留历史，创建未审批新版本 B 且 `intro_safe_ms=0`）均作为不同事件记录。

## 2. 本地标签与 LRC 署名解析

- **音频标签**：优先读取 `title`、`artist`、`album_artist`、`album`、`disc`（保留文字如 `Disc 1 - Snow`）、`track`、`composer`、`date`、`genre`、`isrc`、是否内嵌封面、编解码、采样率、声道与码率；缺字段时才从文件名 `艺人 - 曲名` 推断提示，保留多语与括号版本词（`Live` / `Remix` / `Instrumental`）。
- **同名 LRC 解析**：
  - 兼容 UTF-8 BOM、常规 `[mm:ss.xx]` 时间戳与网易云逐行 JSON `{"t":0,"c":[{"tx":"作曲 Composer: "},{"tx":"虚构甲"}]}` 混排。
  - 分类提取 `composer`（作曲）、`arranger`（编曲）、`lyricist`（作词）、`vocals`（人声）、`chorus`（合唱）、`instruments`（演奏者与乐器）、`mixing`（录混/制作）等署名。
  - **严格安全规则**：署名行的 `t` 值不是演唱起点；当 LRC 同时出现「纯音乐，请欣赏」与合唱/人声署名时，记录 `lrc_vocal_conflict` 告警，**绝不据此把前奏判为安全可压**。
  - 无 LRC 仍可正常播出；解析失败仅降级该字段，全量歌词不发给编剧模型、不对听众公开。

## 3. 可选 NCM 只读元信息补全与匹配规则

- 依赖独立的 [`integrations/ncm/ncm_reader.py`](../integrations/ncm/ncm_reader.py)（默认禁用，开发阶段通过脱敏离线 fixture 驱动）。
- 支持 `playlist tracks`（数组）、`search song`（`data.records`）、`song lyric`（补署名）、`album get`（补发行日/公司/专辑简介）。`id` 与 `originalId` 统一按字符串分存。
- **在线不可播 ≠ 本地不可播**：线上 `visible=false / playFlag=false` 仅记录渠道状态，不影响本地文件播出资格；没有本地音频的歌单条目永远为 `metadata_only`。
- **匹配优先级与置信度**：
  1. 主人已锁定的录音版本绑定（最高优先级）。
  2. 可信已存外部 ID / ISRC + 版本与时长复核。
  3. 规范化后的 `艺人 + 主副标题 + 版本词 + 专辑 + 时长` 综合打分（不抹去 `Live`/`Remix`/`Instrumental`）。
  - 仅当多证据一致、版本不冲突、时差 `≤ 2000ms` 且无近似竞争者时自动关联（仍不等同于使用审批）；多候选、明显时差、缺艺人或版本冲突一律进入 `needs_review` 待主人选择/锁定/拒绝。
- 物理时长与采样率永远以本地 48 kHz 实测为准。

## 4. 五维状态与主人日常工作流

数据库对每个录音版本分开记录五个独立状态字段及 `reason_codes`：
- `local_availability`：`available` / `missing` / `corrupt` / `replaced`
- `match_state`：`unmatched` / `auto_matched` / `needs_review` / `locked` / `rejected`
- `owner_approval`：`pending` / `approved` / `rejected`
- `analysis_state`：`pending` / `ready` / `failed`
- `playout_eligibility`：`eligible` / `blocked`

### 随手新增一批歌时发生什么（日常流转）
1. 主人向收件目录放入新文件（例如 20 个：16 合格新录音、2 完全重复、1 版本冲突、1 损坏）。
2. 执行扫描（手动或 worker 轻量增量）：跳过未稳定写入的临时文件；报告按类别统计且总和 = 20；普通目录默认进入待确认，不自动扩池、不自动调 DeepSeek 或合成。
3. 主人查看摘要/差异，对 16 首合格新录音一键批量批准入池，对冲突项选择/锁定或跳过，坏件保留明确原因；立即二次扫描新增 = 0。
4. **生效日规则**：若 D 日下午导入时 D+1 已冻结，新歌默认最早进入 D+2；如需赶上 D+1，须显式新建 `D+1/r002` 预览并仅重做受影响段落，原版保持可播直至 `r002` 通过完整 QC。

## 5. CLI 命令入口

- `python -m server.cli library-scan --music-dir <dir>`：只读增量扫描与快照提交。
- `python -m server.cli library-summary`：输出发现数、唯一录音数、已批准可播总时长、待确认/冲突/坏件统计。
- `python -m server.cli library-enrich --from-fixture <json>`：导入脱敏离线 NCM 响应并执行候选匹配与事实提取。
- `python -m server.cli matches-review [--recording-id <id> --action lock|reject --candidate-id <cid>]`：查看或人工裁决匹配候选。
- `python -m server.cli library-approve --pool <pool_id> [--all-eligible | --recording-id <id>]`：批准合格录音进入指定曲池。
- `python -m server.cli library-inspect --recording-id <id>` / `--line-id <id>`：双向追溯（录音→日版/文案/实播；台词→音乐版本/事实证据）。
- `python -m server.cli m1-demo`：一键运行 M1 纵向闭环离线样例并输出可读报告。
