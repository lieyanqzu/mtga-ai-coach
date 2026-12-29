# 万智牌白龙助手

一个面向《万智牌：竞技场》（MTGA）的本地 MCP 服务。服务读取详细日志和本机卡牌库，重建对局、轮抓及决策点。你选择的 MCP 客户端和模型负责生成建议，操作仍由玩家完成。

支持实时对局、离线复盘、轮抓牌池恢复、套牌战术笔记和可选的 Windows 白龙桌宠与对话气泡。

## 免责声明

本项目用于**学习与研究大语言模型在万智牌中进行复杂决策的能力**。

对局状态仅通过 MTGA 的详细日志重建，**不读取游戏进程内存，不注入游戏进程**；本机卡牌库用于提供牌名和规则文本。工具只提供分析与建议，**不会自动进行游戏**，选牌、出牌与攻防操作均由玩家完成。

**不建议使用本工具参与竞争级线上赛事。** 使用前请自行确认游戏平台及所在赛事对辅助工具的规定。

## 简洁版使用教程：交给 Agent

把本项目的 GitHub 仓库地址 `https://github.com/lieyanqzu/mtga-ai-coach`发给能在你的电脑上执行命令、连接 MCP 的 Agent，例如 Codex 或 Claude Code，并附上这句话：

> 请阅读这个项目，帮我安装并配置“万智牌白龙助手”，检查 MTGA 的详细日志和卡牌库，连接 MCP 并打开桌宠。我要打 BO1 标准构筑，请持续等待决策并给出建议，每局结束自动等待下一局，直到我叫停。

玩轮抽时，把最后的对局需求改为“我要玩竞技轮抽，请确认当前系列和赛制，预热卡池，打开桌宠准备选牌，抓完后帮我组牌并连续陪练”。安装、配置、连接检查和启动都可以交给 Agent；游戏中的选牌和出牌由玩家完成。

Agent 应先通过 `get_coach_status` 确认 MCP 已连接，再开始监听。如果当前客户端没有发现这些工具，先完成 MCP 配置并重新连接。

