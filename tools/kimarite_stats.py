"""v261: 選手のコース別「決まり手」成績（data/kimarite_stats.json）を boatraceopenapi の日別結果から作る・足す。

形式: {"start": "YYYYMMDD", "asof": "YYYYMMDD", "keys": [...], "stats": {"登番": {"コース": [数値 x len(keys)]}}}
  keys:
    n      出走（そのコースに入った回数）
    w      1着
    t2     2着まで
    nige   自分が1着・決まり手「逃げ」
    sashi  自分が1着・「差し」
    makuri 自分が1着・「まくり」
    msashi 自分が1着・「まくり差し」
    other  自分が1着・「抜き」「恵まれ」
    nigasi 自分が2コース以上で、1コースの艇が「逃げ」で1着（逃がした）
    sasare 自分が1コースで、他の艇が「差し」で1着（差された）
    makurare 自分が1コースで、他の艇が「まくり」「まくり差し」で1着（まくられた）
  コースは結果の進入コース。決まり手は result.technique_number（1逃げ 2差し 3まくり 4まくり差し 5抜き 6恵まれ）。
使い方:
  python tools/kimarite_stats.py update            # asof の翌日〜昨日(JST)を openapi から足す
  python tools/kimarite_stats.py build DIR...      # 手元の日別JSON(.json / .json.gz)から作り直す
"""
import datetime as dt
import glob
import gzip
import json
import os
import sys
import urllib.request

OUT = "data/kimarite_stats.json"
URL = "https://raw.githubusercontent.com/boatraceopenapi/api/gh-pages/docs/v1/{y}/{hd}.json"
KEYS = ["n", "w", "t2", "nige", "sashi", "makuri", "msashi", "other", "nigasi", "sasare", "makurare"]
_TECH = {1: "nige", 2: "sashi", 3: "makuri", 4: "msashi", 5: "other", 6: "other"}


def add_day(stats, data):
    """1日分の openapi JSON を stats に足す。足したレース数を返す。"""
    n = 0
    K = {k: i for i, k in enumerate(KEYS)}
    progs = (data or {}).get("programs") or {}
    for st in (progs.get("stadiums") or {}).values():
        for r in (st.get("races") or {}).values():
            res = r.get("result") or {}
            rr = res.get("racers") or {}
            rc = r.get("racers") or {}
            if len(rr) != 6:
                continue
            tech = _TECH.get(res.get("technique_number"))
            rows = []
            for i in range(1, 7):
                x = rr.get(str(i)) or {}
                a = rc.get(str(i)) or {}
                tb = a.get("number") or x.get("number")
                co = x.get("course_number")
                pl = x.get("place_number")
                if not tb or not co:
                    continue
                rows.append((str(tb), int(co), pl))
            if len(rows) != 6:
                continue
            win = [c for _, c, pl in rows if pl == 1]
            wc = win[0] if len(win) == 1 else None
            n += 1
            for tb, co, pl in rows:
                s = stats.setdefault(tb, {}).setdefault(str(co), [0] * len(KEYS))
                if len(s) < len(KEYS):
                    s.extend([0] * (len(KEYS) - len(s)))
                s[K["n"]] += 1
                if pl == 1:
                    s[K["w"]] += 1
                    if tech:
                        s[K[tech]] += 1
                if isinstance(pl, int) and pl <= 2:
                    s[K["t2"]] += 1
                if wc is not None and tech:
                    if co >= 2 and wc == 1 and tech == "nige":
                        s[K["nigasi"]] += 1
                    if co == 1 and wc != 1:
                        if tech == "sashi":
                            s[K["sasare"]] += 1
                        elif tech in ("makuri", "msashi"):
                            s[K["makurare"]] += 1
    return n


def _load(path):
    with (gzip.open(path, "rt", encoding="utf-8") if path.endswith(".gz") else open(path, encoding="utf-8")) as f:
        return json.load(f)


def build(dirs):
    files = {}
    for d in dirs:
        for p in glob.glob(os.path.join(d, "*.json*")):
            hd = os.path.basename(p)[:8]
            if hd.isdigit():
                files[hd] = p
    stats = {}
    for hd in sorted(files):
        add_day(stats, _load(files[hd]))
    out = {"start": min(files), "asof": max(files), "keys": KEYS, "stats": stats}
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print("built", out["start"], out["asof"], len(stats), "racers")


def update():
    with open(OUT, encoding="utf-8") as f:
        cur = json.load(f)
    jst = dt.timezone(dt.timedelta(hours=9))
    yday = dt.datetime.now(jst).date() - dt.timedelta(days=1)
    d = dt.datetime.strptime(cur["asof"], "%Y%m%d").date() + dt.timedelta(days=1)
    while d <= yday:
        hd = d.strftime("%Y%m%d")
        try:
            with urllib.request.urlopen(URL.format(y=hd[:4], hd=hd), timeout=60) as r:
                data = json.loads(r.read().decode("utf-8"))
        except Exception as e:
            print("stop at", hd, type(e).__name__)
            break
        n = add_day(cur["stats"], data)
        if n == 0:
            print("no results yet", hd)
            break
        cur["asof"] = hd
        print("added", hd, n)
        d += dt.timedelta(days=1)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, separators=(",", ":"))


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "build":
        build(sys.argv[2:])
    else:
        update()
