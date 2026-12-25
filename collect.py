#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
증시 공탐이 앱 데이터 수집기
GitHub Actions가 정해진 시간마다 실행해서 4개국 점수를 out/latest.json 하나로 모아요.

  미국 : CNN 발표 값 (막히면 일본·대만 저장소에 있는 값)
  한국 : 앱 전용 계산식 (아래 KR_WEIGHTS)
  일본 : feargreedjapan 저장소의 계산 코드를 임시로 실행한 값 (실패하면 저장소에 있는 값)
  대만 : feargreed-taiwan 저장소의 값

out/kr-live.json 은 앱이 한국 현재가로 점수를 바로 다시 계산할 때 쓰는 재료예요.
나라마다 지수·환율(quotes)과, 지표별 점수 옆에 그 근거가 된 실제 숫자도 함께 담아요.

한 나라가 실패해도 나머지는 갱신하고, 실패한 나라는 직전 값에 stale(지연) 표시를 붙여 남겨요.
"""
import json
import math
import os
import sys
import time
from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote

import requests

KST = timezone(timedelta(hours=9))
ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "out", "latest.json")
KR_LIVE = os.path.join(ROOT, "out", "kr-live.json")
JP_LOCAL = os.path.join(ROOT, ".jp", "public", "data", "latest.json")

RAW = "https://raw.githubusercontent.com/kimpobblare1/"
JP_URL = RAW + "feargreedjapan/main/public/data/latest.json"
TW_URL = RAW + "feargreed-taiwan/main/data/latest.json"
TW_CACHE = RAW + "feargreed-taiwan/main/data/tw_cache.json"
GEMI = RAW + "gemidata-data/data/"
KR_API = "https://feargree-api.vercel.app/api"
CNN_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"}

# ── 한국 지수 규칙 ─────────────────────────────────────────
# 지표마다 "최근 1년(250거래일) 중 어느 위치인지"를 0~100으로 바꾼 뒤 비중대로 더해요.
KR_WEIGHTS = {"momentum": .25, "vol": .20, "rsi": .15, "kosdaq": .10, "fx": .15, "credit": .15}
KR_INVERT = {"vol", "fx"}   # 값이 클수록 공포인 지표 (변동성 확대, 원화 약세)
WINDOW = 250
MIN_POINTS = 120            # 비교할 기록이 이보다 적으면 그 지표는 빼요
MIN_WEIGHT = .6             # 구한 지표의 비중 합이 이보다 작으면 점수를 내지 않아요
SMOOTH = 1                  # 며칠 평균하지 않고 그날 값만 써요 (3으로 바꾸면 최근 3거래일 평균)
LEAN = .9                   # 점수를 중립(50)에서 공포·탐욕 쪽으로 살짝 밀어요. 1이면 안 밀고, 작을수록 많이 밀어요 (.9는 최대 2점)
DAYS = 30                   # 그래프에 쓰는 거래일 수

CNN_KEYS = [("market_momentum_sp500", "momentum"), ("stock_price_strength", "highs"),
            ("stock_price_breadth", "breadth"), ("put_call_options", "putcall"),
            ("market_volatility_vix", "vol"), ("junk_bond_demand", "junk"), ("safe_haven_demand", "safe")]
# 일본 저장소는 지표 이름이 일본어라서 앱에서 쓰는 이름표로 바꿔요
JP_KEYS = {"市場モメンタム": "momentum", "変動性": "vol", "株価の強さ": "strength",
           "短期の過熱感": "rsi", "為替（円）": "fx", "安全資産への選好": "safe"}
JP_US_KEYS = {"市場モメンタム": "momentum", "株価の強さ": "highs", "株価の幅": "breadth", "プット／コール": "putcall",
              "市場の変動性": "vol", "ジャンクボンド需要": "junk", "安全資産への需要": "safe"}


def log(*a):
    print(*a, flush=True)


def get_json(url, headers=UA, tries=3, timeout=20, **kw):
    err = None
    for i in range(tries):
        try:
            r = requests.get(url, headers=headers, timeout=timeout, **kw)
            r.raise_for_status()
            return r.json()
        except Exception as e:  # noqa: BLE001
            err = e
            time.sleep(2 * (i + 1))
    raise RuntimeError("%s: %s" % (url.split("?")[0], err))


def yahoo(symbol, rng="3y", least=WINDOW + 130):
    """야후 일별 종가 → [(YYYY-MM-DD, 종가), ...] (오래된 순)"""
    err = None
    for host in ("query1", "query2"):
        try:
            res = get_json("https://%s.finance.yahoo.com/v8/finance/chart/%s" % (host, quote(symbol, safe="")),
                           params={"interval": "1d", "range": rng}, tries=2)["chart"]["result"][0]
            meta = res.get("meta") or {}
            off = meta.get("gmtoffset") or 0
            iso = lambda t: datetime.fromtimestamp(t + off, timezone.utc).date().isoformat()  # noqa: E731
            out = {iso(t): float(c) for t, c in zip(res["timestamp"], res["indicators"]["quote"][0]["close"]) if c}
            if meta.get("regularMarketPrice") and meta.get("regularMarketTime"):   # 오늘 칸이 비어 있을 때 최근 체결가로 채움
                d = iso(meta["regularMarketTime"])
                if d > max(out):
                    out[d] = float(meta["regularMarketPrice"])
            if len(out) < least:
                raise ValueError("기록이 너무 적어요 (%d일)" % len(out))
            return sorted(out.items())
        except Exception as e:  # noqa: BLE001
            err = e
    raise RuntimeError("야후 %s: %s" % (symbol, err))


def f2(v):
    return None if v is None else round(float(v), 2)


def raw_of(**kw):
    """지표 옆에 붙이는 근거 숫자. 비어 있는 것은 빼요."""
    return {k: f2(v) for k, v in kw.items() if v is not None}


def quote_row(key, series):
    """[이름표, 값, 전날보다 얼마, 몇 %, 날짜]"""
    (_, a), (d, b) = series[-2], series[-1]
    return [key, f2(b), f2(b - a), f2((b / a - 1) * 100), d]


def quotes(*pairs):
    """(이름표, 야후 기호 또는 이미 받은 기록) 여러 개 → 지수·환율 목록. 못 받은 것은 빼요."""
    out = []
    for key, src in pairs:
        ser = soft(key, yahoo, src, "1mo", 2) if isinstance(src, str) else src
        if ser and len(ser) > 1:
            out.append(quote_row(key, ser))
    return out


# ── 계산 도구 ─────────────────────────────────────────────
def momentum(c, n=125):
    """n일 평균보다 몇 % 위(아래)에 있는지"""
    return [None if i < n - 1 else (c[i] / (sum(c[i - n + 1:i + 1]) / n) - 1) * 100 for i in range(len(c))]


def change(c, n=20):
    """n일 전보다 몇 % 변했는지"""
    return [None if i < n else (c[i] / c[i - n] - 1) * 100 for i in range(len(c))]


def volatility(c, n=20):
    """최근 n일 하루 등락률의 표준편차(연율 %)"""
    r = [0.0] + [math.log(b / a) for a, b in zip(c, c[1:])]
    out = [None] * len(c)
    for i in range(n, len(c)):
        w = r[i - n + 1:i + 1]
        m = sum(w) / n
        out[i] = math.sqrt(sum((x - m) ** 2 for x in w) / (n - 1) * 252) * 100
    return out


def rsi(c, n=14):
    """최근 오른 힘과 내린 힘의 비율 (와일더 방식)"""
    out = [None] * len(c)
    up = [max(b - a, 0) for a, b in zip(c, c[1:])]
    dn = [max(a - b, 0) for a, b in zip(c, c[1:])]
    g, l = sum(up[:n]) / n, sum(dn[:n]) / n
    for i in range(n, len(c)):
        if i > n:
            g, l = (g * (n - 1) + up[i - 1]) / n, (l * (n - 1) + dn[i - 1]) / n
        out[i] = 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    return out


def rsi_state(c, n=14):
    """와일더 평균 [오른 힘, 내린 힘]의 마지막 두 날 값 (앱이 오늘 값을 이어 계산할 때 써요)"""
    up = [max(b - a, 0) for a, b in zip(c, c[1:])]
    dn = [max(a - b, 0) for a, b in zip(c, c[1:])]
    g, l = sum(up[:n]) / n, sum(dn[:n]) / n
    out = [[g, l]]
    for i in range(n, len(up)):
        g, l = (g * (n - 1) + up[i]) / n, (l * (n - 1) + dn[i]) / n
        out.append([g, l])
    return out[-2:]


def align(base, series, max_gap=10):
    """base의 각 날짜에 대해 그날 또는 직전 값을 붙임 (너무 오래된 값은 쓰지 않음)"""
    ds = [d for d, _ in series]
    out = []
    for d in base:
        i = bisect_right(ds, d) - 1
        ok = i >= 0 and series[i][1] is not None and (date.fromisoformat(d) - date.fromisoformat(ds[i])).days <= max_gap
        out.append(series[i][1] if ok else None)
    return out


def rank(vals, i):
    """최근 1년 값들 가운데 i번째 값의 위치 (0~100)"""
    if vals[i] is None:
        return None
    w = [v for v in vals[max(0, i - WINDOW + 1):i + 1] if v is not None]
    if len(w) < MIN_POINTS:
        return None
    x = vals[i]
    return 100.0 * (sum(v < x for v in w) + .5 * sum(v == x for v in w)) / len(w)


def r0(v):
    return None if v is None else int(math.floor(float(v) + .5))


def lean(v):
    d = v - 50
    return 50 + math.copysign(50 * (abs(d) / 50) ** LEAN, d)


def compute_kr(kospi, kosdaq=None, fx=None, credit=None):
    """재료가 일부 빠져도 남은 지표로 계산해요. 코스피는 꼭 있어야 해요."""
    dates, c = [d for d, _ in kospi], [v for _, v in kospi]
    ret = change(c)
    raw = {"momentum": momentum(c), "vol": volatility(c), "rsi": rsi(c)}
    if kosdaq:
        kq = align(dates, [(d, v) for (d, _), v in zip(kosdaq, change([v for _, v in kosdaq]))], 5)
        raw["kosdaq"] = [a - b if a is not None and b is not None else None for a, b in zip(kq, ret)]
    if fx:
        raw["fx"] = align(dates, [(d, v) for (d, _), v in zip(fx, change([v for _, v in fx]))], 5)
    if credit:
        raw["credit"] = align(dates, [(d, v) for (d, _), v in zip(credit, change([v for _, v in credit]))], 10)

    rows = []
    for i in range(max(0, len(c) - DAYS - 25), len(c)):
        parts = {}
        for k, vals in raw.items():
            p = rank(vals, i)
            if p is not None:
                parts[k] = 100 - p if k in KR_INVERT else p
        w = sum(KR_WEIGHTS[k] for k in parts)
        if w >= MIN_WEIGHT:
            rows.append((dates[i], sum(parts[k] * KR_WEIGHTS[k] for k in parts) / w, parts))
    if not rows or rows[-1][0] != dates[-1]:
        raise RuntimeError("한국 지수를 계산할 기록이 부족해요")
    sm = [(rows[i][0], lean(sum(r[1] for r in rows[max(0, i - SMOOTH + 1):i + 1]) / len(rows[max(0, i - SMOOTH + 1):i + 1])))
          for i in range(len(rows))]
    last = rows[-SMOOTH:]
    ind = []
    for k in KR_WEIGHTS:
        v = [r[2][k] for r in last if k in r[2]]
        if v:
            ind.append([k, r0(sum(v) / len(v))])
    at = lambda n: r0(sm[-n][1]) if len(sm) >= n else None  # noqa: E731
    now = lambda k: raw[k][-1] if k in raw else None  # noqa: E731
    facts = {
        "momentum": raw_of(now=c[-1], avg=sum(c[-125:]) / 125, gap=now("momentum")),
        "vol": raw_of(vol=now("vol")),
        "rsi": raw_of(rsi=now("rsi")),
        "kosdaq": raw_of(kosdaq=kq[-1] if kosdaq else None, kospi=ret[-1], gap=now("kosdaq")),
        "fx": raw_of(rate=fx[-1][1] if fx else None, chg=now("fx")),
        "credit": raw_of(bal=credit[-1][1] if credit else None, chg=now("credit")),
    }
    ind = [[k, v, facts[k]] for k, v in ind]
    log("   한국 실측값:", {k: round(v[-1], 2) for k, v in raw.items() if v[-1] is not None})
    # 앱에서 현재가로 다시 계산할 때 필요한 재료 (최근 1년 실측값과 며칠치 종가)
    tail = lambda k: [None if v is None else round(v, 5) for v in raw[k][-WINDOW:]] if k in raw else None  # noqa: E731
    now20 = lambda ser: round((ser[-1][1] / ser[-21][1] - 1) * 100, 5) if ser and len(ser) > 20 else None  # noqa: E731
    kit = {"as_of": dates[-1], "weights": KR_WEIGHTS, "invert": sorted(KR_INVERT), "smooth": SMOOTH, "lean": LEAN, "min_points": MIN_POINTS,
           "raw": {k: tail(k) for k in raw}, "kospi": c[-126:], "kosdaq": [v for _, v in kosdaq[-22:]] if kosdaq else None,
           "rsi": rsi_state(c), "rows": [[s, parts] for _, s, parts in rows[-3:]],
           "fx": [now20(fx), fx[-1][1]] if fx else None, "credit": [now20(credit), credit[-1][1]] if credit else None}
    return {"score": at(1), "prev": at(2), "week": at(6), "month": at(22), "as_of": dates[-1],
            "ind": ind, "hist": [[d, r0(s)] for d, s in sm[-DAYS:]], "kit": kit}


# ── 나라별 수집 ───────────────────────────────────────────
def soft(name, fn, *a):
    try:
        return fn(*a)
    except Exception as e:  # noqa: BLE001
        log("   ⚠ %s 실패: %s" % (name, e))
        return None


def credit_series():
    s = get_json(GEMI + "credit-trend.json")["data"]["series"]
    iso = lambda d: "%s-%s-%s" % (d[:4], d[4:6], d[6:])  # noqa: E731
    return sorted((iso(r["date"]), float(r["creditLoanBalance"])) for r in s if r.get("creditLoanBalance"))


def get_kr():
    kospi = yahoo("^KS11")
    kosdaq = soft("코스닥", yahoo, "^KQ11")
    fx = soft("원달러", yahoo, "KRW=X")
    credit = soft("신용잔고", credit_series)
    ant = soft("gemidata 현재가", lambda: get_json(GEMI + "antdata.json")["data"])
    if ant:
        # 5분마다 갱신되는 현재가로 '오늘' 값을 바꿔요. 휴장일 착각을 막으려고 야후에 오늘 값이 있을 때만,
        # 두 값의 차이가 3% 이내일 때만 써요.
        t = datetime.fromtimestamp(ant["updatedAt"] / 1000, KST)
        today = datetime.now(KST).date().isoformat()
        fresh = t.date().isoformat() == today and (datetime.now(KST) - t) < timedelta(minutes=40)
        for name, ser in (("kospi", kospi), ("kosdaq", kosdaq)):
            v = soft(name, lambda n=name: float(ant["indices"][n]["value"]))
            if ser and v:
                gap = abs(v / ser[-1][1] - 1) * 100
                log("   %s 야후 %s %.2f / gemidata %.2f (차이 %.2f%%)" % (name, ser[-1][0], ser[-1][1], v, gap))
                if fresh and ser[-1][0] == today and gap <= 3:
                    ser[-1] = (today, v)
        mc = ant.get("marketCredit") or {}
        if credit and len(mc.get("date", "")) == 8 and mc.get("creditLoanBalance"):
            d = "%s-%s-%s" % (mc["date"][:4], mc["date"][4:6], mc["date"][6:])
            if d > credit[-1][0]:
                credit.append((d, float(mc["creditLoanBalance"])))
    api = soft("한국 API 현재가", get_json, KR_API)
    if api:
        i = api.get("indices") or {}
        t = datetime.fromisoformat(api["timestamp"].replace("Z", "+00:00"))
        log("   한국 API: 코스피 %s, 코스닥 %s, %d초 전 값, 지연 표시 %s" % (
            (i.get("kospi") or {}).get("value"), (i.get("kosdaq") or {}).get("value"),
            (datetime.now(timezone.utc) - t).total_seconds(), (api.get("kr") or {}).get("stale")))
    out = compute_kr(kospi, kosdaq, fx, credit)
    with_dir(KR_LIVE, out.pop("kit"))
    out["quotes"] = quotes(("kospi", kospi), ("kosdaq", kosdaq), ("usdkrw", fx))
    return out


def cnn():
    h = dict(UA, Referer="https://edition.cnn.com/markets/fear-and-greed", Origin="https://edition.cnn.com",
             Accept="application/json")
    j = get_json(CNN_URL, headers=h, tries=2)
    fg = j["fear_and_greed"]
    hist = {}
    for p in (j.get("fear_and_greed_historical") or {}).get("data") or []:
        hist[datetime.fromtimestamp(p["x"] / 1000, timezone.utc).date().isoformat()] = r0(p["y"])
    as_of = str(fg["timestamp"])[:10]

    def last(name):
        try:
            return float(j[name]["data"][-1]["y"])
        except Exception:  # noqa: BLE001
            return None

    spx, avg = last("market_momentum_sp500"), last("market_momentum_sp125")
    facts = {
        "momentum": raw_of(now=spx, avg=avg, gap=(spx / avg - 1) * 100 if spx and avg else None),
        "highs": raw_of(net=last("stock_price_strength")),
        "breadth": raw_of(sum=last("stock_price_breadth")),
        "putcall": raw_of(ratio=last("put_call_options")),
        "vol": raw_of(vix=last("market_volatility_vix"), avg=last("market_volatility_vix_50")),
        "junk": raw_of(gap=last("junk_bond_demand")),
        "safe": raw_of(gap=last("safe_haven_demand")),
    }
    log("   미국 실측값:", facts)
    hist = {d: v for d, v in hist.items() if date.fromisoformat(d).weekday() < 5 and d <= as_of}
    hist[as_of] = r0(fg["score"])
    return {"score": r0(fg["score"]), "prev": r0(fg.get("previous_close")), "week": r0(fg.get("previous_1_week")),
            "month": r0(fg.get("previous_1_month")), "as_of": as_of,
            "ind": [[k, r0(j[c]["score"]), facts[k]] for c, k in CNN_KEYS if isinstance(j.get(c), dict) and j[c].get("score") is not None],
            "hist": [[d, hist[d]] for d in sorted(hist)[-DAYS:]]}


def pick(b, ind, hist):
    """형제 저장소 형식 → 앱 형식"""
    if b.get("score") is None:
        raise RuntimeError("점수가 비어 있어요")
    out = {"score": r0(b["score"]), "prev": r0(b.get("previous_close")), "week": r0(b.get("previous_1_week")),
           "month": r0(b.get("previous_1_month")), "as_of": b.get("as_of"), "ind": ind, "hist": hist[-DAYS:]}
    if b.get("stale"):
        out["stale"] = True
    return out


def get_jp(j):
    n225, fx = soft("닛케이225", yahoo, "^N225"), soft("엔달러", yahoo, "JPY=X", "3mo", 21)
    facts = {}
    for i in j["jp"]["indicators"]:
        k, v = JP_KEYS.get(i["name"]), i.get("raw")
        facts[k] = {"momentum": raw_of(gap=v), "vol": raw_of(vol=v), "strength": raw_of(chg=v), "rsi": raw_of(rsi=v),
                    "fx": raw_of(rate=fx[-1][1] if fx else None, chg=v), "safe": raw_of(gap=v)}.get(k)
    if n225:
        c = [v for _, v in n225]
        avg = sum(c[-125:]) / 125
        facts["momentum"] = raw_of(now=c[-1], avg=avg, gap=(c[-1] / avg - 1) * 100)
    out = pick(j["jp"], [[JP_KEYS[i["name"]], r0(i["value"]), facts.get(JP_KEYS[i["name"]]) or {}]
                         for i in j["jp"]["indicators"] if i["name"] in JP_KEYS],
               [[h["date"], h["jp"]] for h in j["history"] if h.get("jp") is not None])
    out["quotes"] = quotes(("n225", n225), ("usdjpy", fx))
    return out


def get_tw(j):
    t = j["tw"]
    cache = soft("대만 원자료", get_json, TW_CACHE) or {}
    raw = {i["key"]: i.get("raw") for i in t["indicators"]}

    def at(name):          # 점수 기준일(또는 그 직전)의 원자료
        s_ = cache.get(name) or {}
        ds = [d for d in s_ if d <= t["as_of"]]
        return s_[max(ds)] if ds else None

    closes = [v for d, v in sorted((cache.get("taiex") or {}).items()) if d <= t["as_of"]]
    br, margin = at("breadth") or [None, None], at("margin")
    facts = {
        "momentum": raw_of(now=(t.get("taiex") or {}).get("close"), avg=sum(closes[-125:]) / 125 if len(closes) >= 125 else None, gap=raw.get("momentum")),
        "volatility": raw_of(vol=raw.get("volatility")),
        "breadth": raw_of(up=br[0], down=br[1], net=raw.get("breadth")),
        "margin": raw_of(bal=margin / 1e5 if margin else None, chg=raw.get("margin")),   # 천 대만달러 → 억 대만달러
        "foreign": raw_of(net=raw.get("foreign")),
        "pcr": raw_of(ratio=raw.get("pcr")),
        "fx": raw_of(rate=at("fx"), chg=raw.get("fx")),
    }
    out = pick(t, [[i["key"], r0(i["value"]), facts.get(i["key"], {})] for i in t["indicators"]],
               [[h["date"], h["tw"]] for h in j["history"] if h.get("tw") is not None])
    out["quotes"] = quotes(("twii", "^TWII"), ("usdtwd", "TWD=X"))
    if not any(q[0] == "twii" for q in out["quotes"]) and t.get("taiex"):
        x = t["taiex"]
        out["quotes"].insert(0, ["twii", f2(x["close"]), f2(x["change"]), f2(x["change_pct"]), t["as_of"]])
    return out


def get_us(jp, tw):
    out = us_score(jp, tw)
    out["quotes"] = quotes(("spx", "^GSPC"), ("ndq", "^IXIC"), ("dji", "^DJI"), ("vix", "^VIX"))
    return out


def us_score(jp, tw):
    try:
        return cnn()
    except Exception as e:  # noqa: BLE001
        log("   ⚠ CNN 직접 조회 실패, 저장소 값으로 대신해요: %s" % e)
    ind = [[JP_US_KEYS[i["name"]], r0(i["value"])] for i in (jp or {}).get("us", {}).get("indicators", []) if i["name"] in JP_US_KEYS]
    src = [j for j in (jp, tw) if j and (j.get("us") or {}).get("score") is not None]
    if not src:
        raise RuntimeError("미국 값을 찾지 못했어요")
    best = max(src, key=lambda j: j["us"].get("as_of") or "")
    hist = {h["date"]: h["us"] for h in (best.get("history") or []) if h.get("us") is not None}
    end = best["us"].get("as_of") or "9"      # 일본·대만 날짜에 맞춰 붙은 미국 휴장일 칸은 빼요
    return pick(best["us"], ind, [[d, hist[d]] for d in sorted(hist) if d <= end])


def with_dir(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def main():
    prev = (load(OUT) or {}).get("markets") or {}
    jp = load(JP_LOCAL) or soft("일본 저장소", get_json, JP_URL)
    tw = soft("대만 저장소", get_json, TW_URL)
    jobs = {"us": lambda: get_us(jp, tw), "kr": get_kr, "jp": lambda: get_jp(jp), "tw": lambda: get_tw(tw)}
    markets, ok = {}, 0
    for key, fn in jobs.items():
        log("■", key)
        m = soft(key, fn)
        if m and not 0 <= m["score"] <= 100:
            log("   ⚠ 점수 범위를 벗어났어요:", m["score"])
            m = None
        old = prev.get(key)
        if m and old and (old.get("as_of") or "") > (m["as_of"] or ""):   # 데이터 제공처가 잠깐 옛날 값을 줄 때
            log("   ⚠ 직전 값(%s)보다 오래돼서 직전 값을 유지해요" % old["as_of"])
            m = old
        if m:
            ok += 1
            log("   → %s점 (%s 기준, 지표 %d개)" % (m["score"], m["as_of"], len(m["ind"])), m.get("quotes"))
        elif old:
            m = dict(old, stale=True)
        if m:
            markets[key] = m
    if not ok:
        log("❌ 4개국 모두 실패해서 파일을 바꾸지 않아요")
        return 1
    with_dir(OUT, {"v": 1, "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "markets": markets})
    log("✅ 저장 완료 (%d/4)" % ok)
    return 0


if __name__ == "__main__":
    sys.exit(main())
