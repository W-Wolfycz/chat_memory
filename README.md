# ChatMemory 2.1

把群聊和私聊的每一条消息存下来，再让你的 Bot 用这份存档当上下文。

从 1.x 的"每条消息按实例各存一份"，到 2.0 的"一条消息只存一份、三个 BOT 共享同一份事实"，再到 2.1 的"只保留合并存储一套读写"——这条合并存储的路拆过好几版设计、也踩过双写丢正文的坑，现在只走一套表。

- 版本 `2.2.0` ｜ 平台：NapCat（`aiocqhttp`）、`qq_official` ｜ AstrBot `>=4.16,<5`
- 仓库：<https://github.com/W-Wolfycz/chat_memory>

---

## 0. 前置配置：开启平台自身消息上报

CM 要记录**你自己说了什么**——分段回复的每一段、平台改写后的正文、这句话到底发没发出去——这些只有平台回显能给。发送那一刻，插件只知道"准备发什么"。

**怎么做**：

1. **NapCat 侧**：打开「上报自身消息」（`reportSelfMessage`，对应 OB11 的 `message_sent` 事件）。
2. **插件侧**：`sent_capture_history` 保持关闭（`false`）。它是"发送后去拉群历史"的兜底，只有回显用不了时才需要开。

**怎么确认生效**：启动日志里会有 `已订阅平台自身消息回显（platform=BOT1…）`，每个实例一条；查询台里能看到自己的回复分段和送达状态。一直订不上时插件会提醒你一次。

**不开会怎样**：存档照常（别人说的、事件、工具调用都不受影响），但 BOT 说过的话只剩"发送前的全文"（一轮多段时按顺序拼成一段）——看不到真实分段，也判断不了那一句到底发没发出去。

---

## 1. 功能概览

| 你想要的 | CM 给你的 |
|---|---|
| 不丢聊天记录 | 每条消息即时落库：正文、发送者、时间、@/引用/转发、图片语音等形态、人格、所属轮次 |
| 多个 BOT 别重复存 | 一条群消息只存一份，三个 BOT 共享同一份事实，各自视角（谁发的、属于哪轮、什么状态）单独记 |
| 让 BOT 记得上下文 | 可选接管：CM 成为唯一上下文源，按轮取、跨会话/整群/按人格，重启也不丢 |
| 随时查历史 | 自带查询台：检索、工具调用、媒体回看、数据库体检 |
| 媒体别丢 | 图片/语音/视频/文件落盘，同一张图只存一份，按保留期与总量自动清理 |

---

## 2. 安装

1. 插件目录放到 `data/plugins/chat_memory/`，重载插件。
2. 首次加载自动建库：`data/plugin_data/chat_memory/chat_memory.db`。
3. 依赖见 `requirements.txt`（`sqlalchemy[asyncio]`、`aiosqlite`、`aiohttp`、`Pillow`、`quart`、`tzdata`）。
4. 按 §0 打开平台自身消息上报。

---

## 3. 从 1.x 升级

**`2.1` 起只保留合并存储**：`chat_memory_records` / `chat_memory_tool_records` 不再建表、不再迁移、不再读写。

```
1.x  ──▶  2.0.x（双写，旧表+新表同时写）  ──双写跑一段时间──▶  2.1（只写新表）
```

- **从 1.x 直接升到 2.1 会丢一段历史**：2.1 不写旧表，合并存储里没有双写期之前的数据。要么先升 2.0.x 让双写跑一段时间，要么接受旧历史只在库里躺着、本插件不再读它。
- 升级是自动的：加载时检测合并存储结构版本并迁移，消息行号不变。
- **旧表不会自动删除**：`chat_memory_records` / `chat_memory_tool_records` 留在数据库文件里，占用空间但不影响运行，需要腾地方时自己用 SQLite 工具删掉。
- 双写期间磁盘占用会翻倍（两份数据），2.1 停写旧表后不再增长。

详细信息见 [CHANGELOG](CHANGELOG.md) 的 2.2.0 段。

---

## 4. 常用配置示例

**只想存档，不碰上下文**（最省心）
```text
context_takeover.enable = false
```

**让 CM 当唯一上下文源**（私聊/群聊各自记忆）
```text
context_takeover.enable = true
context_takeover.clear_native_history = true     # 别让两套上下文打架
context_takeover.limit_rounds = 30
context_takeover.llm_status_filter = ["llm_success"]
```

**群聊整群感知**（Bot 知道群里大家在聊什么）
```text
context_takeover.enable = true
context_takeover.full_group = true
context_takeover.include_content_kinds = ["text", "image", "emoji", "event"]
context_takeover.limit_rounds = 60
```

