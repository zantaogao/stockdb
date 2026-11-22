# -*- coding: utf-8 -*-
"""event_sleeve_shadow.py — 利空事件袖套影子仓（每日增量前向跟踪，11-22 上线）
依据: rqalpha_lab/baseline/AB_EVENT_SLEEVE.md（回测 20250304~20260730 NW-t2.35，复检全过 verify_sleeve_1122.json）
规则(与回测一致): 候选=利空族(续亏/首亏/预减/略减)公告后20交易日窗内 ∩ f8截面pct rank≥30;
  f8=0.25*reg10+0.75*reg40(当日 signal_history 生产分, 0927后生产链=v8系); 10槽等权;
  卖出优先序 止损-12% > 事件窗失效 > 持满10日 > 分数跌破30; 尾盘收盘价成交, 涨停不买;
  成本 买0.15% 卖0.15%。
数据源: scores=signals.db signal_history(22:00信号链产出); prices=tushare.db daily;
  events=shadow/event_sleeve/events.db(自 tushare.db forecast 全量初始化 + 每日按公告日增量, 不写主库)。
输出: 交易日打印摘要(cron 静默模式 deliver 主QQ), 无交易日 stdout 空。可回补: 逐日追平。
"""
import json, os, sys, sqlite3, warnings
import duckdb
warnings.filterwarnings('ignore')
import pandas as pd

HOME = os.path.expanduser('~')
SD = HOME + '/.hermes/stockdb'
ST = os.environ.get('ES_ST') or SD + '/shadow/event_sleeve'
os.makedirs(ST, exist_ok=True)
STATE_F, NAV_F, TR_F, EVDB = (ST + '/state.json', ST + '/nav_log.csv', ST + '/trades.csv', ST + '/events.db')
SLOTS, STOP, HOLD, MINSCORE, CB, CS = 10, -0.12, 10, 30.0, 0.0015, 0.0015
NEG = {'续亏', '首亏', '预减', '略减'}
ALL_TYPES = NEG | {'扭亏', '预增', '略增', '续盈'}

def ts_of(c):
    return c + '.SH' if c.startswith(('6', '68')) else (c + '.BJ' if c.startswith('9') else c + '.SZ')

# ── events.db 初始化/增量 ──
evc = sqlite3.connect(EVDB)
evc.execute("CREATE TABLE IF NOT EXISTS events(ts_code TEXT, ann_date TEXT, end_date TEXT, type TEXT, "
            "UNIQUE(ts_code, ann_date, end_date, type))")
have = evc.execute("SELECT COALESCE(MAX(ann_date),'') FROM events").fetchone()[0]
if have < '20260101':  # 一次性全量初始化（保留八类备扩展）
    src = duckdb.connect(SD + '/tushare.db', read_only=True).execute(
        "SELECT ts_code, coalesce(nullif(f_ann_date,''), nullif(ann_date,'')) ann, end_date, type "
        "FROM forecast WHERE type IN ('续亏','首亏','预减','略减','扭亏','预增','略增','续盈')").fetchall()
    evc.executemany("INSERT OR IGNORE INTO events VALUES(?,?,?,?)",
                    [(r[0], str(r[1]), str(r[2]), r[3]) for r in src if r[1] and len(str(r[1])) == 8])
    evc.commit()
    print(f'[init] events 全量 {evc.execute("SELECT COUNT(*) FROM events").fetchone()[0]} 条', file=sys.stderr)
# 每日增量: 拉最近缺失公告日（tushare 接口, 失败不阻塞——已有存量仍可用）
try:
    import tushare as ts
    tok = json.load(open(SD + '/config.json'))['tushare_token']
    ts.set_token(tok); pro = ts.pro_api()
    cal_probe = duckdb.connect(SD + '/tushare.db', read_only=True).execute(
        "SELECT DISTINCT trade_date FROM daily WHERE trade_date > ? ORDER BY trade_date", (have or '20260101',)).fetchall()
    for (d,) in cal_probe[-90:]:  # 全量初始化后缺口一次性追平(公告日缺3个月), 此后每日仅1天
        d = str(d)
        df = pro.forecast(ann_date=d)
        if df is not None and len(df):
            neg8 = df[df['type'].isin(ALL_TYPES)]
            evc.executemany("INSERT OR IGNORE INTO events VALUES(?,?,?,?)",
                            [(r.ts_code, str(r.ann_date), str(r.end_date), r.type) for r in neg8.itertuples()])
            evc.commit()
            print(f'[events] +{d} {len(neg8)}条', file=sys.stderr)
except Exception as e:
    print(f'[events] 增量拉取失败(用存量继续): {e}', file=sys.stderr)

# ── 状态 ──
if os.path.exists(STATE_F):
    st = json.load(open(STATE_F))
else:
    st = {'last_run': None, 'cash': 1.0, 'positions': {}}
last_run = st['last_run']

sig = sqlite3.connect(SD + '/signals.db')
T = os.environ.get('ES_T') or sig.execute("SELECT MAX(date) FROM signal_history").fetchone()[0]
if T is None or (last_run and T <= last_run):
    sys.exit(0)  # 分数未更新（周末/信号链未跑）

