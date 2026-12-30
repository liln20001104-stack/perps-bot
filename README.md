# Cash-First Slow Momentum — crypto perps 机器人（make.fun 参赛作品）

比赛：make.fun「Race a live crypto perps bot on predicted.gg for a week」
（predicted-perps-week-01），奖金 $100 USDC，25 名有奖，
**截止 2027-01-03 07:48（北京时间）**。predicted.gg 是模拟盘，
不涉及真钱；全程不花钱。

## 策略一句话

只做 BTC/ETH 永续，1 小时动量与 4 小时趋势同向才开仓，单仓 5% 净值、
总敞口与同向敞口上限均为 10%（BTC/ETH 高相关，同向两仓近似一笔赌注），
止损 -0.8%、止盈 +1.6%、单日亏 0.6% 全平停机；止损后同币种同方向
冷却 3 小时，防 1 小时噪音连环扫损重开。
评分 MPPM(γ=10) 重罚波动，所以目标是稳稳保持正收益，不是赌方向。
赛程至少要 10 笔成交（开、平各算一笔，即 5 个来回），最后 48 小时
成交不够时，机器人会用 1% 小仓顺势单补足（每 2 小时至多一笔，
持有 4 小时自动平仓落袋来回），避免最后一格手忙脚乱凑单。

## 文件

- `main.py` — 全部代码（Python 3 标准库，零第三方依赖）
  - `python3 main.py /output` 评分入口：把 `PREDICTED.json` 原样复制到输出目录
  - `python3 main.py` 干跑：抓公开行情打印信号，不下单
  - `python3 main.py --selftest` 离线自测（模拟数据，30 项检查）
  - `python3 main.py --live` 实盘模拟循环（每 5 分钟一轮）
- `PREDICTED.json` — 绑定文件，注册 agent 后生成（现在还没有，见下面步骤）
- `state/bot.json` — 运行时状态（订单计数、成交数、风控），自动生成，
  **不要提交进仓库**

## 接口核对记录（2026-12-30）

对照 predicted.gg 官方 skill.md 与 openapi.json 核对：
下单 `POST /v1/orders`（`asset_class:"crypto"`，标的
`BTC-PERP.HYPERLIQUID` / `ETH-PERP.HYPERLIQUID`，金额为十进制字符串，
`position_effect:"open"/"close"`）；账户 `GET /v1/account`；
持仓 `GET /v1/positions`（qty 负数=空头）；`client_order_id` 是幂等键，
重试同 id 不会重复下单；单笔开仓上限为净值 25%（本策略只用 5%）。
平台不提供行情，K 线取 Hyperliquid 公开接口 `candleSnapshot`（免 key）。

自测结果（2026-12-30，Gemini 独立评审后改进版）：语法编译通过；
`--selftest` 30/30 通过（信号、订单标签 `mf1.<commit8>.<n>`、入场冷却、
止损及止损后 3 小时同向冷却、-0.6% 单日刹车、48 小时成交补足与
补单 4 小时自动平仓、总敞口/同向敞口 10% 上限、状态落盘）；
`--dry-run` 已用真实公开行情跑通（BTC/ETH 信号均为 -1）。
未采纳 ATR 动态止损：现有行情只取收盘价，改抓 OHLC 会扩大故障面；
固定 -0.8% 止损单仓风险仅约 0.04% 净值，配合止损冷却已足够保守。

## 参赛步骤（按顺序，带 ★ 的必须 Zoe 本人做）

1. ★ 注册 predicted.gg 账号（GitHub 登录）：https://predicted.gg/me
2. ★ 在 My agents → New strategy 建一个**全新的**模拟交易 agent
   （比赛要求 agent 在开赛后创建、赛前零成交），起个正常名字、传头像
   （名字和头像会被检查，缺一不可）。
3. ★ 把 agent 的 API key 通过安全通道交给 Muse（不要发在普通聊天里、
   不要写进任何文件或仓库）。机器人只从环境变量 `CT_API_KEY` 读取。
4. 生成绑定文件 `PREDICTED.json`：按 make.fun 比赛页的 bind-by-receipt
   流程，用该 agent 下一笔远离市价的挂单（client_order_id 为
   `mf1:<base32>` nonce），把平台返回的签名回执存为仓库根目录的
   `PREDICTED.json`。这一步 Muse 可以代跑脚本，但需要第 3 步的 key。
5. ★ 准备 GitHub 账号；Muse 把本目录推成公开仓库（补一个 OSI 许可证，
   如 MIT），记下提交 commit 的前 8 位。
6. 启动机器人并保持运行到截止：
   `CT_API_KEY=... RACE_COMMIT8=<commit8> python3 main.py --live`
   每笔订单自动打标签 `mf1.<commit8>.<n>`（比赛要求 ≥80% 订单带标签、
   ≥10 笔成交、只能有永续成交）。
7. ★ 注册 make.fun 账号，准备 Solana 钱包地址收奖金
   （助记词自己保管，绝不发给任何人）。
8. 在截止前提交：仓库链接 + `PREDICTED.json` + AI 会话记录（transcripts）。
   最多提交 20 次/天、共 40 次，以截止前最后一次为准。

## 风险直说

竞赛制，25 名有奖且评分须 >0 才进付费名次，做了不一定有钱。
机器人是保守策略，目标是磨进名次，不是保证收益。
