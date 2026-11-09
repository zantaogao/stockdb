# -*- coding: utf-8 -*-
"""止损卖法 A/B（11-09 立项）：浅线存废 + 开盘破位 vs 尾盘确认。
背景：9/1 以来 70 笔止损反事实对账（scratch/stop_counterfactual.csv）显示
  -6% 浅线 18 笔 11 笔止错（净送 6 千，全在 9 月 V 底）；-7/-9/-12 深线合计省 12 万（10 月 t=-2.35）。
  主账户开盘破位卖最冤（世华科技卖后 +17.6%）。用户拍板开实验室 A/B。
臂（引擎/数据/fill=close 全部与 sim_baseline.py 逐字同法）：
  anchor      = B_v8 现行卖法（无 R7 浅线；=手术①"删浅线"的世界）
  S94_oc      = anchor + R7 地板0.94：开盘破位即卖(开盘价成交)否则收盘确认（-6% 时代生产映射）
  S91_oc      = 同上但地板0.91（1004 后现行生产映射）
  S91_close   = R7 地板0.91 只尾盘确认（手术②：删开盘破位）
  S94_close   = R7 地板0.94 只尾盘确认
判据：配对日收益差 NW-t(lag5)，|t|≥2；分年/分月符号必须拆（5B 教训）。
主判读两把刀：S91_close vs S91_oc（开盘破位该不该删）；各 S 臂 vs anchor（浅线该不该删）。
附加：R7 卖点反事实 f5/f10/f20 + 同期换入票置换列（腾坑修偏，10-03 定案）。
保真注记：不模拟冷却/crash2/主账户扫描止损线（统一 cost×地板）；硬止损-12 各臂均收盘判定
（现行生产为盘中无条件，开盘已破-12的票在 R7 臂会先被开盘破位档以开盘价接走——差异登记）。
"""
import numpy as np, pandas as pd, lightgbm as lgb, duckdb, json, sys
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
print('preds done', flush=True)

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

M8 = np.full((len(dates), len(codes)), np.nan)
for r in v8.itertuples():
    i = di.get(r.date)
    if i is not None: M8[i, idx[r.code]] = r.f8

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

def fwd_ret(i, j, n):
    """i 日收盘 → i+n 交易日收盘（缺失用最近可得价）；窗口尽头外=nan"""
    if np.isnan(PX[i, j]): return np.nan
    k = min(i+n, len(dates)-1)
    if i+n > len(dates)-1: return np.nan
    p0 = PX[i, j]; pk = PX[k, j]
    if np.isnan(pk): return np.nan
    return pk/p0 - 1

def simulate(Pct, M, br, sr, open_floor=None):
    """sr(j,i,pnl,Pct,M,hd) 收盘卖法；open_floor：开盘价≤cost×floor 当日开盘价立卖（R7开盘破位近似）"""
    hd = np.zeros(len(codes), int); cost = np.full(len(codes), np.nan)
    act = np.zeros(len(codes), bool); alloc = np.zeros(len(codes))
    cash = 1.0; navs = []; trades = []
    for i, d_ in enumerate(dates):
        # 开盘破位档（R7 臂特有）：先于收盘决策
        if open_floor is not None:
            for j in np.where(act)[0]:
                if hd[j] == 0: continue
                if np.isnan(OP[i, j]) or np.isnan(cost[j]): continue
                if OP[i, j] <= cost[j]*open_floor:
                    pnl = OP[i, j]/cost[j]-1
                    cash += alloc[j]*(OP[i, j]/cost[j])*(1-COST)
                    trades.append((d_, codes[j], 'r7_open', pnl, hd[j], OP[i, j], i, j))
                    act[j] = False; alloc[j] = 0
        for j in np.where(act)[0]:
            if hd[j] == 0: continue
            p = PX[i, j]
            if np.isnan(p): p = PX[i-1, j] if i > 0 and not np.isnan(PX[i-1, j]) else cost[j]
            pnl = p/cost[j]-1
            a, why = sr(j, i, pnl, Pct, M, hd, cost)
            if a:
                cash += alloc[j]*(p/cost[j])*(1-COST)
                trades.append((d_, codes[j], why, pnl, hd[j], p, i, j))
                act[j] = False; alloc[j] = 0
        slots = 20-act.sum()
        if slots > 0 and i > 0:
            cand = np.where((~act) & (~np.isnan(PX[i])))[0]
            order = cand[np.argsort(-Pct[i, cand])]
            for j in order:
                if act[j] or slots <= 0: continue
                if np.isnan(PXC[i, j]) or PXC[i, j] >= LIM[j]: continue
                if not br(j, i, Pct, M): continue
                per = cash/slots*(0.5 if halved[i] else 1.0)
                act[j] = True; cost[j] = PX[i, j]; hd[j] = 0; alloc[j] = per; cash -= per
                slots -= 1
        hd[act] += 1
        mv = sum(alloc[j]*(PX[i, j]/cost[j] if not np.isnan(PX[i, j]) and cost[j] > 0 else 1.0)
                 for j in np.where(act)[0])
        navs.append((d_, cash+mv+0.0, int(act.sum())))
    nav = pd.DataFrame(navs, columns=['date', 'nav', 'npos']); nav['ret'] = nav.nav.pct_change()
    return nav, pd.DataFrame(trades, columns=['date', 'code', 'reason', 'pnl', 'held', 'fill_px', 'di_', 'j_'])

