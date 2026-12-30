#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""闭环闸门自检（P2，1230 落盘，R10 口径：判分类逻辑禁止内联，sha 入台账）。
三阳性: [A]哨兵对NAV=0.90必须ALERT [B]续窗用尽必须判未兑现(耗尽) [C]30笔全亏必须判未兑现。
任一瞎 → GATE SELFTEST FAIL（周复盘上报，禁止信任当周判分结果）。"""
import json, os, shutil, subprocess, sys

SRC = os.path.expanduser('~/.hermes/stockdb/improve/scripts')
SCR = os.path.expanduser('~/.hermes/cache/scratch/gate_selftest')


def card(_id, **kw):
    c = {"id": _id, "face": "评分", "hypothesis": "x", "change": "x",
         "expect": {"metric": "shadow_trades", "detail": "x", "criteria": [],
                    "window_rationale": "x", "window_days": None,
                    "window_gate": "trades_roundtrip>=30"},
         "max_extensions": 1, "extensions_used": 0, "go_live_date": "2026-11-20",
         "rollback": {"detail": "x", "criteria": [{"field": "nav_min", "op": "<", "value": 0.95}]},
         "status": "影子", "baseline": {}, "evidence": []}
    for k, v in kw.items():
        if k == 'expect_over':
            c['expect'].update(v)
        else:
            c[k] = v
    return c


def main():
    shutil.rmtree(SCR, ignore_errors=True)
    sh = os.path.join(SCR, 'shadow/event_sleeve')
    os.makedirs(sh)
    open(sh + '/nav_log.csv', 'w').write('date,nav,npos\n20261230,0.90,1\n')
    rows = ['date,code,side,reason,px,pnl,held,score']
    for i in range(30):
        rows.append(f'202612{i%28+1:02d},0000{i%9:02d},SELL,expired,10.0,-0.5,10,50')
    rows.append('20261229,000099,SELL,expired,10.0,0.0,10,50')  # D阳性: 平手单
    open(sh + '/trades.csv', 'w').write('\n'.join(rows) + '\n')
    # E阳性需要 ledger.db 可连且配对日<20: 造最小库(5天)
    import sqlite3
    db = sqlite3.connect(os.path.join(SCR, 'ledger.db'))
    db.execute('CREATE TABLE trade_log(strategy TEXT, direction TEXT, trade_date TEXT, code TEXT)')
    db.execute('CREATE TABLE strategy_accounts_legacy(account_id TEXT, date TEXT, daily_ret REAL)')
    for d in ('20261201', '20261202', '20261203', '20261204', '20261205'):
        for acct in ('agent_auto', 'cmmr_fusion'):
            db.execute('INSERT INTO strategy_accounts_legacy VALUES(?,?,?)', (acct, d, 0.001))
    db.commit(); db.close()
    cases = {
        'A': ('CARDS_A.md', card('ST-A'), 'sentinel_cards.py',
              lambda o: 'SENTINEL ALERT' in o and 'nav_min' in o),
        'B': ('CARDS_B.md', card('ST-B', expect_over={
                  'window_gate': 'trades_roundtrip>=50',
                  'criteria': [{"field": "win_rate", "op": ">=", "value": 0.5}]},
              extensions_used=1), 'score_cards.py',
              lambda o: '窗口耗尽' in o),
        'C': ('CARDS_C.md', card('ST-C', expect_over={
                  'criteria': [{"field": "win_rate", "op": ">=", "value": 0.5},
                               {"field": "avg_pnl", "op": ">", "value": 0}]}),
              'score_cards.py', lambda o: '未兑现' in o and 'win_rate' in o),
        # D 1230二轮: pnl=0.0 平手单不许被静默丢(丢=计数口径边界失真)
        'D': ('CARDS_D.md', card('ST-D', expect_over={
                  'window_gate': 'trades_roundtrip>=100',   # 未到样本门, 只看data计数
                  'criteria': []}),
              'score_cards.py',
              lambda o: '"trades_roundtrip": 31' in o),  # 30亏+1平手=31行都在
        # E 1230二轮: 时间窗死线——go_live很久前+配对日不足 → 未兑现(窗口过期)
        'E': ('CARDS_E.md', dict(card('ST-E'), expect={
                  "metric": "buy_overlap", "detail": "x", "criteria": [],
                  "window_rationale": "x", "window_days": 20},
              go_live_date='2025-01-01', status='小仓'),
              'score_cards.py', lambda o: '窗口过期' in o),
        # F 1230二轮: 活跃卡无 go_live_date → 哨兵必须ALERT(与判分器同口径)
        'F': ('CARDS_F.md', dict(card('ST-F'), status='小仓', go_live_date=None,
              expect={"metric": "buy_overlap", "detail": "x", "criteria": [],
                      "window_rationale": "x", "window_days": 20}),
              'sentinel_cards.py', lambda o: 'SENTINEL ALERT' in o and 'go_live_date' in o),
        # G 1230三轮Q2回归: shadow_trades类活跃卡无锚 → 哨兵同样ALERT
        # (二轮修法只对buy_overlap特判=按metric打补丁, 收口后任何metric同违规)
        'G': ('CARDS_G.md', dict(card('ST-G'), status='影子', go_live_date=None),
              'sentinel_cards.py', lambda o: 'SENTINEL ALERT' in o and 'ST-G' in o),
    }
    bad = []
    for tag, (cf, cd, script, judge) in cases.items():
        p = os.path.join(SCR, cf)
        open(p, 'w').write('```card\n' + json.dumps(cd, ensure_ascii=False) + '\n```\n')
        env = dict(os.environ, IMP_STOCKDB=SCR, IMP_CARDS=p)
        r = subprocess.run(['/usr/bin/python3', '-B', os.path.join(SRC, script)],
                           capture_output=True, text=True, env=env, timeout=120)
        if judge(r.stdout):
            print(f'[{tag}] OK')
        else:
            bad.append(tag)
            print(f'[{tag}] BLIND out={r.stdout[:150]!r}')
    shutil.rmtree(SCR, ignore_errors=True)
    if bad:
        print('GATE SELFTEST FAIL blind=' + ','.join(bad))
        sys.exit(1)
    print(f'GATE SELFTEST OK n={len(cases)}')


if __name__ == '__main__':
    main()
