"""
S案（AIモデル・荒れ型A級1人）の計算部品。app.py から import して使う。学習用スクリプトもこのファイルの関数で特徴量を作る
（アプリと学習で計算がずれないようにするため）。

- 選手の過去成績の「状態」(state) を持ち、確定したレースの結果で1レースずつ更新する。
- 出走表＋直前情報（boatraceopenapi の1レース分の dict）と state から、6艇の特徴量を作る。
- LightGBM のランキングモデル（data/s_model.json に木を書き出したもの）を numpy だけで計算し、
  Plackett-Luce で3連単120通りの確率にする。
- S案の判定: モデルの1号艇1着確率≤30% かつ A級（A1・A2）が6人中1人 かつ モデル1位の艇の1着確率≤40%
  → モデル上位3点の3連単。
"""
import datetime as _dt
import gzip
import itertools
import json
import math

import numpy as np

S_P1_MAX = 0.30
S_W1_MAX = 0.40
S_NA = 1
S_TOP = 3

ST_MAXLEN = 12
HIST_MAXLEN = 30
SER_DAYS = 6
MOT_DAYS = 60

FEATURES = None   # モデルファイルから読む


def _dord(date_int):
    d = int(date_int)
    return _dt.date(d // 10000, d // 100 % 100, d % 100).toordinal()


def _num(x):
    try:
        if x is None or x == "":
            return None
        v = float(x)
        return None if math.isnan(v) else v
    except (TypeError, ValueError):
        return None


def new_state():
    return {"hist": {}, "ch": {}, "sth": {}, "ser": {}, "mot": {}, "last_date": 0, "applied": {}}


def _racers(race):
    return (race or {}).get("racers") or {}


def _result_places(race):
    """{枠: (着順 or None, 本番コース, 本番ST)}。結果が無ければ None。"""
    res = (race or {}).get("result") or {}
    rr = res.get("racers") or {}
    if not rr:
        return None
    out = {}
    for k, v in rr.items():
        try:
            e = int(k)
        except (TypeError, ValueError):
            continue
        v = v or {}
        out[e] = (v.get("place_number"), v.get("course_number"), v.get("start_timing"))
    if not out or all(x[0] is None for x in out.values()):
        return None
    return out


def race_key(date_int, jcd, rno):
    return "%d_%d_%d" % (int(date_int), int(jcd), int(rno))


def update_state(st, race, date_int, jcd, rno):
    """確定したレースの結果で state を更新する（学習時と同じ規則）。更新したら True。"""
    k = race_key(date_int, jcd, rno)
    if k in st["applied"]:
        return False
    pl = _result_places(race)
    if pl is None:
        return False
    rs = _racers(race)
    nums = []
    for e in range(1, 7):
        b = rs.get(str(e)) or {}
        nums.append(b.get("number"))
    if any(n is None for n in nums):
        st["applied"][k] = 1
        return False
    D = _dord(date_int)
    for e in range(1, 7):
        b = rs.get(str(e)) or {}
        num = str(b.get("number"))
        place, rcourse, rst = pl.get(e, (None, None, None))
        p_hist = place if isinstance(place, int) else 7
        if p_hist >= 7:
            p_hist = 7
        h = st["hist"].setdefault(num, [])
        h.append(p_hist)
        if len(h) > HIST_MAXLEN:
            del h[:-HIST_MAXLEN]
        c = rcourse if rcourse in (1, 2, 3, 4, 5, 6) else e
        s = st["ch"].setdefault("%s|%d" % (num, c), [0, 0, 0])
        s[0] += 1
        s[1] += 1 if p_hist == 1 else 0
        s[2] += 1 if p_hist <= 3 else 0
        p2 = place if (isinstance(place, int) and place <= 6) else 7
        if isinstance(rst, (int, float)) and not isinstance(rst, bool):
            t = st["sth"].setdefault(num, [])
            t.append(float(rst))
            if len(t) > ST_MAXLEN:
                del t[:-ST_MAXLEN]
        st["ser"].setdefault("%s|%d" % (num, int(jcd)), []).append([D, p2])
        mno = b.get("motor_number")
        if mno is not None:
            st["mot"].setdefault("%d|%s" % (int(jcd), mno), []).append([D, p2])
    st["applied"][k] = 1
    st["last_date"] = max(int(st.get("last_date") or 0), int(date_int))
    return True


def prune_state(st, today_int):
    """古い今節・モーター・適用済みキーを捨てて小さく保つ。"""
    D = _dord(today_int)
    for key, days in (("ser", SER_DAYS + 1), ("mot", MOT_DAYS + 1)):
        dd = st[key]
        for k in list(dd.keys()):
            v = [x for x in dd[k] if D - x[0] <= days]
            if v:
                dd[k] = v
            else:
                del dd[k]
    lim = int((_dt.date.fromordinal(D - 3)).strftime("%Y%m%d"))
    st["applied"] = {k: 1 for k in st["applied"] if int(k.split("_")[0]) >= lim}


# ---------------- 特徴量 ----------------
_REL = ['nw', 'n2', 'lw', 'm2', 'b2', 'ext', 'est', 'ast', 'rec_avg', 'rec_win', 'cw', 'c3', 'wt']
_REL_ASC = {'ext', 'est', 'ast', 'rec_avg'}
_REL2 = ['st_avg', 'ser_avg', 'ser_top2', 'mot_avg', 'mot_top2']


def _rank_avg(vals, ascending):
    """pandas の rank(method='average') と同じ。NaN は NaN。"""
    idx = [i for i, v in enumerate(vals) if v is not None and not (isinstance(v, float) and math.isnan(v))]
    out = [float('nan')] * len(vals)
    srt = sorted(idx, key=lambda i: vals[i], reverse=not ascending)
    i = 0
    while i < len(srt):
        j = i
        while j + 1 < len(srt) and vals[srt[j + 1]] == vals[srt[i]]:
            j += 1
        r = (i + j) / 2.0 + 1
        for t in range(i, j + 1):
            out[srt[t]] = r
        i = j + 1
    return out


def race_features(st, race, date_int, jcd, rno):
    """6艇ぶんの特徴量 dict のリスト（枠順）。出走表が欠けていれば None。"""
    rs = _racers(race)
    pvw = (race or {}).get("preview") or {}
    pv = pvw.get("racers") or {}
    D = _dord(date_int)
    rows = []
    for e in range(1, 7):
        b = rs.get(str(e)) or {}
        if b.get("number") is None:
            return None
        p = pv.get(str(e)) or {}
        num = str(b.get("number"))
        cpv = p.get("course_number")
        c = cpv if cpv in (1, 2, 3, 4, 5, 6) else e
        h = st["hist"].get(num) or []
        n = len(h)
        cs = st["ch"].get("%s|%d" % (num, c)) or [0, 0, 0]
        sth = st["sth"].get(num) or []
        sr = [x[1] for x in (st["ser"].get("%s|%d" % (num, int(jcd))) or []) if D - x[0] <= SER_DAYS]
        mno = b.get("motor_number")
        mr = [x[1] for x in (st["mot"].get("%d|%s" % (int(jcd), mno)) or []) if D - x[0] <= MOT_DAYS] if mno is not None else []
        ext = _num(p.get("exhibition_time"))
        if ext is not None and ext <= 0:
            ext = None
        rows.append(dict(
            jcd=int(jcd), e=e, c=c, rank=_num(b.get("rank_number")), age=_num(b.get("age")), wt=_num(b.get("weight")),
            F=_num(b.get("flying_count")), L=_num(b.get("late_count")), ast=_num(b.get("average_start_timing")),
            nw=_num(b.get("national_win_rate")), n2=_num(b.get("national_top_2_percent")), n3=_num(b.get("national_top_3_percent")),
            lw=_num(b.get("local_win_rate")), l2=_num(b.get("local_top_2_percent")), l3=_num(b.get("local_top_3_percent")),
            m2=_num(b.get("motor_top_2_percent")), m3=_num(b.get("motor_top_3_percent")), b2=_num(b.get("boat_top_2_percent")),
            ext=ext, est=_num(p.get("start_timing")), tilt=_num(p.get("tilt_adjustment")),
            wadj=_num(p.get("weight_adjustment")), prop=(1 if p.get("propeller") else 0), parts=len(p.get("parts") or []),
            wind=_num(pvw.get("wind_speed")), wdir=_num(pvw.get("wind_direction_number")), wave=_num(pvw.get("wave_height")),
            rec_n=n, rec_avg=(float(np.mean([min(x, 7) for x in h])) if n else None),
            rec_win=(sum(1 for x in h if x == 1) / n if n else None),
            rec_top3=(sum(1 for x in h if x <= 3) / n if n else None),
            cw=(cs[1] + 0.5) / (cs[0] + 3), c3=(cs[2] + 1.5) / (cs[0] + 3), cn=cs[0],
            grade=_num(race.get("grade_number")), day=_num(race.get("day_number")),
            st_avg=(float(np.mean(sth)) if sth else None), st_sd=(float(np.std(sth)) if len(sth) > 2 else None),
            st_late=(sum(1 for x in sth if x > 0.2) / len(sth) if sth else None),
            ser_n=len(sr), ser_avg=(float(np.mean(sr)) if sr else None),
            ser_win=(sum(1 for x in sr if x == 1) / len(sr) if sr else None),
            ser_top2=(sum(1 for x in sr if x <= 2) / len(sr) if sr else None),
            mot_n=len(mr), mot_avg=(float(np.mean(mr)) if mr else None),
            mot_top2=(sum(1 for x in mr if x <= 2) / len(mr) if mr else None)))
    for col in _REL + _REL2:
        vals = [r[col] for r in rows]
        ok = [v for v in vals if v is not None]
        m = (sum(ok) / len(ok)) if ok else None
        for r, v in zip(rows, vals):
            r[col + '_d'] = (v - m) if (v is not None and m is not None) else None
        if col in _REL:
            rk = _rank_avg([v if v is not None else float('nan') for v in vals], col in _REL_ASC)
            for r, x in zip(rows, rk):
                r[col + '_r'] = None if math.isnan(x) else x
    exs = [r['ext'] for r in rows if r['ext'] is not None]
    mn = min(exs) if exs else None
    for i, r in enumerate(rows):
        r['ext_min_gap'] = (r['ext'] - mn) if (r['ext'] is not None and mn is not None) else None
        prev = rows[i - 1]['ext'] if i > 0 else None
        r['inner_ext_d'] = (r['ext'] - prev) if (r['ext'] is not None and prev is not None) else None
        r['course_moved'] = 1 if r['c'] != r['e'] else 0
    nm = sum(r['course_moved'] for r in rows)
    for r in rows:
        r['n_moved'] = nm
        r['est_vs'] = (r['est'] - r['st_avg']) if (r['est'] is not None and r['st_avg'] is not None) else None
    return rows


# ---------------- モデル（numpy だけで計算） ----------------
class TreeModel:
    def __init__(self, d):
        self.features = d["features"]
        self.trees = d["trees"]          # 各木: [feat, thr, left, right, default_left, missing_nan, leaf_value]
        self.pl = d["pl"]                # Plackett-Luce の係数 [a, b, c]
        self.version = d.get("version", "")

    def score(self, X):
        """X: (n, F) float（欠損は nan）→ スコア (n,)"""
        out = np.zeros(X.shape[0])
        for t in self.trees:
            feat, thr, left, right, dl, mnan, val = t
            for i in range(X.shape[0]):
                node = 0
                while node >= 0:
                    x = X[i, feat[node]]
                    if math.isnan(x):
                        go_left = dl[node] if mnan[node] else (0.0 <= thr[node])
                    else:
                        go_left = x <= thr[node]
                    node = left[node] if go_left else right[node]
                out[i] += val[-node - 1]
        return out


_PERMS = list(itertools.permutations(range(6), 3))


def trifecta_probs(scores, pl):
    a, b, c = pl
    s = np.asarray(scores, dtype=float)
    E1, E2, E3 = np.exp(a * s), np.exp(b * s), np.exp(c * s)
    S1, S2, S3 = E1.sum(), E2.sum(), E3.sum()
    out = {}
    for i, j, k in _PERMS:
        p = E1[i] / S1 * E2[j] / (S2 - E2[i]) * E3[k] / (S3 - E3[i] - E3[j])
        out["%d-%d-%d" % (i + 1, j + 1, k + 1)] = float(p)
    return out


def load_model(path):
    op = gzip.open if str(path).endswith(".gz") else open
    with op(path, "rt", encoding="utf-8") as f:
        return TreeModel(json.load(f))


def predict_race(model, st, race, date_int, jcd, rno):
    rows = race_features(st, race, date_int, jcd, rno)
    if rows is None:
        return None
    X = np.array([[(r.get(f) if r.get(f) is not None else float('nan')) for f in model.features] for r in rows], dtype=float)
    sc = model.score(X)
    tp = trifecta_probs(sc, model.pl)
    win = [0.0] * 6
    for k, p in tp.items():
        win[int(k[0]) - 1] += p
    return {"rows": rows, "scores": sc.tolist(), "tri": tp, "win": win}


def s_judge(pred, race):
    """S案の判定。{"status": "買い"/"見送り", "picks":[{combo,p}], "p1","w1","nA","reason"}"""
    if not pred:
        return {"status": "見送り", "reason": "モデルの計算に必要なデータがない", "picks": []}
    rs = _racers(race)
    nA = 0
    for e in range(1, 7):
        rk = _num((rs.get(str(e)) or {}).get("rank_number"))
        if rk is not None and rk <= 2:
            nA += 1
    win = pred["win"]
    p1 = win[0]
    w1 = max(win)
    top = sorted(pred["tri"].items(), key=lambda x: -x[1])[:S_TOP]
    picks = [{"combo": k, "p": round(v, 4)} for k, v in top]
    ok = (p1 <= S_P1_MAX) and (nA == S_NA) and (w1 <= S_W1_MAX)
    if ok:
        reason = "モデルの1号艇1着%.0f%%（≤%d%%）・A級%d人・本命の1着%.0f%%（≤%d%%）→ モデル上位%d点" % (
            p1 * 100, S_P1_MAX * 100, nA, w1 * 100, S_W1_MAX * 100, S_TOP)
    else:
        why = []
        if p1 > S_P1_MAX:
            why.append("1号艇1着%.0f%%＞%d%%" % (p1 * 100, S_P1_MAX * 100))
        if nA != S_NA:
            why.append("A級%d人（1人のときだけ）" % nA)
        if w1 > S_W1_MAX:
            why.append("本命の1着%.0f%%＞%d%%" % (w1 * 100, S_W1_MAX * 100))
        reason = "・".join(why)
    return {"status": "買い" if ok else "見送り", "picks": picks if ok else [], "skip_picks": [] if ok else picks,
            "p1": round(p1, 4), "w1": round(w1, 4), "nA": nA,
            "win": [round(x, 4) for x in win], "reason": reason}
