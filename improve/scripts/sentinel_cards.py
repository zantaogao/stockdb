#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RSI 闭环承诺哨兵（1230 老师判分后 v2）。
v1 病: 各卡回滚线在本脚本里硬编码阈值与自写SQL → 与判分器两套口径
(NAV末行vs任一月、t值vs天数计数)。v2 制度: 取数走 card_metrics 单一取数源，
回滚线=卡上 rollback.criteria 机器可读字段，本脚本只做机械比较，不藏任何阈值。
静默契约：全部安全打 'SENTINEL OK'（字节稳定）；触线打 'SENTINEL ALERT'+明细
（patrol 哈希变→夜巡 LLM 只上报不自动回滚；回滚按卡 evidence 的 diff 锚执行）。
铁律：只读 DB、禁 LLM、不写任何库。"""
import json, os, re, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from card_metrics import METRICS

CARDS = os.environ.get('IMP_CARDS') or os.path.join(
    os.path.expanduser('~'), '.hermes/stockdb/improve/CARDS.md')
ACTIVE = ('影子', '小仓', '生产')

_OPS = {
    '>=': lambda a, b: a >= b, '>': lambda a, b: a > b,
    '<=': lambda a, b: a <= b, '<': lambda a, b: a < b,
}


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


def main():
    alerts_all, statuses = [], []
    for card in load_cards():
        m = card['expect']['metric']
        rb = (card.get('rollback') or {}).get('criteria') if isinstance(card.get('rollback'), dict) else None
        if m not in METRICS:
            alerts_all.append(f"{card['id']}: 指标 {m} 无实现(补 card_metrics)")
            continue
        if not rb:
            alerts_all.append(f"{card['id']}: 卡缺 rollback.criteria——回滚线未机器化，哨兵失明按纪律打回补卡")
            continue
        if m == 'buy_overlap' and not card.get('go_live_date'):
            # 1230二轮Q2修: 活跃卡(影子/小仓/生产)无 go_live_date = 纪律违规，
            # 与判分器同口径报ALERT(此前"静默挂起"=两脚本对同一违规处置不一致)
            alerts_all.append(f"{card['id']}: 状态={card['status']} 但卡无 go_live_date——上线日无锚=纪律违规，补卡或降级状态")
            continue
        try:
            data = METRICS[m](card)
        except Exception as e:
            alerts_all.append(f"{card['id']}: 取数异常 {e!r}"[:150])
            continue
        hits = []
        for c in rb:
            f, op, v = c['field'], c['op'], c['value']
            got = data.get(f)
            # 样本门: gate_min 防止小样本误触（与卡口径同源字段）
            if got is not None and ('gate_field' not in c or (data.get(c['gate_field']) or 0) >= c['gate_min']):
                if _OPS[op](got, v):
                    hits.append(f"{f}={got:.4g} 触线 {op}{v}")
        statuses.append(f"{card['id']}[{card['status']}] " + json.dumps(
            {k: data[k] for k in data if k in ('nav_last', 'trades_roundtrip', 'win_rate',
                                               'overlap_ratio', 'bad_days', 'paired_days')},
            ensure_ascii=False))
        alerts_all += [f"{card['id']}: {h}" for h in hits]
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
