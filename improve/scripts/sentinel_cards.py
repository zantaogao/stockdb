#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RSI 闭环承诺哨兵（框架④环，P1 工件）。
读 improve/CARDS.md 中状态∈{影子,小仓,生产} 的卡，从只读 DB 取该卡回滚条件涉及的指标，
逐条对拍回滚线。静默契约：全部安全打 'SENTINEL OK'（字节稳定）；触线打
'SENTINEL ALERT' + 逐条明细（patrol 哈希变 → 夜间巡逻 LLM 按报告处置，脚本本身不回滚——
回滚动作=git revert 到卡 evidence 的 diff 锚 / 配置回写，由巡逻报告上报后人工或周复盘执行）。
铁律：只读 DB、禁 LLM、不写任何库。"""
import csv, json, os, re, sqlite3, sys

HOME = os.path.expanduser('~')
STOCKDB = os.path.join(HOME, '.hermes/stockdb')
CARDS = os.environ.get('IMP_CARDS') or os.path.join(STOCKDB, 'improve/CARDS.md')
ACTIVE = ('影子', '小仓', '生产')


def load_cards():
    txt = open(CARDS, encoding='utf-8').read()
    out = []
    for m in re.finditer(r'```card\n(.*?)\n```', txt, re.S):
        try:
            c = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if c.get('status') in ACTIVE:
            out.append(c)
    return out


def _ro(db):
    return sqlite3.connect(f'file:{os.path.join(STOCKDB, db)}?mode=ro', uri=True)


# ---- 各卡回滚条件的机械读数（口径写死，与卡 rollback 字段一一对应） ----

def roll_shadow_trades(card):
    """IMP-002 回滚线: 影子 NAV<0.95 或 (样本>=15 且 胜率<0.40)."""
    base = os.path.join(STOCKDB, 'shadow/event_sleeve')
    navs = []
    p = os.path.join(base, 'nav_log.csv')
    if os.path.exists(p):
        with open(p) as f:
            navs = [float(r['nav']) for r in csv.DictReader(f)]
    sells = []
    p = os.path.join(base, 'trades.csv')
    if os.path.exists(p):
        with open(p) as f:
            sells = [float(r['pnl']) for r in csv.DictReader(f)
                     if r.get('side') == 'sell' and r.get('pnl')]
    alerts = []
    if navs and navs[-1] < 0.95:
        alerts.append(f"影子NAV={navs[-1]:.4f} < 0.95")
    if len(sells) >= 15:
        wr = sum(1 for x in sells if x > 0) / len(sells)
        if wr < 0.40:
            alerts.append(f"胜率={wr:.2f} < 0.40 (样本{len(sells)})")
    return alerts, f"nav={navs[-1] if navs else 'NA'} sells={len(sells)}"


def roll_buy_overlap(card):
    """IMP-001 回滚线(上线后生效): aa vs cf 同日收益差 < -1%/日 连续或 aa胜率<35%.
    口径: 逐日 nav 差序列取近20交易日; aa胜率=近20日SELL中 pnl>0 占比(代理, trade_log无单笔pnl则跳过)."""
    c = _ro('ledger.db')
    nav = {}
    for acct in ('agent_auto', 'cmmr_fusion'):
        nav[acct] = dict(c.execute(
            "SELECT date, daily_ret FROM strategy_accounts_legacy WHERE account_id=?", (acct,)))
    days = sorted(set(nav['agent_auto']) & set(nav['cmmr_fusion']))[-20:]
    diffs = [nav['agent_auto'][d] - nav['cmmr_fusion'][d] for d in days]
    alerts = []
    # 回滚条件仅在改动上线后评估：卡状态≥小仓才算数
    if card['status'] in ('小仓', '生产'):
        worse_days = sum(1 for x in diffs if x < -0.01)
        if worse_days >= 10:  # 20日内≥半数日恶化超-1%/日
            alerts.append(f"近{len(diffs)}日 aa-cf 日收益差 <-1% 的天数={worse_days}≥10")
    c.close()
    return alerts, f"paired_days={len(diffs)}(改动未上线时仅登记不判)"


ROLL = {'shadow_trades': roll_shadow_trades, 'buy_overlap': roll_buy_overlap}


def main():
    alerts_all, statuses = [], []
    for card in load_cards():
        m = card['expect']['metric']
        if m not in ROLL:
            alerts_all.append(f"{card['id']}: 回滚指标 {m} 无哨兵实现(补 ROLL)")
            continue
        try:
            alerts, detail = ROLL[m](card)
        except Exception as e:
            alerts_all.append(f"{card['id']}: 哨兵取数异常 {e!r}"[:150])
            continue
        statuses.append(f"{card['id']}[{card['status']}] {detail}")
        alerts_all += [f"{card['id']}: {a}" for a in alerts]
    if alerts_all:
        print('SENTINEL ALERT')
        for a in alerts_all:
            print('  ROLLBACK-LINE ' + a)
    else:
        print('SENTINEL OK')
    for s in statuses:
        print('  ' + s)


if __name__ == '__main__':
    main()
