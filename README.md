# astrbot_plugin_self_model 自我模型

给 AstrBot 人格一份「此刻的我」和一份「我是谁」——不是又一个记忆插件，而是让 bot 在每次说话前都知道：我现在什么心情、最近发生了什么、我怎么看自己。

## 它做什么

三块状态全部落盘，每次 LLM 请求前（带 mtime 缓存）读一次并注入 system prompt：

| 文件 | 内容 | 谁来写 |
|---|---|---|
| `mood.json` | 空境：mood / energy / focus | 配合「每日回顾」类插件写入，也可以自己改 |
| `self_model.md` | 第一人称自述（我是谁 / 我怎么看他 / 我最近在意的 / 我不想变成的） | **每周由 LLM 自己重写一次**，基于旧自述 + 重要记忆 + 近几天日记 |
| `curiosity.json` | 「想知道但还没弄明白的事」3 条 | 每次重写自述时顺带生成，注入时按天轮换 |

注入块形如：

```
[此刻的我]
心境：平静，有点没力气，心里惦记着装机
惦记着的：他电源到底定了没
最近发生的事：
- ...
你对自己的认识：
## 我是谁 ...
以上是你自己的状态和自我认识，不是任务说明。说话时自然带着……
```

## 命令

| 命令 | 说明 |
|---|---|
| `/自我` | 查看当前自述 |
| `/心境` | 查看此刻心境、精力与惦记的事 |
| `/重写自我` | 立即触发一次自述重写（平时按计划每周自动跑） |

## 配置

| 项 | 默认 | 说明 |
|---|---|---|
| `inject_sessions` | `[]` | 注入的会话列表（`platform:MessageType:id` 格式） |
| `only_owner` | `true` | 只在上述会话注入；关掉则所有会话都带心境 |
| `max_inject_chars` | `720` | 自述注入截断长度（优先保留前两节） |
| `rewrite_weekday` / `rewrite_time` | `6` / `23:40` | 每周重写时间（0=周一） |
| `owner_id` | — | 主人用户 ID，用于从知识库筛「TA 的记忆」（对应记忆 metadata 的 `owner_user_id`） |
| `provider_id` / `provider_model` | `deepseek` / `deepseek-chat` | 重写调用的 Provider 与模型 |
| `keep_previous` | `true` | 重写前备份旧自述为 `self_model.prev.md` |

## 记忆来源

插件自动选择 AstrBot 内置知识库（`data/knowledge_base/` 下 `doc.db` 条目最多的那个），读取格式约定为 `memory: <内容>` 行 + metadata 中 `owner_user_id` / `importance` / `domain` 字段——与 astrbot_plugin_memory_split（长记忆拆分为原子事实）产出的格式一致。没有这些字段时对应部分会静默留空，不影响其余功能。

## 安装

把本目录放进 AstrBot 的 `data/plugins/` 后重载即可。首次启动会在 `data/plugin_data/astrbot_plugin_self_model/` 写入一份种子自述，可自行编辑（或者让 `/重写自我` 改掉它）。

## 说明

- 只做「让 TA 更像一个连续的自己」，不承诺任何意识层面的东西。
- 重写 prompt（人设核心、四个小节标题）在 `main.py` 顶部的 `REWRITE_PROMPT` / `CURIOSITY_PROMPT`，按你的人格改。

## License

MIT
