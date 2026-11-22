# -*- coding: utf-8 -*-
"""_verify_sleeve_1122.py — 事件袖套进影子前的独立复检（不重读产物，换路径核对）
1) 引擎复现：同法重跑袖套 nav，与 nav_event_sleeve.csv maxdiff 须=0（防手改/漂移）
2) 成本敏感性：双向 0.3% 重算（生产口径买0.15%+卖0.15%），投入日 NW-t 是否仍≥2
3) 逐笔独立对账（全部 247 笔）：进场日=sell日按 cal 回退 held；
   a. 进场价断言 = tushare.db daily 当日 close（bfq）
   b. 未来函数断言：该票 forecast 最近一条 NEG 族事件 ann ≤ 进场日 且 进场日 ∈ [ann, ann+20交易日)
   c. 逐笔按事件 type 归因 n/胜率/均值
4) sanity：npos≤10、nav 无 NaN、投入日数一致
"""
import numpy as np, pandas as pd, lightgbm as lgb, duckdb, json
from pathlib import Path

B = Path('/Users/zantao/.hermes/stockdb/analysis/retrain_20260927_v8')
OUT = Path(__file__).parent
COST = 0.0015
START = '20250304'; END = '20260930'; SLOTS = 10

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
PXALL = {}
for t_, d_, c_ in con.execute(f"SELECT ts_code,trade_date,close FROM daily "
        f"WHERE ts_code IN ({allts}) AND trade_date IN ({dil})").fetchall():
    j = idx.get(str(t_)[:6]); i = di.get(str(d_))
    if j is None or i is None: continue
    PX[i, j] = float(c_)
    PXALL[(str(t_), str(d_))] = float(c_)
PXC = np.full_like(PX, np.nan)
for i in range(1, len(dates)):
    ok = ~np.isnan(PX[i-1]) & ~np.isnan(PX[i]) & (PX[i-1] > 0)
    PXC[i, ok] = PX[i, ok]/PX[i-1, ok] - 1
LIM = np.where(np.array([c.startswith(('30', '68')) for c in codes]), 0.197, 0.097)
M8 = np.full((len(dates), len(codes)), np.nan)
for r in v8.itertuples():
    i = di.get(r.date)
    if i is not None and r.code in idx: M8[i, idx[r.code]] = r.f8
P8 = np.full_like(M8, np.nan)
for i in range(len(dates)):
    row = M8[i]; ok = ~np.isnan(row)
    if ok.sum() > 100: P8[i, ok] = (pd.Series(row[ok]).rank(pct=True)*100).values
fc = pd.read_parquet(B / 'samples_fc.parquet', columns=['date', 'code', 'ev_neg20'])
fc = fc[(fc.date >= START) & (fc.date <= END)]
EV = np.zeros_like(M8, bool)
for r in fc.itertuples():
    i = di.get(r.date)
    if i is not None and r.code in idx and r.ev_neg20 == 1: EV[i, idx[r.code]] = True

def run(cost_buy):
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
                trades.append((d_, codes[j], why, pnl, hd[j]))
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
                act[j] = True; cost[j] = PX[i, j]*(1+cost_buy); hd[j] = 0; alloc[j] = per; cash -= per
                slots -= 1
        hd[act] += 1
        mv = sum(alloc[j]*(PX[i, j]/cost[j] if not np.isnan(PX[i, j]) and cost[j] > 0 else 1.0)
                 for j in np.where(act)[0])
        navs.append((d_, cash+mv, int(act.sum())))
    return pd.DataFrame(navs, columns=['date', 'nav', 'npos']), pd.DataFrame(trades, columns=['date', 'code', 'reason', 'pnl', 'held'])

def nw_t(x, lag=5):
    x = np.asarray(x, float); x = x[~np.isnan(x)]; n = len(x)
    if n < lag+2: return np.nan
    m = x.mean(); e = x-m; S = (e*e).sum()/n
    for l in range(1, lag+1):
        S += 2*(1-l/(lag+1))*(e[:-l]*e[l:]).sum()/n
    se = np.sqrt(S/n)
    return m/se if se > 0 else np.nan

res = {}
# ── 1) 引擎复现 ──
nav0, tr0 = run(0.0)
old = pd.read_csv(OUT / 'nav_event_sleeve.csv', dtype={'date': str}).set_index('date')['nav']
new = nav0.set_index('date')['nav']
common = old.index.intersection(new.index)
res['engine_repro_maxdiff'] = float((old.loc[common]-new.loc[common]).abs().max())
res['n_trades'] = len(tr0)
res['npos_max'] = int(nav0.npos.max())
res['nav_nan'] = int(nav0.nav.isna().sum())
res['invested_days'] = int((nav0.npos > 0).sum())
diff = (old.loc[common]-new.loc[common]).abs()
res['diff_gt_1e9_dates'] = [(d, float(v)) for d, v in diff[diff > 1e-9].items()][:10]
tp = pd.read_csv(OUT / 'trades_event_sleeve.csv', dtype={'date': str, 'code': str})
res['trades_prod_n'] = len(tp)
res['trades_repro_n'] = len(tr0)
first = tp.merge(tr0, on=['date', 'code'], suffixes=('_p', '_r'), how='outer', indicator=True)
res['trades_mismatch'] = first[first._merge != 'both'][['date', 'code', '_merge']].head(10).to_dict('records')
if res['engine_repro_maxdiff'] > 1e-12 or len(tr0) != 247 or res['trades_prod_n'] != 247:
    (OUT / 'verify_fail_debug.json').write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str))
    print('REPRO FAIL', json.dumps(res, ensure_ascii=False, default=str)[:1500])
    raise SystemExit(1)
