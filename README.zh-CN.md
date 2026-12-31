# Hermes Adaptive Model Router

[English](README.md) · **简体中文**

**先看看不同任务适合哪个模型，再决定要不要切换。** 这个 Hermes Agent 插件会记录路由建议，供你和网关实际使用的模型对照。比如，查询状态和排查跨文件故障可能得到不同建议。影子模式下，原来的模型照常回答。

![用户请求仍交给当前模型，另一条路径用脱敏样本生成模型建议，不会自动切换。](docs/images/overview.svg)

为 **Hermes Agent v1.1.2**（`d8778557`）和旧版 **v0.21.5** 提供各自的补丁。自动切换模型仍处于关闭状态。

> **数据边界**　下方安装示例显式关闭采集，默认允许的平台列表为空。开启影子采集后，所选的 HTTP 引擎可能收到每个合格回合最多 1,200 字符的脱敏片段。`rules` 只使用本地特征。

[离线试用](#离线试用) · [启用影子采集](#启用影子采集) · [生产验证证据](#生产验证证据) · [停止采集](#停止采集)

| 到达网关的回合 | 插件行为 |
| --- | --- |
| 用户在允许的平台上发送符合条件的消息 | 核对回合来源，消息通过隐私检查后，将一次路由观测加入队列。v1.1.2 仅放行经核验的实时飞书消息。 |
| 子代理、内部通知、后台审查或续接回合使用同一平台 | 在构建路由摘要前拒绝该回合。来源缺失或未知时也拒绝。 |
| 所选引擎超时、出错或队列已满 | 丢弃建议或样本，网关仍使用已配置的模型处理该回合。 |

## 离线试用

CI 使用 Python 3.11。获取源码后，在本地仓库运行下列测试。测试仅依赖标准库，运行时无需凭据、网络或运行中的 Hermes。

```bash
git clone https://github.com/INEEDBUG/hermes-adaptive-model-router.git
cd hermes-adaptive-model-router

python3 tests/test_router.py
python3 tests/test_turn_boundary.py
python3 tests/test_state.py
```

想了解实际记录的字段，可以查看[合成的影子记录](examples/shadow-record.example.json)和[合成的拒绝计数](examples/skipped-turn-counters.example.json)。

## 离线比较双模型复核

[复核时机对比](docs/async-review.md)包含后台审查、串行复核和并行预取。在下方命令中加上 `--timing` 可以区分提交前拦截与事后发现的错误。

[200 道模拟题对比](docs/cloud-pair-replay.md)中，Flash 单判命中 183 题，加 Luna 复核命中 185 题。加 Astra 复核时，不限时命中 193 题，两段共用 3 秒则命中 178 题。

```sh
python3 tools/replay_cloud_pair.py examples/cloud-pair.jsonl.example
```

可以分别比较 Flash 单判、复核模型单判和两者串行复核。组合方案只在 Flash 建议用快模型时请求复核。双方的快模型分数都达到 0.65 才通过，任一环节失败就保留强模型。工具只读文件或标准输入，输出汇总计数，不调用模型，也不改动 Hermes。

每行 JSON 需要唯一正整数 `id`、预期路线 `expected`（`fast` 或 `strong`）、`flash` 和 `reviewer` 两个判断。每个判断含 0 到 1 的快模型分数 `score` 和耗时 `ms`，失败填 `null`。请只使用模拟任务的分数。工具会拒绝额外字段。

`raw` 不限时，`deadline` 在两段合计超过 3000 毫秒时保留强模型。示例中组合不限时答对 4/4，限时答对 3/4。第 1 行刚好 3000 毫秒，仍然通过，第 3 行超出 1 毫秒。看 `under` 可知多少强模型任务被误降级，看 `over` 可知多少快模型任务被误升级。

## 启用影子采集

在源码检查通过前保持采集关闭。从路由器仓库根目录运行下列命令。已有部署请参考[受控部署手册](docs/controlled-production-convergence.md)。

1. **验证回合来源。** v1.1.2（`d8778557`）使用[对应补丁](patches/hermes-v1.1.2-turn-origin.patch)。如已应用补丁，只运行最后一条检查命令。

   ```bash
   hermes_root=/path/to/hermes-agent
   patch_file="$PWD/patches/hermes-v1.1.2-turn-origin.patch"

   (cd "$hermes_root" && patch --dry-run --batch -N -p1) < "$patch_file" &&
   (cd "$hermes_root" && patch --batch -N -p1) < "$patch_file" &&
   python3 tools/check_turn_origin_patch.py --hermes-root "$hermes_root"
   ```

   检查工具通过安装标记 `install-stamp.json` 或 Git 提交识别 v1.1.2。官方标签中的 `pyproject.toml` 仍写着 `1.0.6`。退出码 `0` 表示源码集成通过检查。若返回 `3`，保持采集关闭并处理不匹配。升级 Hermes 后应再次检查。

   旧版继续保留 [v0.21.5 补丁](patches/hermes-v0.21.5-turn-origin.patch)。公开差异文件缺少新增 `agent/turn_origin.py` 的差异块头。开启采集前，必须用源码检查工具确认补丁已完整集成。

   v1.1.2 只有经核验、由真人实时发送的飞书 `im.message.receive_v1` 消息可以获得 `turn_origin == "user"` 标签。CLI、重放、合批和自动任务等回合会在构建路由摘要前被拒绝。

2. **安装插件。** 将 `HERMES_HOME` 设为目标网关实际使用的目录。检查预览结果后再安装。

   ```bash
   export HERMES_HOME=/path/to/hermes-home

   ./tools/install_plugin.sh --hermes-home "$HERMES_HOME" --state-mode off --dry-run
   ./tools/install_plugin.sh --hermes-home "$HERMES_HOME" --state-mode off
   ```

   [安装器](tools/install_plugin.sh)会复制插件，在缺少 `JEV_ROUTER_ROOT` 时添加该值，并使用 `PATH` 中的 `hermes` CLI 将 `jev-shadow-router` 合并到 `plugins.enabled`。修改已有的 `.env` 或 `config.yaml` 前会先备份，相应备份失败则停止。安装器默认以 `shadow` 初始化新的状态文件，所以上例显式传入 `--state-mode off`。重复安装时，已有的 `mode.json` 和 `KILL` 文件逐字节保留。重启前请确认当前运行模式。

3. **配置并启动影子采集。** 按[配置样例](examples/config.example.env)设置网关进程环境或 Hermes 的 `.env`。要试用 Flash 影子采集，将 `JEV_DECISION_ENGINE` 设为 `deepseek_flash`，并配置 `DEEPSEEK_API_KEY`。在 `JEV_AVAILABLE_ROUTES` 中仅列出已验证的执行路由。v1.1.2 如获准采集飞书消息，将 `JEV_ALLOWED_PLATFORMS` 设为 `feishu`。在采集关闭时重启网关以加载配置，再预览并开启影子采集。

   ```bash
   python3 tools/init_state.py --dry-run
   python3 tools/init_state.py
   ```

   v1.1.2 请由真人实时发送一条飞书测试消息，在 `$HERMES_HOME/logs/router` 或配置的 `JEV_LOG_DIR` 中检查影子遥测。可运行 `python3 tools/shadow_stats.py` 查看汇总。

### 选择决策引擎

`JEV_DECISION_ENGINE` 每次只设一个值。四种引擎都只在影子模式下生成建议，网关仍使用已配置的模型处理请求。

| 引擎 | 配置和请求去向 |
| --- | --- |
| `jev` | 未设置时的默认值。使用 `TYPESAFE_API_KEY` 和 `JEV_MODEL` 别名访问 TypeSafe JEV。 |
| `deepseek_flash` | 从网关进程环境或同一个 Hermes `.env` 读取 `DEEPSEEK_API_KEY`。固定请求 `https://api.deepseek.com/chat/completions` 的 `deepseek-flash`，禁用思考并返回 JSON 分类。 |
| `rules` | 只读本地结构化特征，无 HTTP 请求。 |
| `local` | 使用已有的 OpenAI 兼容聊天服务。显式配置 `JEV_LOCAL_BASE_URL=http://127.0.0.1:<port>/v1` 和 `JEV_LOCAL_MODEL`。插件通过回环地址直连，无需代理或远端 API 密钥。选择此引擎前需自行准备推理服务。 |

切换引擎时先运行 `python3 tools/init_state.py --mode off`，再修改配置并重启网关，最后按需恢复影子采集。引擎出错时网关照常用原模型处理回合，路由器不会改用其他引擎生成建议。

新建的影子状态会绑定所选引擎。配置丢失或更换引擎导致绑定不匹配时，采集自动关闭。飞书上的 Flash 和本机 HTTP 引擎要求使用本分支的 v1.1.2 补丁，仅读取当前 WebSocket 事件中可核验的纯文本。引用上下文、附件和重放消息不参与分类。

用 `python3 tools/shadow_stats.py --engine deepseek_flash` 查看 Flash 的建议、耗时、错误和用量。质量分析工具 `tools/routing_quality.py` 默认选择历史 JEV 记录，分析其他引擎时也要指定 `--engine`。模型自评和规则分数不能代表实际任务成功率。

### 检查 JEV 访问

此工具只检查 `jev` 引擎。Flash 使用独立的凭据和接口。

运行 `python3 tools/check_jev_access.py` 查询 TypeSafe 的模型列表。要同时验证路由请求，运行 `python3 tools/check_jev_access.py --synthetic`。该命令会额外发送一次固定的合成请求，可能消耗额度。两种检查均可在真实消息采集关闭时运行。

如果返回 `http_403_organization_deactivated`，请保持采集关闭，等 TypeSafe 恢复组织状态后再次验证路由请求。更换模型无法解决此错误。影子进程遇到此类拒绝会停止发送后续 JEV 样本，包括已排队的 JEV 样本。排障后需重启网关才能解除该进程内的暂停，磁盘上的采集开关不会自动改变。

### 运行时配置

插件运行时读取状态目录下的 `mode.json`。文件缺失、不可读或无效时进入 `off`。库的默认设置 `ROUTER_MODE=shadow` 无法启动采集。路由配置优先读取环境变量，其次是 `.env`，最后使用内建默认值。

| 配置项 | 默认值 | 用途 |
| --- | --- | --- |
| `JEV_ALLOWED_PLATFORMS` | 空 | 消息平台允许列表。为空时拒绝所有回合。 |
| `JEV_AVAILABLE_ROUTES` | 空 | 此部署已验证的路由。为空时记录 `would_execute: null`。 |
| `JEV_DECISION_ENGINE` | `jev` | 从 `jev`、`deepseek_flash`、`rules`、`local` 中选择一个。 |
| `JEV_MODEL` | `jev-latest` | `jev` 引擎的模型别名。 |
| `JEV_MIN_CONFIDENCE` / `JEV_MIN_MARGIN` | `0.65` / `0.15` | 模拟决策的阈值。置信度或前两名概率差太低时，优先推荐能力更强的路由。 |
| `JEV_TIMEOUT_SECONDS` | `3` | HTTP 决策请求超时。 |
| `JEV_INTERNAL_MARKERS` | 空 | 可选的异常标记。匹配时可以否决某条消息，无法放行回合。 |
| `JEV_STATE_DIR` / `JEV_LOG_DIR` | `$HERMES_HOME/jev_router/state` / `$HERMES_HOME/logs/router` | 分别存放运行时控制文件和遥测。 |

`init_state.py` 以原子方式写入 `shadow` 或 `off`。即使状态文件请求 `auto`，并且 `JEV_AUTO_APPROVED`、有效租约和心跳都齐备，插件也最多进入影子模式。[状态解析](docs/shadow-mode.md) · [自动路由设计](docs/auto-routing-design.md)

### 停止采集

在默认状态目录创建 `KILL` 文件，下一回合即停止采集，无需重启。如果设置了 `JEV_STATE_DIR`，将文件建在该目录。

```bash
touch "$HERMES_HOME/jev_router/state/KILL"
```

`KILL` 文件优先于状态文件和熔断标志。该文件存在时，初始化工具拒绝写入。恢复采集前需要主动移除它。普通暂停且没有 `KILL` 文件时，可以运行 `python3 tools/init_state.py --mode off`。[故障处理与停止开关](docs/failover-and-kill-switch.md)

## 发送和记录的数据

- **决策输入。** `pre_api_request` 仍只放行允许列表上的平台，且要求 `turn_origin == "user"`。使用 HTTP 引擎时，每个合格真人回合最多发出一次额外请求，远端请求可能收费。输入包括当前回合最多 1,200 字符的脱敏片段和相关任务特征，排除会话历史、记忆、工具输出和文件内容。识别到私钥材料时只记录本地隐私事件，并阻止发送。
- **本地遥测。** 影子记录用 `decision_engine`、`decision_model` 和 `score_kind` 标记建议，同时记录实际使用的模型和模拟路由。Flash 和本地模型的分数属于未校准的模型自评（`self_report`），规则分数属于启发式评分。汇总时须与 JEV 准确率分开统计。拒绝计数仍不含消息内容。
- **汇总统计。** [影子统计工具](tools/shadow_stats.py)汇总路由分布、置信度、概率差、延迟、失败和摘要大小区间。只有会话能在 Hermes 会话数据库中找到，且来源是真实消息平台，记录才计入生产流量。手动测试、CLI 单次会话和故障注入会单独列出。

[架构](docs/architecture.md) · [隐私模型](docs/privacy-model.md) · [结果信号](docs/privacy-safe-outcome-signals.md) · [安全策略](SECURITY.md)

## 生产验证证据

下方已发布的观测结果来自旧版 v0.21.5。

| 检查 | 已发布的结果 |
| --- | --- |
| 真人回合来源边界 | 实际网关中，真人消息触发一次观测，子代理、内部通知、后台审查和来源缺失的回合均为零次。[影子模式验证](docs/shadow-mode.md) |
| 服务商集成 | DeepSeek V4.1 Flash 和 MiMo V2.6 Pro 均验证了文本、推理、工具、多步循环、编码和错误处理。[验证矩阵](docs/provider-validation.md) |
| 故障时继续执行 | 通过故障注入和一次实际路由超时验证。[故障处理证据](docs/failover-and-kill-switch.md) |
| 逐回合结果 | 2026 年 10 月 6 日，一个自然产生的真人回合生成一条路由观测和一条匹配的 `turn-outcome-v1` 记录。关联级别为 `EXACT_PROSPECTIVE`，仅使用结构化字段。[生产验证总结](docs/production-convergence-closeout-2026-10-06.md) |

最新带标签的发行版是 [v0.2.0](https://github.com/INEEDBUG/hermes-adaptive-model-router/releases/tag/v0.2.0)。`main` 和 10 月 6 日文档所述部署均为未打标签的 **0.3.0**。当时观察到的运行时为公开的影子模式主线实现，提交是 `922bd11aa3e019059acfc0195bf7dd1b24bc5e9c`，部署代号为 `canonical-922bd11`。[早期差异报告](docs/production-reconciliation.md)记录的是历史状态。

**真实流量样本仍未达到放行门槛。** 已发布样本以分布形式呈现，数量不足以证明节约成本、提高性能或支撑何种规模。自动切换服务商还需要更多证据，以及实测的并发隔离验证。未来的切换策略也需要真实会话上下文大小和提示词缓存信号。当前的 `dossier_token_estimate` 衡量的是路由输入，切换服务商可能使其提示词缓存失效。[G1 影子证据](docs/g1-shadow-evidence-2026-10-06.md) · [路由质量评估](docs/routing-quality-evaluation.md) · [路线图 Issue](https://github.com/INEEDBUG/hermes-adaptive-model-router/issues/1)

## 开发与验证

[CI 工作流](.github/workflows/ci.yml)运行离线测试、源码契约检查、部署演练、状态初始化预览、工作区和 Git 历史的密钥扫描。扫描发现问题时返回 `1`，扫描不完整时返回 `3`。早期发布的验证计数包括 39 项离线路由检查、37 项真人回合边界检查、26 项停止开关检查、24 项扫描器检查和 36 项安装器检查。历史的 JEV 在线检查要求同时设置 `RUN_LIVE_TESTS=1` 并配置 TypeSafe 凭据。CI 离线运行决策检查。

可从[插件钩子](plugin/__init__.py)、[路由配置](router/config.py)和[合成配置样例](examples/config.example.env)开始阅读。[部署评审](docs/deployment-review-2026-10-06.md)记录钩子契约、演练和验收证据。

## 许可证与致谢

[MIT](LICENSE)。本项目是面向 Nous Research 所开发的 Hermes Agent 的独立集成，与 Nous Research 无隶属关系，仓库不包含 Hermes 源码树。