**按人格隔离**（同群多个 BOT，各记各的）
```text
context_takeover.filter_by_persona = true
```

**跨会话，但群聊不串味**（只在私聊里想起这个人在别处说过的话）
```text
context_takeover.cross_session = true
context_takeover.cross_session_private_only = true
```

**媒体归档**：`media_archive.enabled = true`（默认），保留期 `retention_days = 30`、总量上限 `max_total_mb = 2048`。视频默认不归档（`include_video = false`）。

同一组下还有两项控制图片怎么进上下文：`keep_image_caption = true`（默认）留存主模型不支持识图时 AstrBot 生成的图片描述，历史记录里的图片因此带内容说明；`image_read_tool = false`（默认）决定是否给模型一个按图片编号回档看原图的工具——**只有主模型本身支持识图时才会注入**，主模型不识图时开了也不生效（AstrBot 只会把工具取回的图交给能识图的模型）。图片本体始终不进上下文。

完整配置项（含说明与默认值）见文末 §9.1。

---

## 5. 查询台使用

AstrBot → 插件 → ChatMemory，三个页面：

- **数据概览**：记录/会话/用户/工具/媒体计数、近 30 天活动、状态分布、数据库体检。
- **记录查询**：8 个筛选 + 关键词；卡片上直接标出内容类型、群聊与否、是否已撤回；高级模式还能按 persona 收窄、看到"这一轮配没配上"。
- **工具调用**：Bot 调过哪些工具、参数与结果、属于哪一轮。

三种模式：只读（默认）/ 高级只读 / 删除（软删除与恢复，只在插件实时库可用）。数据源可以切成只读副本，切走后写操作自动禁用。

---

## 6. 记录内容

一句话：**一条物理消息一行**，另记"每个 BOT 是怎么看待这条消息的"。

- **消息本身**：正文、发送者与显示名、平台时间、@/引用/转发、媒体形态、是否被撤回/删除。
- **每个 BOT 的视角**：谁发的（`role`）、属于哪一轮、这一轮的 LLM 状态与发送状态、哪个 persona 处理的。
- **一轮回复可以是多段**：同一轮的多段回复会按平台顺序拼回一句（查询台与上下文都是合并后的样子）。
- **事件也有记录**：禁言、成员变动、撤回、戳一戳、表情回应等作为"事件行"存在，不当成谁说的话。

---

## 7. 常见问题

**自己的回复在存档里显示不全 / 只有一段？**
先看 §0 的回显有没有开；启动日志里没有"已订阅…回显"就是没开。

**查询台空白 / 打不开？**
检查插件实时库路径是否存在；数据源被切成别的只读副本时写操作会禁用（只读仍可查）。

**上下文很长、回复变慢？**
调低 `context_takeover.limit_rounds` 或设 `max_context_chars`；群聊整群模式（`full_group`）消息量大，建议从 60 轮起试。

**BOT 记不住自己刚说过的话？**
看查询台里那段回复有没有"已配对"标记；没有的话多半是回显没到（§0），或那一轮在发送后 60 秒内还没认领到轮次。

---

## 8. 已知限制

1. **看不到双写起点之前的历史**：合并存储从双写那天开始记，更早的记录留在旧表里，本插件不再读。
2. **自己发言的形态依赖回显**：宽限内没认领到轮次的段只写物理行，这一轮会退回"草稿正文"（同一轮多段时按序拼接）。
3. **上下文窗口是"最近 N 轮"**：超限时按 `context_takeover.retain_ratio` 回退到块对齐的起点再补满，前缀缓存命中率约等于该比例；`100` 等于逐条裁剪。开启 `cross_session` 时窗口起点**按会话各记一份**（每个会话记住自己在窗口里的最早一条），所以跨会话池里各会话的消息序号从 1 数起、量级差上千倍也不会互相挤掉——缓存收益与单会话时一样。
4. **旧表仍在库里**：`chat_memory_records` / `chat_memory_tool_records` 停用但不自动删除，需要腾空间时自己清理。

---

## 9. 附录

### 9.1 完整配置项

