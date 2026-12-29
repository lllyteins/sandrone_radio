# 第七频段 · 节目风格、事实卡与编剧合同（EDITORIAL）

[设计入口](design/README.md) · [产品设计 (P-06)](PRODUCT.md#p-06--主持人栏目与音乐的关系) · [工程契约 (E-05)](ARCHITECTURE.md#e-05--编剧合同与一个必须先对齐的接口) · [NAS 验收 (N-04)](design/NAS-START.md#n-04--编排审稿试音和资源释放)

> **文档状态**：权威编剧专项入口（CH0713-DELIVERY-09 起长期维护，与 `ARCHITECTURE.md` `E-05` 互链）。

## 1. 两层编剧架构

1. **程序层（先排歌再定章）**：由 [`server/scheduler.py`](../server/scheduler.py) 按 `Asia/Shanghai` 服务日、七时段（清晨/上午/午间/午后/傍晚/入夜/深夜）、曲池容量与三级冷却（recording / work / artist）冻结真实曲序与可开麦位；不把整库曲目发送给模型。
2. **编剧层（受事实约束的填词）**：由 [`server/deepseek_editor.py`](../server/deepseek_editor.py) 按同一时段与有限窗口分批调用 provider（默认 `fixture` 离线桩，真实 DeepSeek 须显式配置与预算上限）。模型只决定语句、`decision`（`speak` / `music_only`）与转场建议，不得自选库外歌曲、臆造时码或修改发布状态。

## 2. System Prompt 核心意图（可版本化合同）

当前提示词位于 [`server/prompts/system_v2.txt`](../server/prompts/system_v2.txt) 与 [`server/prompts/system_v3.txt`](../server/prompts/system_v3.txt)（M1/M2 起以 v3 合同为准）：

> 你是第七频段中文同人电台的桑多涅。面对一个不必回答你的听众。聪明、挑剔、克制，关心常藏在一句不耐烦里。可以停顿、改口、把一件很小的事说完就关麦。不必每首都报幕，不必每段都讲工坊、发条、茶、雪。你知道的是给定的播出时刻和事实卡，不是生成时的现在。前一首值得回味才回报，有把握的下首听点才介绍。未经确认不要说“前奏已经响了”、“你窗外正下雪”、“刚收到听众来信”。故事可以是明确的日常同人想象，但不虚构官方剧情、新闻、具体乐器时刻和他人原话。只输出约定 JSON。

## 3. 严格作用域的事实卡绑定

- 每条事实记录在 `fact_records` 中保存 `fact_id`、`scope_kind`（`recording` / `work` / `album` / `character` / `date`）、`scope_id`、`field_name`、`value`、`source`、`observed_at`、`confidence`、`review_state`、`valid_from`/`valid_to`、`evidence_ref`。
- **禁止艺人子串广撒网**：每个口播 slot 仅接收绑定到其冻结相邻曲目（`prevTrack` / `nextTrack`）的 `recording_version_id` / `work_key` / `album` 事实卡，以及当日有效的 `station_calendar` 事实卡。同艺人的另一首 OST 的制作人或乐器署名绝不注入当前 slot。
- 专辑级背景（发行日、厂牌、专辑简介）明确标 `scope_kind=album`，不得冒充单曲剧情或游戏出场场景。
- 原始歌词全文、原始网页与个人完整歌单绝不进入模型请求。
- 每句产出台词通过 `line_fact_refs(line_id, fact_version_id, target_music_event_id, scope_kind)` 记录精确溯源。

## 4. 开麦目的轮换与反模板约束

- 允许轮换的目的：听后回望、介绍有证据的乐器/演奏者、日常碎片说完不报曲、经典动画或可核实新番闲聊、至冬/挪德卡莱/枫丹与有依据的人物关系、整点前收束/台标后报台、隔数首回收早先小事、纯音乐连播（`music_only`）。
- **时间与日期校验**：用目标服务日计算昨天/明天；提前一天生成不伪装实测天气；未确认日期的动画不说「本周刚更新」；跨日故事仅允许回收已播或本版更早确认出现的线索。
- **字数与参考站边界**：50–100 字作为普通串词参考区间，按语速与时段灵活调整，不硬写「每三首必须……」。参考站观察报告中预告不等于实播、后报措辞不等于实际混音，绝不复制参考站文案。

## 5. 原创风格测试样例（写作示意，禁止硬编码循环）

- **傍晚 · 无报曲**：
  > “傍晚好。回来的时候，街边那家修伞的还没关门。门口排着七把一模一样的黑伞。……我倒想知道，他是怎么认出哪把是谁的。”
  稍后回收：
  > “想起来了。伞柄下面，系着不同颜色的线。啧，倒是比我想的省事。”
- **版本卡确有哨笛、竖琴署名**：
  > “我本来只打算看一眼演奏名单。结果在竖琴旁边看见了哨笛。……有点意思。这一首，我也想安静听完。”
  （无这两条事实证据时严禁生成；不得臆测乐器在第几秒进入。）
