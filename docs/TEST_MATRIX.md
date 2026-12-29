# 测试矩阵与未验项清单（TEST_MATRIX）

| 模块 | 覆盖内容 | 执行命令 | 环境状态 |
| --- | --- | --- | --- |
| 前端单测与回归 | 时间轴、Web Speech、面板状态保留、被动缩屏 `inert`、刷新静音门禁、绝对截止睡眠定时、转屏相位与唤醒重试 | `npm test` | 【已通过 · 离线 jsdom】 |
| 前端类型与生产构建 | TypeScript 严格检查 + Vite 打包 | `npm run typecheck && npm run build` | 【已通过 · 离线】 |
| 后端 M0/M1/M2 全套回归 | 只读曲库边界、M1 四层曲库快照/LRC冲突/NCM离线匹配/严格事实绑定/20文件入库/双向溯源、M2 曲池容量预检与两日 24h dry-run、租约 epoch、20:00→22:00 跨 tick 发布、3 秒短片拦截、TTS 隔离、48k 交叠混音 | `python -m pytest -v tests_py/` | 【已通过 · 离线】 |
| M1 一键纵向闭环样例 | 合成带标签 MP3 + LRC + 脱敏 NCM 匹配 + `system_v3` 事实绑定编剧 + 双向溯源报告 | `python -m server.cli m1-demo --work-dir runtime/m1-demo` | 【已通过 · 合成信号 + 离线 fixture】 |
| TTS 批量管道契约 | 双包幂等、缺收据、损坏包、错日、308 续传、上传失败不发收据、会话释放、真实服务端 importer | `RADIO_SERVER_ROOT="$PWD" python tools/tts/test_pipeline.py` | 【已通过 · 离线替身 + 真实 importer】 |
| 舞台媒体完整性 | `public/radio/` 与 `dist/radio/` 尺寸、24fps、720 帧、30.000s、48k AAC 及全解码校验 | `python scripts/verify_stage_media.py` | 【已通过 · FFmpeg 实测】 |
| 10 分钟 48k 交叠样带 | 600s 48kHz 双声道、响度/真峰、交叠区双信号检出 | `python -m server.cli build-audition-10m` | 【已通过 · 合成信号】 |
| Docker Compose 配置 | 零密钥冷启配置语法校验 | `docker compose --env-file .env.example config --quiet` | 【已通过 · 配置校验】 |

---

## 明确未验项（需目标真机/主人授权后验收）

1. **真实 NAS 硬件（x86_64 / arm64）**：24 小时全天连续编码墙钟耗时、RSS 内存峰值、磁盘水位与宿主机 Nginx/Caddy 反代 Range 吞吐。
2. **真机浏览器与扬声器**：iOS / macOS Safari 下 30s MP4 原生 `loop` 跨界无缝度、真机横竖屏旋转、锁屏 Media Session 及人耳听审随画房间声。
3. **外部授权服务**：真实 DeepSeek 在线模型调用、NAS 端 `google-colab-cli==0.8.1` + Drive `drive.file` 实传/续传与宿主超时清理器、主人本机 `@music163/ncm-cli@0.1.7` 实时同步与 `mpv` 播放。
4. **正式角色音色**：当前仅含合成日语测试参考预览，正式生产需主人完成获准声线的独立听审与 NAS 审批。