| 键 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `max_content_length` | int | `0` | 单条正文落库上限（0＝不截断） |
| `auto_cleanup_days` | int | `0` | 自动清理阈值（0＝不清理） |
| `log_with_bot_id` | bool | `false` | 日志前缀加 `[platform:{platform_id}]` |
| `sent_capture_history` | bool | `false` | 发送后拉群历史（回显的兜底） |
| `context_takeover.enable` | bool | `false` | 接管上下文 |
| `context_takeover.cross_session` | bool | `false` | 跨 UMO 取数（窗口起点按会话各记一份，各会话不会互相挤掉） |
| `context_takeover.cross_session_private_only` | bool | `false` | 只在私聊里跨会话（群聊只读当前群）；勾了 `cross_session` 才显示 |
| `context_takeover.cross_session_blacklist` | list | `[]` | 黑名单 `G:<群号>` / `F:<用户号>` |
| `context_takeover.full_group` | bool | `false` | 整群取数（不限当前用户） |
| `context_takeover.limit_rounds` | int | `30` | 窗口上限（只选 `llm_success` 时按轮，否则按消息条数） |
| `context_takeover.retain_ratio` | int（滑块 1~100） | `80` | 超限时回退到这个比例再让新消息补满；起点在块内不动，前缀缓存命中率 ≈ 该比例。`100` = 关闭块对齐 |
| `context_takeover.max_context_chars` | int | `0` | 上下文字符上限（0＝不限） |
| `context_takeover.llm_status_filter` | list | `["llm_success"]` | 取哪些 LLM 状态（`["no_llm"]`＝空值） |
| `context_takeover.include_content_kinds` | list | `["text"]` | 内容白名单 |
| `context_takeover.event_kinds` | list | 全部 8 类 | 事件子类白名单 |
| `context_takeover.recall_skip_context` | bool | `false` | 撤回消息不进上下文 |
| `context_takeover.include_all_match` | bool | `false` | 白名单全含 / 任一 |
| `context_takeover.clear_native_history` | bool | `true` | 清原生历史 |
| `context_takeover.fallback_to_native_on_empty` | bool | `false` | 取不到时回退原生历史 |
| `context_takeover.filter_by_persona` | bool | `false` | 按当前 persona 过滤 |
| `context_takeover.keep_tool_turns` | int | `2` | 工具段回放轮数 |
| `media_archive.enabled` | bool | `true` | 归档开关 |
| `media_archive.include_video` | bool | `false` | 归档视频 |
| `media_archive.retention_days` | int | `30` | 保留天数 |
| `media_archive.max_total_mb` | int | `2048` | 归档总量上限 |
| `media_archive.keep_image_caption` | bool | `true` | 留存图片描述，历史记录里的图片带内容说明 |
| `media_archive.image_read_tool` | bool | `false` | 允许模型按需看原图；**仅主模型支持识图时才注入**，开启后每张图多消耗 token |

### 9.2 表结构（合并存储，结构线 6）

| 表 | 粒度 | 关键列 |
|---|---|---|
| `chat_memory_messages` | 一条物理消息一行 | `msg_uid`(PK)、`seq`、`platform_seq`、`content`(模板)、`content_kind`、`relation_data`、`recalled_at`、`deleted_at` |
| `chat_memory_message_bots` | 每实例参与行 | 唯一键 `(msg_uid, platform_id, self_id, conversation_id)`；`role`、`llm_status`、`send_status`、`persona_id`、`target_id`、`turn_id`、`platform_message_id` |
| `chat_memory_reply_messages` | 一轮一条草稿 | `turn_id`(PK)、`umo`、`conversation_id`、`content`、`content_kind`、`llm_status`、`send_status` |
| `chat_memory_tool_calls` | 每次工具调用 | 唯一键 `(turn_id, call_index)` |
| `chat_memory_session_seq` | 会话序号计数器 | `(platform_name, message_type, session_id) → last_seq`，只增不减 |
| `chat_memory_group_names` | 群名快照 | `(platform_name, session_id) → group_name` |
| `chat_memory_shadow_meta` | 结构元信息 | `schema_version` / `dual_write_started_at` / `shadow_migrate` |

概念三条：**物理消息**（一行）／**参与行**（每个 BOT 的视角）／**轮次**（`turn_id` 把提问、回复、工具调用绑在一起）。

### 9.3 对外查询 API（Python）

```python
cm = context.get_registered_star("chat_memory")
rows = await cm.query_history(umo, cid, user_id="10001", limit=20,
                              llm_status=["llm_success"], content_kind=["text"])
rounds = await cm.query_rounds(umo, cid, user_id="10001", limit_rounds=10)
# → [[user_dict, assistant_dict], ...]，assistant 侧是合并后的一轮回复
```

| 方法 | 读源 |
|---|---|
| `query_history` / `query_rounds` | 合并存储（唯一读源） |
| `query_history_v2` / `query_rounds_v2` | 与上一行等价（保留下来的显式入口，老调用方不必改） |
| `build_takeover_contexts` | 复用接管配置拼上下文（不写库、不清原生历史） |
| `get_shared_store_status` | 只读状态：`schema_version` / `expected_schema_version` / `dual_write_started_at` |
| `count_unrendered_tokens(text)` | **同步**：统计正文里残留的已知内部 token（`{"⟦CM_IMAGE": 2}`），空字典＝渲染干净 |

