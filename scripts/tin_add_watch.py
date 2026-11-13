#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""锡业股份(000960)加仓/风控哨兵 (no_agent cron用, 空stdout=静默)。
判据(2026-11-13与用户对齐, FOMC=12-08/09, 结果落12-10 03:00):
  加仓①: CME"到明年1月累计50bp"概率从峰值(>=60%)回落至<=55% 且 沪锡主连>=345000
  加仓②: 12-10后 市场对"再加一脚"(最远月累计25bp)定价<40% 且 沪锡站稳350000
  风控①: 沪锡主连 < 345000 (现货逻辑瓦解线; 收复350k自动解除并提示)
  风控②: 锡业股份现价 < 21.5 (减半仓观察线, 收复自动解除)
  预警: 12-10前 到明年1月累计75bp概率>=20% (市场在给第三脚定价, 别加)
CME概率源: 新浪7x24翻页抓最新一条"美联储观察/加息的概率"快讯(24h内), 也可--prob50/--prob75手动覆盖。
去重: tin_watch_state.json 同状态当日只报一次。
"""
import json, os, re, sys, time, urllib.request, datetime, gzip, io

DB = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = os.path.join(DB, 'tin_watch_state.json')

def get(url, referer=False):
    h = {'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)'}
    if referer:
        h['Referer'] = 'https://finance.sina.com.cn'
    req = urllib.request.Request(url, headers=h)
    r = urllib.request.urlopen(req, timeout=12)
    raw = r.read()
    if r.headers.get('Content-Encoding') == 'gzip' or raw[:2] == b'\x1f\x8b':
        raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
    return raw

def fetch_price():
    t = get('https://hq.sinajs.cn/list=sz000960', referer=True).decode('gbk')
    f = t.split('"')[1].split(',')
    return float(f[3]), float(f[2]), f[30]  # 现价 昨收 日期(YYYY-MM-DD)

def fetch_sn():
    last = None
    for attempt in range(3):
        try:
            e = json.loads(get('https://push2.eastmoney.com/api/qt/stock/get?secid=113.snm&fields=f43&invt=2&fltt=2'))
            return float(e['data']['f43'])
        except Exception as ex:
            last = ex
            time.sleep(3)
    # 兜底: 新浪国内期货主连 nf_SN0 (字段8=最新价)
    t = get('https://hq.sinajs.cn/list=nf_SN0', referer=True).decode('gbk')
    return float(t.split('"')[1].split(',')[8])

def fetch_cme():
    """翻新浪7x24找最新'美联储观察'快讯, 返回({累计bp:概率}, 快讯时间) 或 (None,None)"""
    now = datetime.datetime.now()
    for page in range(1, 25):
        try:
            d = json.loads(get(f'https://zhibo.sina.com.cn/api/zhibo/feed?zhibo_id=152&page={page}&page_size=50'))
        except Exception:
            return None, None
        items = d.get('result', {}).get('data', {}).get('feed', {}).get('list', [])
        if not items:
            return None, None
        for it in items:
            t = it.get('rich_text', '') or ''
            if ('美联储' in t and '概率' in t and '加息' in t) or '美联储观察' in t:
                create = it.get('create_time', '')  # 'YYYY-MM-DD HH:MM:SS'
                try:
                    ts = datetime.datetime.strptime(create, '%Y-%m-%d %H:%M:%S')
                    if (now - ts).total_seconds() > 26 * 3600:
                        return None, None
                except Exception:
                    return None, None
                pairs = re.findall(r'累计加息(\d+)个基点的概率为?([\d.]+)%', t)
                cum = {int(bp): float(p) for bp, p in pairs}
                if cum:
                    return cum, create
    return None, None

def arg(flag):
    if flag in sys.argv:
        return float(sys.argv[sys.argv.index(flag) + 1])
    return None

def main():
    try:
        stock_px, stock_pre, stock_date = fetch_price()
        sn_px = fetch_sn()
    except Exception as e:
        print(f'哨兵取价失败: {e}')  # 报错才吭声
        return
    today = datetime.date.today().isoformat()
    if stock_date != today:
        return  # 非交易日, 静默
    try:
        st = json.load(open(STATE))
    except Exception:
        st = {'prob_peak': 0.0, 'sent': {}}
    st.setdefault('sent', {}); st.setdefault('prob_peak', 0.0)

    manual50, manual75 = arg('--prob50'), arg('--prob75')
    if manual50 is not None:
        cum = {50: manual50, 75: (manual75 or st.get('cum', {}).get(75))}
        stamp = today
    else:
        cum, stamp = fetch_cme()
    alerts = []

    def fire(key, msg):
        if st['sent'].get(key) != today:
            st['sent'][key] = today
            alerts.append(msg)

    if cum:
        st['cum'] = cum; st['cum_at'] = stamp
        far_bp = max(cum.keys())
        if today < '2026-12-10':
            p50, p75 = cum.get(50), cum.get(75)
            st['prob_peak'] = max(st['prob_peak'], p50 or 0.0)
            if p50 is not None and p50 <= 55 and st['prob_peak'] >= 60 and sn_px >= 345000:
                fire('buy_prob_drop', f'🟢加仓信号: 到明年1月累计50bp概率 {p50:.1f}%(峰值{st["prob_peak"]:.1f}%→回落) 且沪锡{sn_px:.0f}守住345k → 锡业可补仓')
                st['prob_peak'] = 0.0
            if p75 is not None and p75 >= 20:
                fire('prob75_high', f'⚠️预警: 累计75bp概率升到{p75:.1f}% 市场在给第三脚定价 → 不要加仓')
        else:  # FOMC后快讯会重新锚定: "累计25bp"=决议后再加一脚的概率
            p_extra = cum.get(25)
            if p_extra is not None:
                if p_extra < 40 and sn_px >= 350000:
                    fire('buy_after_fomc', f'🟢加仓信号: FOMC已过, 市场对再加息定价仅{p_extra:.1f}% 且沪锡站稳350k({sn_px:.0f}) → 锡业可补仓')
                elif p_extra >= 60:
                    fire('extra_high', f'⚠️预警: FOMC后再加息定价升到{p_extra:.1f}% → 紧缩未完, 别加')
    if sn_px < 345000:
        fire('risk_sn_break', f'🔴风控: 沪锡主连{sn_px:.0f}跌破345000现货逻辑瓦解线 → 锡业底仓重新评估')
        st['sent'].pop('sn_recover', None)
    else:
        if sn_px >= 350000 and 'risk_sn_break' in st['sent']:
            fire('sn_recover', f'✅沪锡收复350k({sn_px:.0f}), 破位预警解除')
            st['sent'].pop('risk_sn_break', None)
    if stock_px < 21.5:
        fire('risk_stock_break', f'🔴风控: 锡业股份现价{stock_px:.2f}跌破21.5减半仓观察线 (日内{(stock_px/stock_pre-1)*100:+.1f}%)')
    else:
        st['sent'].pop('risk_stock_break', None)

    json.dump(st, open(STATE, 'w'), ensure_ascii=False)
    for a in alerts:
        print(a)  # 无触发=空stdout=不推送

if __name__ == '__main__':
    main()
