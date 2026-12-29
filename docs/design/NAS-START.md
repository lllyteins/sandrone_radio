# NAS 开工单｜先做一段能听的节目，再接管明天

[设计入口](README.md) · [产品验收](../PRODUCT.md) · [工程契约](../ARCHITECTURE.md) · [里程碑路线图](../ROADMAP.md) · [实测证据](../TEST_MATRIX.md)

适用对照 `b3c1bb1`。本文不表示已经接入 NAS。接手先查当前 SHA、[`docs/ROADMAP.md`](../ROADMAP.md) 和最近的 [`docs/TEST_MATRIX.md`](../TEST_MATRIX.md)；接口变更时以当前 `--help` 核实参数并回写。每关允许 FAIL 或 BLOCKED，不允许用“程序退出 0”代替内容验收。N-01 可立即做，N-02 以后需要独立试运行环境。每次只打开本关所需资源。

## N-01 · 还没买 NAS，今天可以做什么

使用一份干净的开发检出，在仓库根目录，Python 3.12、FFmpeg/ffprobe、Node 24.15.x 和 npm。首次安装依赖可能需要联网，以下用例不需要任何云服务或真实歌曲。用单独终端，不复用装有生产配置的环境。创建根目录 `.venv` 是为了兼容本版本有测试直接调用该路径。

```bash
set -eu
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
ffmpeg -version
ffprobe -version
unset RADIO_MUSIC_DIR RADIO_STATE_DIR RADIO_WORK_DIR RADIO_BROADCAST_DIR
unset RADIO_EXCHANGE_DIR RADIO_STATIC_DIST_DIR
LAB="$(mktemp -d)"
export RADIO_RUNTIME_DIR="$LAB/runtime" DEEPSEEK_PROVIDER=fixture
.venv/bin/python -m pytest -q tests_py/test_m1_library_vertical.py tests_py/test_m2_capacity_and_24h.py
.venv/bin/python -m server.cli m1-demo --work-dir "$LAB/demo"
```

检查 `$LAB/demo/m1_report.json` 和 `m1_report.md`。每次新建 LAB，演示会重建其中的测试 DB，不得指向旧成果。对照点本地复核：两组测试 7 项通过；单独演示 3 个唯一可用录音、2 个离线自动关联、1 个仅本地、1 个仅平台、2 个发言槽共 4 句。**不是**联网匹配、模型创作、实际合成或全天渲染的成绩。另跑全量后端及前端回归并分别记结果：

```bash
.venv/bin/python -m pytest -q tests_py
npm ci
npm test
npm run build
```

