# 舞台媒体规格、校验与 Mac 系统试读自测指南

[设计入口](design/README.md) · [产品设计 (P-03)](PRODUCT.md#p-03--画面房间声音与操作) · [NAS 验收 (N-02/N-06)](design/NAS-START.md#n-06--双设备直播回听与舞台)

## 一、当前舞台视觉资产（`firelight-30-v1`）

`public/radio/` 已部署并校验以下 4 个文件（由 [`src/config/stageMedia.ts`](../src/config/stageMedia.ts) 按内容指纹 `?h=<sha256前8位>` 引用以彻底规避旧版 10s 缓存）：

- `public/radio/sandrone-workshop-desktop-loop.mp4`：`1280×720`，H.264 `yuv420p`，`24fps`，`720` 帧，`30.000s`，AAC `48 kHz` 双声道（`SHA256: effa5456...`）
- `public/radio/sandrone-workshop-mobile-loop.mp4`：`720×1280`，H.264 `yuv420p`，`24fps`，`720` 帧，`30.000s`，AAC `48 kHz` 双声道（`SHA256: f11f49d8...`）
- `public/radio/sandrone-workshop-desktop.webp`：`1280×720`，横屏视频真实第 0 帧海报（`SHA256: 409ec86c...`）
- `public/radio/sandrone-workshop-mobile.webp`：`720×1280`，竖屏视频真实第 0 帧海报（`SHA256: 6c488377...`）

运行以下脚本可对 `public/radio/` 与构建后的 `dist/radio/` 做完整 `ffprobe` + `ffmpeg` 全解码校验：
```bash
python scripts/verify_stage_media.py
```

### 声音与渲染策略
- 正式页 `/` 默认保持 `audioMode: 'muted'` 与 `includesFireAudio: true`（禁用重复的独立炉火底噪）；需经人工在 `/demo` 显式点按「单听原片声音 / 同时试听」听审确认后，再切换为 `audioMode: 'embedded_scene'`。
- [`src/components/Stage.tsx`](../src/components/Stage.tsx) 按横竖屏只加载一个方向版本，旋转前通过 `useLayoutEffect` 清理阶段捕获相位，换源后按 `(旧相位 + 耗时) % 30` 无缝续播；切后台自动暂停，省流或减少动态退回海报，失败退回静态自绘空房；视频时钟与节目主带完全独立。

---

## 二、Mac 真机系统试读（Web Speech API）自测步骤

> 说明：仅限 `/demo` 调试路由使用，正式电台 `/` 绝不初始化 Web Speech。云端 Linux 容器无 macOS 本地中文语音，须在主人 Mac 浏览器中自测。

1. 可选本机终端校验：
   ```bash
   say -v Tingting "先别调。那点儿杂音是我这里的。"
   ```
2. 访问 `/demo`：
   - 默认静音，话筒灯熄灭；
   - 点击「系统试读」确认检测到本地 `Tingting (zh-CN)`（`localService: true`）；
   - 点击「试听一句」确认话筒灯仅在真实 `onstart`–`onend` 期间亮起，不被跟读帧循环误停；
   - 开启 `1×` 跟读时仅读台词、切 `2×` 自动停读、暂停/拖动/切页立即清空队列且恢复不补念。
