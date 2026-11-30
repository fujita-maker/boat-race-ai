"""v240: Render の台帳を月ごとのファイルに分けて data/tri_render_ledger/YYYYMM.csv に保存する。

GitHub は1ファイル100MBを超えると push を拒否する。tri_render_ledger.csv が
103.7MB に達し、2026-11-25 08:30 以降の push が止まっていた（台帳凍結）。
- 1か月分のファイルが 90MB を超えたら、前半(1〜15日)_1 と後半(16日〜)_2 に分ける。
- 台帳の中身（行）は書き換えない。Render の CSV の行をそのまま、日付の月ごとに振り分けるだけ。
- 旧ファイル data/tri_render_ledger.csv は 11/25 で止めたまま残す（更新しない）。
使い方: python tools/split_ledger.py <取得したCSV> <出力フォルダ>
"""
import csv, os, sys

csv.field_size_limit(10**9)
LIMIT = 90 * 1024 * 1024


def main(src, outdir):
    os.makedirs(outdir, exist_ok=True)
    with open(src, newline="", encoding="utf-8") as f:
        rd = csv.reader(f)
        header = next(rd)
        di = header.index("date")
        groups = {}
        for row in rd:
            if len(row) <= di:
                continue
            d = (row[di] or "").strip()
            if len(d) != 8 or not d.isdigit():
                continue
            groups.setdefault(d[:6], []).append(row)
    written = []
    for ym, rows in sorted(groups.items()):
        parts = {ym: rows}
        tmp = os.path.join(outdir, ym + ".csv.tmp")
        _write(tmp, header, rows)
        if os.path.getsize(tmp) > LIMIT:
            os.remove(tmp)
            parts = {ym + "_1": [r for r in rows if int(r[di][6:]) <= 15],
                     ym + "_2": [r for r in rows if int(r[di][6:]) > 15]}
            stale = os.path.join(outdir, ym + ".csv")
            if os.path.exists(stale):
                os.remove(stale)
        else:
            os.replace(tmp, os.path.join(outdir, ym + ".csv"))
            written.append((ym, len(rows)))
            continue
        for name, rs in parts.items():
            _write(os.path.join(outdir, name + ".csv"), header, rs)
            written.append((name, len(rs)))
    for name, n in written:
        p = os.path.join(outdir, name + ".csv")
        print(f"{name}: {n} rows, {os.path.getsize(p)/1024/1024:.1f} MB")


def _write(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