**直播或录制（OBS）**　让 Agent 启动桌宠并提供透明浏览器源。在 OBS 中添加「浏览器」来源，默认地址为 `http://127.0.0.1:18765/obs`，画布设为 `720×360`，即可透明叠加白龙和教练建议。桌宠需要保持运行，旁聊默认隐藏；更多设置见 [OBS 透明浏览器源](#obs-透明浏览器源)。

## Power Cube 轮抽

可以告诉模型「开始 Power Cube 竞技轮抽陪练，预热概览，跟踪每一抓，抓完帮我组 40 张主牌」。传统轮抽请说明是 BO3。

- 使用 `prepare_draft_set(expansion="POWERCUBE", event_format="PremierDraft", section="overview")` 预热一次。传统轮抽改用 `TradDraft`，Arena Direct 轮抽使用 `ArenaDirect_Draft`。也接受 `Power Cube`、`Powered Cube` 和 `Cube - Powered`。
- 活动名称含 Powered Cube 或 Cube Powered 等明确标识时自动识别。若日志没有活动名或只写 Cube，预热会为当前或下一场未明确系列的真人轮抽指定 Power Cube。普通 Cube 和 Planar Cube 不会自动当成 Power Cube。
- 17Lands 使用 `Cube - Powered` 专用统计，单卡与色组仅取对应赛制最近一期（`LATEST_EVENT`）。概览预热强制刷新，实时查询仅复用 5 分钟内的同赛制数据，不借用全历史或其他赛制。按实际卡包展示牌文、跟踪轮回和已抓牌池，不需要加载全系列分片。断网且没有缓存时可按本地卡牌库选牌。组牌时分别评估零费牌、一次性爆发、持续加速与调色。

## 标准 BO3 陪练与复盘

可以直接告诉模型「陪我打传统标准 BO3，局间给出换入、换出和先后手建议，提交后核对实际牌表，整场结束再复盘」。

- 启用详细日志后，换备会像调度一样触发决策。`get_sideboard_brief` 提供比分、库存、跨局公开信息和适用笔记。模型可用 `set_matchup_hypothesis` 单独记录推测，已展示的牌按各局同时可见的最高张数统计。
- `validate_sideboard_plan` 接受两个字典 `sideboard_in` 和 `sideboard_out`，键用完整牌名或编号字符串，值为正整数。默认试算，传入本次 `decision_token` 和 `publish=true` 后登记并尝试推送到桌宠。支持不等量换备。工具检查库存和赛事张数，对已知地牌和色源变化给出提示，复杂产费、同伴等特殊限制需另行核实。
- 在游戏内自行提交。教练收到客户端牌表及服务端确认后核对差异，按实际牌表计算下一局概率。日志缺失或总库存不一致时会标记未核实，暂停使用旧牌表计算。
- `get_match_review(match_index=3)` 复盘日志中第 3 场比赛，省略场次则查看当前场。用 `load_replay_log(match_index=3)` 定位后，可调用 `get_match_history(game_number=2, start_turn=1)` 阅读第二局战报。决策编号跨小局连续，包含换备请求。旧版本记录的决策号可能偏移。复盘后调用 `switch_to_live_mode()`。

## 实测范围与模型推荐

目前主要实测了 **BO1 标准构筑**和**竞技轮抽（PremierDraft／真人轮抽，BO1 对局）**。传统标准 BO3 已通过本地真实日志回放和模拟实时事件验证。其他赛制仍需要更多实战验证。

日常陪练推荐以下性价比最优的模型与推理强度组合：

| 模型 | 推理强度 |
| --- | --- |
| GPT 6.3 Astra（`gpt-6.3-astra`） | `low`（低） |
| GPT 6.2 Sol（`gpt-6.2-sol`） | `medium`（中） |

**轮抽结束后的构筑阶段**，建议切换到更高思考强度，完整核对牌池、费用曲线、协同、去除和色源，再确定最终套牌。组牌完成后，可以切回日常推荐强度进行实时陪练。

订阅额度较高的玩家可以尝试更高推理强度。更高强度通常消耗更多额度，也可能延长响应时间；真人轮抽和实时对局要兼顾倒计时。

## 安装与配置

推荐使用 Windows、[uv](https://docs.astral.sh/uv/getting-started/installation/) 和 Python 3.13。代码支持 Python 3.11 起的版本。桌宠所需界面依赖通过 `overlay` 可选项安装。运行服务本身无需配置模型 API Key。

1. 在 MTGA 的设置中开启 **Detailed Logs / Detailed Logs (Plugin Support)**，按客户端提示重启游戏。先打一局或进入练习对局，确保日志已有内容。
2. 在本仓库根目录执行以下命令。第二条会在临时目录中使用空日志测试连接，无需打开游戏。

```powershell
uv sync --extra overlay --locked
uv run --no-sync python -X utf8 scripts/check_mcp.py
```

3. 将下面的配置加入支持 stdio 的 MCP 客户端。把 `C:/projects/mtga-ai-coach` 改为本仓库的绝对路径。使用 `--no-sync` 前请完成上一步，更新依赖后先关闭旧服务并重新执行 `uv sync --extra overlay --locked`。只使用状态工具时，也可用 `uv sync --locked` 安装核心依赖。

```json
{
  "mcpServers": {
    "mtga-ai-coach": {
      "command": "uv",
      "args": ["--directory", "C:/projects/mtga-ai-coach", "run", "--no-sync", "mtga-coach-mcp"]
    }
  }
}
```

4. 重启客户端并调用 `get_coach_status`，确认已找到日志和官方卡库。若找不到，在上述服务配置中添加 `env` 对象，按下表指定路径。服务启动时如果尚无日志，生成日志后调用 `switch_to_live_mode` 重新探测。

| 变量 | 用途 |
| --- | --- |
| `MTGA_INSTALL_DIR` | 包含 `MTGA_Data` 的安装目录。默认检查工作目录和常用 Windows 安装位置 |
| `MTGA_LOG_PATH` | 指定 `Player.log` 或 `UTC_Log*.log` 文件。留空时自动选择，指定无效路径时不会读取其他日志 |
| `MTGA_RULINGS_PATH` | 可选的本地单卡注释 JSON 文件路径。默认读取用户目录下的 `.mtga-coach-rulings.json` |
| `MTGA_OVERLAY_PORT` | 悬浮窗本地端口，默认 `18765`。手动启动时两端要一致 |

中文版牌名依赖本机可选的 `BepInEx/extras/Raw_CardDatabase.mtga`。缺少时可能显示英文牌名或卡牌编号。日志解析和官方卡库查询无需安装 BepInEx。

## 如何使用

| 场景 | 可直接对模型说的话 | MCP 提示词 |
| --- | --- | --- |
| 实时陪练 | 开启悬浮窗陪练，连续打到我叫停 | `start_live_coach` |
| 轮抓 | 我要打某系列的快抓，请先按系列代码预热卡池 | `start_draft_coach` |
| 离线复盘 | 帮我复盘日志中第二局的调度和关键战斗 | `review_match_replay` |

**对局**　调用 `wait_for_my_decision` 等待决策。启用悬浮窗时，用 `push_and_wait` 推送建议并继续等待。请原样传递快照中的 `M#-D#` 或 `R#-P#-N#-S#` 令牌，切换模式或重启服务后重新获取。客户端的工具超时应大于单次等待时间，建议等待 25 秒。`toggle_overlay` 控制悬浮窗，也可运行 `uv run --no-sync mtga-coach-overlay`。使用窗口或无边框模式，按 Alt+Q 聚焦旁聊，Esc 返回游戏。

**决策过滤**　两种模式都会保留首次支付生命、下地后新增的合法操作和变化后的响应机会。默认 `aggressive` 会合并相同确认和无新增选择的部分过渡窗口。需要更多响应机会时指定 `filter_level="balanced"`，或用 `skip_noise=false` 关闭去噪。回放期间禁用实时建议推送。

**桌宠**　白龙形象会随待机、思考、建议、风险提醒和对局结束切换表情，并轻摇与眨眼。对话气泡显示操作、风险、理由和旁聊回复，长内容可用滚轮查看，输入栏保持在气泡底部。连续建议合并刷新，保留未发送的草稿；重复建议和状态更新保留阅读位置。拖动角色或气泡空白处移动窗口，点击角色收起或展开气泡，右键角色或点击气泡的 `⋯` 打开控制菜单。展开或收起时保持角色的位置，靠近屏幕边缘时气泡会调整方向。气泡收起后，新建议会自动展开。

在「外观设置」中，白龙大小可设为 50%～200%，透明度可设为 20%～100%，支持滑杆、数值输入和 `− / +` 按钮，精度为 0.1%。外观和位置会自动保存，省略参数再次调用 `toggle_overlay` 会保留你的选择。也可通过 `pet_scale`、`opacity` 显式调整，或在命令行使用 `--pet-scale`、`--opacity`。

「对话记录」保留最近 20 条完整建议，支持选择回看；Alt+← / Alt+→ 可翻看前后建议。输入框的 `↑` 发送旁聊，`✦` 或 Ctrl+Enter 触发立刻决策。置顶和关闭入口仍在控制菜单中。形象图片随安装包提供，运行时无需下载。

**牌库概率**　剩余数量与游戏报告不符或牌库含未识别牌时，显示偏差或未知数量并暂停精确概率。数量一致也不能证明每张牌的身份都已还原。

**轮抓**　开抓前确认系列和赛制，调用 `prepare_draft_set`，使用相同的 `expansion` 和 `event_format` 依次读取 `overview`、`WUB` 和 `RGMCL`。使用 `get_draft_state` 查看当前包，抓完后调用 `get_draft_deck_build_view`。简报使用精简规则，部分长文本会在选牌时补充。17Lands 的跨赛制统计仅供参考。真人单选的回执和卡包差分符合八人轮回时才显示轮回推测。轮抓日志缺少场次标识时，恢复结果可能不完整。

**决策依据**　套牌简报按本局牌表生成。战术笔记根据本局牌表匹配，使用时仍需核对实际对手和当前局面。限制赛按实际色源、曲线与可用牌组牌。`get_set_combat_tricks` 优先读取当前对局，无法确认时可显式指定系列和赛制。

**回放**　先调用 `load_replay_log()` 列出对局，再调用 `load_replay_log(match_index=2, stop_at_decision=3)` 定位第二局第三个决策。`match_index` 使用日志内局号，令牌中的 M 编号用于识别会话。用 `get_game_state` 和 `get_match_history` 查看详情，结束后调用 `switch_to_live_mode()`。本地也可用 `uv run --locked python -X utf8 scripts/replay_demo.py` 检查日志。

战报默认返回最近三回合的最后 80 条，并说明实际覆盖范围。长局可指定 `start_turn`、`end_turn` 和 `limit`（最多 200 条）；存在更早记录时，按返回的 `before_event` 游标读取前一页。分页时沿用同一回合范围，游标只适用于当前对局。内存保留最近 500 条历史，更早内容可通过离线回放定位。

<details>
<summary>按功能查看全部 22 个 MCP 工具</summary>

- 状态和复盘 — `get_coach_status`、`get_game_state`、`get_match_history`、`load_replay_log`、`switch_to_live_mode`
- 决策和战斗 — `wait_for_my_decision`、`get_prethink_brief`、`analyze_combat`
- 牌张和套牌 — `get_my_deck_brief`、`get_card_oracle`、`get_keyword_rules`、`get_deck_odds`、`save_deck_playbook`、`list_deck_playbooks`
- 轮抓和限制赛 — `prepare_draft_set`、`get_draft_state`、`get_draft_deck_build_view`、`get_set_combat_tricks`
- 悬浮窗和旁聊 — `toggle_overlay`、`push_and_wait`、`push_coach_message`、`poll_overlay_messages`

</details>

## OBS 透明浏览器源

1. 先启动桌宠，更新代码后请重新打开桌宠进程。`get_coach_status` 会列出本机浏览器源地址。
2. 在 OBS 的「来源」中添加「浏览器」，取消「本地文件」，URL 填 `http://127.0.0.1:18765/obs`。如果设置过 `MTGA_OVERLAY_PORT`，用实际端口替换 `18765`。
3. 宽度设为 `720`、高度设为 `360`，帧率可用 30。保留默认透明背景，删除自定义 CSS 里的不透明背景色。将来源放在游戏画面上方，在 OBS 中拖动或缩放，不需要色度键。建议用「游戏采集」捕获 MTGA，避免显示器采集把桌面白龙叠加第二遍。

待机时仅显示白龙。新消息抵达会显示操作、提醒和理由，长内容自动滚动。浏览器源每 400 毫秒读取一次当前画面，不会取走旁聊或同步桌面的输入框、菜单、历史回看和折叠状态。关闭桌宠也会停止本地网页服务。已加载的页面断线后会隐藏并重试。若打开 OBS 时桌宠还没启动，请先启动桌宠再刷新浏览器源。

| URL 参数 | 效果 |
| --- | --- |
| `bubble=0` | 仅显示角色，建议画布 `272×336` |
| `side=left` | 角色靠左，气泡在右侧 |
| `scale=75` | 画面缩放至适配尺寸的 75%，可设 1～100 |
| `opacity=90` | 整体不透明度 90%，可设 1～100 |
| `chat=1` | 同时显示当前玩家提问及标记为 `CHAT` 的回复，默认隐藏 |

参数只对当前来源生效，可组合使用，例如 `http://127.0.0.1:18765/obs?side=left&opacity=90`。不带参数时独立使用 100% 尺寸和不透明度。

**直播隐私**　默认页面不会收到旁聊输入或 `CHAT` 回复，但普通建议仍可能包含手牌和玩家提供的信息。`chat=1` 只控制是否显示旁聊。同机程序可以请求含旁聊的当前快照，切勿转发该端口。只想展示角色时使用 `bubble=0`。

## 管理战术笔记和单卡注释

### 套牌 Playbook

新安装不附带私人套牌策略。教练提示词会引导已连接的模型在局后或复盘时，根据当前已识别的构筑牌表总结赢法、调度、组合及结算顺序，并通过 `save_deck_playbook` 保存。实际写入取决于客户端是否执行工具调用。也可以直接告诉模型「根据这局牌表生成并保存战术笔记」，用 `list_deck_playbooks` 查看结果。

默认保留已有同名记录。需要更新时传入 `overwrite=true` 和完整的新内容。新笔记按同名牌张数计算交集与并集之比。双方有地牌数据时，非地牌占 85%，地牌占 15%。非地和综合相似度均须达到 60%，指挥官必须一致，已识别且不同的赛制不混用。旧笔记缺少数量时仍按非地牌名集合匹配。缺少原有非地牌时隐藏组合字段。用 `get_my_deck_brief` 可重新查看本局简报。

每小局首次提供完整决策上下文时重新匹配本地战术笔记。连续使用相同套牌时只省略重复牌文，保留精简的战术、调度和适用组合。同一小局内不会反复发送，随时可用 `get_my_deck_brief` 查看完整简报。

BO3 使用首局注册主牌匹配和保存笔记。可在 `save_deck_playbook` 的 `matchups` 参数中传入对阵列表。更新同名笔记时省略该参数会保留原列表，传入新列表会整体替换。以下是结构示例，实际张数应以自己的牌表为准。

```json
[
  {
    "matchup": "蓝白控制",
    "format": "Standard",
    "best_of": 3,
    "on_play": {"sideboard_in": {"点破咒语": 2}, "sideboard_out": {"乘势突袭": 2}},
    "on_draw": {"sideboard_in": {"点破咒语": 3}, "sideboard_out": {"乘势突袭": 3}},
    "adjustments": [
      {"trigger": "看到天顶盟星笼", "sideboard_in": {"量子设谜者": 2}, "sideboard_out": {"冷酷贷剑客": 2}}
    ],
    "games_played": 3,
    "games_won": 2
  }
]
```

先后手方案可以用 `condition` 注明适用条件。先后手基础方案相对注册牌表，条件调整相对基础方案。局间简报将每个候选方案独立换算为从当前牌表出发的完整进出，选定一套即可。条件是否满足由教练判断，样本数由保存者按实战记录填写。

### 外部单卡知识库

将下面的示例保存为用户目录下的 `.mtga-coach-rulings.json`，把示例牌名换成 `get_card_oracle` 返回的完整英文名。支持 UTF-8，牌名匹配忽略大小写。

```json
{
  "version": 1,
  "cards": {
    "Example Card": {
      "note": "施放前核对目标和附加费用。",
      "opponent": "对手控制该永久物时，留意其启动条件。"
    }
  }
}
```

- 每张牌至少填写一个非空字段。`note` 用于己方主牌简报及主动查牌，`opponent` 仅在确认对手控制该战场永久物时显示。
- 修改后重启 MCP 服务，用 `get_coach_status` 查看加载状态。文件缺失或格式错误时，服务继续提供卡库查询和通用计算。
- 仅加载可信的本地文件。命中的笔记可能随工具输出发送给模型。注释供参考，需核对规则原文和当前盘面。不要将私人数据提交到仓库。

## 多客户端存档

本机各客户端共用轮抓存档与战术笔记。请同时更新所有客户端，以便它们使用同一套文件锁和版本检查。锁文件会保留在存档旁。轮抓出现写入冲突时，检查 `get_coach_status` 并核对当前日志。笔记出现同名更新冲突时，先调用 `list_deck_playbooks` 重新读取。不同电脑之间的文件同步不受本机文件锁保护。

## 隐私和使用限制

- 服务只读游戏日志与卡库，不注入游戏进程，不执行游戏操作。日志事件可能缺失，战斗估算无法穷举隐藏信息和所有卡牌异能。请自行确认游戏服务条款和所在赛事的辅助工具规则。
- 日志、回放摘要、状态输出及旁聊可能含昵称、路径、手牌和套牌信息。MCP 客户端可能将工具结果发送给模型供应商。仅连接可信客户端。请勿公开原始日志、牌库、快照或私人聊天。
- 轮抓预热、冷缓存后台查询和战斗诡计查询会向 [17Lands](https://www.17lands.com/) 请求公开统计，参数包含系列、赛制或日期。普通系列缓存有效期 12 小时，时间表示本地获取时间。过期或跨赛制数据会标明来源。单卡排序用 300 局先验权重将小样本向本系列中位数收缩（样本至少 300 局的牌不足 10 种时参考 50%）。显示的 GIH 保留原值。
- 用户目录下的 `.mtga-coach-cache/` 保存评分和最近轮抓，`.mtga-coach-playbooks.json` 保存战术笔记，`.mtga-coach-overlay.json` 保存窗口设置。悬浮窗控制接口仅监听 `127.0.0.1`，同机程序仍可访问，请勿将其转发至网络。

## 开发与许可

测试和构建说明见 [贡献指南](CONTRIBUTING.md)。本项目按 [GNU GPL 第 3 版](LICENSE)（`GPL-3.0-only`）授权。分发修改版本时请遵守该许可的源代码提供等要求。

这是非官方项目，与 Wizards of the Coast 和 17Lands 无隶属关系。游戏商标、卡牌内容和第三方统计数据的权利归各自权利人所有。发行包不附带游戏数据库、原始日志或 17Lands 数据集。

## 致谢

感谢 [josharmour/mtgacoach](https://github.com/josharmour/mtgacoach) 为本项目提供灵感。

**龙娘立绘与表情素材**：感谢 [GPT娘 · 白龙（suhong11300/gpt-niang）](https://github.com/suhong11300/gpt-niang) 项目及形象包贡献者，为万智牌白龙助手提供龙娘立绘和表情素材。

这些美术资源按上游 MIT 许可使用，版权、固定上游版本和许可全文保存在 `src/mtga_coach/assets/gpt_niang/`，并随发行包提供。桌宠动画由本项目独立使用 Qt 实现，Pillow 负责按实际显示尺寸采样；上游 `native/figure.js` 的 AGPL 许可例外不涉及本项目使用的美术资源。
