"""v247: 選手の性別 data/racer_sex.json を作る・足す（6艇の表の「女」表示用）。

openapi の出走表には性別が無いので、女子だけのレース（オールレディース・ヴィーナス・レディース・クイーン など）と
男女W戦の「女子」のレースに出た選手を女子として集める。ファン手帳（tools/import_fan.py）を取り込むと、そちらの性別で上書きする。
形式: {"asof": "YYYYMMDD", "women": {"登番": "名前"}, "fan": "fan2604" or null, "fan_men": [登番...]}
  women に無い選手は男子として表示する（ファン手帳があれば fan_men も使う）。
使い方:
  python tools/racer_sex.py build DIR...   # 手元の日別JSON(.json / .json.gz)から作り直す
  python tools/racer_sex.py update         # asof の翌日〜今日(JST)を openapi から足す（今日は出走表だけでよい）
"""
import datetime as dt
import glob
import gzip
import json
import os
import re
import sys
import urllib.request

OUT = "data/racer_sex.json"
URL = "https://raw.githubusercontent.com/boatraceopenapi/api/gh-pages/docs/v1/{y}/{hd}.json"
WOMEN_TITLE = re.compile(r"女子|レディース|ヴィーナス|ビーナス|クイーン|オールレディ|ガールズ")
# 男子も出る併催・対抗戦（例「チャレンジカップ/G2レディースCC」「レディースVSルーキーズバトル」「ほぼ女子戦」「男女W優勝戦」）
MIXED_TITLE = re.compile(r"男女|/|／|ＶＳ|VS|vs|対抗|ほぼ|ルーキー|混合")


def women_race(title, subtitle):
    """女子だけのレースか。男子も出る併催・対抗戦（MIXED_TITLE）は副題に「女子」があるときだけ
    （副題で男女が分からない併催は数えない）。"""
    t = title or ""; s = subtitle or ""
    if MIXED_TITLE.search(t) or ("男子" in t and "女子" in t):
        return "女子" in s
    return bool(WOMEN_TITLE.search(t)) or "女子" in s


def add_day(women, data):
    """1日分の openapi JSON から女子の選手を足す。女子だけのレースの数を返す。"""
    n = 0
    progs = (data or {}).get("programs") or {}
    for st in (progs.get("stadiums") or {}).values():
        for r in (st.get("races") or {}).values():
            if not women_race(r.get("title"), r.get("subtitle")):
                continue
            n += 1
            for a in (r.get("racers") or {}).values():
                if isinstance(a, dict) and a.get("number"):
                    women[str(a["number"])] = (a.get("name") or "").replace("　", " ")
    return n


def _load(path):
    with (gzip.open(path, "rt", encoding="utf-8") if path.endswith(".gz") else open(path, encoding="utf-8")) as f:
        return json.load(f)


def _save(cur):
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(cur, f, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def build(dirs):
    files = {}
    for d in dirs:
        for p in glob.glob(os.path.join(d, "*.json*")):
            hd = os.path.basename(p)[:8]
            if hd.isdigit():
                files[hd] = p
    women = {}
    for hd in sorted(files):
        add_day(women, _load(files[hd]))
    cur = {"asof": max(files), "women": women, "fan": None, "fan_men": []}
    _save(cur)
    print("built", min(files), cur["asof"], len(women), "women")


def update():
    with open(OUT, encoding="utf-8") as f:
        cur = json.load(f)
    jst = dt.timezone(dt.timedelta(hours=9))
    today = dt.datetime.now(jst).date()
    d = dt.datetime.strptime(cur["asof"], "%Y%m%d").date() + dt.timedelta(days=1)
    before = len(cur["women"])
    while d <= today:
        hd = d.strftime("%Y%m%d")
        try:
            with urllib.request.urlopen(URL.format(y=hd[:4], hd=hd), timeout=60) as r:
                data = json.loads(r.read().decode("utf-8"))
        except Exception as e:
            print("stop at", hd, type(e).__name__)
            break
        n = add_day(cur["women"], data)
        if d < today:
            cur["asof"] = hd   # 今日の分は出走表だけなので、明日もう一度読む
        print("read", hd, "women races", n)
        d += dt.timedelta(days=1)
    _save(cur)
    print("women", before, "->", len(cur["women"]))


def merge_fan(recs, name):
    """ファン手帳の性別（1=男・2=女）で上書きする。tools/import_fan.py から呼ぶ。"""
    try:
        with open(OUT, encoding="utf-8") as f:
            cur = json.load(f)
    except Exception:
        cur = {"asof": "20260101", "women": {}, "fan": None, "fan_men": []}
    men = set(cur.get("fan_men") or [])
    nw = nm = 0
    for r in recs:
        tb = r.get("toban"); sx = r.get("sex")
        if not (tb and tb.isdigit()):
            continue
        if sx == "2":
            cur["women"][tb] = r.get("name") or cur["women"].get(tb, ""); men.discard(tb); nw += 1
        elif sx == "1":
            cur["women"].pop(tb, None); men.add(tb); nm += 1
    if nw < 100 or nm < 1000:   # レイアウトずれの検査
        print("fan sex skipped: women", nw, "men", nm)
        return
    cur["fan"] = name; cur["fan_men"] = sorted(men)
    _save(cur)
    print("fan sex merged", name, "women", nw, "men", nm)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "build":
        build(sys.argv[2:])
    else:
        update()
