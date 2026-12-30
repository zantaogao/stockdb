#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RSI 闭环判分对账器（1230 老师判分后 v2）。
v1 三处被点破，本版修因：
  Q1 判分/哨兵两套口径 → 取数全部走 card_metrics（单一取数源，本脚本与
     sentinel_cards.py 不许再各写 SQL）；兑现判据在卡 JSON 里机器可读
     （expect.criteria），同源数据，判分与回滚不可能拿两套数。
  Q2 窗口起点/续窗上限无锚 → 卡必须有 go_live_date(上线日,状态推过影子/小仓时登记)
     与 max_extensions；超限自动判"未兑现(窗口耗尽)"。
  Q3 结论由谁写 → verdict 由本脚本按 criteria 机械产出，--write 直接 append 进
     CARDS.md 判分记录（脚本写结论，sha 锚脚本；周复盘 LLM 只搬运不判定）。
铁律：只读 DB（mode=ro）、禁 LLM。"""
import argparse, hashlib, json, os, re, sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from card_metrics import METRICS, invariant_violations  # 单一取数源+不变式

HOME = os.path.expanduser('~')
STOCKDB = os.path.join(HOME, '.hermes/stockdb')
CARDS = os.environ.get('IMP_CARDS') or os.path.join(STOCKDB, 'improve/CARDS.md')


def load_cards():
    txt = open(CARDS, encoding='utf-8').read()
    cards = []
    for m in re.finditer(r'```card\n(.*?)\n```', txt, re.S):
        try:
            cards.append(json.loads(m.group(1)))
        except json.JSONDecodeError as e:
            print(f'[SKIP] 卡片 JSON 解析失败: {e}', file=sys.stderr)
    return cards


_OPS = {
    '>=': lambda a, b: a >= b, '>': lambda a, b: a > b,
    '<=': lambda a, b: a <= b, '<': lambda a, b: a < b,
    'abs<': lambda a, b: abs(a) < b,
}


def verdict(card, data):
    """机械三态: 兑现 / 未兑现 / 证据不足(续窗计数,有上限)。criteria 全机器可读。"""
    exp = card['expect']
    viols = invariant_violations(card)
    if viols:
        return '未兑现(纪律违规): ' + '; '.join(viols), None
    if card['status'] in ('提案', '过闸'):
        return '未到判分时点(未上线)', None
    # 样本门
    gate = exp.get('window_gate')
    if gate:
        gfield, gmin = gate.split('>=')
        if (data.get(gfield) or 0) < int(gmin):
            ext = int(card.get('extensions_used', 0))
            mx = int(card.get('max_extensions', 1))
            if ext >= mx:
                return f'未兑现(窗口耗尽: 样本{data.get(gfield)}/{gmin}, 续窗{ext}/{mx}用尽)', None
            return f'证据不足(样本{data.get(gfield)}/{gmin}, 应续窗{ext+1}/{mx}——周复盘核可后在卡上 extensions_used+1)', 'EXTEND'
    # 【口径定版 1230三轮Q1】extensions_used/max_extensions 只服务样本门；
    # 日历窗(buy_overlap类)故意不设续窗——窗口长度是预注册观点的一部分，
    # 事后续窗=事后选窗(cherry-picking)。日历卡的两条终局: 成熟判criteria、
    # 过期判未兑现。对这类卡 max_extensions 是声明性死字段(schema统一保留)。
    # 时间窗门（buy_overlap 类）：窗口成熟才判；到期未熟设死线——
    # go_live 起日历日 > 2×window_days 仍未凑满配对日 = 数据链病，判未兑现，
    # 杜绝"无限证据不足"（1230二轮Q1修：续窗上限此前只锚样本门没锚时间窗门）。
    if data.get('window_days_target') is not None and not data.get('window_mature'):
        wdt = int(data['window_days_target'])
        deadline_hit = data.get('cal_days_since_golive')
        if deadline_hit is not None and deadline_hit > 2 * wdt:
            return f"未兑现(窗口过期: go_live起已过{deadline_hit}日历日>{2*wdt}天死线, 配对日仅{data['window_elapsed']}/{wdt})", None
        return f"证据不足(窗口未熟 {data['window_elapsed']}/{wdt}日)", None
    crit = exp.get('criteria')
    if not crit:
        return '打回(卡缺 expect.criteria——判分口径未机器化，按纪律补卡)', data
    fails = []
    for c in crit:
        f, op, v = c['field'], c['op'], c['value']
        got = data.get(f)
        if got is None and c.get('skip_if_none'):
            continue
        if got is None or not _OPS[op](got, v):
            fails.append(f"{f}={got} 不满足 {op}{v}")
    if fails:
        return '未兑现: ' + '; '.join(fails), data
    return '兑现(全部criteria通过)', data


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--asof', default=str(date.today()))
    ap.add_argument('--write', action='store_true',
                    help='把结论 append 进 CARDS.md 判分记录节（脚本写结论）')
    a = ap.parse_args()
    here = os.path.dirname(os.path.abspath(__file__))
    sha = hashlib.sha256(open(os.path.join(here, 'score_cards.py'), 'rb').read()).hexdigest()[:16]
    msha = hashlib.sha256(open(os.path.join(here, 'card_metrics.py'), 'rb').read()).hexdigest()[:16]
    lines = [f'# 判分对账 asof={a.asof} score_sha={sha} metrics_sha={msha}']
    recs = []
    for card in load_cards():
        m = card['expect']['metric']
        if m not in METRICS:
            lines.append(f'[{card["id"]}] 指标 {m} 无实现(补 card_metrics)')
            continue
        card['_asof'] = a.asof
        try:
            data = METRICS[m](card)
        except Exception as e:
            lines.append(f'[{card["id"]}] 取数异常 {e!r}'[:200])
            continue
        v, ext = verdict(card, data)
        lines.append(f'\n[{card["id"]}] metric={m} status={card["status"]}')
        lines.append('  data: ' + json.dumps(data, ensure_ascii=False))
        lines.append('  verdict: ' + v)
        # 终局结论 + 续窗决定都落台账（1230二轮Q3: 续窗"谁批准何时"必须留痕）
        if v.startswith(('兑现', '未兑现', '打回')) or ext == 'EXTEND':
            # 1230三轮Q3: data 关键读数摘要同行落账——DB快照不可复现，
            # 台账须自证"当时依据什么数字下的结论"，不等 audit 再跑
            brief = {k: (round(x, 4) if isinstance(x, float) else x)
                     for k, x in (data or {}).items()
                     if k in ('trades_roundtrip', 'win_rate', 'avg_pnl', 'nav_last', 'nav_min',
                              'overlap_ratio', 'navdiff_t', 'bad_share', 'paired_days',
                              'cal_days_since_golive')}
            recs.append(f'- {a.asof} | {card["id"]} | {v} | data={json.dumps(brief, ensure_ascii=False)} | score_sha={sha} metrics_sha={msha}')
    print('\n'.join(lines))
    if a.write and recs:
        # 1230二轮Q3修: 判分记录节恒在文件末尾，纯 append——旧实现的
        # "（空）"replace 会反转记录顺序(新在前)，违背 append-only。
        txt = open(CARDS, encoding='utf-8').read()
        if '## 判分记录' not in txt:
            txt += '\n## 判分记录（append-only，由 score_cards.py --write 产出）\n'
        txt = txt.replace('\n（空）\n', '\n') if txt.endswith('（空）\n') else txt.rstrip('\n') + '\n'
        txt = txt.rstrip('\n') + '\n' + '\n'.join(recs) + '\n'
        open(CARDS, 'w', encoding='utf-8').write(txt)
        print(f'\n[WRITE] {len(recs)} 条判分记录已 append 进 CARDS.md(顺序=时间序)')


if __name__ == '__main__':
    main()
