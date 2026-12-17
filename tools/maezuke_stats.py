"""v282: 選手の前付けのくせと場ごとの進入の乱れ（data/maezuke_stats.json）を openapi の展示進入から作る・足す。

P案の朝の候補（展示で5艇以上動きそうなレース）だけに使う。買いの判定には使わない。
形式: {"start","asof","r": {"登番": [3〜6号艇での出走, 2コース以上内へ入った回数, 内へ入ったコース数の合計]}, "v": {"場": [レース数, 5艇以上動いた数]}}
使い方:
  python tools/maezuke_stats.py update            # asof の翌日〜昨日(JST)を足す
  python tools/maezuke_stats.py build DIR [TO]    # 手元の日別JSONから作り直す（TO=YYYYMMDD まで）
"""
import datetime as dt
import glob
import json
import os
import sys
import urllib.request

OUT = "data/maezuke_stats.json"
URL = "https://raw.githubusercontent.com/boatraceopenapi/api/gh-pages/docs/v1/{y}/{hd}.json"


def courses(rc):
    """展示の進入 [1号艇のコース, …]。6艇そろわなければ None。"""
    p = ((rc or {}).get("preview") or {}).get("racers") or {}
    c = [(p.get(str(i)) or {}).get("course_number") or 0 for i in range(1, 7)]
    return c if sorted(c) == [1, 2, 3, 4, 5, 6] else None


def add_day(cur, data):
    n = 0
    for j, st in (((data or {}).get("programs") or {}).get("stadiums") or {}).items():
        for rc in (st.get("races") or {}).values():
            c = courses(rc)
            if not c:
                continue
            n += 1
            v = cur["v"].setdefault(str(int(j)), [0, 0])
            v[0] += 1
            v[1] += 1 if sum(1 for i in range(6) if c[i] != i + 1) >= 5 else 0
            for i in range(2, 6):
                tb = ((rc.get("racers") or {}).get(str(i + 1)) or {}).get("number")
                if not tb:
                    continue
                g = i + 1 - c[i]
                s = cur["r"].setdefault(str(tb), [0, 0, 0])
                s[0] += 1
                s[1] += 1 if g >= 2 else 0
                s[2] += max(0, g)
    return n


def _save(cur):
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, separators=(",", ":"))


def build(d, to="99999999"):
    fs = sorted(p for p in glob.glob(os.path.join(d, "*.json")) if os.path.basename(p)[:8].isdigit() and os.path.basename(p)[:8] <= to)
    cur = {"start": os.path.basename(fs[0])[:8], "asof": os.path.basename(fs[-1])[:8], "r": {}, "v": {}}
    for p in fs:
        with open(p, encoding="utf-8") as f:
            add_day(cur, json.load(f))
    _save(cur)
    print("built", cur["start"], cur["asof"], len(cur["r"]), "racers")


def update():
    with open(OUT, encoding="utf-8") as f:
        cur = json.load(f)
    yday = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date() - dt.timedelta(days=1)
    d = dt.datetime.strptime(cur["asof"], "%Y%m%d").date() + dt.timedelta(days=1)
    while d <= yday:
        hd = d.strftime("%Y%m%d")
        try:
            with urllib.request.urlopen(URL.format(y=hd[:4], hd=hd), timeout=60) as r:
                data = json.loads(r.read().decode("utf-8"))
        except Exception as e:
            print("stop at", hd, type(e).__name__)
            break
        n = add_day(cur, data)
        if n == 0:
            print("no previews yet", hd)
            break
        cur["asof"] = hd
        print("added", hd, n)
        d += dt.timedelta(days=1)
    _save(cur)


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "build":
        build(*sys.argv[2:4])
    else:
        update()
