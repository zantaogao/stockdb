# -*- coding: utf-8 -*-
"""ab_entry.py — 入场时点单腿 A/B：决策日收盘进场（锚） vs 次日开盘进场。
动机（1122 mine_timing）：指数隔夜收益 -0.107%/日 t-11 二十二年全负——
尾盘进场承担负漂移。但打分选的是强势票，可能有正隔夜溢价（动量自选效应），
指数规律不一定在我们自己的票上成立。本实验量的是"我们的票"的真实隔夜溢价。

臂：E0_anchor    = B_v8 现行口径（买卖均决策日 close）——先复现 nav_B_v8 逐位=0 差
    E1_entryopen = 买入腿挂单次日 OPEN 成交（开盘一字涨停=买不进则跳过该笔），
                   卖出腿不动（决策日 close）。
判据（两层）：
  第一层 事件研究（主判据）：锚臂全部买入事件（由卖出记录 date-held 回推），
        隔夜溢价 gap = 次日open×adj / 决策日close×adj − 1，均值/t/分年/正gap占比。
        这是精确反事实（同决策不同价），不是近似。
  第二层 账户配对 NW-t(lag5)（辅证）+ 开盘涨停买不进的漏单数与其锚实现 pnl（机会成本）。
口径：bfq 价格与锚一致；gap 用 adj_factor 复权防除权假跳空。
产物：nav_E0_anchor.csv / trades_E0_anchor.csv / nav_E1_entryopen.csv / trades_E1_entryopen.csv
      / ab_entry_summary.json / entry_gap_events.csv
"""
import numpy as np, pandas as pd, lightgbm as lgb, duckdb, json
from pathlib import Path

B = Path('/Users/zantao/.hermes/stockdb/analysis/retrain_20260927_v8')
OUT = Path(__file__).parent
COST = 0.0015
START = '20250304'
END = '20260930'

con = duckdb.connect('/Users/zantao/.hermes/stockdb/tushare.db', read_only=True)
cal = [str(r[0]).replace('-', '') for r in
       con.execute("SELECT DISTINCT trade_date FROM daily ORDER BY trade_date").fetchall()]
ci = {x: i for i, x in enumerate(cal)}
imap = {str(t).replace('-', ''): float(c) for t, c in
        con.execute("SELECT date,close FROM index_daily WHERE index_code='000852'").fetchall()}

def ts_of(c):
    return c+'.SH' if c.startswith(('6', '68')) else (c+'.BJ' if c.startswith('9') else c+'.SZ')

P = {}
for k in ['10d', '20d', '40d']:
    m = lgb.Booster(model_str=(B / f'lgb_reg_{k}_v8.txt').read_text())
    d = pd.read_parquet(B / f'samples_{k}.parquet'); nf = m.num_feature()
    sub = d[d.date >= START]
    P[k] = pd.DataFrame({'date': sub.date.values, 'code': sub.code.values,
                         'p_' + k: m.predict(sub.iloc[:, 2:2+nf].values)})
v8 = P['10d'].merge(P['20d'], on=['date', 'code']).merge(P['40d'], on=['date', 'code'])
v8['f8'] = 0.25*v8.p_10d + 0.75*v8.p_40d
v8['fo'] = 0.375*v8.p_20d + 0.625*v8.p_40d

dates = sorted(d for d in v8.date.unique() if ci.get(d) is not None and d <= END)
codes = sorted(v8.code.unique()); idx = {c: i for i, c in enumerate(codes)}; di = {d: i for i, d in enumerate(dates)}
dil = ",".join(f"'{d}'" for d in dates); allts = ",".join(f"'{ts_of(c)}'" for c in codes)

PX = np.full((len(dates), len(codes)), np.nan)
OP = np.full_like(PX, np.nan)
adj = {(str(t), str(d)): float(f) for t, d, f in
       con.execute("SELECT ts_code, trade_date, adj_factor FROM adj_factor").fetchall()}
for t_, d_, c_, o_ in con.execute(
        f"SELECT ts_code,trade_date,close,open FROM daily "
        f"WHERE ts_code IN ({allts}) AND trade_date IN ({dil})").fetchall():
    j = idx.get(str(t_)[:6]); i = di.get(str(d_))
    if j is None or i is None: continue
    PX[i, j] = float(c_); OP[i, j] = float(o_)
PXC = np.full_like(PX, np.nan)
for i in range(1, len(dates)):
    ok = ~np.isnan(PX[i-1]) & ~np.isnan(PX[i]) & (PX[i-1] > 0)
    PXC[i, ok] = PX[i, ok]/PX[i-1, ok] - 1
LIM = np.where(np.array([c.startswith(('30', '68')) for c in codes]), 0.197, 0.097)