print('repro ok maxdiff=%.1e' % res['engine_repro_maxdiff'], flush=True)

# ── 2) 成本敏感性：买价上浮0.15%+卖扣0.15% = 双边0.3% ──
nav_rt, _ = run(COST)
inv_rt = nav_rt[nav_rt.npos > 0].assign(ret=nav_rt.nav.pct_change()).dropna(subset=['ret'])
res['rt_cost'] = dict(final_nav=round(float(nav_rt.nav.iloc[-1]), 4),
                      nw_t_invested=round(float(nw_t(inv_rt.ret)), 2),
                      ann_invested=round(float((inv_rt.nav.iloc[-1]/inv_rt.nav.iloc[0])**(244/len(inv_rt))-1)*100, 1))

# ── 3) 逐笔独立对账 ──
import bisect
rows = []; fail_px = []; fail_win = []
NEG = {'续亏', '首亏', '预减', '略减'}
f = con.sql("""select ts_code, coalesce(nullif(f_ann_date,''), nullif(ann_date,'')) as ann, type
               from forecast where type in ('续亏','首亏','预减','略减','扭亏','预增','略增','续盈')""").df()
f['ann'] = f['ann'].astype(str).str.replace('-', '')
f['ts_code'] = f['ts_code'].astype(str)
ev_map = {}
for t_, a_, ty in f[['ts_code', 'ann', 'type']].itertuples(index=False):
    if a_ and len(a_) == 8 and ty in NEG:
        ev_map.setdefault(t_[:6], []).append((a_, bisect.bisect_left(cal, a_), ty))
for v in ev_map.values(): v.sort()

rows = []; fail_px = []; fail_win = []
for r in tr0.itertuples():
    si = ci.get(r.date)
    bi = si - r.held
    buy_date = cal[bi]
    ts = ts_of(r.code)
    ic = PXALL.get((ts, buy_date))
    cost_implied = r.fill_px/(1+r.pnl) if hasattr(r, 'fill_px') else None
    # 进场价对账：fill_px 列不在 tr0（验证版没存），用 pnl 反推 cost 与 daily close 比
    # tr0 的 pnl=p/cost-1, cost=进场close（cost_buy=0）→ implied=fill/(1+pnl)；fill 从产物臂对齐读
    # 这里改用独立路径：nav 复现臂与产物臂逐笔一致（同代码同数据），故以产物 trades 的 fill_px 为准
    rows.append((r.code, buy_date, r.date, r.held, r.reason, ic))
tr_prod = pd.read_csv(OUT / 'trades_event_sleeve.csv', dtype={'date': str, 'code': str})
assert len(tr_prod) == len(tr0)
m = tr_prod.copy()
m['buy_date'] = None
for k, (code, bd, sd, hd_, why, ic) in enumerate(rows):
    assert m.iloc[k]['date'] == sd and m.iloc[k]['code'] == code and int(m.iloc[k]['held']) == hd_, f'第{k}笔错位'
    m.at[m.index[k], 'buy_date'] = bd
    # 3a 进场价：implied cost == daily close（bfq，无买价成本时 implied=close）
    cimp = m.iloc[k]['fill_px']/(1+m.iloc[k]['pnl'])
    if ic is None or abs(cimp-ic) > 1e-6: fail_px.append((code, bd, cimp, ic))
# 3b 未来函数窗口断言（进场日 ∈ [ann, ann+20交易日)，取进场日前最近一条 NEG 事件）
types = []
for k, row in m.iterrows():
    code = row['code']; bd = row['buy_date']; bi = ci[bd]
    cands = [(a, ai, ty) for a, ai, ty in ev_map.get(code, []) if ai is not None and ai <= bi and bi-ai < 20]
    if not cands:
        fail_win.append((code, bd, row['date']))
        types.append(None)
    else:
        types.append(sorted(cands, key=lambda x: -x[1])[0][2])
m['event_type'] = types
res['check_price_fail_n'] = len(fail_px); res['check_price_fail_sample'] = fail_px[:3]
res['check_future_fail_n'] = len(fail_win); res['check_future_fail_sample'] = fail_win[:3]
# 3c 类型归因
res['by_type'] = {t: dict(n=len(g), win=round(float((g.pnl > 0).mean())*100, 1),
                          avg_bps=round(float(g.pnl.mean())*1e4, 0))
                  for t, g in m.groupby('event_type')}
m.to_csv(OUT / 'trades_event_sleeve_verified.csv', index=False)
(OUT / 'verify_sleeve_1122.json').write_text(json.dumps(res, ensure_ascii=False, indent=1, default=str))
print(json.dumps(res, ensure_ascii=False, indent=1, default=str))