四个查询方法都支持 `skip_recalled=True`：跳过被撤回的消息（默认 `False`，与旧版行为一致）。
**长期记忆、画像这类"落库"型消费者应当开启**——否则撤回内容会被当成正常发言永久存进下游，
事后无法与真实发言区分。

注意：`since`/`until` 按 UTC naive 解释；返回的 `created_at` 是配置时区的 naive 字符串，做游标请用 `created_at_utc`。2.0 起返回 dict 不再有 `reply_group`（按 `turn_id` / `segments` 归组）。

### 9.4 查询台 Web API

前缀 `/api/plug/chat_memory/`：`about`、`snapshot`（锁定当前库快照）、`settings`(GET/POST)、`health`、`overview`、`facets`、`query`、`record`、`soft-delete`、`restore`、`tools`、`group-names`、`personas`、`media/<id>`、`export`、`export/<file>`。除软删除/恢复/导出/保存设置外全只读。

### 9.5 钩子与写入时机

| Hook | 优先级 | 用途 |
|---|---|---|
| `event_message_type(ALL)` | 2000 | 学平台实例、确认自身消息回显订阅 |
| `event_message_type(ALL)` | 1000 | 入站消息 / 事件通知捕获 |
| `on_llm_request` | 默认 / `-100` / `-1000` | 补捕获、升 `llm_pending`、接管上下文、当前轮焦点 |
| `on_llm_tool_respond` | — | 工具调用落库 |
| `on_decorating_result` | 10000 | 写本轮草稿行、记发送侧账本 |
| `after_message_sent` | — | 标记 `send_attempted` |

自己的消息靠 **push 回显**（主）与 **pull 拉群历史**（兜底）进入合并存储；撤回通知先于消息落库时按 0.5/1.5/3/8 秒退避重试。

### 9.6 外部只读读者契约

给只用 `mode=ro` 打开的独立进程：

```sql
SELECT msg_uid, seq, platform_name, message_type, session_id, sender_id, sender_nickname,
       platform_timestamp, content, content_kind, relation_data, platform_seq,
       recalled_at, deleted_at, created_at
  FROM chat_memory_messages WHERE deleted_at IS NULL ORDER BY seq;

SELECT msg_uid, platform_id, self_id, conversation_id, umo, role, platform_message_id,
       turn_id, llm_status, send_status, persona_id, target_id, raw_timestamp
  FROM chat_memory_message_bots WHERE COALESCE(turn_id, '') <> '';
```

- `content` 是**模板**：`⟦CM_AT:n⟧` 等占位符要按 `relation_data` 渲染后再用（渲染逻辑在 `relation_codec.render_content_template()`，纯函数，可照抄）。已知 token 清单见 `relation_codec.KNOWN_CONTENT_TOKENS`，渲染后自检用 `count_unrendered_tokens()`（返回空字典＝干净）；**跨插件不要直接 import 子模块**（会 ModuleNotFoundError），走插件实例的同名方法：`cm.count_unrendered_tokens(text)`（同步）。遇到不认识的 token 建议计数告警，不要静默吞掉。
- 图片在渲染结果里是 `<cm_image id="媒体编号">描述</cm_image>`（无描述时 `<cm_image id="媒体编号"/>`），编号即 `relation_data.media[].id`。**自行渲染时拿不到描述文本**——描述存在 `chat_memory_media_archive_caption` 表，按编号可取；不取也只会得到不带内容的标签，不是错误。
- 消息表没有"收/发"之分：谁发的看 `sender_id`，是不是本实例发的看参与行 `role`。
- `seq` 只增不减、**允许空洞**（删除与并发观察会留空号）；不要用 `rowid` 代替。
- 幂等键用 `msg_uid`，不要用 `(content, 时间)`。
- `schema_version` 变化就当结构变了，重新校验列清单。

完整契约（稳定面/内部面、游标分区、多 persona 可见性、撤回与草稿行语义、上线自检清单）见 [docs/V2_READER_CONTRACT.md](docs/V2_READER_CONTRACT.md)。

### 9.7 版本与结构

- 插件版本 `2.2.0`；合并存储结构线 `6`。
- 结构变更走 `SHADOW_MIGRATIONS` 累积迁移，不丢弃重建；起点时间 `dual_write_started_at` 随迁移保留。
- 后续路线：删旧表与旧索引（本版只停用不删）→ 合并存储结构线继续演进。
