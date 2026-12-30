# 改进项卡台账（RSI 闭环 · append-only）

> 框架定稿：~/.hermes/plans/2026-12-30_181000-trading-rsi-loop.md
> 规则：一卡一 JSON 块（机器可对账），状态只能 提案→过闸→影子→小仓→生产→判分/回滚 顺序推进（知识面闸形式=口径对账+阳性对照检索）。
> 判分窗口=提卡时自报，须与买入依据的信息衰减周期同框；判分只读 DB 机械对账，禁 LLM 判分。
> 未兑现假设 → 同族 90 天冷却（COOLDOWN 节）。

## 索引

| 编号 | 改动面 | 假设一句话 | 状态 |
|---|---|---|---|
| IMP-001 | 执行 | 榜单源对齐后 aa/cf 买入名单应重合 | 提案 |
| IMP-002 | 评分 | 利空族事件窗+f8≥30 袖套有正 alpha | 影子 |

---

## IMP-001 · agent_auto 候选池与 cmmr_fusion 榜单源对齐

1229 周复盘 OB-6 判定：aa 与 cf 共用 fusion_score_cmmr 合成分但买入名单几乎不重叠（活跃期 26 vs 18 票、交集 0），根因=盘中实时榜 vs 日更榜两套票。越出单账户纪律权限，转本卡走全流程。

```card
{"id":"IMP-001","face":"执行","hypothesis":"agent_auto 候选池改用与 cmmr_fusion 相同的日更榜单源后，两账户买入名单应大幅重合，aa 相对 cf 的净值差收窄到噪声内","change":"agent_auto 盘中买入候选来源由实时榜改为 cmmr_fusion 日更榜（改动点提卡时未定，过闸前补 diff 锚）","expect":{"metric":"buy_overlap","detail":"1201起 agent_auto 与 cmmr_fusion BUY codes 交集占比(交集/aa买入数) 从基线0.0升至>=0.5；nav: aa vs cf 区间日收益差 |t|<2 或 aa 不再系统性跑输","window_rationale":"观点=两榜票源差异是当日信息(实时榜含盘中新信息，日更榜是T-1收盘信息)，衰减周期1个交易日→对齐效果20个交易日窗口内必然显形，观点与窗口同框","window_days":20},"rollback":"对齐后20日内 aa 相对 cf 日收益差恶化超 -1%/日 或 aa 胜率跌破 35% 即 revert 到实时榜源","status":"提案","baseline":{"overlap_ratio_active_since_1201":0.0,"note":"AUDIT_LOG L177: aa26票 cf18票 交集0；本卡状态=提案，改动未上线，判分=上线后T+20"},"evidence":["agent_auto/AUDIT_LOG.md L177/L186/L189"]}
```

## IMP-002 · 事件袖套（利空族事件窗 + f8≥30）

1122 回测过闸（OPS_FACTS L296：NW-t=2.35、复检全过、用户拍板进影子），影子 cron 138f552da557 自 11-20 跑，当前事件淡季 0 笔成交——判分窗口按观点衰减周期定：利空预告兑现周期≈事件窗 20d+hold10，且需成交样本。

```card
{"id":"IMP-002","face":"评分","hypothesis":"利空族(续亏/首亏/预减/略减)事件窗20d内+f8≥30 买入有正 alpha，可从小仓升实盘","change":"影子链已上线(scripts/event_sleeve_shadow.py, cron 138f552da557)；升门条件=本卡判分","expect":{"metric":"shadow_trades","detail":"影子成交>=30笔后对账：胜率>=0.50 且 单笔均值>0 且 分年符号一致 且 影子NAV>=1.0；不达则判未兑现","window_rationale":"观点=利空事件的信息价值在事件窗20d+hold10内衰减完(卖出腿expired/hold10即此口径)，判分窗口须等一个事件旺季(1/31年报预告季633事件/日)且成交样本>=30笔——窗口由信息衰减+样本量共同定，非固定日历档","window_days":null,"window_gate":"trades>=30"},"rollback":"影子期任一月 NAV<0.95 或 胜率<0.40(样本>=15笔时) 即停影子并登记未兑现","status":"影子","baseline":{"nav_1120":1.0,"trades_to_date":0},"evidence":["OPS_FACTS.md L296","AB_EVENT_SLEEVE.md","shadow/event_sleeve/"]}
```

---

## COOLDOWN（未兑现假设族，90 天）

（空）

## 判分记录（append-only，由 improve/scripts/score_cards.py 产出后登记）

（空）
