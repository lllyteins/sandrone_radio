# 第七频段 Sandrone Radio（CH 0713）NAS 部署与运维手册

> **实测平台说明**：本阶段全部自动化测试与 FFmpeg 混音已在 **Linux x86_64**（Ubuntu 24.04 / Python 3.12 / Node 22–24 / FFmpeg 6.1.1）验证。**arm64 构建与真实 NAS 整天 24 小时连续编码耗时、磁盘峰值与首包延迟均标注为「待目标 NAS 实测」**，请勿以虚拟时钟测试代替目标硬件实测。

---

## 一、目录挂载与权限规范

- `/music:ro`：仅挂主人本地曲库，**严格只读**，扫描与混音绝不修改源文件。
- `/state`：SQLite 数据库（WAL 模式）与语音缓存，**必须位于 NAS 本地盘/SSD，禁止置于 SMB/NFS 网络共享文件系统**。
- `/work`：临时解码与 staging 目录（按 24h 160kbps M4A 约 1.73 GB/天计，建议预留 ≥ 6 GB 空闲空间；渲染前自动检查磁盘水位）。
- `/broadcast`：不可变已发布版本目录（`{day}/{revision}/day.m4a`、`manifest.json`、`cues.json`、`checksums.json`），`radio-web` 仅只读挂载。
- `/exchange`：Colab 离线 TTS 任务包目录（`outgoing/{jobId}/request.json`、`lines.txt`、`nas_manifest.json`）。

---

## 二、首次引导配置步骤（6 步开播）

1. **准备挂载目录**：在 NAS 本地盘建立 `state / work / broadcast / exchange`，将曲库目录以 `:ro` 挂至 `/music`。
2. **启动容器**：
   ```bash
   # x86_64 本地构建启动
   docker compose up -d --build

   # arm64 NAS 可使用 buildx 交叉构建（待目标 arm64 硬件实测）
   docker buildx build --platform linux/arm64 -t sandrone-radio:arm64 --load .
   ```
3. **扫描曲库并导入元数据（先预览再应用）**：
   ```bash
   docker compose exec radio-worker python -m server.cli scan
   docker compose exec radio-worker python -m server.cli import-pool --pool default --file /exchange/pool_meta.csv
   # 核对预览无误后加 --apply
   docker compose exec radio-worker python -m server.cli import-pool --pool default --file /exchange/pool_meta.csv --apply
   ```
4. **先跑 10 分钟离线交叠样带验证（与生产库严格隔离）**：
   ```bash
   # 生成在 /work/audition/ 下的 10 分钟 48k 交叠样带，绝不修改生产曲库与发布指针
   docker compose exec radio-worker python -m server.cli build-audition-10m
   ```
   > 如需单独体验无曲库 90 秒演示，`init-demo` 已完全隔离至 `/state/demo_sandbox` 与 `/broadcast/demo_sandbox`，不会影响生产 SQLite 数据库、真实曲目或 `published_days`。
5. **两台设备局域网试听验证**：在手机与电脑同时打开反代 HTTPS（或 VPN 局域网地址）`/`，点击「打开收音机」核对同步进度与 Range 拖动；访问 `/demo` 可随时打开第一阶段静态预演。
6. **按需启用真实 DeepSeek 编剧与 Colab 语音交接**：
   - 默认 `DEEPSEEK_PROVIDER=fixture`（零外网调用、零费用），**默认 `docker-compose.yml` 并未挂载任何密钥文件**。
   - 如需在 NAS 本地启用真实 API，请创建本地只读密钥文件（绝不提交到 Git），在 `docker-compose.yml` 的 `radio-worker.volumes` 中取消注释 `- ./secrets/deepseek_api_key:/run/secrets/deepseek_api_key:ro`，并设置 `DEEPSEEK_PROVIDER=deepseek`。
   - 每日批量导出待录包：`docker compose exec radio-worker python -m server.cli export-tts --date 2026-12-30 --rev r001`
   - 从 Colab 取回 ZIP 后校验导入：`docker compose exec radio-worker python -m server.cli import-tts --job-id <JOB_ID> --zip /exchange/incoming/<file>.zip --require-publishable`

---

## 三、NAS 反向代理配置要点（保留 Range、禁媒体动态压缩）

### Nginx 示例
```nginx
location / {
    proxy_pass http://127.0.0.1:8713;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
}

location /media/ {
    proxy_pass http://127.0.0.1:8713;
    proxy_set_header Range $http_range;
    proxy_set_header If-Range $http_if_range;
    proxy_force_ranges on;
    gzip off;
    proxy_buffering off;
}
```

### Caddy 示例
```caddy
radio.home.lan {
    reverse_proxy 127.0.0.1:8713 {
        # Caddy 默认透传 Range，确保不对 /media/* 启用 encode gzip
    }
}
```

---

## 四、SQLite 备份、回滚与空间维护

- **在线热备份**（WAL 安全）：
  ```bash
  sqlite3 ./runtime/state/radio.sqlite3 ".backup './runtime/state/radio_backup_$(date +%Y%m%d).sqlite3'"
  ```
- **版本回滚**：
  ```bash
  docker compose exec radio-worker python -m server.cli rollback --date 2026-12-30
  ```
- **清理旧版本**（自动保护当前在播版本、常备应急版本）：
  ```bash
  docker compose exec radio-worker python -m server.cli cleanup
  ```
