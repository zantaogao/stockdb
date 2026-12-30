#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""改进项卡指标唯一取数源（1230 老师判分 Q1/Q3 修因）。
病根: score_cards.py 与 sentinel_cards.py 各自实现同一指标=两套SQL两口径
(t值 vs 计数天数、'>=2026-12-01' vs 无日期过滤)，判分器与哨兵可对同一张卡
给出矛盾结论——正是1229"口径测错配对"的复发形态。
制度: 指标只在此处实现一次，判分器与哨兵都 import 本模块；卡上 expect/rollback
引用的每个数字必须由本模块产出，脚本内不许另写SQL。只读DB(mode=ro)。"""
import csv, os, re, sqlite3

HOME = os.path.expanduser('~')
STOCKDB = os.environ.get('IMP_STOCKDB') or os.path.join(HOME, '.hermes/stockdb')


def _ro(db):
    return sqlite3.connect(f'file:{os.path.join(STOCKDB, db)}?mode=ro', uri=True)


_DATE_RE = re.compile(r'^(\d{4})-?(\d{2})-?(\d{2})$')


def _norm(d, hyphen):
    """日期归一。1230老师二轮点破的实锤: trade_log 存 '2026-12-30' 带横杠、
    strategy_accounts_legacy 存 '20261230' 无横杠——字符串跨格式比较静默错位
    ('20261230'>='2026-11-20' 恒真)。规则: 卡上 go_live_date 必须过本函数校验
    (格式非法当场抛错，不许带病进SQL)，并按目标表格式输出。"""
    m = _DATE_RE.match(str(d).strip())
    if not m:
        raise ValueError(f'非法日期(须YYYY-MM-DD或YYYYMMDD): {d!r}')
    y, mo, dd = m.groups()
    return f'{y}-{mo}-{dd}' if hyphen else f'{y}{mo}{dd}'


def _paired_t(a, b):
    """配对样本差的 t 值（双侧）。n<5 返 None。"""
    d = [a[k] - b[k] for k in sorted(set(a) & set(b)) if a[k] is not None and b[k] is not None]
    n = len(d)
    if n < 5:
        return None, n
    mean = sum(d) / n
    var = sum((x - mean) ** 2 for x in d) / (n - 1)
    if var <= 0:
        return None, n
    return mean / (var ** 0.5 / n ** 0.5), n


# ───────────────────────── 指标: buy_overlap (IMP-001) ─────────────────────────
# 单一口径，两个消费方共用。窗口起点=卡上的 go_live_date（改动上线日），
# 窗口长度=卡上的 window_days。无 go_live_date ⇒ 改动未上线，一切判定挂起。

def buy_overlap(card):
    """返回 dict: 事实读数 + 判分/哨兵各自结论(同一份数据,不可能互相矛盾)。"""
    gla = card.get('go_live_date')
    if not gla:
        return {'go_live_date': None, 'window_open': False,
                'note': '改动未上线(卡无 go_live_date)，判分与回滚判定全部挂起'}
    wdays = int(card.get('window_days') or 20)
    # 按目标表格式归一（trade_log带横杠 / legacy无横杠），非法格式当场抛错
    gla_h = _norm(gla, True)    # trade_log 侧
    gla_c = _norm(gla, False)   # strategy_accounts_legacy 侧
    asof_h = _norm(card.get('_asof') or '9999-12-31', True)
    c = _ro('ledger.db')
    q = ("SELECT DISTINCT code FROM trade_log WHERE strategy=? AND direction='BUY' "
         "AND trade_date>=? AND trade_date<=?")
    aa = {r[0] for r in c.execute(q, ('agent_auto', gla_h, asof_h))}
    cf = {r[0] for r in c.execute(q, ('cmmr_fusion', gla_h, asof_h))}
    ov = (len(aa & cf) / len(aa)) if aa else None
    nav = {}
    for acct in ('agent_auto', 'cmmr_fusion'):
        nav[acct] = dict(c.execute(
            "SELECT date, daily_ret FROM strategy_accounts_legacy "
            "WHERE account_id=? AND date>=?", (acct, gla_c)))
    c.close()
    t, npair = _paired_t(nav['agent_auto'], nav['cmmr_fusion'])
    # 回滚线（与卡 rollback 字段逐字对应: "aa 相对 cf 日收益差恶化超 -1%/日"）
    # = 窗口内配对日收益差序列中 <-1% 的天数占比 ≥ 半数（频率判据），
    # 判分主判据 = 同一序列的配对 t（幅度判据）。两者同源同数据，不再两套SQL。
    days = sorted(set(nav['agent_auto']) & set(nav['cmmr_fusion']))
    diffs = [nav['agent_auto'][d] - nav['cmmr_fusion'][d] for d in days]
    bad = sum(1 for x in diffs if x < -0.01)
    # 日历日死线锚: go_live→asof 的日历天数（判分器据此设 2×window_days 死线）
    from datetime import date as _d
    _g = tuple(int(x) for x in _norm(gla, True).split('-'))
    _a = tuple(int(x) for x in asof_h.split('-')) if asof_h != '9999-12-31' else (_d.today().year, _d.today().month, _d.today().day)
    cal_days = (_d(*_a) - _d(*_g)).days
    return {'go_live_date': gla, 'window_open': len(days) > 0,
            'aa_n': len(aa), 'cf_n': len(cf), 'overlap_ratio': ov,
            'paired_days': len(diffs), 'navdiff_t': t,
            'bad_days': bad, 'bad_share': (bad / len(diffs)) if diffs else None,
            'window_days_target': wdays, 'window_elapsed': len(diffs),
            'window_mature': len(diffs) >= wdays,
            'cal_days_since_golive': cal_days}


# ───────────────────────── 指标: shadow_trades (IMP-002) ─────────────────────
# 1230 实查 event_sleeve_shadow.py L130/L145: trades.csv 买卖两腿都落盘
# (SELL行带pnl, BUY行pnl空)。本指标只数 side==SELL 且有pnl 的行 = 已完成的
# 完整往返笔数 = 卡上"成交笔数"口径(买而不卖不算兑现)。v1 哨兵曾用小写
# 'sell' 匹配恒空=胜率闸形同虚设，v2 大写 'SELL' 已修——口径必须对源头大小写。

def _rows(base):
    p = os.path.join(base, 'trades.csv')
    if not os.path.exists(p):
        return []
    with open(p) as f:
        # 1230二轮修: pnl 判空用 !=''（真值判空会静默丢 pnl=0.0 平手单）
        return [r for r in csv.DictReader(f)
                if r.get('side') == 'SELL' and r.get('pnl', '') != '']


def _yearly_signs(years, pnls):
    """分年单笔均值符号是否一致（>=2个年份且每份>=3笔才给判定，否则 None=不评）。"""
    agg = {}
    for y, x in zip(years, pnls):
        agg.setdefault(y, []).append(x)
    usable = {y: v for y, v in agg.items() if len(v) >= 3}
    if len(usable) < 2:
        return None
    signs = {sum(v) / len(v) > 0 for v in usable.values()}
    return 1 if len(signs) == 1 else 0


def shadow_trades(card):
    base = os.path.join(STOCKDB, 'shadow/event_sleeve')
    navs = []
    p = os.path.join(base, 'nav_log.csv')
    if os.path.exists(p):
        with open(p) as f:
            navs = [(r['date'], float(r['nav'])) for r in csv.DictReader(f)]
    rows = _rows(base)
    sells = [float(r['pnl']) for r in rows]
    years = [r['date'][:4] for r in rows]
    n = len(sells)
    return {'trades_roundtrip': n,                       # =sells(只记SELL腿,一行=一次往返)
            'trades_gate': int((card['expect'].get('window_gate') or 'trades_roundtrip>=30').split('>=')[1]),
            'win_rate': (sum(1 for x in sells if x > 0) / n) if n else None,
            'avg_pnl': (sum(sells) / n) if n else None,
            'yearly_consistent': _yearly_signs(years, sells),
            'nav_last': navs[-1][1] if navs else None,
            'nav_min': min(v for _, v in navs) if navs else None,
            'nav_trail': navs[-12:]}


METRICS = {'buy_overlap': buy_overlap, 'shadow_trades': shadow_trades}

ACTIVE_STATUSES = ('影子', '小仓', '生产')


def invariant_violations(card):
    """活跃卡纪律不变式（1230三轮Q2制度收口）: 检查放取数源层，判分器与哨兵
    都调本函数——按 metric 在各消费方打补丁是二轮病根的复发形态，禁止。
    返回违规描述列表(空=合法)。"""
    v = []
    st = card.get('status')
    if st in ACTIVE_STATUSES:
        if not card.get('go_live_date'):
            v.append(f"状态={st} 但无 go_live_date——上线日无锚=纪律违规")
        else:
            try:
                _norm(card['go_live_date'], True)
            except ValueError as e:
                v.append(f"go_live_date 格式非法: {e}")
    if st in ACTIVE_STATUSES and not (card.get('rollback') or {}).get('criteria'):
        v.append('活跃卡 rollback.criteria 缺失——回滚线未机器化')
    return v
