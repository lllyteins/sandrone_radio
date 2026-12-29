# 舞台媒体替换入口与 Mac 系统试读自测指南

## 一、后续补齐 4 个视觉文件的准确入口

1. 将 4 个成品文件放入项目的 `public/radio/` 目录：
   - `public/radio/sandrone-workshop-desktop.webp`（1920×1080，横版静帧海报）
   - `public/radio/sandrone-workshop-mobile.webp`（1080×1920，竖版独立构图海报）
   - `public/radio/sandrone-workshop-desktop-loop.mp4`（1280×720，9.625s，横版循环视频）
   - `public/radio/sandrone-workshop-mobile-loop.mp4`（720×1280，8.75s，竖版循环视频）

2. 打开 `src/config/stageMedia.ts`，将 `STAGE_MEDIA_CONFIG` 中的 `null` 替换为对应相对路径：
   ```ts
   desktop: {
     posterUrl: '/radio/sandrone-workshop-desktop.webp',
     videoUrl: '/radio/sandrone-workshop-desktop-loop.mp4',
     ...
   },
   mobile: {
     posterUrl: '/radio/sandrone-workshop-mobile.webp',
     videoUrl: '/radio/sandrone-workshop-mobile-loop.mp4',
     ...
   }
   ```

3. 舞台组件 `src/components/Stage.tsx` 会自动完成：
   - 按横竖屏只加载一个方向版本，绝不裁切横版当竖版；
   - 先显示海报，视频首帧就绪（`onCanPlay`）后再静音 `loop playsInline` 淡入；
   - `object-fit: cover` 配合焦点 `53% 44%`（桌面）/ `50% 46%`（竖屏）保留脸与双手；
   - 页面切后台自动暂停视频；省流模式（`saveData`）或减少动态（`prefers-reduced-motion`）自动退回海报；加载失败自动退回静态自绘空房；
   - 视频时钟与节目时钟完全独立，且不叠加新人物、炉火、雪花或口型。

---

## 二、Mac 真机系统试读（Web Speech API）自测步骤

> 说明：云端 Linux 容器没有 macOS 本地中文语音，以下仅在用户自己的 Mac 浏览器（Safari / Chrome）中自测。

1. **可选：先在 Mac 终端验证本机普通话语音可用**（网页运行不依赖此命令）：
   ```bash
   say -v Tingting "先别调。那点儿杂音是我这里的。"
   ```
   若无 `Tingting`，可在「系统设置 → 辅助功能 → 朗读内容 → 系统声音 → 中文（中国大陆）」下载「婷婷（Tingting）」。

2. **网页端真机验证清单**：
   - 打开网页，默认处于**静音/未开启试读**状态，话筒灯不亮。
   - 点击左下控制台「系统试读」，确认顶部显示「调试音色 · 非正式配音」以及检测到的本地 `Tingting (zh-CN)`（`localService: true`）。
   - 点击「试听一句」，确认能听到中文普通话朗读，且话筒灯仅在真实 `onstart` 至 `onend` 期间亮起冰蓝色。
   - 开启「1× 台词跟读」并点击「开始预演」：
     - 确认只朗读台词，不读预告、卡名与器物声提示；
     - 切到 `2×` 倍速时立即停止朗读、仅保留字幕；
     - 点击暂停、拖动进度条、切换模式、切到其他标签页或到达 90 秒终点时，立即清队列停声，恢复播放不补念错过的句子。
