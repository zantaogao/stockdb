# -*- coding: utf-8 -*-
"""ab_event_sleeve.py — 事件独立袖套回测（执行端，不进打分模型）。
背景（uncon-feature-ic-findings 事件研究 1122）：续亏/首亏公告后事件窗超额 +1.3%/10d、
公告后40d归零、f8融合≥30分位带超额最强（+1.48%）。打分端加维已否（fc_1122），
本实验验证其作为独立袖套的账面价值：事件窗内做、窗外空仓吃现金。
规则：候选=ev_neg20=1（续亏/首亏公告后20交易日窗内）且 f8截面分位≥30；
     槽10 等权、按 f8 分位降序补位、fill=close、COST=0.0015；
     卖因：stop(pnl≤-12%) / expired(ev窗结束) / hold10(满10日脉衝窗) / score(分位<30)。
报告口径：袖套独立净值；投入日（持仓>0）表现为主指标；与 nav_B_v8 的相关/配对差仅参考
（袖套是增量资金臂，不是替换主账户）。
产物：nav_event_sleeve.csv / trades_event_sleeve.csv / ab_event_sleeve_summary.json
"""
import numpy as np, pandas as pd, lightgbm as lgb, duckdb, json
from pathlib import Path

B = Path('/Users/zantao/.hermes/stockdb/analysis/retrain_20260927_v8')
OUT = Path(__file__).parent
COST = 0.0015
START = '20250304'
END = '20260930'
SLOTS = 10

con = duckdb.connect('/Users/zantao/.hermes/stockdb/tushare.db', read_only=True)
cal = [str(r[0]).replace('-', '') for r in
       con.execute("SELECT DISTINCT trade_date FROM daily ORDER BY trade_date").fetchall()]
ci = {x: i for i, x in enumerate(cal)}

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
for t_, d_, c_ in con.execute(
        f"SELECT ts_code,trade_date,close FROM daily "
        f"WHERE ts_code IN ({allts}) AND trade_date IN ({dil})").fetchall():
    j = idx.get(str(t_)[:6]); i = di.get(str(d_))
    if j is None or i is None: continue
    PX[i, j] = float(c_)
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
P8 = np.full_like(M8, np.nan)
for i in range(len(dates)):
    row = M8[i]; ok = ~np.isnan(row)
    if ok.sum() > 100: P8[i, ok] = (pd.Series(row[ok]).rank(pct=True)*100).values

fc = pd.read_parquet(B / 'samples_fc.parquet', columns=['date', 'code', 'ev_neg20'])
fc = fc[(fc.date >= START) & (fc.date <= END)]
EV = np.nan_to_num(mkmat('ev_neg20', fc), nan=0.0).astype(bool)
print(f'事件袖套域: 候选池日均 {(EV & (P8 >= 30)).sum(axis=1).mean():.1f} 只/日 '
      f'(ev_neg20 日均 {EV.sum(axis=1).mean():.1f})', flush=True)

hd = np.zeros(len(codes), int); cost = np.full(len(codes), np.nan)
act = np.zeros(len(codes), bool); alloc = np.zeros(len(codes))
cash = 1.0; navs = []; trades = []
for i, d_ in enumerate(dates):
    for j in np.where(act)[0]:
        if hd[j] == 0: continue
        p = PX[i, j]
        if np.isnan(p): p = PX[i-1, j] if i > 0 and not np.isnan(PX[i-1, j]) else cost[j]
        pnl = p/cost[j]-1
        why = None
        if pnl <= -0.12: why = 'stop'
        elif not EV[i, j]: why = 'expired'
        elif hd[j] >= 10: why = 'hold10'
        elif P8[i, j] < 30: why = 'score'
        if why:
            cash += alloc[j]*(p/cost[j])*(1-COST)
            trades.append((d_, codes[j], why, pnl, hd[j], p))
            act[j] = False; alloc[j] = 0
    slots = SLOTS-act.sum()
    if slots > 0 and i > 0:
        cand = np.where((~act) & EV[i] & (P8[i] >= 30) & (~np.isnan(PX[i])))[0]
        order = cand[np.argsort(-P8[i, cand])]
        for j in order:
            if slots <= 0: break
            if np.isnan(PXC[i, j]) or PXC[i, j] >= LIM[j]: continue
            per = cash/slots
            if per <= 1e-9: break
            act[j] = True; cost[j] = PX[i, j]; hd[j] = 0; alloc[j] = per; cash -= per
            slots -= 1
    hd[act] += 1
    mv = sum(alloc[j]*(PX[i, j]/cost[j] if not np.isnan(PX[i, j]) and cost[j] > 0 else 1.0)
             for j in np.where(act)[0])
    navs.append((d_, cash+mv, int(act.sum())))
nav = pd.DataFrame(navs, columns=['date', 'nav', 'npos']); nav['ret'] = nav.nav.pct_change()
nav.to_csv(OUT / 'nav_event_sleeve.csv', index=False)
tr = pd.DataFrame(trades, columns=['date', 'code', 'reason', 'pnl', 'held', 'fill_px'])
tr.to_csv(OUT / 'trades_event_sleeve.csv', index=False)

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

inv = nav[nav.npos > 0].dropna(subset=['ret'])
res = dict(n_days=len(nav), invested_days=len(inv),
           final_nav=round(float(nav.nav.iloc[-1]), 4),
           ann_all=round(float((nav.nav.iloc[-1]/nav.nav.iloc[0])**(244/len(nav))-1)*100, 1),
           ann_invested=round(float((inv.nav.iloc[-1]/inv.nav.iloc[0])**(244/len(inv))-1)*100, 1) if len(inv) else None,
           sharpe_invested=round(float(inv.ret.mean()/inv.ret.std()*np.sqrt(244)), 2) if len(inv) and inv.ret.std() > 0 else None,
           maxdd=round(float((nav.nav/nav.nav.cummax()-1).min())*100, 1),
           n_trades=len(tr), win=round(float((tr.pnl > 0).mean())*100, 1) if len(tr) else None,
           avg_pnl_bps=round(float(tr.pnl.mean())*1e4, 0) if len(tr) else None,
           med_pnl_pct=round(float(tr.pnl.median())*100, 2) if len(tr) else None,
           reasons=tr.reason.value_counts().to_dict() if len(tr) else {},
           ret_nwt=round(float(nw_t(inv.ret)), 2) if len(inv) else None)
tr['yr'] = tr.date.str[:4]
res['by_year'] = {y: dict(n=len(g), win=round(float((g.pnl > 0).mean())*100, 1),
                          avg_bps=round(float(g.pnl.mean())*1e4, 0))
                  for y, g in tr.groupby('yr')}
# 与主账户参照对比（参考项非判据）
base = pd.read_csv(OUT / 'nav_B_v8.csv', dtype={'date': str}).set_index('date')['ret']
s = nav.set_index('date')['ret']
common = base.index.intersection(s.index)
b = base.loc[common].fillna(0); x = s.loc[common].fillna(0)
res['corr_vs_B_v8'] = round(float(np.corrcoef(b, x)[0, 1]), 3)
d = (x-b)
res['paired_vs_B_v8'] = dict(mean_daily_bps=round(float(d.mean())*1e4, 1), nw_t5=round(float(nw_t(d)), 2))
(OUT / 'ab_event_sleeve_summary.json').write_text(json.dumps(res, ensure_ascii=False, indent=1))
print(json.dumps(res, ensure_ascii=False, indent=1), flush=True)