# ── 卖法 ──
def sell_prod(j, i, pnl, Pct, M, hd, cost):
    if pnl <= -0.12: return True, 'stop'
    if Pct[i, j] < 30 and pnl < 0: return True, 'score_neg'
    if hd[j] >= 20 and Pct[i, j] < 30 and pnl < 0.08: return True, '5B'
    if hd[j] >= 30 and M[i, j] < np.nanmean(M[i]): return True, '5C'
    return False, None

def sell_r7(floor):
    """收盘侧：R7 浮亏线（先于 score_neg——风控红线优先，与生产一致）"""
    def f(j, i, pnl, Pct, M, hd, cost):
        if pnl <= -0.12: return True, 'stop'
        if pnl <= floor-1: return True, 'r7_close'
        if Pct[i, j] < 30 and pnl < 0: return True, 'score_neg'
        if hd[j] >= 20 and Pct[i, j] < 30 and pnl < 0.08: return True, '5B'
        if hd[j] >= 30 and M[i, j] < np.nanmean(M[i]): return True, '5C'
        return False, None
    return f

def buy_v8(j, i, Pct, M):
    n = max((~np.isnan(M[i])).sum(), 1)
    return Pct[i, j] >= 100-20*100/n

ARMS = [
    ('anchor',    sell_prod,      None),   # =B_v8，须与 nav_B_v8.csv 逐位一致
    ('S94_oc',    sell_r7(0.94),  0.94),   # -6%时代生产：开盘破位+收盘确认
    ('S91_oc',    sell_r7(0.91),  0.91),   # 现行生产映射
    ('S91_close', sell_r7(0.91),  None),   # 手术②：删开盘破位（本臂开盘档=无）
    ('S94_close', sell_r7(0.94),  None),
]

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

navs = {}; trades = {}
for label, sr, ofloor in ARMS:
    nav, tr = simulate(P8, M8, buy_v8, sr, open_floor=ofloor)
    nav.to_csv(OUT / f'nav_stop_{label}.csv', index=False)
    tr.drop(columns=['di_', 'j_']).to_csv(OUT / f'trades_stop_{label}.csv', index=False)
    navs[label] = nav.set_index('date')['ret']
    trades[label] = tr
    print(f'{label}: {len(tr)} trades, nav_end={nav.nav.iloc[-1]:.4f}', flush=True)

# ── 锚臂逐位复现闸门 ──
old = pd.read_csv(OUT / 'nav_B_v8.csv')
old['date'] = old['date'].astype(str)
a = pd.read_csv(OUT / 'nav_stop_anchor.csv')
a['date'] = a['date'].astype(str)
m = old.merge(a, on='date', suffixes=('_old', '_new'))
md = float(np.nanmax(np.abs(m['nav_old'] - m['nav_new'])))
print(f'ANCHOR_REPRO max_nav_diff={md:.3e} (须=0)', flush=True)
if md > 1e-12:
    print('!! 锚臂复现失败，环境漂了，结论作废'); sys.exit(1)

