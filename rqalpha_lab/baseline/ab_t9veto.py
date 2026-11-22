# -*- coding: utf-8 -*-
"""ab_t9veto.py — 执行端负向过滤 A/B：t9×n3 派发交互维做买入否决。
背景：截面端该交互 NW-t -11.2 三年同号（高上榜×慢爬=派发，负向）；打分端加维被否
（int_1122 NW-t 1.53 不过闸），机制改走执行端——买入选票时否决派发形态票。
臂：T0_anchor = B_v8 现行（锚，nav 与 nav_B_v8.csv 逐位=0 差）
    T97_veto  = 买入时否决 ix_t9n3 当日截面 ≥P97 的票（否决前 3%）
    T90_veto  = 否决 ≥P90 的票（前 10%，看剂量方向）
判据：配对日收益差 NW-t(lag5) |t|≥2（skill 铁律2），否决命中数/年被剂量审计。
ix_t9n3 源=samples_int.parquet（rank_c 复刻 _combo_mine_1031，面板宇宙口径）。
产物：nav/trades_T{0,97,90}* / ab_t9veto_summary.json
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

dates = sorted(d for d in v8.date.unique() if ci.get(d) is not None and d <= END)
codes = sorted(v8.code.unique()); idx = {c: i for i, c in enumerate(codes)}; di = {d: i for i, d in enumerate(dates)}
dil = ",".join(f"'{d}'" for d in dates); allts = ",".join(f"'{ts_of(c)}'" for c in codes)

PX = np.full((len(dates), len(codes)), np.nan)
OP = np.full_like(PX, np.nan)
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

def mkmat(col, src):
    M = np.full((len(dates), len(codes)), np.nan)
    for r in src.itertuples():
        i = di.get(r.date)
        if i is not None and r.code in idx: M[i, idx[r.code]] = getattr(r, col)
    return M
M8 = mkmat('f8', v8)

def pctmat(M):
    O = np.full_like(M, np.nan)
    for i in range(len(M)):
        row = M[i]; ok = ~np.isnan(row)
        if ok.sum() > 100: O[i, ok] = (pd.Series(row[ok]).rank(pct=True)*100).values
    return O
P8 = pctmat(M8)

# 否决掩码：ix_t9n3 当日截面分位
sm = pd.read_parquet(B / 'samples_int.parquet', columns=['date', 'code', 'ix_t9n3'])
sm = sm[(sm.date >= START) & (sm.date <= END)]
IX = mkmat('ix_t9n3', sm)
Q = {}
for q in (90, 97):
    V = np.zeros_like(PX, bool)
    for i in range(len(dates)):
        row = IX[i]; ok = ~np.isnan(row)
        if ok.sum() > 100:
            thr = np.nanpercentile(row, q)
            V[i] = ok & (row >= thr)
    Q[q] = V
    print(f'否决掩码 P{q}: 日均否决 {V.sum(axis=1).mean():.0f} 只/日', flush=True)

halved = np.full(len(dates), False)
for i, d_ in enumerate(dates):
    if d_ in imap and ci[d_] > 0 and cal[ci[d_]-1] in imap:
        halved[i] = imap[d_]/imap[cal[ci[d_]-1]] - 1 <= -0.02

def simulate(Pct, M, br, sr, veto=None):
    hd = np.zeros(len(codes), int); cost = np.full(len(codes), np.nan)
    act = np.zeros(len(codes), bool); alloc = np.zeros(len(codes))
    cash = 1.0; navs = []; trades = []; veto_hits = 0
    for i, d_ in enumerate(dates):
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
        slots = 20-act.sum()
        if slots > 0 and i > 0:
            cand = np.where((~act) & (~np.isnan(PX[i])))[0]
            order = cand[np.argsort(-Pct[i, cand])]
            for j in order:
                if act[j] or slots <= 0: continue
                if np.isnan(PXC[i, j]) or PXC[i, j] >= LIM[j]: continue
                n = max((~np.isnan(M[i])).sum(), 1)
                if not (Pct[i, j] >= 100-20*100/n): continue
                if veto is not None and veto[i, j]:
                    veto_hits += 1
                    continue
                per = cash/slots*(0.5 if halved[i] else 1.0)
                act[j] = True; cost[j] = PX[i, j]; hd[j] = 0; alloc[j] = per; cash -= per
                slots -= 1
        hd[act] += 1
        mv = sum(alloc[j]*(PX[i, j]/cost[j] if not np.isnan(PX[i, j]) and cost[j] > 0 else 1.0)
                 for j in np.where(act)[0])
        navs.append((d_, cash+mv+0.0, int(act.sum())))
    nav = pd.DataFrame(navs, columns=['date', 'nav', 'npos']); nav['ret'] = nav.nav.pct_change()
    return nav, pd.DataFrame(trades, columns=['date', 'code', 'reason', 'pnl', 'held', 'fill_px']), veto_hits

def sell_prod(j, i, pnl, Pct, M, hd):
    if pnl <= -0.12: return True, 'stop'
    if Pct[i, j] < 30 and pnl < 0: return True, 'score_neg'
    if hd[j] >= 20 and Pct[i, j] < 30 and pnl < 0.08: return True, '5B'
    if hd[j] >= 30 and M[i, j] < np.nanmean(M[i]): return True, '5C'
    return False, None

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

res = {}; navs = {}
for label, veto in [('T0_anchor', None), ('T97_veto', Q[97]), ('T90_veto', Q[90])]:
    nav, tr, hits = simulate(P8, M8, None, sell_prod, veto)
    nav.to_csv(OUT / f'nav_{label}.csv', index=False)
    tr.to_csv(OUT / f'trades_{label}.csv', index=False)
    navs[label] = nav.set_index('date')['ret']
    res[label] = dict(veto_hits_total=hits, n_trades=len(tr),
                      win=round(float((tr.pnl > 0).mean())*100, 1) if len(tr) else None,
                      avg_pnl_bps=round(float(tr.pnl.mean())*1e4, 0) if len(tr) else None)
    print(label, 'hits=', hits, 'trades=', len(tr), flush=True)

old = pd.read_csv(OUT / 'nav_B_v8.csv', dtype={'date': str}).set_index('date')['nav']
new = pd.read_csv(OUT / 'nav_T0_anchor.csv', dtype={'date': str}).set_index('date')['nav']
common = old.index.intersection(new.index)
maxd = float((old.loc[common]-new.loc[common]).abs().max())
res['anchor_repro_maxdiff'] = maxd
print('REPRO maxdiff =', maxd, flush=True)
assert maxd == 0.0, '锚复现失败=环境漂'

pairs = {}
for label in ['T97_veto', 'T90_veto']:
    d = (navs[label]-navs['T0_anchor']).dropna()
    yr = {}
    for y, g in d.groupby(d.index.str[:4]):
        yr[y] = dict(mean_bps=round(float(g.mean())*1e4, 1), nw_t=round(float(nw_t(g)), 2), n=len(g))
    pairs[label] = dict(mean_daily_bps=round(float(d.mean())*1e4, 1),
                        nw_t5=round(float(nw_t(d)), 2), n_days=int(len(d)), by_year=yr)
res['paired'] = pairs
(OUT / 'ab_t9veto_summary.json').write_text(json.dumps(res, ensure_ascii=False, indent=1))
print('PAIRED:', json.dumps(pairs, ensure_ascii=False), flush=True)
