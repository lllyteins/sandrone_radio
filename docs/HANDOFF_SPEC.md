# 第七频段 Sandrone Radio｜CH 0713 — 第一阶段约束与架构备忘（已过时 / Superseded）

> **SUPERSEDED**：本文档仅保留第一阶段历史记录。当前权威规范已迁移至 [`PRODUCT.md`](PRODUCT.md)、[`ARCHITECTURE.md`](ARCHITECTURE.md)、[`LIBRARY.md`](LIBRARY.md)、[`EDITORIAL.md`](EDITORIAL.md) 与 [`ROADMAP.md`](ROADMAP.md)。

## 1. 产品定位与范围
- 台名：**第七频段**（`SANDRONE RADIO`），台号 `CH 0713`，虚构短波 `SW 7.130 MHz`（非 713 kHz），非官方中文同人。
- 打开即「至冬·炉边工坊」，无首页介绍、首屏大标题、欢迎弹窗、后台、弹幕或聊天框。
- 第一阶段聚焦纯文字交接：默认《第四只茶杯》90 秒无声预演，可切换至「12 月 29 日 · 年末编排」完整 1 小时文字模式（29 卡、14 曲位共 52:01、9 处拟压前奏），以及 32 首候选曲库（`lib-` 命名空间，纯元数据，`rights: 'unverified'`，`asset: null`）。
- 音乐卡仅显示作者/曲名/进度/下一项与跳转；不伪造音乐播放、VU、音量、下载、监听或直播状态。
- 后续留待实现（本阶段不做）：真实母带、外部曲库授权、四路私有声景（炉火/窗雪/擒纵轮/器物）、跨块排播与可信站钟。

## 2. 工程分层
- `src/components/Stage.tsx`：可替换舞台，无素材时渲染克制静态 CSS/SVG 工坊，零缺图请求。
- `src/components/TopBar.tsx`：左上角台标、节目内时间（UTC+8，跨夜显示次日）与视图模式切换（标准/专注/纯景）。
- `src/components/Caption.tsx`：机身上方 12px 最多两行字幕，以及独立开关的器物声/音乐淡入提示（绝不剧透）。
- `src/components/Receiver.tsx`：左下角深色黄铜收音机控制台、固定频率刻度、独立细进度条与系统试读调试面板。
- `src/components/Schedule.tsx`：上窗「正在预演」，一卡对应一次播出，已过可展开、未来仅预告/首句、手动滚动暂停跟随。
- `src/components/ProgrammeIndex.tsx`：下窗「特别节目 · 编排示例」，同源 P01/P02 卡片、本晚完整 29 项编排、32 首候选曲库筛选与另录稿手记。
- `src/engine/timeline.ts`：纯函数时间轴引擎，`clock = baseMs + (performance.now() - anchor) * speed`，区间左闭右开 `[startMs, endMs)`。
- `src/engine/speechAdapter.ts`：独立 `SpeechAdapter` 与代际隔离 `SpeechFollowController`。

## 3. 90 秒样片严格边界
- 5 卡：`[0, 6000)` M03 尾奏、`[6000, 15000)` L03 试音、`[15000, 75000)` P01 第四只茶杯、`[75000, 81000)` B01 第四拍、`[81000, 90000)` M04 开头。
- 14 句精确台词时码（`startMs` / `spokenEndMs` / `hideMs`），90000ms 清字幕停表可重看。
- 29.6s 故意空拍，绝不提示「少了一声」；64.8–66.2s 仅显示「第四声，较轻」，至 69s 留白不解释；25–81s 不插额外器物信息，不揭示缺席者身份。
- 完整 1 小时模式在 `765000–855000ms`（23:12:45–23:14:15）精准复用同一组时码。

## 4. 口播音色参考与后续成品音频接入约束（补充 04）
- 参考音色页：`https://fish.audio/zh-TW/m/aa62e4bc5fa647ff9438935b9f5e7f7b/`（模型 ID：`aa62e4bc5fa647ff9438935b9f5e7f7b`）。
- 性质与署名边界：页面标注中文、未核实日配来源，属于 **AI 同人试音**，**严禁**标注为官方录音或声优本人配音。
- 非直链约束：该链接仅为音色参考页，不是 MP3 音频直链，不得写入 `audio.src`，亦不在本项目内重复合成或调用付费 API。
- 后续接入规则：待作者交付《第四只茶杯》L03 + P01 的 90 秒试混成品音频与更新时码后，用 `audio.currentTime * 1000` 替换无声锚点时源；成品音频播放时自动关闭浏览器「系统试读」避免双声，无音频模式或调试场景仍保留现有系统试读兜底。