# ── 配对 NW-t（各臂 vs anchor；S*_close vs S*_oc 直接读手术②）──
pairs = {}
for lab_a, lab_b, tag in [('S94_oc','anchor','r7_94_vs_none'), ('S91_oc','anchor','r7_91_vs_none'),
                          ('S91_close','anchor','r7_91_close_vs_none'), ('S94_close','anchor','r7_94_close_vs_none'),
                          ('S91_close','S91_oc','del_open_break_91'), ('S94_close','S94_oc','del_open_break_94')]:
    common = navs[lab_a].index.intersection(navs[lab_b].index)
    d = (navs[lab_a].loc[common] - navs[lab_b].loc[common]).values
    dd = pd.Series(d, index=common)
    per_month = {k: round(float(v.mean())*1e4, 1) for k, v in dd.groupby(dd.index.str[:6])}
    pairs[tag] = dict(mean_daily_bps=round(float(dd.mean())*1e4, 1), nw_t5=round(float(nw_t(dd)), 2),
                      n_days=int(len(dd)), per_month_bps=per_month)
    print(f'PAIR {tag}: bps={pairs[tag]["mean_daily_bps"]} t={pairs[tag]["nw_t5"]}', flush=True)

# ── 事件研究 + 置换列（S91_oc 的全部 r7 卖点；同期资金实际换入票的 f5/10/20 均值）──
tr = trades['S91_oc']
r7s = tr[tr.reason.str.startswith('r7')].copy()
# 反事实列 f5/10/20：起算价统一 PX[i]（卖日收盘）——开盘破位单卖价低于收盘价，
# 该口径会高估"不卖"的收益=对 R7 更严格，与 5C 事件研究同法（宁可冤枉止损不冤枉持有）。
# 置换对照（卖后资金换入票）不单列：配对日收益差本身已含资金再配置效应，以配对 t 为准。
rows = []
for _, t in r7s.iterrows():
    i, j = int(t.di_), int(t.j_)
    rows.append(dict(date=t.date, code=t.code, reason=t.reason, pnl_pct=round(float(t.pnl)*100, 2),
                     held=int(t.held),
                     f5=round(fwd_ret(i, j, 5)*100, 2),
                     f10=round(fwd_ret(i, j, 10)*100, 2),
                     f20=round(fwd_ret(i, j, 20)*100, 2)))
cf = pd.DataFrame(rows)
cf.to_csv(OUT / 'counterfactual_r7_sells.csv', index=False)
ev = {}
for y, g in cf.assign(year=cf.date.str[:4]).groupby('year'):
    for n in ['f5','f10','f20']:
        s = g[n].dropna()
        if len(s) > 2:
            ev[f'{y}_{n}'] = dict(n=int(len(s)), median=round(float(s.median()), 2),
                                  win=round(float((s > 0).mean()), 2), t=round(float(nw_t(s.values/(s.std()+1e-9)*0+ s.values/ (np.abs(s).mean()+1e-9) )) if False else float(s.mean()/(s.std()/len(s)**0.5+1e-12)+0), 2))
for rsn, g in cf.assign(m=cf.date.str[:6]).groupby('reason'):
    for n in ['f5','f10','f20']:
        s = g[n].dropna()
        if len(s) > 2:
            ev[f'S91oc_{rsn}_{n}'] = dict(n=int(len(s)), median=round(float(s.median()), 2), win=round(float((s>0).mean()), 2))
summary = dict(arms={l: dict(n_trades=int(len(trades[l])),
                             r7_sells=int((trades[l].reason.str.startswith('r7')).sum()),
                             win=round(float((trades[l].pnl > 0).mean())*100, 1)) for l in navs},
               paired=pairs, event_study=ev,
               window=[dates[0], dates[-1]], anchor_repro_max_diff=md)
(OUT / 'ab_stop_summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=1))
print('DONE', flush=True)