con = duckdb.connect(SD + '/tushare.db', read_only=True)
cal = [str(r[0]) for r in con.execute("SELECT DISTINCT trade_date FROM daily ORDER BY trade_date").fetchall()]
import bisect
if T not in cal:
    sys.exit(0)
start_pos = bisect.bisect_right(cal, last_run) if last_run else cal.index(T)  # 首次=T当日起步
if not last_run:
    start_pos = cal.index(T)

def day_scores(d):
    h = pd.read_sql("SELECT stock_code code, reg10, reg40 FROM signal_history WHERE date=?", sig, params=(d,))
    h = h.dropna(subset=['reg10', 'reg40'])
    h['f8'] = 0.25 * h.reg10 + 0.75 * h.reg40
    h['p8'] = h.f8.rank(pct=True) * 100
    return dict(zip(h.code, h.p8))

def day_close(d):
    rs = con.execute("SELECT ts_code, close FROM daily WHERE trade_date=?", (d,)).fetchall()
    return {str(t)[:6]: float(c) for t, c in rs}

def day_pct(pnow, pprev):
    return {c: pnow[c] / pprev[c] - 1 for c in pnow if c in pprev and pprev[c] > 0 and c in pnow}

def ev_cover(d):  # 当日被任一无利空公告后20交易日窗覆盖的股票集合 + 最近一次覆盖窗的ann
    ti = cal.index(d)
    out = {}
    for ts_, ann, ty in evc.execute("SELECT ts_code, ann_date, type FROM events WHERE type IN ('续亏','首亏','预减','略减')"):
        ai = bisect.bisect_left(cal, str(ann))
        if 0 <= ti - ai < 20:
            out[str(ts_)[:6]] = ann
    return out

tr_f = open(TR_F, 'a'); need_hdr = os.path.getsize(TR_F) == 0 if os.path.exists(TR_F) else True
if need_hdr: tr_f.write('date,code,side,reason,px,pnl,held,score\n')
lines_out = []
for pos_i in range(start_pos, cal.index(T) + 1):
    d = cal[pos_i]
    if not last_run and d != T:
        continue
    pnow = day_close(d)
    pprev = day_close(cal[pos_i - 1]) if pos_i > 0 else {}
    pcts = day_pct(pnow, pprev)
    sc = day_scores(d)
    ev = ev_cover(d)
    sold = []
    for code in list(st['positions'].keys()):
        p = st['positions'][code]
        px = pnow.get(code, p.get('last_px', p['cost']))
        p['last_px'] = px
        pnl = px / p['cost'] - 1
        why = None
        if pnl <= STOP: why = 'stop'
        elif code not in ev: why = 'expired'
        elif p['hd'] >= HOLD: why = 'hold10'
        elif sc.get(code, 50.0) < MINSCORE: why = 'score'
        if why:
            st['cash'] += p['alloc'] * (px / p['cost']) * (1 - CS)
            tr_f.write(f"{d},{code},SELL,{why},{px:.3f},{pnl:.4f},{p['hd']},{sc.get(code,0):.1f}\n")
            sold.append(f"{code}卖{why}{pnl*100:+.1f}%")
            del st['positions'][code]
    buys = []
    slots = SLOTS - len(st['positions'])
    if slots > 0 and pprev:
        cand = [(c, s) for c, s in sc.items() if c in ev and c not in st['positions']
                and s >= MINSCORE and c in pnow and pcts.get(c, 0) < (0.197 if c.startswith(('30', '68')) else 0.097)]
        cand.sort(key=lambda x: -x[1])
        for c, s in cand:
            if slots <= 0: break
            per = st['cash'] / slots
            if per <= 1e-9: break
            st['positions'][c] = {'cost': pnow[c] * (1 + CB), 'alloc': per, 'hd': 0, 'last_px': pnow[c]}
            st['cash'] -= per
            tr_f.write(f"{d},{c},BUY,,{pnow[c]:.3f},,,{s:.1f}\n")
            buys.append(f"{c}买(s{s:.0f})")
            slots -= 1
    for p in st['positions'].values():
        p['hd'] += 1
    mv = sum(p['alloc'] * p['last_px'] / p['cost'] for p in st['positions'].values())
    nav = st['cash'] + mv
    with open(NAV_F, 'a') as nf:
        import os.path as _op
        if _op.getsize(NAV_F) == 0: nf.write('date,nav,npos\n')
        nf.write(f"{d},{nav:.6f},{len(st['positions'])}\n")
    st['last_run'] = d
    if buys or sold or last_run is None:
        lines_out.append(f"{d}: {' '.join(buys + sold)} | 持{len(st['positions'])}只 NAV={nav:.4f}")
tr_f.close()
json.dump(st, open(STATE_F, 'w'), ensure_ascii=False)
if lines_out:
    print('【事件袖套影子】')
    print('\n'.join(lines_out[-3:]))