def mkmat(col):
    M = np.full((len(dates), len(codes)), np.nan)
    for r in v8.itertuples():
        i = di.get(r.date)
        if i is not None: M[i, idx[r.code]] = getattr(r, col)
    return M
M8 = mkmat('f8'); Mo = mkmat('fo')

def pctmat(M):
    O = np.full_like(M, np.nan)
    for i in range(len(M)):
        row = M[i]; ok = ~np.isnan(row)
        if ok.sum() > 100: O[i, ok] = (pd.Series(row[ok]).rank(pct=True)*100).values
    return O
P8 = pctmat(M8)

halved = np.full(len(dates), False)
for i, d_ in enumerate(dates):
    if d_ in imap and ci[d_] > 0 and cal[ci[d_]-1] in imap:
        halved[i] = imap[d_]/imap[cal[ci[d_]-1]] - 1 <= -0.02

def simulate(Pct, M, br, sr, buy_fill):
    """buy_fill: 'close'=决策日收盘(锚) | 'next_open'=次日开盘、开盘涨停跳过。卖出腿恒决策日close。"""
    hd = np.zeros(len(codes), int); cost = np.full(len(codes), np.nan)
    act = np.zeros(len(codes), bool); alloc = np.zeros(len(codes))
    cash = 1.0; navs = []; trades = []
    pend_b = []; pend_b_amt = {}
    skipped_limit = []          # (date, code, 开盘溢价)
    for i, d_ in enumerate(dates):
        for j in pend_b:
            if act[j]: continue
            g = OP[i, j]/PX[i-1, j] - 1 if not np.isnan(OP[i, j]) and not np.isnan(PX[i-1, j]) else 0.0
            if buy_fill == 'next_open' and g >= LIM[j]:      # 开盘一字/涨停买不进
                skipped_limit.append((d_, codes[j], g))
                pend_b_amt.pop(j, None)
                continue
            bp = OP[i, j] if not np.isnan(OP[i, j]) else PX[i, j]
            act[j] = True; cost[j] = bp; hd[j] = 0; alloc[j] = pend_b_amt.pop(j, 0.0)
            cash -= alloc[j]
        pend_b.clear()
        for j in np.where(act)[0]:
            if hd[j] == 0: continue
            p = PX[i, j]
            if np.isnan(p): p = PX[i-1, j] if i > 0 and not np.isnan(PX[i-1, j]) else cost[j]
            pnl = p/cost[j]-1
            a, why = sr(j, i, pnl, Pct, M, hd)
            if a:
                cash += alloc[j]*(p/cost[j])*(1-COST)
                trades.append((d_, codes[j], why, pnl, hd[j], p))
                act[j] = False; alloc[j] = 0
        slots = 20-act.sum()-len(pend_b)
        if slots > 0 and i > 0:
            cand = np.where((~act) & (~np.isnan(PX[i])))[0]
            order = cand[np.argsort(-Pct[i, cand])]
            for j in order:
                if act[j] or j in pend_b or slots <= 0: continue
                if np.isnan(PXC[i, j]) or PXC[i, j] >= LIM[j]: continue
                if not br(j, i, Pct, M): continue
                per = (cash - sum(pend_b_amt.values()))/slots*(0.5 if halved[i] else 1.0)
                if buy_fill == 'close':
                    act[j] = True; cost[j] = PX[i, j]; hd[j] = 0; alloc[j] = per; cash -= per
                else:
                    pend_b.append(j); pend_b_amt[j] = per
                slots -= 1
        hd[act] += 1
        mv = sum(alloc[j]*(PX[i, j]/cost[j] if not np.isnan(PX[i, j]) and cost[j] > 0 else 1.0)
                 for j in np.where(act)[0])
        navs.append((d_, cash+mv+0.0, int(act.sum())))
    nav = pd.DataFrame(navs, columns=['date', 'nav', 'npos']); nav['ret'] = nav.nav.pct_change()
    return nav, pd.DataFrame(trades, columns=['date', 'code', 'reason', 'pnl', 'held', 'fill_px']), skipped_limit

def sell_prod(j, i, pnl, Pct, M, hd):
    if pnl <= -0.12: return True, 'stop'
    if Pct[i, j] < 30 and pnl < 0: return True, 'score_neg'
    if hd[j] >= 20 and Pct[i, j] < 30 and pnl < 0.08: return True, '5B'
    if hd[j] >= 30 and M[i, j] < np.nanmean(M[i]): return True, '5C'
    return False, None
def buy_v8(j, i, Pct, M):
    n = max((~np.isnan(M[i])).sum(), 1)
    return Pct[i, j] >= 100-20*100/n

