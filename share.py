#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
첫 화면 공유용 사진 만들기 (1200×600)
앱에서 '공유하기'를 누르면 링크에 붙는 사진이에요. 네 나라 점수가 그대로 들어가서, 점수가 바뀌면 새로 그려야 해요.
  out/og/home-한국-미국-일본-대만.png   예) home-45-54-50-32.png
한국은 장중에 앱에서 1분마다 점수가 바뀌니까, 지금 점수 위아래로 몇 점씩 미리 그려 둬요.
나라별 사진(og/kr-45.png 등)은 0~100점이 이미 모두 들어 있어서 새로 그리지 않아요.
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone

from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.abspath(__file__))
OG = os.path.join(ROOT, "out", "og")
STYLE = 3           # 사진 모양이나 글을 바꾸면 1 올려요. 예전 모양 사진을 지우고 새로 그려요
KEEP = 300          # 지난 사진은 이만큼만 남겨요 (예전에 보낸 링크에도 사진이 보이게)
SPREAD = 6          # 한국 장중에 위아래로 미리 그려 둘 점수 폭
NAMES = [("kr", "한국"), ("us", "미국"), ("jp", "일본"), ("tw", "대만")]
ZONES = [(24, "극단적 공포", "#17307f"), (44, "공포", "#2f62e3"), (54, "중립", "#c3cde2"), (74, "탐욕", "#ff9b54"), (100, "극단적 탐욕", "#dc2f2f")]
INK, SOFT, HOT, COLD = "#101f5c", "#5a6690", "#dc2f2f", "#2f62e3"
FOOT, UNIT, BASE, LEFT = 236, 2.5, 498, 408

font = lambda name, size: ImageFont.truetype(os.path.join(ROOT, "share", name), size)  # noqa: E731
zone = lambda s: next(z for z in ZONES if s <= z[0])  # noqa: E731


def home(scores):
    """scores = [한국, 미국, 일본, 대만] → 이미지"""
    im = Image.new("RGB", (1200, 600), "#fff")
    d = ImageDraw.Draw(im)
    low = BASE
    for i, (to, _, color) in enumerate(ZONES):
        top = 0 if i == 4 else round(BASE - FOOT - UNIT * (to + .5))
        d.rectangle((LEFT, top, 1200, low), fill=color)
        low = top
    d.rectangle((LEFT, BASE, 1200, 600), fill="#fff")
    big, mid, small = font("title.ttf", 38), font("body.ttf", 24), font("body.ttf", 20)
    for i, (s, (key, name)) in enumerate(zip(scores, NAMES)):
        x = LEFT + 44 + i * 184
        p = Image.open(os.path.join(ROOT, "share", "pillar-%d.png" % s)).convert("RGBA")
        im.paste(p, (x, BASE - p.height), p)
        f = Image.open(os.path.join(ROOT, "share", "flag-%s.png" % key)).convert("RGBA")      # 이마의 국기 스티커
        im.paste(f, (x + 75 - f.width // 2, BASE - p.height + 5), f)
        d.text((x + 75, 541), name, font=big, fill=INK, anchor="ms")
        d.text((x + 75, 578), zone(s)[1], font=mid, fill=SOFT, anchor="ms")
    # 왼쪽 글: 앱 첫 화면 제목과 같은 기준
    order = sorted(zip(scores, [n for _, n in NAMES]), key=lambda t: t[0])
    lo, hi = order[0], order[-1]
    lead, huge = font("title.ttf", 37), font("title.ttf", 92)
    if hi[0] - lo[0] < 8:
        word = zone(order[2][0])[1]
        rows = [(150, "지금은 네 나라 모두", lead, INK), (250, word, font("title.ttf", 92 if len(word) < 4 else 62), INK), (312, "근처예요", lead, INK)]
    else:
        rows = [(104, "가장 뜨거운 곳은", lead, INK), (200, hi[1], huge, HOT), (292, "가장 차가운 곳은", lead, INK), (388, lo[1], huge, COLD)]
    for y, text, f, color in rows:
        d.text((56, y), text, font=f, fill=color, anchor="ls")
    d.text((56, 500), "증시 공탐이", font=font("title.ttf", 30), fill=INK, anchor="ls")
    d.text((56, 531), "실시간 코스피 공포탐욕지수", font=small, fill=SOFT, anchor="ls")
    d.text((56, 560), "미국 점수 출처: CNN Fear & Greed Index", font=font("body.ttf", 16), fill=SOFT, anchor="ls")
    return im.quantize(160, dither=Image.Dither.NONE)


def main():
    m = json.load(open(os.path.join(ROOT, "out", "latest.json"), encoding="utf-8"))["markets"]
    if any(k not in m for k, _ in NAMES):
        print("네 나라 점수가 다 모이지 않아서 사진을 만들지 않아요")
        return
    kr, rest = m["kr"]["score"], [m[k]["score"] for k in ("us", "jp", "tw")]
    now = datetime.now(timezone(timedelta(hours=9)))
    spread = SPREAD if now.weekday() < 5 and 8 <= now.hour < 16 else 0
    os.makedirs(OG, exist_ok=True)
    listing = os.path.join(OG, "list.json")
    try:
        had = json.load(open(listing, encoding="utf-8"))
        names = [n for n in had["names"] if os.path.exists(os.path.join(OG, n))] if had["style"] == STYLE else []
    except (OSError, ValueError, KeyError, TypeError):
        names = []
    for f in os.listdir(OG):
        if f.endswith(".png") and f not in names:
            os.remove(os.path.join(OG, f))
    made = 0
    # 지금 점수에서 먼 것부터 넣어서, 지금 점수 사진이 가장 오래 남게 해요
    for gap in sorted(range(-spread, spread + 1), key=lambda g: -abs(g)):
        s = kr + gap
        if not 0 <= s <= 100:
            continue
        name = "home-%s.png" % "-".join(map(str, [s] + rest))
        if name in names:
            names.remove(name)
        else:
            home([s] + rest).save(os.path.join(OG, name), optimize=True)
            made += 1
        names.append(name)
    for old in names[:-KEEP]:
        os.remove(os.path.join(OG, old))
    names = names[-KEEP:]
    json.dump({"style": STYLE, "names": names}, open(listing, "w", encoding="utf-8"), ensure_ascii=False)
    print("✅ 공유 사진 새로 %d장, 모두 %d장 (지금 점수 %s)" % (made, len(names), names[-1]))


if __name__ == "__main__":
    sys.exit(main())