没设备时的开发顺序：先补 [E-05](../ARCHITECTURE.md#e-05--编剧合同与一个必须先对齐的接口) 的真实格式模拟与逐句引用，再补 worker 准入和审批；随后把 [E-07](../ARCHITECTURE.md#e-07--时间线编译混音与音质) 的 600 秒测试带走到正式共用内核，补丢租约、导出中断和关机恢复。无论测试多绿，合成素材均不得作正式主带。

## N-02 · 设备、磁盘和第一次启动

首次使用五个全新、明确区分测试与生产的路径。设备记录 CPU 架构/核心、可分配内存、卷类型及空闲量、Docker Engine / Compose v2、镜像版本、系统时区、时间同步、反代路径和重启策略。先验证镜像在目标架构构建并能解码实际格式，不预设 ARM 一定能跑完。单机无需购置 GPU。

- `RADIO_HOST_MUSIC` → `/music`，worker 只读，先放获准的少量测试文件，不要直接接整库。核实设备和根标识，空挂载即停。
- `RADIO_HOST_STATE` → `/state`，本地持续可写卷，存 DB、语音缓存和任务状态。Web 当前启动会初始化数据库，不能简单把整个 state 设成只读。
- `RADIO_HOST_WORK` → `/work` 放临时工作与试听；`RADIO_HOST_BROADCAST` → `/broadcast` 放不可变成品，Web 只读。最终 staging 必须在发布目标同一文件系统。
- `RADIO_HOST_EXCHANGE` → `/exchange` 放出入包、收据、隔离区。不是媒体服务目录。B 类包装素材还需要明确位置、清单及只读挂载；对照 Compose 没有通用 `/assets` 卷。前端舞台在构建产物内，按 [`docs/MEDIA_STAGE_GUIDE.md`](../MEDIA_STAGE_GUIDE.md) 单独核对。

空间预估：160 kb/s × 86,400 ÷ 8 ≈ 1.728 GB/日（不含容器开销）。7 天成品 + 明日 + 一版重做就约 15.55 GB；还要计入常青、历史钉住版本、临时编码和备份。2,400 秒 24k 单声道 PCM16 干声约 115.2 MB，不含多次录制及来回 ZIP。按每个卷分别估算，建议峰值后仍剩 20%，不够先停制作，不清理正在播或可回退的版本。

手工从 [`.env.example`](../../.env.example) 在**空白试用环境**建立本机 `.env`，填五个预建绝对路径、匹配 ACL 的 `RADIO_UID/RADIO_GID`，`DEEPSEEK_PROVIDER=fixture`、`RADIO_BIND_HOST=127.0.0.1`、`RADIO_PORT=8713`。不复制生产密钥。对照版 `.env.example` 的 `RADIO_WORKER_POOL_ID` 与 `RADIO_WORKER_INTERVAL_SEC` 未透传到 Compose worker；上线前明确传入并在容器内只核对这两项。不要把完整配置或环境转储发到聊天。

```bash
docker compose --env-file .env config --quiet
docker compose --env-file .env build
docker compose --env-file .env up -d radio-web
docker compose --env-file .env ps
BASE=http://127.0.0.1:8713
curl -fsS "$BASE/healthz"
curl -si "$BASE/readyz"
curl -fsS "$BASE/api/v1/now"
```

等 Web 启动完再查。空库期望 200、503、`offline` 且无媒体地址。若意外出现旧节目或演示，先查目录映射；服务本身未启动先看 Web 日志与权限。这里的 503 不是要求启动常驻 worker 的信号。家庭访问只走受控局域网反代或家庭 VPN，外部访问须有访问控制与 HTTPS。

## N-03 · 少量录音验证入库与加歌

以下 Compose 操作在同一终端按段执行。定义一次性命令，不开启定时生产。即使只查状态，CLI 也会初始化所在环境的目录和数据库。容器内用容器路径。

```bash
radio() { docker compose --env-file .env run --rm --no-deps radio-worker python -m server.cli "$@"; }
radio --help
radio library-scan --music-dir /music --root-id default
radio library-summary
```

保存本次 `details[].recordingId`、差异分类、快照 ID。检查来源/标题/时长。若需模拟外部数据，先按 [`docs/NCM.md`](../NCM.md) 准备脱敏 JSON 放入测试 exchange，再运行 `radio library-enrich --from-fixture /exchange/ncm-fixture.json`；不需要平台时跳过。将 `RID` 设为实际候选值：

```bash
radio library-inspect --recording-id "${RID:?请先选择录音}"
radio matches-review --recording-id "$RID" --action list
```

仅在主人核对用途和版本后执行批准；首次不使用全量自动批准。候选锁定不是曲池批准。离线数据缺失可以只审本地信息。

```bash
radio library-approve --pool default --recording-id "${RID:?缺少确认的录音}"
radio library-summary
radio pool-capacity --pool default --budget-sec 2400
```

做 [P-04](../PRODUCT.md#p-04--主人加歌正常情况不填表) 的 20 文件演练，并在测试副本测改名、副本、同路径替换、换回旧内容、仅改 LRC、重复扫描、坏文件、暂时缺盘。核对审批与冷却没有悄悄变化。少量曲库应报告容量缺口，这时停在这里，不能为了继续而取消严格检查。素材不足可先用 N-01 的合成测试验证排期。

可选的 CSV 补充偏好按 [`docs/sample_pool_metadata.csv`](../sample_pool_metadata.csv)；`allowed_dayparts` 格内为逗号，整个字段用双引号包住，`energy` 是 0–1。先 `radio import-pool --pool default --file /exchange/pool.csv` 预览，全量对账后才考虑 `--apply`。导入偏好不得绕过录音审批，必须验证资格集合一致。

## N-04 · 编排、审稿、试音和资源释放

只在合格容量充足且池中都已获准时做。设 `D` 为目标播出日 `YYYY-MM-DD`，`R` 为该日未使用版本如 `r001`。`plan` 会写入冻结版本，**不是 dry-run**。实测先在隔离环境，用本地 fixture。

```bash
radio plan --date "${D:?缺播出日}" --rev "${R:?缺新版本}" --pool default --strict-capacity --budget-sec 2400
radio script --date "$D" --rev "$R"
radio library-inspect --recording-id "$RID"
```

抽查七时段、同艺人 OST、午夜两侧、首拍主唱、截止前新加曲和重排影响。`RID` 若未入选换为实际入选录音，选报告中的行 ID：`radio library-inspect --line-id "$LINE"`。核对每句真实证据与目标曲，不能只看数量。对照 [E-05](../ARCHITECTURE.md#e-05--编剧合同与一个必须先对齐的接口) 验证 `music_only`、错日、跨曲、错误格式、改一句不重做全天。留存稿件批准和版本记录。

使用当前预览工具时，`VOICE` 对应 `ch0713-ono-anna-test-v1`，`REF` 为 [`docs/COLAB.md`](../COLAB.md) 指明的合成参考摘要。先核对本地实际文件与摘要，不要用占位值。导出和回包工具在不同环境运行：现有运行镜像只拷入 `server/` 与前端，`tools/tts/` 需另备隔离的宿主检出和依赖，路径映射到同一试用 exchange，不能假定它已在 worker 镜像内。

```bash
radio export-tts --date "$D" --rev "$R" --voice-version "${VOICE:?试音配置}" --reference-id "${REF:?试音参考编号}" --purpose preview
```

按实际导出结果 `packs[].jobId/dir/lineCount` 逐包处理。把经核验的试音回包放在测试 `/exchange`，设 `PACK` 为容器内绝对 ZIP 路径，`JOB` 为该包导出任务 ID。此处只接受本轮明确标为预览的产物。

```bash
radio import-tts --job-id "${JOB:?导出任务号}" --zip "${PACK:?回包位置}"
radio jobs
radio status
```

预期试音不得得到正式资格；没有要配的行时不应创建空任务。仅当需要且有条件时，分别启用三项真实集成：网易云只读补全（失效退回本地）；DeepSeek 先一小批，核对模型、合同、用量和费用限制；Colab 先小包、断点再到整日，按 [`docs/COLAB.md`](../COLAB.md) 记录排队、冷启动、微批、GPU 型号/显存峰值、生成秒数、合成耗时、收件、重复入包和释放凭据。测 `RTF=合成墙钟秒/生成音频秒`，总窗口另含上传、排队和重试。外部无条件时继续用替身，不把云服务当 NAS 首次启动依赖。

## N-05 · 试听、正式内核与发布闸门

```bash
radio build-audition-10m --label "audition-$(date +%Y%m%d%H%M%S)" --duration-sec 600
```

每次使用新 label，旧同名目录会被重建。听 `/work/audition/` 下该次输出；对照样带是合成节奏和音符，只可验证时序，另测 [E-07](../ARCHITECTURE.md#e-07--时间线编译混音与音质) 中在 9.800 秒处进歌的构造用例（非现有样带的绝对时刻）。在独立隔离版换成已获准试音和歌曲后，再请第二个人盲听口播和前奏是否抢声，检查结尾、差异音量、房间声是否盖台。保存查验记录和音频指纹。

**停止线：M3 未通过、仍是 preview、未获准素材、只有部分事件或没有完整 QC 时，到此为止。** 不能把 audition、90 秒演示或 `render --max-events` 结果改名发布。后续在具备正式适配器和清晰授权后，另以正式任务验证 [E-06](../ARCHITECTURE.md#e-06--tts云端交换与本地审批) 审批，`validated` 后才能做下列独立操作。先在隔离发行环境演练。

1. `radio render --date "$D" --rev "$R"`。记录实耗、速度、内存、温度、磁盘峰值、QC 和状态 `ready`。验证 `day.m4a`、`cues.json`、`manifest.json` 及 `checksums.json`。检查 [E-07](../ARCHITECTURE.md#e-07--时间线编译混音与音质) 所有音频和语义断言，包括最后一秒及首拍。若只有探测时长，没有整带解码，仍不放行。
2. 确认日期、版本、回滚目标与批准后才执行 `radio publish --date "$D" --rev "$R"`。目标日未到时只在 `/api/v1/next-day` 观察预告，不改今天。空环境没有今天主带时仍是 offline。
3. 测试选定日生效后，核对 `/readyz` 为 200 和 `/api/v1/now` 中的实际版本。对照阶段预算，20:00 开始渲染到 22:00 预发布只有两小时，全天需至少 12 倍实时速度且尚未算复核。若达不到，调早制作或改渲染架构，不压缩质检。

## N-06 · 双设备直播、回听与舞台

从 `/api/v1/now` 复制当前已发布的 `mediaUrl` 到 `MEDIA`（以 `/media/` 开头的路径）。在源站和家庭反代各做一次。默认以下仅取头或少量字节。

```bash
curl -fsSI "$BASE${MEDIA:?请选已发布版本}"
curl -sS -D - -o /dev/null --max-filesize 16 -H 'Range: bytes=0-15' "$BASE$MEDIA"
curl -sS -D - -o /dev/null --max-filesize 4096 -H 'Range: bytes=999999999999-' "$BASE$MEDIA"
```

依次要求完整长度与 ETag、206 且 `Content-Length: 16` 和正确 `Content-Range`、416 且说明总长度。另测尾部 Range、匹配/失配 `If-Range`、过期版本和未来请求。反代不得把 206 改为整日下载。确认 UI 分页、字幕窗口与媒体指向同一日版。

1. 桌面 Chrome 与手机 Safari 或 Android 错开入台；首次等待 30 秒才点开，仍在直播点。建议家庭网验收指标：连续稳定 30 秒后设备直播位置差 ≤2 秒，字幕随各自实际音频，记录 10 次开机首声耗时和失败数。测量扣除观察时差，不宣称多房间无拍差。
2. A 回听，B 直播。A 点到第一拍，暂停、恢复、返回直播后立即暂停，旧回调不能重启。快速切字幕、节目单、专题，慢网无重复声音。断网重连和设备睡眠后遵守最后一次操作。
3. 23:59:50 至 00:00:20 同时测两端，含两天都叫 `r001`。B 换到新日，A 仍在旧版；A 返回现在后才进入新日。另测明日失约、常青循环、无备用与旧版已过期。
4. 横竖屏各看三轮完整循环、旋转切换、底部抽屉、纯净模式、锁屏与字幕。房间声单开与叠主带各听，核对总静音、暂停保留房间声、睡眠截止无残响。记录浏览器和系统对后台播放的限制。

## N-07 · 故障演练、备份与恢复

仅对可丢弃的测试环境注入故障：目录失联、空间不足、编剧超时、导出中断、缺包/重复包、渲染进程退出、失租、校验失败和重启。每次对照原播放指针、历史、缓存和任务、恢复次数及外部用量。要求当前有效节目不变、失租者不再写、重试不重复计费、不误报成功。分别验证 `20:00 ready → 重启 → 22:00 发布` 和迟启动追赶。

回退前核对该日期至少有一个仍完整的已发布历史版本。先查 `radio status`，按 [E-07](../ARCHITECTURE.md#e-07--时间线编译混音与音质) 复验旧版，再在试验环境执行 `radio rollback --date "$D"`，核对指针、音频、字幕与历史；没有旧版时保留好版本或转已验常青/离线。`radio cleanup` 默认只列候选，逐项核对回听与恢复保护，本开工单不做删除。

数据库用 SQLite Online Backup API 或 `sqlite3` 的 `.backup`；不裸拷正在写的 DB 文件。备份窗口暂停新生产，记录高水位、schema、日版指针和各文件摘要，一起保护选择的主带、事实、审批、语音缓存、交换收据和必要配置。源音乐单独备份，密钥单独管理。升级前和每日各保留一致快照，至少一份独立存放。恢复在新路径、相同兼容版本、无 worker 状态下进行；检查 `PRAGMA integrity_check` 为 `ok`、`foreign_key_check` 无行、抽查文件和审批，完成 N-06 后才切回。记录实际丢失窗口和恢复耗时。

## N-08 · 开启日常运行及交接

先在试运行环境受控执行 `radio worker-once`，它会执行到期任务，不是状态查询。检查当天、次日、错误和重启分支，关掉网络补全后仍有本地路径。实机连续两次成功生产不同服务日，至少一次真实跨午夜和一次恢复演练；对已启用的外部服务分别确认预算、审批、释放与失败替代。不满足时维持手工制作或预演。

通过后在生产环境复核卷、备份、当前与次日合法主带、时区和唯一 worker，再执行 `docker compose --env-file .env up -d radio-worker`。首次接管观察一次完整周期；异常可先 `docker compose --env-file .env stop radio-worker`，保留 Web 和已发布节目，先对账再重试。不要在常驻任务外重复启动第二个写入者。

日常只查三件事：今天播得对吗、明天有风险吗、曲库有需要决定的吗。按以下模板把**脱敏结果**追加到 [`docs/TEST_MATRIX.md`](../TEST_MATRIX.md)，保留未实测项，不提交媒体、个人路径或密钥：

```text
日期 / SHA / 关卡编号 / PASS、FAIL 或 BLOCKED
设备、版本、卷类型、输入类型（fixture 或获准实物）
操作与预期；实际结果；关键数值及本地证据编号
当前选择、次日选择、恢复目标；未验项、责任人、下一步
```