def nw_t(x, lag=5):
    x = np.asarray(x, float); x = x[~np.isnan(x)]
    n = len(x)
    if n < lag+2: return np.nan
    m = x.mean(); e = x-m
    S = (e*e).sum()/n
    for l in range(1, lag+1):
        w = 1-l/(lag+1)
        S += 2*w*(e[:-l]*e[l:]).sum()/n
    se = np.sqrt(S/n)
    return m/se if se > 0 else np.nan

res = {}
navs = {}
for label, bf in [('E0_anchor', 'close'), ('E1_entryopen', 'next_open')]:
    nav, tr, sk = simulate(P8, M8, buy_v8, sell_prod, bf)
    nav.to_csv(OUT / f'nav_{label}.csv', index=False)
    tr.to_csv(OUT / f'trades_{label}.csv', index=False)
    pd.DataFrame(sk, columns=['date', 'code', 'open_gap']).to_csv(OUT / f'skipped_{label}.csv', index=False)
    navs[label] = nav.set_index('date')['ret']
    res[label] = dict(fill_buy=bf, n_trades=len(tr), n_skipped_limit=len(sk))
    print(label, 'done nav=', round(float(nav.nav.iloc[-1]), 4), 'skipped=', len(sk), flush=True)

# 复现铁律：E0 与既有 nav_B_v8 逐位差须=0
old = pd.read_csv(OUT / 'nav_B_v8.csv', dtype={'date': str}).set_index('date')['nav']
new = pd.read_csv(OUT / 'nav_E0_anchor.csv', dtype={'date': str}).set_index('date')['nav']
common = old.index.intersection(new.index)
maxdiff = float((old.loc[common]-new.loc[common]).abs().max())
res['anchor_repro_maxdiff'] = maxdiff
print('REPRO maxdiff =', maxdiff, flush=True)

# 第二层：账户配对
d = (navs['E1_entryopen']-navs['E0_anchor']).dropna()
res['paired'] = dict(mean_daily_bps=round(float(d.mean())*1e4, 1), nw_t5=round(float(nw_t(d)), 2), n_days=int(len(d)))
py = {}
for y, g in d.groupby(d.index.str[:4]):
    py[y] = dict(mean_bps=round(float(g.mean())*1e4, 1), nw_t5=round(float(nw_t(g)), 2), n=int(len(g)))
res['paired_by_year'] = py

# 第一层（主判据）：事件研究——锚臂买入事件由卖出记录回推 (sell_idx - held)
tr0 = pd.read_csv(OUT / 'trades_E0_anchor.csv', dtype={'date': str, 'code': str})
rows = []
for r in tr0.itertuples():
    si = di.get(r.date)
    if si is None: continue
    bi = si - int(r.held)
    if bi is None or bi < 0 or bi+1 >= len(dates): continue
    j = idx.get(r.code)
    if j is None: continue
    pc, op = PX[bi, j], OP[bi+1, j]
    ts = ts_of(r.code)
    a0 = adj.get((ts, dates[bi])); a1 = adj.get((ts, dates[bi+1]))
    if np.isnan(pc) or np.isnan(op) or pc <= 0 or a0 is None or a1 is None: continue
    gap = (op*a1)/(pc*a0) - 1
    rows.append((dates[bi], r.date, r.code, gap, dates[bi+1] <= END, r.pnl))
ev = pd.DataFrame(rows, columns=['buy_date', 'sell_date', 'code', 'gap', 'fillable', 'anchor_pnl'])
ev['year'] = ev.buy_date.str[:4]
ev.to_csv(OUT / 'entry_gap_events.csv', index=False)
def st(x):
    x = np.asarray(x, float); x = x[np.isfinite(x)]
    if len(x) < 5: return None
    return dict(n=len(x), mean_bps=round(float(x.mean())*1e4, 1), t=round(float(x.mean()/(x.std(ddof=1)/np.sqrt(len(x)))), 2),
                pct_pos=round(float((x > 0).mean())*100, 1))
res['event_gap'] = {'ALL': st(ev.gap)}
for y, g in ev.groupby('year'):
    res['event_gap'][y] = st(g.gap)
lim = ev[(ev.gap >= ev.code.map(lambda c: 0.197 if c.startswith(('30', '68')) else 0.097))]
res['event_gap']['open_limit_up_missed'] = dict(n=len(lim), mean_anchor_pnl_bps=round(float(lim.anchor_pnl.mean())*1e4, 1) if len(lim) else None)
(OUT / 'ab_entry_summary.json').write_text(json.dumps(res, ensure_ascii=False, indent=1))
print(json.dumps(res, ensure_ascii=False, indent=1))
