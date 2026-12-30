#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RSI 闭环判分对账器（框架 P0 工件）。
铁律：只读 DB（mode=ro）、禁 LLM 判分、结论只写 stdout 与本脚本 sha；
回写 CARDS.md 判分记录须由调用方以 append 方式追加（本脚本不改动卡片）。
用法: /usr/bin/python3 -B improve/scripts/score_cards.py [--asof YYYY-MM-DD]
"""
import argparse, json, os, re, sqlite3, sys
from datetime import date

HOME = os.path.expanduser('~')
STOCKDB = os.path.join(HOME, '.hermes/stockdb')
CARDS = os.path.join(STOCKDB, 'improve/CARDS.md')


def load_cards():
    txt = open(CARDS, encoding='utf-8').read()
    cards = []
    for m in re.finditer(r'```card\n(.*?)\n```', txt, re.S):
        try:
            cards.append(json.loads(m.group(1)))
        except json.JSONDecodeError as e:
            print(f'[SKIP] 卡片 JSON 解析失败: {e}', file=sys.stderr)
    return cards


def _ro(db):
    return sqlite3.connect(f'file:{os.path.join(STOCKDB, db)}?mode=ro', uri=True)


# ---- 指标计算器（每卡口径写死在卡 expect.detail，此处只实现 metric 名对应的取数） ----

def metric_buy_overlap(asof):
    """IMP-001: 1201起两账户 BUY codes 交集占比 + 区间日收益差 t 值."""
    c = _ro('ledger.db')
    aa = {r[0] for r in c.execute("SELECT DISTINCT code FROM trade_log WHERE strategy='agent_auto' AND direction='BUY' AND trade_date>='2026-12-01'")}
    cf = {r[0] for r in c.execute("SELECT DISTINCT code FROM trade_log WHERE strategy='cmmr_fusion' AND direction='BUY' AND trade_date>='2026-12-01'")}
    ov = len(aa & cf) / len(aa) if aa else None
    # NAV 日收益差配对 t（简化: 同日两账户 daily_ret 差）
    nav = {}
    for acct in ('agent_auto', 'cmmr_fusion'):
        nav[acct] = dict(c.execute("SELECT date, daily_ret FROM strategy_accounts_legacy WHERE account_id=? AND date>='2026-12-01'", (acct,)))
    days = sorted(set(nav['agent_auto']) & set(nav['cmmr_fusion']))
    diffs = [nav['agent_auto'][d] - nav['cmmr_fusion'][d] for d in days]
    t = None
    if len(diffs) >= 5:
        n = len(diffs); mean = sum(diffs) / n
        var = sum((x - mean) ** 2 for x in diffs) / (n - 1)
        t = mean / (var ** 0.5 / n ** 0.5) if var > 0 else None
    c.close()
    return {'aa_n': len(aa), 'cf_n': len(cf), 'overlap_ratio': ov, 'days_paired': len(diffs), 'navdiff_t': t}


def metric_shadow_trades(asof):
    """IMP-002: 影子成交统计（trades.csv）+ NAV."""
    base = os.path.join(STOCKDB, 'shadow/event_sleeve')
    trades = []
    p = os.path.join(base, 'trades.csv')
    if os.path.exists(p):
        import csv
        with open(p) as f:
            trades = [r for r in csv.DictReader(f) if r.get('side') == 'sell']
    navs = []
    p = os.path.join(base, 'nav_log.csv')
    if os.path.exists(p):
        import csv
        with open(p) as f:
            navs = [(r['date'], float(r['nav'])) for r in csv.DictReader(f)]
    sells = [float(t['pnl']) for t in trades if t.get('pnl')]
    win = sum(1 for x in sells if x > 0) / len(sells) if sells else None
    return {'sells': len(sells), 'win_rate': win,
            'avg_pnl': sum(sells) / len(sells) if sells else None,
            'nav_last': navs[-1][1] if navs else None}


METRICS = {'buy_overlap': metric_buy_overlap, 'shadow_trades': metric_shadow_trades}


def score(card, asof):
    """判分三态: 兑现 / 未兑现 / 证据不足(续窗)。只出机械结论，不修辞。"""
    m = card['expect']['metric']
    if m not in METRICS:
        return m, None, f'证据不足(指标 {m} 无计算器，先补 METRICS 实现)'
    data = METRICS[m](asof)
    gate = card['expect'].get('window_gate')
    if gate == 'trades>=30' and (data.get('sells') or 0) < 30:
        return m, data, f'证据不足(样本 {data.get("sells")}/30，续窗)'
    if card['status'] in ('提案', '过闸'):
        return m, data, '未到判分时点(状态未达生产/影子+改动未上线)'
    # 具体兑现判据按卡 detail 逐条实现，P0 先给数据不出结论，人工核 detail 后固化
    return m, data, '数据已就位(兑现判据逐条对 detail 核，P2 固化到脚本)'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--asof', default=str(date.today()))
    a = ap.parse_args()
    import hashlib
    sha = hashlib.sha256(open(__file__, 'rb').read()).hexdigest()[:16]
    print(f'# 判分对账 asof={a.asof} script_sha={sha}')
    for card in load_cards():
        m, data, verdict = score(card, a.asof)
        print(f'\n[{card["id"]}] metric={m} status={card["status"]}')
        print(f'  data: {json.dumps(data, ensure_ascii=False)}')
        print(f'  verdict: {verdict}')


if __name__ == '__main__':
    main()
