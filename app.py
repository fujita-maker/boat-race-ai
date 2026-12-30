"""
ボートレース 妙味スコア予想 バックエンド
- 出走表・直前情報（展示/ST/コース）: boatraceopenapi の JSON（安定）
- 2連単オッズ: boatrace.jp を best-effort スクレイプ（取れなければ null → フロントは推定にフォールバック）
FastAPI / Render 対応。
"""
import os
import time
import json
import itertools
import gzip
import base64
import math
import re
import html as _html_mod
import datetime as dt
from typing import Any, Optional

import numpy as np
import requests
from bs4 import BeautifulSoup
from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

app = FastAPI(title="Boatrace Myoumi API")

# v284(2026-12-21 藤田「進入がもっとわかりやすくしてほしい　見逃す時がある」): 表示だけ（判定・買い目・金額・台帳・通知は変えない）。
#   進入を「1〜6コースの艇番を艇の色の四角で並べる」形にし、枠なり崩れは橙の帯「⚠ 進入崩れ ○艇動いた」、動いた艇は赤枠で目立たせる。
#   本番で展示から変わったときは赤の帯。カード（黄色い枠）と各案ブロックの進入表示（_i_lane_html）を同じ見た目にそろえる。
# v283(2026-12-20 藤田「S案を回収率的中率良くしたい」→「1、2両方入れて」): S案だけの変更（ほかの案の判定・買い目・金額は変えない）。
#   1) 公式の直前情報から補ったレースで空欄だった 展示ST・チルト・調整重量・風速・波高 も読んで、S案のAIに渡す。そろわないときは見送り（仮の3点を記録だけ・sv["inc"]）。風向きは買い目にほぼ影響しないので補わない。
#   2) 買うのは1〜6Rだけ。7〜12Rは同じ3点を記録だけ（sv["r7"]）。
#   検証（本番モデル・学習に使っていない7/1〜12/19・公式払戻・3点）: 欠けたまま 405R 的中14.6%・109%・上位3本除く87% → そろえて 269R 17.5%・122%・104% → さらに1〜6R 203R 19.2%・139%・115%（7〜12R 66R 12.1%・71%）。
#   2025/2〜の学習外モデル: 1〜6R 834R 14.3%・113.5%・102.6%／7〜12R 233R 9.4%・61.5%。⚠ 1〜6Rは約20通りの分け方から見つけたので偶然の可能性が残る。
#   見直し: v283から実弾50Rで回収80%未満なら記録のみ、100Rで上位3本除く90%未満なら記録のみ。_S_V283=False で v282 と同じ。
# v282(2026-12-17 藤田「M案みたいに朝に候補レースを出すようにして」): ③今日の予定に「P案の候補」を追加。A級3人以上のレースから、選手の前付けのくせ（data/maezuke_stats.json・毎晩 tools/maezuke_stats.py が足す）で「展示で5艇以上動く確率」を朝に出す。
#   ◎40%以上／○20%以上／△その日の上位3件（10%以上）。買い目は判定時のオッズで決まるので朝は出さない。買いの判定・買い目・金額・通知・台帳は変えない（表示だけ）。
#   検証（3/1〜9/22で学習・9/23〜12/16の85日で確認）: ◎54R 76%が5艇以上・P案の条件63%／○44R 18%・16%／△71R 8%・7%。拾えたP案の条件 46/82（56%）。_P_MORNING=False で v281 と同じ。
# v281(2026-12-17 藤田「出走表が見にくくなってるよ」): v280の「1艇2段」をやめる。スマホでは上に1艇1行の出走表、その下に6艇の棒グラフをまとめて並べる（表示だけ・PCは変えない）。注記はスマホだけ短い言い方にする。
# v280(2026-12-17 藤田「携帯で見る時に棒グラフとかが途切れてる」「参考とか展開を押すと画面が一番下までいってしまう」): 表示だけ（判定・買い目・台帳・通知は変えない）。
#   ①スマホ幅（760px以下）では6艇の表を1艇2段にし、棒グラフと注記を2段目いっぱいに出す ②タブを押しても押した場所が動かないようにする（タブは全カード一緒に切り替わり、上のカードの高さが変わるのが原因だった）
#   ③30秒ごとの自動更新の後も、見ていたレースの位置に戻す
# v279(2026-12-17 藤田「T案の実弾を「AとB 両方」だけにして」): T案は A（展示進入で2〜4艇が動いた）と B（判定時の3連単オッズから見た1号艇の1着率50%以上 かつ 展示タイム1〜2位）が両方そろったレースだけ買う。外れたら見送り（同じ買い目を skip_picks に記録だけ）。目の選び方・1点1,000円・最大6点は同じ。
#   検証9/23〜12/16（締切10分前の板・公式払戻）: 両方 13R 的中9本69% 投資65,000 払戻262,200 回収403%（前半8R 264%／後半5R 587%・直近30日3R 583%・上位3本除く183%）／Aだけ 24R 44%／Bだけ 80R 85%／どちらでもない 111R 83%。⚠ 13R＝目安100R未達・約200通りから結果を見て選んだ条件＝この回収率は続かない前提。見直し: v279から実弾20Rで回収100%未満なら記録のみに戻す。_T_V279=False で v278 と同じ。
# v278(2026-12-17 藤田「展示で動いたのが2〜4艇だったレースだけ…このモデルにして」): T案は、展示進入で2〜4艇がコースを動いたレースだけ買う。枠なり・5〜6艇・進入が取れないレースは見送り（同じ買い目を skip_picks に記録だけ）。目の選び方・1点1,000円・最大6点は同じ。
#   検証9/23〜12/16（締切10分前の板・公式払戻）: 37R 的中12本32.4% 投資179,000 払戻312,700 回収174.7% 上位3本除く94.8%（前半117%／後半249%・直近30日 10R 213%・上位3本除く14%）。⚠ 37R＝目安100R未達・結果を見てからの切り分け。見直し: v278から実弾30Rで回収80%未満なら記録のみに戻す。_T_V278=False で v277 と同じ。
# v277(2026-12-17 藤田「2、3で進めて」): T案に記録だけ追加（買い目・金額・通知・実弾の合計は変えない）。①展示で動いた艇数 nmove を tplan に残し、④成績表に「5艇以上動いた」「4艇以下」の内訳を出す ②進入コースも見るモデルで同じT案の条件を当てた版を tcplan に記録のみ。
#   検証9/23〜12/16（oddsts 締切10分前・公式払戻）: 今のT案 228R 的中21.9%・回収98.5%・上位3本除く83.6%（うち5艇以上 8R 的中0）／進入コース版 310R 的中21.6%・回収90.9%・上位3本除く80.4%。着順の予測は良くなるが回収率は上がらない＝差し替えない。_T_REC277=False で v276 と同じ。
# v276(2026-12-16 藤田「買うレースをもっと絞れば的中率も上がる気がする」→「1、2、3 で進めてほしい」): P案3BOXは、①A級（A1・A2）が6艇中3人以上のレースだけ買う ②展示で1号艇の順位が取れないレースは見送る（締切約5分前に公式の直前情報からもう一度取り直す）③買い目は4BOX 24点のまま。見送った分は a2／noex に記録だけ。
#   検証9/23〜12/16・P案の条件106R（公式払戻・1点1,000円）: 今まで 的中38%・回収120%・上位3本除く83% → A級3人以上 58R 的中47%・167%・99%（前半73%／後半238%）／見送る48R 的中27%・64%（前半68%／後半55%）。⚠ 58R＝目安100R未達。24点化後の「A級3人以上」は7Rで的中0。見直し: v276から実弾30Rで回収80%未満なら記録のみに戻す。_P_V276=False で v275 と同じ。
# v275(2026-12-15 藤田「この文字はいらない　参考にするめだから」): 参考タブの「今は買う目がありません」「このレースは買っていません」の枠を消す。買いのレースの「実際に買う目」は残す。表示だけ。
# v274(2026-12-15 藤田「これの買い目から選ぶの？」→「進めて」): カードの「買い目」タブを「参考」に改名し、一番上に「実際に買う目」（出走表タブと同じ表）を出す。独自予想20点は参考と明記。表示だけ。
# v273(2026-12-15 藤田「T案を実際に買いにして」): T案を実弾に（1点1,000円・最大6点）。今日の実弾合計・①②・このレースで買う合計・④成績表・通知に入る。目安未達のまま実弾（上位3本除く86.2%）。見直し: 実弾50Rで回収80%未満なら記録のみに戻す／100Rで上位3本除く90%未満なら記録のみに戻す。表示名は「T案（検証中）」（藤田指示・表記だけ。金額には数える）。_T_LIVE=False で記録のみ。
# v272(2026-12-15 藤田「比較的当てやすいのにオッズがつくレースを今後選んで予測して3連単で当てたい　新しい案を作成して」): T案（当てやすい×オッズがつく）を記録のみで追加。実弾の合計・①②・通知には入れない。_T_EVAL=False で v271 と同じ。
# v271(2026-12-13 藤田「4BOX 24点全部に切り替えて」): P案3BOXに{2・3・5番手}のBOXを足し、4BOX 24点を全部買う（一番人気8倍未満の見送り・展示1号艇1〜3位などの条件はそのまま）。検証9/23〜12/12・P案の条件96R（締切10分前の並びで作り直し・公式払戻）: 3BOX18点 的中28%・回収114%・上位3本除く59%・収支+24.3万・最大連敗13 → 4BOX24点 的中37%・回収124%・上位3本除く83%・収支+56.0万・最大連敗7（前半108%／後半159%）。見直し: v271から実弾30Rで回収80%未満なら3BOXに戻す。_P_V271=False で v270 と同じ。v270より前の記録は18点のまま数える。
# v270(2026-12-13 藤田「荒れそうにないレースは見送りたい」→「変えて」): P案3BOXは、判定時（締切約10〜13分前）の3連単で一番人気の目が8倍未満のレースを見送る（同じ買い目は fav8 に記録だけ・通知しない）。過去9/23〜12/12 116R 101%→93R 118%、見送る23Rは33%（前半35%・後半30%）。見直し: v270から実弾30Rで回収が見送り側を下回る、または50Rで80%未満なら戻す。_P_FAVMIN=0 で v269 と同じ。
# v269(2026-12-13 藤田「今の3点M案のところに新しい案内容と最大連敗数まで記載したい」): 本日のM案3点版の欄に、v267の買い方の説明と、v267以降の実績（R・的中・回収・今の連敗・最大連敗。3点全部だった場合も並べる）と過去データでの連敗の目安を表示（表示のみ）。
# v267(2026-12-13 藤田「M案3点版の買い目を「補正した期待値1.0以上の点だけ」にして1点5000円で作成して」): M案3点版は上位3点のうち、補正した確率×判定時オッズ≥1.0の点だけ1点5,000円で買う。1点も無ければ見送り（t3["evskip"]）。3点全部は t3["picks_all"] に記録して比べる。過去データ9/23〜12/12 118R 回収128.2%・上位3本除く102.7%。見直し: 実弾50Rで上位3本除く90%未満なら3点全部に戻す。_M3_EVSEL=False で v265 と同じ。
# v265(2026-12-10 藤田「毎回3連単BOX全部買うので」「オッズの低いのは買わないを辞める　買う時間がないから」→「直近３０日の成績を反映させて　BOX18点で良い」): P案3BOXは20倍未満・500倍以上の切りをやめ、判定時の3BOX18点を全部買う（1点1,000円＝1レース18,000円）。v264以前の記録も④・通算・成績は18点全部買った数字で数え直す（台帳は書き換えない・払戻は台帳の公式3連単払戻）。④のP案の行に直近30日を出す（_P_V265=False で v264 と同じ）。
# v264(2026-12-08 藤田「買い目のタブに今まで出たのは今まで通り出走表に出して」): 今までの買い目の表・黄色い枠・結果は「出走表」のタブ（6艇の表の下）に戻し、「買い目」のタブは独自予想の上位20点だけにする（_FT_V264=False で v263 と同じ）。
# v263(2026-12-08 藤田「タブになる買い目の中も独自の予想で２０個まで買い目と買い目のオッズを出して」): 買い目のタブの下に独自予想（実践データの着順確率）の3連単 上位20点を確率・オッズ・期待値つきで表示。表示だけ（_AI20_ON=False で消える）。
# v262(2026-12-08 藤田「タブがわかりにくい　このサイトをもっとオシャレで見やすい高級な感じにしたい」): /final の見た目を黒紺×金・アイボリー・明朝の見出しに。タブは選んだものが黒地に金文字で大きく。表示だけ（_LUX_ON=False で v261 と同じ）。
# v261(2026-12-08 藤田「出走表　オッズ　展開　もタブにあるでしょ…買い目は今のシステムの独自アルゴリズムで」): /final のカードを「出走表／オッズ／展開／買い目」のタブに。オッズ＝最新の3連単・2連単（買う目に色）、展開＝1M展開（実践データの1着確率×選手のコース別の決まり手）と枠別成績。表示だけ（_FT_ON=False で v260 と同じ）。決まり手は data/kimarite_stats.json（tools/kimarite_stats.py・course-stats.yml で毎晩）。
# v260(2026-12-08 藤田「2位だけ外す（1位＋3位以下）これで新しい案で買い目で今から出るようにして」): M案3点版は展示で1号艇が2位のときだけ見送る（1位・3位以下は買う）。台帳10/18〜12/8で 79R 的中56% 回収123.1%・上位3本除く100.8%（目安未達・後付け）。見直し: 実弾50Rまでに上位3本除く90%未満なら v245（3位以下だけ）に戻す。_M3_V260=False で v259 と同じ。
# v259(2026-12-07 藤田「変更しない方向で進めて」): P案3BOXは判定時（締切約10〜13分前）のオッズの並び＝仮の買い目をそのまま決定にする（締切約5分前に並びが変わっても買い目を変えない）。20倍未満・500倍以上の切りは今まで通り締切約5分前のオッズで行う。締切約5分前の並びで作った買い目は late に記録だけ取って比べる（_P_V259=False で v258 と同じ）。
# v258(2026-12-06 藤田「これも記録だけにして」): P案3BOX 展示1号艇4位／P案2頭流し×1号艇B級／O案（検証中）／I案2着広げ（検証中）を④実弾の案 成績表から外し記録のみにする（_V258_REC=True）。O案は買い目・黄色い枠・①・通知にも出さない（判定・決定・台帳の記録は続ける）。
# v257(2026-12-06 藤田「波乱の目　希少の目を今日買い目などを変更したが前のルールに戻して」「今日買い目に出たものはなかった事にシステムには表記して」): v255を止めて波乱BOX（希少・拡張版）を前のルール（展示1号艇4位以下×A級勝負×1〜9R×4艇確率50%・2連単BOX6点＋3連単BOX24点）に戻す。v255で判定した12/6の行は「取り消し（買っていない扱い）」にして金額・成績・通知に数えない（台帳は書き換えない）。
# v256b(2026-12-06): S案のモデル・初期状態を smodel/ に移す（Render の /app/data はディスクが重なりリポジトリの data/ が見えないため）。
# v256(2026-12-06 藤田「これを実践で試す　買い目に出して」): S案（AIモデル・荒れ型A級1人）を実弾で追加。モデルの1号艇1着確率≤30%×A級1人×モデル1位の1着確率≤40%→モデル上位3点の3連単・1点1,000円。s_model.py／data/s_model.json.gz／data/s_state.json.gz。状態確認 /api/splan/status。
# v255(2026-12-06 藤田「じゃあこれを実践で試す　波乱の目をこれにして買い目にして」): 波乱BOX（実弾）を作り替え。波乱の目のうち「判定時オッズの市場1号艇1着≤30%」かつ「展示で1号艇3位以下」だけ買い、買い目は「ズレ上位4艇（新モデル1着率÷市場1着率が大きい4艇）の3連単BOX24点」。2連単BOXは買わない。A級勝負・1〜9R・4艇確率50%・展示4位以下の条件は外す。
# v254(2026-12-05 藤田「I案も検証中にして買い目に出さないで」): I案2着広げを検証中に戻し（_IW_LIVE=False）、買い目の表・黄色い枠に出さない（_IW_HIDE_BUY）。④の表と記録は続ける。I案（新I案）は記録のみのまま。
# v253(2026-12-05 藤田「これをO案にして買い目の検証中にして　今のO案は買い目に出さない」): O案を「荒れやすい崩れレース（1号艇の勝率3位以下・市場の1号艇1着40%未満・A級3人以上のうち2つ以上）×3連単BOX上位5個×締切約5分前200〜500倍の目」に作り替えて検証中（お金に数えない）。旧O案は出さない。
# v252(2026-12-02 藤田「1点1,000円の均等配分 目印あり×10倍以上 で進めて」): O案は「目印」があるレースだけ買い、9点のうち10倍以上を買う。
#   目印＝展示で1号艇1位 か 判定時→決定時に市場の1号艇1着率が+1pt超（1号艇が買われた）。目印なしは見送り（9点は skip_picks に紙の数字で残す）。
# v251(2026-12-02 藤田「P案とI案2着広げも実弾にして main に上げてよい」): P案3BOX（大荒れ狙い）・I案2着広げを実弾に（_P_LIVE・_IW_LIVE）。
#   今日の実弾合計・①②・このレースで買う合計・③④の実弾行・通知に入る。I案2着広げの「買い」通知を追加。
# v250(2026-12-02 藤田): 黄色い枠に 希少・波乱の目BOX／波乱の目・拡張版／O案／M案3点版／E案／P案3BOX／I案2着広げ を並べる（表示だけ）。
# v249(2026-12-02 藤田「黄色い枠は実弾の案とM案の当てやすいだけ」): カードの黄色い枠から記録のみ・検証中・止めた案を外す（_UVBOX_LIVE_ONLY）。表示だけ。
# v248(2026-12-02 藤田「なんかみやすくないな」): 6艇の表の成績を1欄2段（上＝全国・下＝当地）にまとめ、性別は女子だけピンクの「女」を艇番の右に。
#   当地勝率が全国より0.5以上高い＝緑・低い＝赤。/power の出走表は v247 のまま。表示だけ。
# v247(2026-12-02 藤田「女性男性がわかるようにしてほしいのと 全国 当地 勝率 2連対率 3連対率 も表記して」):
#   6艇の表（全カード・①・各案）と /power の出走表に「性別（女＝ピンク）」と全国・当地の勝率／2連率／3連率を出す。表示だけ（判定・買い目・台帳は変えない）。
#   性別は openapi に無いので data/racer_sex.json（女子だけのレースに出た選手＝女子・tools/racer_sex.py が毎晩足す・ファン手帳を取り込めば上書き）。
#   今日の女子戦（題にレディース・ヴィーナス等）はその場で全員を女子にする。
# v189(2026-10-22 藤田「F案も検証して」): F案の判定時10〜20倍の点は、締切5分前に3割以上下がっても買う（下がった組を捨てる根拠が無かった）。
# v188(2026-10-22 藤田「A案とE案の精度を上げるには？溜まってる実践データで検証して」):
#   A案: v179 の EV1.0以上・15倍以上 の下限を外す（EV2.5未満・150倍以下・1着(裏)/2着(逆)除外は残す）。的中R 14.5%→32.0%。
#   E案: 実際に買う6点のうち 150倍以上の点を買わない（判定は変えない）。回収 79.1%→97.0%・的中は減らない。
# v187(2026-10-22 藤田「結果の最終オッズも出してほしい」): 波乱の目・拡張版／希少の表の結果欄に、確定した当たり目の最終オッズ（3連単・2連単・単勝）を表示。払戻÷100の確定値。
# v245(2026-11-30 藤田「M案で選んでるレースが良くない…見直しが必要」): M案3点版は展示で1号艇3位以下のときだけ買う（1〜2位は記録のみ）。新M案は二重買いになるので止めた。
# v244(2026-11-30 中継を Supabase 東京へ移すのに合わせ): boatrace.jp の同じページは短い間（オッズ20秒・直前情報40秒・結果60秒）使い回して中継の回数を減らす。/api/relay/status に cache_hit。中継の返事は UTF-8 で読む（Supabase 対応）。
# v243(2026-11-30 藤田「１−２　１−３　１−４の２連単のオッズが高い時は表記してほしい」): 6艇の表の下に2連単1-2/1-3/1-4の最新オッズ・適正オッズ・🔺高め（確率×オッズ≥1.2）。表示だけ。
# v242(2026-11-30 藤田「もっと醜くなったから元に戻して欲しい　それで%だけ出して」): 棒は v239 までの能力指数に戻し、横の％だけ実践データの1着確率（一番高い艇はオレンジ太字）。
# v241(2026-11-30 藤田「すごく棒グラフがみにくくなった　他に方法ない」): 棒を「1着の確率だけの1本（レース最大を基準）」＋順位①②③に。2着まで・3着までは下に小さく。
# v239(2026-11-30 藤田「今の３点M案もそのまま残して　新しいM案を実際の買い目で出して」): 新M案＝M案3点版のうち展示で1号艇3位以下だけ・1点2,000円×3点（実弾・通知あり）。M案3点版はそのまま。
# v186(2026-10-19 藤田「本日の各案の一覧にM案も載せて」): ⑤詳細の「本日の各案の一覧」にM案3点版（実弾）とM案★★・★（記録のみ）の当日表を追加。
# v185(2026-10-18 藤田「唐津12Rのように予想しやすい・当てやすいモデルも作成して」→「1-2じゃなくてもいい。当てやすいレースを予想して的中率を上げたい」):
#   M案＝当てやすいレース。自モデル(着順モデル)の3連単を確率の高い順に足し、6点以内で当たる確率40%に届くレースだけ、
#   その点を確率に比例した金額(合計10,000円)で買う。4点以内で届く＝★★(1日約5R)・6点以内＝★(1日約35R)。記録のみ・通知なし。
#   根拠(公式払戻・1〜8月で学習→9/1〜10/17は未見): ★★ 227R 的中50.2% 回収87.4%(大穴3本抜き81.5%)／★含む 1,679R 46.8% 79.3%。
#   モデルの確率どおりに当たる(40%目標→47〜50%)。ただし市場も分かっていて回収は8〜9割。
#   v185c(藤田「入れて」「実際の買いにしてね」): 3点版＝上位3点で当たる確率35%以上のレース(1日約2.5R)を実弾に（スマホ通知あり）。検証 121R 的中47.9% 回収92.1%(大穴3本抜き82.2%)。
# v184(2026-10-15 15:44 Render「memory limit を超えて自動再起動」→ 画面が502):
#   スレッドを多く使うと glibc がスレッドごとにメモリ領域(arena)を作り、使い終わっても返さない。
#   領域の数を2つに抑え、画面を作り直すたびに使い終わったメモリを OS に返す。
try:
    import ctypes as _ct
    _LIBC = _ct.CDLL("libc.so.6")
    _LIBC.mallopt(-8, 2)   # M_ARENA_MAX = 2
except Exception:
    _LIBC = None


def _mem_trim():
    try:
        if _LIBC is not None:
            _LIBC.malloc_trim(0)
    except Exception:
        pass

UA = {"User-Agent": "Mozilla/5.0 (compatible; boatrace-myoumi/1.0)"}

# ============ v229(2026-11-19 藤田「オッズが表示されなくなってる」) ============
#   11/18 10:07ごろから、Render(海外)→ boatrace.jp が全部 HTTP 403（0.1秒で拒否・409バイト）。
#   オッズ（単勝・2連単・3連単・3連複）・直前情報・公式結果がすべて取れず、画面は「—倍」「オッズ未取得」。
#   → boatrace.jp 宛ての通信だけを、東京で動く中継（Vercel hnd1・relay/api/bj.js）経由に切り替える。
#   Render の Environment に BJ_RELAY_URL（例 https://xxxx.vercel.app/api/bj）と BJ_RELAY_KEY（合言葉）を入れると有効。
#   未設定なら今までどおり直接読む（＝403のまま）。結果は /api/relay/status で見られる。
_BJ_RELAY_URL = (os.environ.get("BJ_RELAY_URL") or "").strip()
_BJ_RELAY_KEY = (os.environ.get("BJ_RELAY_KEY") or "").strip()
_BJ_RE = re.compile(r"^https?://(?:www\.)?boatrace\.jp(/owpc/pc/race/[a-z0-9]+\?[A-Za-z0-9=&_%-]+)$")
_BJ_STAT = {"ok": 0, "ng": 0, "last": [], "hit": 0}
_requests_get_orig = requests.get
# v244(2026-11-30 中継の無料枠に収めるため): 同じページを短い間に何度も中継へ取りに行かない。
#   成功(200)した返事だけ、ページの種類ごとの秒数だけ使い回す（オッズ20秒・直前情報40秒・結果60秒・他30秒）。
import threading as _thr_bj   # v244
import threading
_BJ_CACHE = {}
_BJ_CACHE_LOCK = _thr_bj.Lock()
_BJ_TTL = {"odds": 20, "beforeinfo": 40, "raceresult": 60}


def _bj_ttl(path):
    pg = path.split("?")[0].rsplit("/", 1)[-1]
    if pg.startswith("odds"):
        return _BJ_TTL["odds"]
    return _BJ_TTL.get(pg, 30)


def _bj_get(url, *a, **kw):
    """v229: boatrace.jp のレースページだけ中継経由で読む（他のサイトはそのまま）。"""
    m = _BJ_RE.match(url) if (_BJ_RELAY_URL and isinstance(url, str) and "params" not in kw) else None
    if not m:
        return _requests_get_orig(url, *a, **kw)
    _now = time.time()
    with _BJ_CACHE_LOCK:   # v244: 使い回し
        _c = _BJ_CACHE.get(m.group(1))
        if _c and _now - _c[0] < _bj_ttl(m.group(1)):
            _BJ_STAT["hit"] += 1
            return _c[1]
        # v286: 使い回しの期限（最長60秒）が過ぎたページはすぐ捨てる。
        #   今までは3000件たまるまで捨てず、レース時間中に公式ページのHTML（1枚 約40KB）が残り続けていた。
        for _k in [k for k, v in _BJ_CACHE.items() if _now - v[0] >= _bj_ttl(k)]:
            _BJ_CACHE.pop(_k, None)
    kw = dict(kw)
    kw["params"] = {"p": m.group(1), "key": _BJ_RELAY_KEY}
    # v230b(2026-11-21): 公式の直前情報・結果は timeout=(接続6秒, 読み25秒) のタプルで呼ぶため、
    #   float(タプル) で TypeError → 中継に行く前に全件失敗していた（11/19 v229〜。展示「待ち」・公式結果の精算が止まる）。
    _to = kw.get("timeout")
    if isinstance(_to, (tuple, list)) and len(_to) == 2:
        kw["timeout"] = (float(_to[0] or 6), max(float(_to[1] or 15), 20))
    else:
        kw["timeout"] = max(float(_to or 15), 20)
    _t0 = time.time()
    try:
        r = _requests_get_orig(_BJ_RELAY_URL, *a, **kw)
        r.encoding = "utf-8"   # v244: Supabase の中継は text/plain（文字コードなし）で返すので、日本語が化けないよう UTF-8 で読む
        _BJ_STAT["ok" if r.status_code == 200 else "ng"] += 1
        if r.status_code == 200 and len(r.text or "") > 500:   # v244
            with _BJ_CACHE_LOCK:
                _BJ_CACHE[m.group(1)] = (time.time(), r)
        _BJ_STAT["last"].append({"ts": time.strftime("%H:%M:%S"), "p": m.group(1)[:60], "code": r.status_code,
                                 "size": len(r.text or ""), "sec": round(time.time() - _t0, 1)})
        del _BJ_STAT["last"][:-40]
        return r
    except Exception as e:
        _BJ_STAT["ng"] += 1
        _BJ_STAT["last"].append({"ts": time.strftime("%H:%M:%S"), "p": m.group(1)[:60],
                                 "err": "%s: %s" % (type(e).__name__, str(e)[:100]), "sec": round(time.time() - _t0, 1)})
        del _BJ_STAT["last"][:-40]
        raise


requests.get = _bj_get   # v229: app.py 内の requests.get(boatrace.jp …) を全部ここに通す
OPENAPI = "https://boatraceopenapi.github.io/api/v1/{y}/{hd}.json"

# ---- openapi 日次ファイルの簡易キャッシュ（3分）----
_cache: dict[str, tuple[float, Any]] = {}

# v182(2026-10-13 藤田「他に方法はないの？何かを挟むとか手間かかる」):
#   openapi は約3分ごとに更新され、展示は締切15〜20分前には入っている。ところが github.io(最大10分キャッシュ)と
#   raw.githubusercontent(5分キャッシュ・?t= は効かない)はどちらも古い版を返し、さらにアプリ側で3分ためていた。
#   → 最新コミットのSHAを git の refs から取り（60秒ごと）、SHA付きの raw URL で読む＝キャッシュを通らず最新版。
#   10/13 15:23 実測: キャッシュ経由は締切15:30まで、SHA指定は15:40まで展示あり。失敗したら従来の URL に戻る。
_OAPI_SHA = {"t": 0.0, "sha": None}

# v183(2026-10-15 藤田「展示レースと結果を反映するのが今日も遅い　最終確定した時に最終オッズも表記して」):
#   ① 公式の直前情報・結果ページは「国外から届かない」のではなく「応答が8秒を超える」だけだった
#      （10/15 15:30 settle_status: 結果待ち6件すべて ReadTimeout(8秒)／同じ公式のオッズページは10〜15秒待ちで100%取得）。
#      → 読み待ちを25秒に。画面作りが止まらないよう、直前情報は裏で15秒ごと・6本並列で先読みする。
#   ② /final は開いた人に古い版を返してから作り直していた → 開催中は45秒ごとに裏で作り直す。
#   ③ 確定したレースのカードに最終オッズ（買い目ごと＋当たり目）を表示。


def _oapi_sha():
    now_ = time.time()
    if now_ - _OAPI_SHA["t"] < 60 and _OAPI_SHA["sha"]:
        return _OAPI_SHA["sha"]
    sha = None
    try:
        r = requests.get("https://github.com/boatraceopenapi/api.git/info/refs?service=git-upload-pack",
                         headers=UA, timeout=8)
        m_ = re.search(rb"([0-9a-f]{40}) refs/heads/gh-pages", r.content)
        sha = m_.group(1).decode() if m_ else None
    except Exception as e:
        print("[openapi-sha]", type(e).__name__, flush=True)
    _OAPI_SHA["t"] = now_
    if sha:
        _OAPI_SHA["sha"] = sha
    return _OAPI_SHA["sha"]


def _oapi_fresh(hd):
    """SHA指定で最新版を読む。失敗は None。"""
    sha = _oapi_sha()
    if not sha:
        return None
    try:
        r = requests.get("https://raw.githubusercontent.com/boatraceopenapi/api/%s/docs/v1/%s/%s.json" % (sha, hd[:4], hd),
                         headers=UA, timeout=15)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        print("[openapi-fresh]", type(e).__name__, flush=True)
    return None


def fetch_openapi(hd: str) -> Any:
    now = time.time()
    today_ = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y%m%d")
    ttl = 60 if hd == today_ else 180   # v182: 当日は60秒
    if hd in _cache and now - _cache[hd][0] < ttl:
        return _cache[hd][1]
    data = _oapi_fresh(hd) if hd == today_ else None   # v182
    if data is None:
        url = OPENAPI.format(y=hd[:4], hd=hd)
        r = requests.get(url, headers=UA, timeout=15)
        r.raise_for_status()
        data = r.json()
    _cache[hd] = (now, data)
    for old_ in sorted(_cache, key=lambda k: _cache[k][0])[:-3]:   # v204: 1日分約5MBが増え続けないよう、新しい3日分だけ残す
        _cache.pop(old_, None)
    return data

# ---- 日次JSONから対象レースを取り出す（構造に多少の揺れがあっても拾えるように）----
def _as_items(node):
    if isinstance(node, dict):
        return list(node.values())
    if isinstance(node, list):
        return node
    return []

def find_race(data: Any, jcd: int, rno: int) -> Optional[dict]:
    progs = data.get("programs", data) if isinstance(data, dict) else data
    stadiums = progs.get("stadiums") if isinstance(progs, dict) else None
    if stadiums is None:
        return None
    stadium = None
    for s in _as_items(stadiums):
        if isinstance(s, dict) and int(s.get("stadium_number", -1)) == jcd:
            stadium = s
            break
    if stadium is None:
        # dict が番号キーの場合
        if isinstance(stadiums, dict) and str(jcd) in stadiums:
            stadium = stadiums[str(jcd)]
    if not isinstance(stadium, dict):
        return None
    races = stadium.get("races")
    for rc in _as_items(races):
        if isinstance(rc, dict) and int(rc.get("race_number", -1)) == rno:
            return rc
    if isinstance(races, dict) and str(rno) in races:
        return races[str(rno)]
    return None

def _collect_with_key(node, key, out):
    if isinstance(node, dict):
        if key in node:
            out.append(node)
        for v in node.values():
            _collect_with_key(v, key, out)
    elif isinstance(node, list):
        for v in node:
            _collect_with_key(v, key, out)

def extract_boats(race: dict) -> list[dict]:
    # 出走表エントリ（national_win_rate を持つ dict が各艇）
    entries: list[dict] = []
    _collect_with_key(race, "national_win_rate", entries)
    entries = {int(e.get("entry_number", 0)): e for e in entries if e.get("entry_number")}
    # 直前(preview: exhibition_time を持つ dict)
    prevs: list[dict] = []
    _collect_with_key(race, "exhibition_time", prevs)
    prevs = {int(p.get("entry_number", 0)): p for p in prevs if p.get("entry_number")}

    boats = []
    for n in range(1, 7):
        e = entries.get(n, {})
        p = prevs.get(n, {})
        course = p.get("course_number") or n
        st = p.get("start_timing")
        if st is None:
            st = e.get("average_start_timing")  # 直前が未確定なら平均STで代用
        boats.append({
            "frame": n,
            "course": int(course),
            "cls": e.get("rank_number_source") or "B1",
            "nat": e.get("national_win_rate"),
            "loc": e.get("local_win_rate"),
            "motor": e.get("motor_top_2_percent"),
            "n2": e.get("national_top_2_percent"),   # v164: 全国2連率（I案のフォーメーション用）
            "ex": p.get("exhibition_time"),
            "st": st,
            "name": e.get("name"),
            "toban": e.get("number"),   # v202: 登番（コース別成績・今節成績用）
            "odds": None,  # 後で埋める
        })
    return boats

# ---- boatrace.jp から 2連単オッズ（best-effort）----
# 軸(1着) -> 各2着 のオッズを返す。取得/解析に失敗したら None を返す。
def fetch_exacta_odds(jcd: int, rno: int, hd: str) -> Optional[dict]:
    url = f"https://boatrace.jp/owpc/pc/race/odds2tf?rno={rno}&jcd={jcd:02d}&hd={hd}"
    try:
        r = requests.get(url, headers=UA, timeout=15)
        r.raise_for_status()
    except Exception:
        return None
    soup = BeautifulSoup(r.text, "lxml")
    cells = soup.select("td.oddsPoint")
    # 2連単は 30通り。
    vals = []
    for c in cells:
        t = c.get_text(strip=True).replace(",", "")
        try:
            vals.append(float(t))
        except ValueError:
            vals.append(None)
    if len(vals) < 30:
        return None
    vals = vals[:30]
    # boatrace.jp の2連単表は「1着1〜6の6列」を横に並べた1枚の表で、oddsPoint セルは
    # 行方向（各行=6列分）に並ぶ。各列(1着番号)内は「自分以外の艇番を昇順」で1行ずつ。
    # row-major で復元する（実オッズと数値一致を確認済み）。
    seconds_by_first = {f: [s for s in range(1, 7) if s != f] for f in range(1, 7)}
    odds = {}
    idx = 0
    for row_i in range(5):
        for first in range(1, 7):
            second = seconds_by_first[first][row_i]
            odds[(first, second)] = vals[idx]
            idx += 1
    return {f"{k[0]}-{k[1]}": v for k, v in odds.items()}

@app.get("/api/race")
def api_race(jcd: int = Query(...), rno: int = Query(...),
             hd: str = Query(...), with_odds: bool = Query(True)):
    try:
        data = fetch_openapi(hd)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"openapi取得失敗: {e}"}, status_code=502)
    race = find_race(data, jcd, rno)
    if race is None:
        return JSONResponse({"ok": False, "error": "該当レースが見つかりません（日付/場/レース番号を確認、または未発売）"}, status_code=404)
    boats = extract_boats(race)

    axis_guess = min(boats, key=lambda b: b["course"])  # 進入1コース
    odds_map = None
    odds_status = "推定（オッズ未取得）"
    if with_odds:
        odds_map = fetch_exacta_odds(jcd, rno, hd)
        if odds_map:
            odds_status = "ライブ（boatrace.jp）"
            first = axis_guess["frame"]
            for b in boats:
                if b["frame"] != first:
                    b["odds"] = odds_map.get(f"{first}-{b['frame']}")
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=9)))
    return {
        "ok": True,
        "jcd": jcd, "rno": rno, "hd": hd,
        "boats": boats,
        "odds_status": odds_status,
        "odds_all": odds_map,
        "updated_at": now.strftime("%H:%M:%S"),
        "note": "出走表/直前はopenapi(約3分更新)、オッズはboatrace.jp best-effort",
    }

# ================= 過去データ学習（条件付きロジットで1着確率を較正）=================
_CLASS = {"A1": 1.0, "A2": 0.66, "B1": 0.33, "B2": 0.0}
_CBASE = {1: 0.55, 2: 0.15, 3: 0.12, 4: 0.10, 5: 0.06, 6: 0.02}

def _num(v, default):
    try:
        f = float(v)
        return f
    except (TypeError, ValueError):
        return default

def race_to_features(race: dict):
    """1レースを (6艇×7特徴, 勝者index) に変換。結果が無ければ None。"""
    boats = extract_boats(race)  # frame,course,cls,nat,loc,motor,ex,st
    # 勝者（place_number==1 の艇）
    places = []
    _collect_with_key(race, "place_number", places)
    winner = None
    for p in places:
        if p.get("place_number") == 1 and p.get("entry_number"):
            winner = int(p["entry_number"])
            break
    if winner is None:
        return None
    X = []
    for b in boats:
        X.append([
            _CBASE.get(b["course"], 0.05),
            _CLASS.get(b["cls"], 0.33),
            _num(b["nat"], 5.0),
            _num(b["loc"], 5.0),
            _num(b["motor"], 35.0),
            _num(b["st"], 0.16),
            _num(b["ex"], 6.80),
        ])
    return X, winner - 1  # index 0-5

def collect_dataset(days: int, step: int):
    """今日からdays日分をstep間隔でサンプルし、(X, winners) を集める。"""
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date()
    Xs, ws, used_days = [], [], 0
    for d in range(1, days + 1, max(1, step)):
        day = today - dt.timedelta(days=d)
        hd = day.strftime("%Y%m%d")
        try:
            data = fetch_openapi(hd)
        except Exception:
            continue
        progs = data.get("programs", data) if isinstance(data, dict) else data
        stadiums = progs.get("stadiums") if isinstance(progs, dict) else None
        if not stadiums:
            continue
        got = 0
        for s in _as_items(stadiums):
            for rc in _as_items(s.get("races") if isinstance(s, dict) else None):
                if not isinstance(rc, dict):
                    continue
                fx = race_to_features(rc)
                if fx:
                    Xs.append(fx[0]); ws.append(fx[1]); got += 1
        if got:
            used_days += 1
    return Xs, ws, used_days

def train_conditional_logit(X, winners, iters=300, lr=0.4):
    X = np.asarray(X, float); winners = np.asarray(winners, int)
    R = len(X)
    flat = X.reshape(-1, X.shape[2])
    mu = flat.mean(0); sd = flat.std(0) + 1e-9
    Z = (X - mu) / sd
    cut = max(1, int(R * 0.8))
    beta = np.zeros(X.shape[2])
    for _ in range(iters):
        s = Z[:cut] @ beta; s -= s.max(1, keepdims=True)
        p = np.exp(s); p /= p.sum(1, keepdims=True)
        chosen = Z[:cut][np.arange(cut), winners[:cut]]
        exp_feat = (p[:, :, None] * Z[:cut]).sum(1)
        beta += lr * (chosen - exp_feat).mean(0)
    def probs(Zt):
        s = Zt @ beta; s -= s.max(1, keepdims=True)
        p = np.exp(s); p /= p.sum(1, keepdims=True); return p
    pte = probs(Z[cut:]); wte = winners[cut:]
    top = pte.argmax(1); ptop = pte.max(1)
    acc = float((top == wte).mean()) if len(wte) else 0.0
    base = float((wte == 0).mean()) if len(wte) else 0.0
    cal = {}
    for b in range(3, 10):
        m = (ptop >= b / 10) & (ptop < (b + 1) / 10)
        if m.sum() >= 10:
            cal[f"{b*10}-{b*10+10}%"] = round(float((top[m] == wte[m]).mean() * 100), 1)
    # 推奨・見送りしきい値: 予測トップ確率が高いほど買い。実的中率60%超えの帯の下限を目安に。
    thr = None
    for b in range(3, 10):
        key = f"{b*10}-{b*10+10}%"
        if cal.get(key, 0) >= 60:
            thr = round(b / 10, 2); break
    return {
        "beta": [round(x, 4) for x in beta.tolist()],
        "mu": [round(x, 4) for x in mu.tolist()],
        "sd": [round(x, 4) for x in sd.tolist()],
        "feature_order": ["course_base", "class", "nat", "loc", "motor", "st", "ex"],
        "test_acc": round(acc * 100, 1),
        "baseline_course1": round(base * 100, 1),
        "n_races": int(R),
        "calibration": cal,
        "suggest_buy_threshold": thr,
    }

@app.get("/api/train")
def api_train(days: int = Query(84), step: int = Query(3), iters: int = Query(300)):
    t0 = time.time()
    Xs, ws, used_days = collect_dataset(days, step)
    if len(Xs) < 200:
        return JSONResponse({"ok": False, "error": f"データ不足（{len(Xs)}レース）。daysを増やすか開催日を確認。"}, status_code=422)
    res = train_conditional_logit(Xs, ws, iters=iters)
    res.update({"ok": True, "used_days": used_days, "seconds": round(time.time() - t0, 1)})
    return res

# ================= バックテスト（時系列分割・実結果/実配当で 見送り×点数 を総当たり）=================
def _payouts(race):
    combos = []
    _collect_with_key(race, "combination", combos)
    ex = tri = None
    for c in combos:
        s = str(c.get("combination", "")); amt = c.get("amount")
        if amt is None:
            continue
        if s.count("-") == 2 and tri is None:
            tri = (s, float(amt))
        elif s.count("-") == 1 and ex is None:
            ex = (s, float(amt))
    return ex, tri

def race_full(race):
    fx = race_to_features(race)
    if fx is None:
        return None
    X, winner = fx
    ex, tri = _payouts(race)
    if tri is None:
        return None
    try:
        order = [int(x) for x in tri[0].split("-")]
    except ValueError:
        return None
    if len(order) != 3:
        return None
    return {"X": X, "winner": winner, "order": order,
            "ex_amt": (ex[1] if ex else None), "tri_amt": tri[1]}

def collect_full(days, step):
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date()
    recs = []
    for d in range(1, days + 1, max(1, step)):
        day = today - dt.timedelta(days=d)
        hd = day.strftime("%Y%m%d")
        try:
            data = fetch_openapi(hd)
        except Exception:
            continue
        progs = data.get("programs", data) if isinstance(data, dict) else data
        stadiums = progs.get("stadiums") if isinstance(progs, dict) else None
        if not stadiums:
            continue
        for s in _as_items(stadiums):
            for rc in _as_items(s.get("races") if isinstance(s, dict) else None):
                if not isinstance(rc, dict):
                    continue
                r = race_full(rc)
                if r:
                    r["day"] = d
                    recs.append(r)
    return recs

def api_backtest_core(days, step, iters):
    recs = collect_full(days, step)
    if len(recs) < 300:
        return {"ok": False, "error": f"データ不足({len(recs)})"}
    recs.sort(key=lambda r: -r["day"])   # 古い順
    n = len(recs); cut = int(n * 0.7)
    train, test = recs[:cut], recs[cut:]
    m = train_conditional_logit([r["X"] for r in train], [r["winner"] for r in train], iters=iters)
    beta = np.array(m["beta"]); mu = np.array(m["mu"]); sd = np.array(m["sd"])
    for r in test:
        Z = (np.asarray(r["X"], float) - mu) / sd
        sc = Z @ beta
        e = np.exp(sc - sc.max()); p = e / e.sum()
        axis = int(sc.argmax())
        r["axis"] = axis + 1; r["headP"] = float(p[axis])
        others = sorted([i for i in range(6) if i != axis], key=lambda i: -sc[i])
        r["secs"] = [i + 1 for i in others]
    THRS = [0.0, 0.55, 0.60, 0.65, 0.70, 0.75, 0.80]
    TICKETS = [("2連単1点", 2, 1), ("2連単2点", 2, 2),
               ("3連単F 軸-2-全", 3, 2), ("3連単F 軸-3-全", 3, 3), ("3連単1点", 3, 1)]
    N = len(test); results = []
    for thr in THRS:
        for name, kind, k in TICKETS:
            staked = returned = hits = nb = 0; profits = []
            for r in test:
                if r["headP"] < thr:
                    continue
                picks = r["secs"][:k]
                if kind == 2:
                    if r["ex_amt"] is None:
                        continue
                    cost = k * 100
                    win = (r["order"][0] == r["axis"] and r["order"][1] in picks)
                    pay = r["ex_amt"] if win else 0
                elif name == "3連単1点":
                    second = r["secs"][0]; third = r["secs"][1]
                    cost = 100
                    win = (r["order"] == [r["axis"], second, third])
                    pay = r["tri_amt"] if win else 0
                else:
                    cost = k * 4 * 100
                    win = (r["order"][0] == r["axis"] and r["order"][1] in picks)
                    pay = r["tri_amt"] if win else 0
                staked += cost; returned += pay; nb += 1
                if win:
                    hits += 1
                profits.append(pay - cost)
            if nb < 20:
                continue
            cum = peak = dd = 0
            for pf in profits:
                cum += pf; peak = max(peak, cum); dd = min(dd, cum - peak)
            arr = np.array(profits, float)
            results.append({
                "見送り条件": (f"1着確率>={int(thr*100)}%" if thr > 0 else "全レース購入"),
                "点数": name, "購入数": nb, "見送り率": round((N - nb) / N * 100, 1),
                "的中率": round(hits / nb * 100, 1), "回収率": round(returned / staked * 100, 1) if staked else 0,
                "総利益": int(returned - staked), "最大DD": int(dd),
                "シャープ": round(float(arr.mean() / (arr.std() + 1e-9)), 3),
            })
    results.sort(key=lambda x: -x["回収率"])
    return {"ok": True, "n_train": len(train), "n_test": N,
            "model_test_acc": m["test_acc"], "baseline_course1": m["baseline_course1"],
            "top": results[:12], "strategies_tested": len(results)}

@app.get("/api/backtest")
def api_backtest(days: int = Query(180), step: int = Query(6), iters: int = Query(250)):
    t0 = time.time()
    res = api_backtest_core(days, step, iters)
    if isinstance(res, dict) and res.get("ok"):
        res["seconds"] = round(time.time() - t0, 1)
    return JSONResponse(res)

# ================= 高オッズEV 前向き検証（ゲート付き）2連単 =================
# 依存追加なし(numpyのみ)。アプリ内蔵の条件付きロジット(焼き込み係数)をサーバ側で再現し、
# 「信頼できるレースだけ(自信度×本命の抜け)通すゲート → 高オッズ×EVプラスの2連単」を推奨・記録・精算する。
import csv as _csv
_LB = [0.6958, 0.1224, 0.728, 0.0152, 0.1583, -0.0137, -0.421]
_LM = [0.1668, 0.5436, 5.2401, 4.6892, 32.7627, 0.088, 6.826]
_LSD = [0.1764, 0.3059, 1.3348, 2.1123, 11.0123, 0.1053, 0.1136]
DATA_DIR = os.environ.get("APP_DATA_DIR", "/app/data" if os.path.isdir("/app/data") else "./data")
LEDGER = os.path.join(DATA_DIR, "ho_ledger.csv")
LCOLS = ["ts", "date", "jcd", "rno", "combo", "P", "odds", "market_p", "EV",
         "stake", "status", "payout", "ret", "hit", "star", "women"]


def predict_power(boats):
    """各艇のP(1着)。フロントJSと同一の焼き込み条件付きロジット。"""
    sc = []
    for b in boats:
        f = [_CBASE.get(b["course"], 0.05), _CLASS.get(b["cls"], 0.33),
             _num(b["nat"], np.nan), _num(b["loc"], np.nan), _num(b["motor"], np.nan),
             _num(b["st"], np.nan), _num(b["ex"], np.nan)]
        s = 0.0
        for k in range(7):
            z = (f[k] - _LM[k]) / _LSD[k]
            if not np.isnan(z):
                s += _LB[k] * z
        sc.append(s)
    s = np.asarray(sc); s -= s.max(); e = np.exp(s); p = e / e.sum()
    return {b["frame"]: float(pi) for b, pi in zip(boats, p)}


def _conf_gap(power):
    """レース自信度(3連単最尤P相当)と本命の抜け。ゲート判定用。"""
    ps = sorted(power.items(), key=lambda kv: kv[1], reverse=True)
    pv = [v for _, v in ps]
    gap = (pv[0] - pv[1]) / pv[0] if pv and pv[0] > 0 else 0.0
    conf = 0.0
    if len(ps) >= 3:
        pi, pj, pk = pv[0], pv[1], pv[2]
        d1, d2 = 1 - pi, 1 - pi - pj
        if d1 > 1e-9 and d2 > 1e-9:
            conf = pi * (pj / d1) * (pk / d2)
    return conf, gap


def _exacta_probs(power):
    out = {}
    for i in range(1, 7):
        for j in range(1, 7):
            if i == j:
                continue
            pi, pj = power.get(i, 0.0), power.get(j, 0.0); d = 1 - pi
            out[(i, j)] = pi * (pj / d) if d > 1e-9 else 0.0
    return out


def highodds_pick(boats, odds_map, odds_min, ev_min, p_floor, min_conf, min_gap, max_n, focus=None):
    # focus: 買い目を絞る組の集合（例 {"1-4","1-5"}）。None なら全2連単が対象。
    power = predict_power(boats)
    conf, gap = _conf_gap(power)
    if conf < min_conf or gap < min_gap:
        return {"decision": "見送り", "reason": f"レースゲート未通過（自信度{conf*100:.0f}%/抜け{gap*100:.0f}%）",
                "conf": round(conf, 4), "gap": round(gap, 4), "picks": []}
    ex = _exacta_probs(power); cand = []
    for (i, j), p in ex.items():
        cs0 = f"{i}-{j}"
        if focus and cs0 not in focus:
            continue
        o = odds_map.get(cs0) if odds_map else None
        if o is None or o < odds_min or p < p_floor:
            continue
        ev = p * o
        if ev < ev_min:
            continue
        cand.append({"combo": f"{i}-{j}", "P": round(p, 4), "odds": o,
                     "market_p": round(1 / o, 4), "EV": round(ev, 3)})
    cand.sort(key=lambda c: c["P"], reverse=True)
    picks = cand[:max_n]
    if not picks:
        return {"decision": "見送り", "reason": "高オッズEV＋の買い目なし",
                "conf": round(conf, 4), "gap": round(gap, 4), "picks": []}
    return {"decision": "買い", "reason": "ゲート通過・高オッズEV＋",
            "conf": round(conf, 4), "gap": round(gap, 4), "picks": picks}


def _append_ledger(hd, jcd, rno, picks, stake, star=0, women=False):
    os.makedirs(DATA_DIR, exist_ok=True)
    exists = os.path.exists(LEDGER)
    seen = set()
    if exists:
        with open(LEDGER, newline="", encoding="utf-8") as f:
            for row in _csv.DictReader(f):
                seen.add((row["date"], row["jcd"], row["rno"], row["combo"]))
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y-%m-%d %H:%M:%S")
    with open(LEDGER, "a", newline="", encoding="utf-8") as f:
        w = _csv.DictWriter(f, fieldnames=LCOLS)
        if not exists:
            w.writeheader()
        for p in picks:
            if (str(hd), str(jcd), str(rno), p["combo"]) in seen:
                continue
            w.writerow({"ts": now, "date": hd, "jcd": jcd, "rno": rno, "combo": p["combo"],
                        "P": p["P"], "odds": p["odds"], "market_p": p["market_p"], "EV": p["EV"],
                        "stake": stake, "status": "pending", "payout": "", "ret": "", "hit": "",
                        "star": star, "women": int(bool(women))})


def _ledger_stats(rows):
    s = [r for r in rows if r["status"] == "settled"]
    stk = sum(float(r["stake"]) for r in s)
    ret = sum(float(r["ret"] or 0) for r in s)
    h = sum(int(r["hit"] or 0) for r in s)
    return {"settled": len(s), "pending": sum(1 for r in rows if r["status"] == "pending"),
            "hits": h, "staked": round(stk), "returned": round(ret), "net": round(ret - stk),
            "roi_pct": round(ret / stk * 100, 1) if stk else 0}


@app.get("/api/highodds")
def api_highodds(jcd: int = Query(...), rno: int = Query(...), hd: str = Query(...),
                 odds_min: float = Query(20.0), ev_min: float = Query(1.20), p_floor: float = Query(0.05),
                 min_conf: float = Query(0.12), min_gap: float = Query(0.30), max_n: int = Query(2),
                 stake: float = Query(100.0), log: bool = Query(False),
                 star: int = Query(0), women: bool = Query(False),
                 focus: str = Query("1-4,1-5")):
    try:
        data = fetch_openapi(hd)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"openapi取得失敗: {e}"}, status_code=502)
    race = find_race(data, jcd, rno)
    if race is None:
        return JSONResponse({"ok": False, "error": "該当レースが見つかりません"}, status_code=404)
    boats = extract_boats(race)
    odds_map = fetch_exacta_odds(jcd, rno, hd)
    focus_set = {c.strip() for c in (focus or "").split(",") if c.strip()} or None
    res = highodds_pick(boats, odds_map, odds_min, ev_min, p_floor, min_conf, min_gap, max_n, focus_set)
    res.update({"ok": True, "jcd": jcd, "rno": rno, "hd": hd,
                "odds_status": "ライブ（boatrace.jp）" if odds_map else "オッズ未取得（見送り扱い推奨）"})
    if log and res["decision"] == "買い" and odds_map:
        _append_ledger(hd, jcd, rno, res["picks"], stake, star, women)
        res["logged"] = len(res["picks"])
    return res


@app.get("/api/highodds/settle")
def api_highodds_settle(hd: str = Query(...)):
    if not os.path.exists(LEDGER):
        return {"ok": False, "error": "台帳がありません"}
    try:
        data = fetch_openapi(hd)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"openapi取得失敗: {e}"}, status_code=502)
    with open(LEDGER, newline="", encoding="utf-8") as f:
        rows = list(_csv.DictReader(f))
    upd = 0
    for row in rows:
        if row["status"] != "pending" or row["date"] != hd:
            continue
        race = find_race(data, int(row["jcd"]), int(row["rno"]))
        if race is None:
            continue
        ex, tri = _payouts(race)
        if ex is None:
            continue
        wc, amt = ex
        hit = (row["combo"] == wc)
        row["status"] = "settled"; row["payout"] = amt if hit else 0
        row["ret"] = round(float(row["stake"]) * amt / 100.0, 1) if hit else 0.0
        row["hit"] = int(hit); upd += 1
    with open(LEDGER, "w", newline="", encoding="utf-8") as f:
        w = _csv.DictWriter(f, fieldnames=LCOLS); w.writeheader(); w.writerows(rows)
    return {"ok": True, "settled_now": upd, **_ledger_stats(rows)}


@app.get("/api/highodds/ledger")
def api_highodds_ledger():
    if not os.path.exists(LEDGER):
        return {"ok": True, "rows": [], "settled": 0, "pending": 0, "hits": 0,
                "staked": 0, "returned": 0, "net": 0, "roi_pct": 0}
    with open(LEDGER, newline="", encoding="utf-8") as f:
        rows = list(_csv.DictReader(f))
    return {"ok": True, "rows": rows[-200:], **_ledger_stats(rows)}


# 自動: その日の対象レースを全部 判定→(結果があれば即)精算 して台帳に追記
TARGET_VENUES = [1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 21, 22, 24]  # 平和島劇場で買える約13場


@app.get("/api/highodds/autorun")
def api_highodds_autorun(hd: str = Query(None),
                         odds_min: float = Query(20.0), ev_min: float = Query(1.20),
                         p_floor: float = Query(0.05), min_conf: float = Query(0.12),
                         min_gap: float = Query(0.30), max_n: int = Query(2),
                         stake: float = Query(100.0), focus: str = Query("1-4,1-5"),
                         venue: int = Query(None)):
    if not hd:
        hd = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y%m%d")
    venues = [venue] if venue else TARGET_VENUES   # venue指定で1場だけ処理(タイムアウト回避)
    try:
        data = fetch_openapi(hd)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"openapi: {e}"}, status_code=502)
    focus_set = {c.strip() for c in focus.split(",") if c.strip()} or None
    seen = set()
    if os.path.exists(LEDGER):
        with open(LEDGER, newline="", encoding="utf-8") as f:
            for row in _csv.DictReader(f):
                seen.add((str(row["date"]), str(row["jcd"]), str(row["rno"]), str(row["combo"])))
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y-%m-%d %H:%M:%S")
    os.makedirs(DATA_DIR, exist_ok=True)
    exists = os.path.exists(LEDGER)
    races = gated = logged = 0
    today_rows = []          # ← この実行で記録した行(GitHub側で永続台帳に追記する用)
    with open(LEDGER, "a", newline="", encoding="utf-8") as f:
        w = _csv.DictWriter(f, fieldnames=LCOLS)
        if not exists:
            w.writeheader()
        for jcd in venues:
            for rno in range(1, 13):
                race = find_race(data, jcd, rno)
                if race is None:
                    continue
                ex, tri = _payouts(race)      # 確定結果(2連単勝ち組と払戻)。無ければ未確定→skip
                if ex is None:
                    continue
                races += 1
                boats = extract_boats(race)
                power = predict_power(boats)
                conf, gap = _conf_gap(power)
                if conf < min_conf or gap < min_gap:
                    continue
                gated += 1
                odds_map = fetch_exacta_odds(jcd, rno, hd)
                if not odds_map:
                    continue
                res = highodds_pick(boats, odds_map, odds_min, ev_min, p_floor,
                                    min_conf, min_gap, max_n, focus_set)
                if res["decision"] != "買い":
                    continue
                wc, amt = ex
                for p in res["picks"]:
                    key = (str(hd), str(jcd), str(rno), str(p["combo"]))
                    if key in seen:
                        continue
                    seen.add(key)
                    hit = (p["combo"] == wc)
                    ret = round(stake * amt / 100.0, 1) if hit else 0.0
                    rowd = {"ts": now, "date": hd, "jcd": jcd, "rno": rno, "combo": p["combo"],
                            "P": p["P"], "odds": p["odds"], "market_p": p["market_p"], "EV": p["EV"],
                            "stake": stake, "status": "settled", "payout": (amt if hit else 0),
                            "ret": ret, "hit": int(hit), "star": 0, "women": 0}
                    w.writerow(rowd)
                    today_rows.append(rowd)
                    logged += 1
                time.sleep(0.2)
    with open(LEDGER, newline="", encoding="utf-8") as f:
        allrows = list(_csv.DictReader(f))
    return {"ok": True, "hd": hd, "確定レース": races, "ゲート通過": gated, "今回記録": logged,
            "records": today_rows, "cols": LCOLS, **_ledger_stats(allrows)}


_HIGHODDS_HTML = """<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>高オッズEV 前向き検証</title>
<style>
:root{--bg:#eef1f4;--card:#fff;--ink:#12263a;--sub:#5b6b7d;--line:#dbe2ea;--buy:#1c7a38;--skip:#8a97a5;--accent:#3a5bd0;}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:-apple-system,"Hiragino Kaku Gothic ProN",sans-serif;padding:14px;}
h1{font-size:20px;margin:2px 0 2px}.sub{color:var(--sub);font-size:13px;margin-bottom:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;margin-bottom:12px;box-shadow:0 1px 3px rgba(0,0,0,.04)}
.warn{background:#fff9ec;border:1px solid #f0e0b8;border-radius:10px;padding:10px 12px;font-size:12.5px;color:#7a5b12;margin-bottom:12px}
label{font-size:12px;color:var(--sub);display:block;margin:6px 0 2px}
select,input{padding:8px;border:1px solid var(--line);border-radius:8px;font-size:15px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end}
button{background:var(--accent);color:#fff;border:0;border-radius:8px;padding:10px 16px;font-size:15px;font-weight:700;cursor:pointer}
button.sec{background:#e7edf5;color:var(--ink)}
button.rec{background:var(--buy)}
.verdict{font-size:22px;font-weight:800;margin:6px 0}
.badge{display:inline-block;padding:3px 12px;border-radius:20px;color:#fff;font-size:15px;font-weight:800}
.b-buy{background:var(--buy)}.b-skip{background:var(--skip)}
table{width:100%;border-collapse:collapse;margin-top:8px}th,td{border-bottom:1px solid var(--line);padding:7px 6px;font-size:13px;text-align:right}
th:first-child,td:first-child{text-align:left}
.stat{display:flex;gap:14px;flex-wrap:wrap}.stat div{font-size:13px;color:var(--sub)}.stat b{display:block;font-size:20px;color:var(--ink)}
.roi{color:var(--buy)}.roi.neg{color:#c0392b}
small{color:var(--sub)}
.detail{font-size:12px;color:var(--sub);margin-top:6px}
details summary{cursor:pointer;color:var(--accent);font-size:13px}
</style></head><body>
<h1>&#127937; 高オッズEV 前向き検証</h1>
<div class="sub">信頼できるレースだけ通し（自信度×本命の抜け）、高オッズ×EVプラスの2連単を"紙トレ"で記録→通算回収率で検証する道具。</div>
<div class="warn">&#9888; これは利益を保証しません。控除率25%は不変。買い/見送りを一貫させ、結果を記録して<b>通算回収率</b>が本当にプラスに乗るかを、実弾ゼロで数週間かけて検証するための道具です。オッズは締切直前が最終値。</div>

<div class="card">
  <b>&#9312; レースを選んで判定</b>
  <div class="row" style="margin-top:8px">
    <div><label>競艇場</label><select id="jcd"></select></div>
    <div><label>レース</label><select id="rno"></select></div>
    <div><label>日付</label><input type="date" id="hd"></div>
    <div><label>梅吉★</label><select id="star"><option value="0">-</option><option value="1">★1</option><option value="2">★2</option><option value="3">★3</option></select></div>
    <div><label>女子戦</label><input type="checkbox" id="women" style="width:20px;height:20px;margin-top:8px"></div>
    <div><button onclick="judge(false)">&#9654; 判定する</button></div>
  </div>
  <div class="detail">※ 梅吉★（あなたが umepyon.com を見て入力）と女子戦フラグは、買い目と一緒に台帳に記録され、後で「★別・女子別」の通算回収率で検証できます。</div>
  <details style="margin-top:10px"><summary>詳細設定（しきい値）</summary>
    <div class="row" style="margin-top:8px">
      <div><label>オッズ下限(倍)</label><input type="number" id="odds_min" value="20" style="width:80px"></div>
      <div><label>EV下限</label><input type="number" id="ev_min" value="1.20" step="0.05" style="width:80px"></div>
      <div><label>自信度下限</label><input type="number" id="min_conf" value="0.12" step="0.01" style="width:80px"></div>
      <div><label>本命抜け下限</label><input type="number" id="min_gap" value="0.30" step="0.05" style="width:80px"></div>
      <div><label>最大点数</label><input type="number" id="max_n" value="2" style="width:70px"></div>
      <div><label>1点賭け金(円)</label><input type="number" id="stake" value="100" style="width:90px"></div>
      <div><label>買い目を絞る（カンマ区切り・空=全部）</label><input type="text" id="focus" value="1-4,1-5" style="width:150px"></div>
    </div>
  </details>
</div>

<div class="card" id="resultCard" style="display:none">
  <div id="verdict"></div>
  <div class="detail" id="reason"></div>
  <div id="picks"></div>
  <div style="margin-top:10px" id="recWrap"></div>
</div>

<div class="card">
  <div class="row" style="justify-content:space-between">
    <b>&#9313; 通算成績（紙トレ台帳）</b>
    <div class="row">
      <input type="date" id="settleDate">
      <button class="sec" onclick="settle()">この日を精算</button>
      <button class="sec" onclick="loadLedger()">更新</button>
    </div>
  </div>
  <div class="stat" id="stats" style="margin-top:10px"></div>
  <div id="ledger"></div>
</div>

<script>
const VENUES={1:"桐生",2:"戸田",3:"江戸川",4:"平和島",5:"多摩川",6:"浜名湖",7:"蒲郡",8:"常滑",9:"津",10:"三国",11:"びわこ",12:"住之江",13:"尼崎",14:"鳴門",15:"丸亀",16:"児島",17:"宮島",18:"徳山",19:"下関",20:"若松",21:"芦屋",22:"福岡",23:"唐津",24:"大村"};
const $=id=>document.getElementById(id);
for(const k in VENUES) $("jcd").insertAdjacentHTML("beforeend",`<option value="${k}">${String(k).padStart(2,'0')} ${VENUES[k]}</option>`);
for(let i=1;i<=12;i++) $("rno").insertAdjacentHTML("beforeend",`<option value="${i}">${i}R</option>`);
const jst=new Date(Date.now()+ (new Date().getTimezoneOffset()+540)*60000);
$("hd").value=jst.toISOString().slice(0,10); $("settleDate").value=$("hd").value;
$("jcd").value="22";

function hdc(v){return v.replace(/-/g,'');}
async function judge(log){
  const q=new URLSearchParams({jcd:$("jcd").value,rno:$("rno").value,hd:hdc($("hd").value),
    odds_min:$("odds_min").value,ev_min:$("ev_min").value,min_conf:$("min_conf").value,
    min_gap:$("min_gap").value,max_n:$("max_n").value,stake:$("stake").value,log:log?"true":"false",
    star:$("star").value,women:$("women").checked?"true":"false",focus:$("focus").value});
  $("resultCard").style.display="block";
  $("verdict").innerHTML="判定中…"; $("reason").innerHTML=""; $("picks").innerHTML=""; $("recWrap").innerHTML="";
  try{
    const r=await fetch("/api/highodds?"+q.toString()); const j=await r.json();
    if(!j.ok){$("verdict").innerHTML="取得失敗"; $("reason").innerHTML=j.error||""; return;}
    const buy=j.decision==="買い";
    $("verdict").innerHTML=`<span class="badge ${buy?'b-buy':'b-skip'}">${j.decision}</span> <small>${VENUES[$("jcd").value]} ${$("rno").value}R</small>`;
    $("reason").innerHTML=`理由: ${j.reason}　/　自信度 ${(j.conf*100).toFixed(0)}%　本命の抜け ${(j.gap*100).toFixed(0)}%　/　オッズ:${j.odds_status}`;
    if(j.picks&&j.picks.length){
      let h='<table><tr><th>買い目(2連単)</th><th>AI予測P</th><th>市場</th><th>オッズ</th><th>EV</th><th>賭け金</th></tr>';
      for(const p of j.picks) h+=`<tr><td><b>${p.combo}</b></td><td>${(p.P*100).toFixed(1)}%</td><td>${(p.market_p*100).toFixed(1)}%</td><td>${p.odds}倍</td><td style="color:var(--buy);font-weight:700">${p.EV}</td><td>${$("stake").value}円</td></tr>`;
      $("picks").innerHTML=h+'</table>';
      if(log){$("recWrap").innerHTML=`<b style="color:var(--buy)">&#10003; ${j.logged}件を台帳に記録しました。</b>`; loadLedger();}
      else $("recWrap").innerHTML=`<button class="rec" onclick="judge(true)">&#128221; この買い目を台帳に記録する</button>`;
    }else{ $("picks").innerHTML='<div class="detail">買い目なし（見送り）。</div>'; }
  }catch(e){ $("verdict").innerHTML="通信エラー"; $("reason").innerHTML=String(e); }
}
async function loadLedger(){
  try{
    const j=await (await fetch("/api/highodds/ledger")).json();
    const neg=j.net<0?"neg":"";
    $("stats").innerHTML=`<div>精算済<b>${j.settled}</b></div><div>未精算<b>${j.pending}</b></div><div>的中<b>${j.hits}</b></div>
      <div>投資<b>${(j.staked||0).toLocaleString()}円</b></div><div>払戻<b>${(j.returned||0).toLocaleString()}円</b></div>
      <div>純益<b class="roi ${neg}">${(j.net||0).toLocaleString()}円</b></div><div>回収率<b class="roi ${neg}">${j.roi_pct}%</b></div>`;
    const settled=(j.rows||[]).filter(r=>r.status=="settled");
    function grp(keyfn,lab){const g={};for(const r of settled){const k=keyfn(r);(g[k]=g[k]||{s:0,ret:0,n:0,h:0});g[k].s+=+r.stake;g[k].ret+=+(r.ret||0);g[k].n++;g[k].h+=+(r.hit||0);}return Object.keys(g).sort().map(k=>`${lab(k)} ${g[k].n}件 的中${g[k].h} ROI ${g[k].s?Math.round(g[k].ret/g[k].s*100):0}%`).join('　/　')||'—';}
    const hyp = settled.length? `<div class="detail" style="margin:8px 0;line-height:1.7"><b>&#128300; 仮説チェック（精算済み）</b><br>★別: ${grp(r=>r.star||"0",k=>k=="0"?"★なし":"★"+k)}<br>女子: ${grp(r=>r.women=="1"?"女子戦":"一般",k=>k)}</div>` : '';
    const rows=(j.rows||[]).slice().reverse().slice(0,30);
    let tbl;
    if(rows.length){
      let h='<table><tr><th>日付</th><th>場R</th><th>買い目</th><th>オッズ</th><th>EV</th><th>★</th><th>女</th><th>状態</th><th>払戻</th></tr>';
      for(const r of rows) h+=`<tr><td>${r.date}</td><td>${r.jcd}-${r.rno}</td><td>${r.combo}</td><td>${r.odds}</td><td>${r.EV}</td><td>${r.star&&r.star!="0"?"★"+r.star:""}</td><td>${r.women=="1"?"女":""}</td><td>${r.status=="settled"?(r.hit=="1"?"的中":"外れ"):"未"}</td><td>${r.ret||""}</td></tr>`;
      tbl=h+'</table>';
    }else tbl='<div class="detail">まだ記録がありません。判定→記録で貯まります。</div>';
    $("ledger").innerHTML=hyp+tbl;
  }catch(e){ $("ledger").innerHTML='<div class="detail">台帳取得エラー: '+e+'</div>'; }
}
async function settle(){
  const hd=hdc($("settleDate").value);
  const j=await (await fetch("/api/highodds/settle?hd="+hd)).json();
  if(j.ok) alert(`精算しました（今回${j.settled_now}件）。通算 ROI ${j.roi_pct}%`); else alert(j.error||"精算失敗");
  loadLedger();
}
loadLedger();
</script></body></html>"""


@app.get("/highodds", response_class=HTMLResponse)
def highodds_page():
    return _HIGHODDS_HTML


# ---- フロント（HTMLを埋め込み：別ファイル不要で確実に配信）----
INDEX_HTML = r'''<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>ボートレース 妙味スコア予想（自動更新版）</title>
<style>
  *{box-sizing:border-box;}
  body{font-family:"Hiragino Kaku Gothic ProN","Yu Gothic",Meiryo,Arial,sans-serif;margin:0;background:#0f1720;color:#1a2330;}
  .wrap{max-width:1080px;margin:0 auto;padding:0 16px 60px;}
  header{background:linear-gradient(135deg,#12263a,#1f3d5c);color:#fff;padding:20px 24px;}
  header h1{margin:0 0 4px;font-size:20px;} header p{margin:0;font-size:13px;color:#b9cbe0;}
  .card{background:#fff;border-radius:12px;padding:16px 20px;margin:14px 0;box-shadow:0 4px 18px rgba(0,0,0,.25);}
  .warn{background:#fff8e6;border-left:5px solid #e0a800;font-size:12.5px;line-height:1.6;color:#5a4600;}
  h2{font-size:15px;margin:2px 0 12px;color:#12263a;border-bottom:2px solid #e5ebf1;padding-bottom:6px;}
  table{border-collapse:collapse;width:100%;font-size:13px;} th,td{border:1px solid #dbe2ea;padding:5px 6px;text-align:center;}
  th{background:#eef3f8;font-weight:700;color:#33475b;} td input,td select{width:100%;border:1px solid #cfd8e3;border-radius:5px;padding:5px 4px;font-size:13px;text-align:center;background:#fbfdff;}
  td.frame{font-weight:800;}
  .chip.b1,td.frame.b1{background:#ffffff;color:#222;border:1.5px solid #b7bec6;}
  .chip.b2,td.frame.b2{background:#1a1a1a;color:#fff;}
  .chip.b3,td.frame.b3{background:#e6303a;color:#fff;}
  .chip.b4,td.frame.b4{background:#1f6fd0;color:#fff;}
  .chip.b5,td.frame.b5{background:#f4c430;color:#333;}
  .chip.b6,td.frame.b6{background:#3aa655;color:#fff;}
  .oddscol{background:#fff9ec!important;}
  button{background:#1f6fd0;color:#fff;border:none;border-radius:8px;padding:10px 20px;font-size:14px;font-weight:700;cursor:pointer;}
  button:hover{background:#175bb0;} .btn2{background:#5a6b7d;font-size:13px;padding:8px 14px;}
  .fetchbar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;}
  .fetchbar select,.fetchbar input{padding:7px 8px;border:1px solid #cfd8e3;border-radius:6px;font-size:14px;}
  .status{font-size:12.5px;color:#33475b;background:#eef3f8;padding:6px 12px;border-radius:20px;}
  .status b{color:#12263a;} .live{color:#1c7a38;font-weight:800;} .est{color:#9a6a10;font-weight:800;}
  .controls{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin-top:10px;}
  .dial,.axisbox{font-size:13px;color:#33475b;background:#f4f7fa;padding:8px 12px;border-radius:8px;}
  .conf{font-size:14px;font-weight:800;padding:11px 14px;border-radius:9px;margin:2px 0 12px;}
  .cHi{background:#e3f6e8;color:#166a30;border:2px solid #3aa655;} .cMid{background:#fdf3e0;color:#8a5a00;border:2px solid #e0a800;} .cLow{background:#fdecec;color:#a02525;border:2px solid #e07272;}
  .rrow{display:grid;grid-template-columns:44px 1fr 76px;gap:10px;align-items:center;padding:9px 0;border-bottom:1px solid #eef2f6;}
  .chip{width:30px;height:30px;border-radius:6px;color:#fff;font-weight:800;display:flex;align-items:center;justify-content:center;}
  .barline{display:flex;align-items:center;gap:8px;margin:2px 0;font-size:11.5px;color:#556;} .barlabel{width:92px;text-align:right;color:#667;}
  .bar{height:12px;border-radius:3px;} .bJ{background:#1f6fd0;}.bM{background:#9aa7b4;}.bY{background:#3aa655;}.bYn{background:#e64c4c;}.bP{background:#7a5cd0;}
  .myo{font-size:19px;font-weight:800;text-align:right;}
  .flag{display:inline-block;font-size:11px;font-weight:800;padding:2px 8px;border-radius:20px;}
  .fAxis{background:#e7eefc;color:#1b4a9c;border:1px solid #9cb8e8;}.fHon{background:#e3f6e8;color:#1c7a38;border:1px solid #7fce9a;}.fSpec{background:#fdf3e0;color:#9a6a10;border:1px solid #e6c47a;}.fSkip{background:#f0f3f6;color:#7a8794;border:1px solid #cdd6df;}
  .verdict{font-size:17px;font-weight:800;padding:14px 16px;border-radius:10px;margin-top:6px;background:#e3f6e8;color:#166a30;border:2px solid #3aa655;}
  .roiNote{font-size:12.5px;margin-top:8px;padding:8px 12px;border-radius:8px;background:#f4f7fa;color:#455;line-height:1.6;}
  .expl{font-size:13px;line-height:1.7;color:#37485a;margin-top:10px;} .small{font-size:11.5px;color:#8794a2;}
</style>
</head>
<body>
<header>
  <h1>🚤 妙味スコア予想（自動更新版）</h1>
  <p>場・R・日付を選ぶと出走表と直前情報を自動取得。オッズは締切まで自動更新（取得できない時は推定にフォールバック）</p>
</header>
<div class="wrap">

  <div class="card warn">
    ⚠ 控除率25%は不変で、これは勝ちを保証しません。買い/見送りを一貫させ、結果を記録して<b>通算回収率</b>で検証する道具です。オッズは目安（取得タイミングで変動）。締切直前に最終確認を。
  </div>

  <div class="card">
    <h2>① レースを選んで取得</h2>
    <div class="fetchbar">
      <select id="jcd"></select>
      <select id="rno"></select>
      <input type="date" id="hd">
      <button onclick="fetchRace()">🔄 データ取得</button>
      <label class="status"><input type="checkbox" id="auto" onchange="toggleAuto()"> 自動更新(30秒)</label>
      <span class="status" id="status">未取得</span>
    </div>
    <p class="small">日付は開催日を選択。取得後は各セルを手で微調整もできます。オッズ列に値が入れば「軸→その艇」の実オッズで妙味を計算します。</p>
  </div>

  <div class="card">
    <h2>② 出走データ</h2>
    <table id="inputTable"><thead><tr>
      <th>艇</th><th>進入</th><th>級別</th><th>全国<br>勝率</th><th>当地<br>勝率</th><th>モーター<br>2連率</th><th>展示<br>タイム</th><th>展示<br>ST</th>
      <th class="oddscol">2連単<br>オッズ</th>
    </tr></thead><tbody id="tbody"></tbody></table>
    <div class="controls">
      <button onclick="calc()">▶ 計算する</button>
      <span class="axisbox">👑 1着軸：
        <select id="axisSel" onchange="if(lastData)calc()">
          <option value="auto">自動判定</option>
          <option value="1">1号艇</option><option value="2">2号艇</option><option value="3">3号艇</option>
          <option value="4">4号艇</option><option value="5">5号艇</option><option value="6">6号艇</option>
        </select></span>
      <span class="dial">🎯 カバー範囲：<input type="range" id="width" min="1" max="5" step="1" value="2" oninput="wv.textContent=this.value; if(lastData)calc()"><b id="wv">2</b> 艇</span>
    </div>
  </div>

  <div class="card">
    <h2>④ 資金管理・実戦判定（バックテスト最適ルール）</h2>
    <div class="controls" style="gap:16px;">
      <span class="axisbox">💰 総資金：<input id="bank" type="number" value="30000" style="width:100px;padding:5px;border:1px solid #cfd8e3;border-radius:5px;"> 円</span>
      <span class="axisbox">賭け方：
        <select id="stakeMethod" onchange="if(lastData)calc()" style="padding:5px;border-radius:5px;border:1px solid #cfd8e3;">
          <option value="fixed">固定額</option><option value="pct">資金の割合</option>
        </select>
        <input id="stakeFixed" type="number" value="1000" style="width:75px;padding:5px;border:1px solid #cfd8e3;border-radius:5px;" onchange="if(lastData)calc()"> 円 ／
        <input id="stakePct" type="number" value="1" step="0.5" style="width:50px;padding:5px;border:1px solid #cfd8e3;border-radius:5px;" onchange="if(lastData)calc()"> %
      </span>
      <span class="axisbox">買い条件：1着確率 <input id="buyThr" type="number" value="80" style="width:50px;padding:5px;border:1px solid #cfd8e3;border-radius:5px;" onchange="if(lastData)calc()"> % 以上</span>
      <span class="axisbox">1日の損切り：<input id="stopLoss" type="number" value="10000" style="width:80px;padding:5px;border:1px solid #cfd8e3;border-radius:5px;" onchange="renderSess()"> 円</span>
    </div>
    <div style="margin-top:10px;display:flex;gap:12px;align-items:center;flex-wrap:wrap;">
      <span class="status">現在資金：<b id="curBank">—</b> 円</span>
      <span class="status">本日収支：<b id="sessPnl">±0</b> 円</span>
      <button class="btn2" style="background:#2e7d46;" onclick="logResult(true)">的中(配当入力)</button>
      <button class="btn2" style="background:#a24b4b;" onclick="logResult(false)">外れ</button>
      <button class="btn2" onclick="resetSession()">資金リセット</button>
      <span class="small" id="stopMsg"></span>
    </div>
    <p class="small">資金管理は「勝ち」を作れません（回収率94.5%＝長期は負け）。役割は破産防止・損失速度の抑制・1日の損失上限。的中/外れを押すと現在資金が更新されます（この端末に保存）。</p>
  </div>

  <div class="card" id="resultCard" style="display:none;">
    <h2>③ 判定結果</h2>
    <div id="conf"></div><div id="verdict"></div><div id="roiNote" class="roiNote"></div>
    <div id="rows" style="margin-top:14px;"></div><div class="expl" id="expl"></div>
  </div>
</div>

<script>
const VENUES={1:'桐生',2:'戸田',3:'江戸川',4:'平和島',5:'多摩川',6:'浜名湖',7:'蒲郡',8:'常滑',9:'津',10:'三国',11:'びわこ',12:'住之江',13:'尼崎',14:'鳴門',15:'丸亀',16:'児島',17:'宮島',18:'徳山',19:'下関',20:'若松',21:'芦屋',22:'福岡',23:'唐津',24:'大村'};
const CC=['b1','b2','b3','b4','b5','b6'];
const CLASS_SCORE={'A1':1.0,'A2':0.66,'B1':0.33,'B2':0.0};
const COURSE_BASE={1:0.55,2:0.15,3:0.12,4:0.10,5:0.06,6:0.02};
let lastData=null, autoTimer=null, lastOddsAll=null;

function initSelectors(){
  const j=document.getElementById('jcd');
  for(const[k,v]of Object.entries(VENUES)) j.insertAdjacentHTML('beforeend',`<option value="${k}">${String(k).padStart(2,'0')} ${v}</option>`);
  j.value='19';
  const r=document.getElementById('rno');
  for(let i=1;i<=12;i++) r.insertAdjacentHTML('beforeend',`<option value="${i}">${i}R</option>`);
  r.value='5';
  const d=new Date(); const jst=new Date(d.getTime()+ (d.getTimezoneOffset()+540)*60000);
  document.getElementById('hd').value=jst.toISOString().slice(0,10);
}
function hdCompact(){return document.getElementById('hd').value.replace(/-/g,'');}

function blankRow(c){return{course:c,cls:'B1',nat:'',loc:'',motor:'',ex:'',st:'',odds:''};}
function buildRows(data){const tb=document.getElementById('tbody');tb.innerHTML='';
 for(let i=0;i<6;i++){const d=data[i];const tr=document.createElement('tr');
  tr.innerHTML=`<td class="frame ${CC[i]}">${i+1}</td>
   <td><input type="number" min="1" max="6" value="${d.course}" data-k="course" data-i="${i}"></td>
   <td><select data-k="cls" data-i="${i}">${['A1','A2','B1','B2'].map(c=>`<option ${c===d.cls?'selected':''}>${c}</option>`).join('')}</select></td>
   <td><input type="number" step="0.01" value="${d.nat}" data-k="nat" data-i="${i}"></td>
   <td><input type="number" step="0.01" value="${d.loc}" data-k="loc" data-i="${i}"></td>
   <td><input type="number" step="0.01" value="${d.motor}" data-k="motor" data-i="${i}"></td>
   <td><input type="number" step="0.01" value="${d.ex}" data-k="ex" data-i="${i}"></td>
   <td><input type="number" step="0.01" value="${d.st}" data-k="st" data-i="${i}"></td>
   <td class="oddscol"><input type="number" step="0.1" value="${d.odds}" placeholder="—" data-k="odds" data-i="${i}"></td>`;
  tb.appendChild(tr);}}
function readInputs(){const data=[...Array(6)].map(()=>({}));
 document.querySelectorAll('#tbody [data-k]').forEach(el=>{const i=+el.dataset.i,k=el.dataset.k;
  if(k==='cls')data[i][k]=el.value;else if(k==='odds')data[i][k]=el.value===''?null:parseFloat(el.value);
  else data[i][k]=parseFloat(el.value);});return data;}

async function fetchRace(){
  const jcd=document.getElementById('jcd').value, rno=document.getElementById('rno').value, hd=hdCompact();
  const st=document.getElementById('status'); st.innerHTML='取得中…';
  try{
    const res=await fetch(`/api/race?jcd=${jcd}&rno=${rno}&hd=${hd}`);
    const j=await res.json();
    if(!j.ok){st.innerHTML='⚠ '+ (j.error||'取得失敗'); return;}
    lastOddsAll=j.odds_all||null;
    buildRows(j.boats.map(b=>({course:b.course, cls:b.cls||'B1',
      nat:b.nat??'', loc:b.loc??'', motor:b.motor??'', ex:b.ex??'', st:b.st??'', odds:b.odds??''})));
    const cls = j.odds_status.startsWith('ライブ')?'live':'est';
    st.innerHTML=`<b>${VENUES[jcd]} ${rno}R</b> 更新 ${j.updated_at} ／ オッズ:<span class="${cls}">${j.odds_status}</span>`;
    calc();
  }catch(e){ st.innerHTML='⚠ 通信エラー: '+e; }
}
function toggleAuto(){
  if(document.getElementById('auto').checked){ fetchRace(); autoTimer=setInterval(fetchRace,30000); }
  else { clearInterval(autoTimer); autoTimer=null; }
}

function norm(a,inv){const v=a.filter(x=>x!=null&&!isNaN(x));const mn=Math.min(...v),mx=Math.max(...v);
 if(!v.length||mx===mn)return a.map(()=>0.5);return a.map(x=>(x==null||isNaN(x))?0.5:(inv?(mx-x)/(mx-mn):(x-mn)/(mx-mn)));}

function calc(){
 const data=readInputs();lastData=data;
 const motorN=norm(data.map(d=>d.motor)),stN=norm(data.map(d=>d.st),true),exN=norm(data.map(d=>d.ex),true),
       locN=norm(data.map(d=>d.loc)),natN=norm(data.map(d=>d.nat));
 const clsN=data.map(d=>CLASS_SCORE[d.cls]??0.33),inner=data.map(d=>(6-d.course)/5);
 // ===== 学習済みモデル（過去約4530レースで較正した1着確率）=====
 // 特徴順: [course_base, class, nat, loc, motor, st, ex]
 const L_BETA=[0.6958,0.1224,0.728,0.0152,0.1583,-0.0137,-0.421];
 const L_MU=[0.1668,0.5436,5.2401,4.6892,32.7627,0.088,6.826];
 const L_SD=[0.1764,0.3059,1.3348,2.1123,11.0123,0.1053,0.1136];
 const scores=data.map(d=>{
   const f=[COURSE_BASE[d.course]??0.05, CLASS_SCORE[d.cls]??0.33, d.nat, d.loc, d.motor, d.st, d.ex];
   let s=0; for(let k=0;k<7;k++){const z=(f[k]-L_MU[k])/L_SD[k]; if(!isNaN(z)) s+=L_BETA[k]*z;} return s;
 });
 const _mx=Math.max(...scores),_e=scores.map(s=>Math.exp(s-_mx)),_sm=_e.reduce((a,b)=>a+b,0)||1;
 const power=_e.map(e=>e/_sm);   // 1着力 ＝ 学習済み1着確率（合計1）
 const pRank=[...power.keys()].sort((a,b)=>power[b]-power[a]);
 const sel=document.getElementById('axisSel').value;
 let axisIdx=(sel==='auto')?pRank[0]:(+sel-1);
 const relGap=(power[pRank[0]]-power[pRank[1]])/power[pRank[0]];
 const axisFrame=axisIdx+1;
 // 選択中の軸に対応する実オッズを全30通り(lastOddsAll)から都度引く（軸を変えると追従）
 const liveOdds=data.map((d,i)=>{
   if(i===axisIdx) return null;
   if(lastOddsAll){const v=lastOddsAll[`${axisFrame}-${i+1}`]; if(v!=null) return v;}
   return d.odds;
 });
 const impl=liveOdds.map(v=>v!=null?1/v:null),implN=norm(impl,false);
 const res=data.map((d,i)=>{const J=0.40*motorN[i]+0.25*stN[i]+0.20*exN[i]+0.15*locN[i];
   const oi=liveOdds[i];
   const M=oi!=null?implN[i]:0.45*clsN[i]+0.35*natN[i]+0.20*inner[i];
   return{i,frame:i+1,course:d.course,power:power[i],J,M,Y:J-M,byOdds:oi!=null,odds:oi};});
 const axis=res[axisIdx];
 const width=parseInt(document.getElementById('width').value);
 const cand=res.filter(r=>r.i!==axis.i).sort((a,b)=>b.Y-a.Y);
 const buys=cand.slice(0,width);const HON=0.15;
 // ---- 期待値(EV)判定：ライブオッズがある時だけ計算 ----
 const psum=power.reduce((a,b)=>a+b,0);
 const p1=power.map(x=>x/psum);                       // 各艇の1着確率(暫定)
 const others=[...Array(6).keys()].filter(i=>i!==axisIdx);
 const osum=others.reduce((s,i)=>s+power[i],0)||1;
 let evList=[];
 for(const i of others){
   const o=liveOdds[i]; if(o==null) continue;
   const p=p1[axisIdx]*(power[i]/osum);               // P(軸=1着 かつ i=2着)
   evList.push({frame:i+1, p, o, ev:p*o-1});
 }
 evList.sort((a,b)=>b.ev-a.ev);
 const evBuys=evList.filter(e=>e.ev>0);
 const confEl=document.getElementById('conf');let cCls;const autoTop=res[pRank[0]],second=res[pRank[1]];
 const headProb=power[pRank[0]]*100;  // 学習モデルの頭の1着確率
 if(headProb>=70){cCls='cHi';confEl.innerHTML=`1着信頼度：<b>高</b>（${autoTop.frame}号艇の1着確率 <b>${headProb.toFixed(0)}%</b>＝学習モデルで堅い）`;}
 else if(headProb>=60){cCls='cMid';confEl.innerHTML=`1着信頼度：<b>中</b>（${autoTop.frame}号艇の1着確率 <b>${headProb.toFixed(0)}%</b>）`;}
 else{cCls='cLow';confEl.innerHTML=`1着信頼度：<b>低 ⚠ 見送り推奨</b>（${autoTop.frame}号艇でも1着確率 <b>${headProb.toFixed(0)}%</b>＝学習モデルの推奨しきい値60%未満）`;}
 if(sel!=='auto'&&axisIdx!==pRank[0])confEl.innerHTML+=`　／ 自動推奨頭は${autoTop.frame}号艇（手動で${axis.frame}号艇指定中）`;
 confEl.className='conf '+cCls;
 const order=[axis,...cand];const rowsEl=document.getElementById('rows');rowsEl.innerHTML='';
 const maxAbs=Math.max(0.5,...res.map(r=>Math.abs(r.Y)));const maxP=Math.max(...power);
 order.forEach(r=>{const isAxis=r.i===axis.i,picked=buys.includes(r);let tag;
  if(isAxis)tag=`<span class="flag fAxis">1着 軸</span>`;
  else if(picked&&r.Y>=HON)tag=`<span class="flag fHon">◎本命妙味</span>`;
  else if(picked)tag=`<span class="flag fSpec">○投機カバー</span>`;else tag=`<span class="flag fSkip">見送り</span>`;
  const yPct=Math.round(Math.abs(r.Y)/maxAbs*100);
  const inner_html=isAxis
   ?`<div class="barline"><span class="barlabel">1着力</span><div class="bar bP" style="width:${Math.round(r.power/maxP*100)}%"></div><span>${(r.power/maxP*100).toFixed(0)}</span></div>`
   :`<div class="barline"><span class="barlabel">実力</span><div class="bar bJ" style="width:${Math.round(r.J*100)}%"></div><span>${(r.J*100).toFixed(0)}</span></div>
     <div class="barline"><span class="barlabel">市場評価</span><div class="bar bM" style="width:${Math.round(r.M*100)}%"></div><span>${(r.M*100).toFixed(0)}</span></div>
     <div class="barline"><span class="barlabel">妙味</span><div class="bar ${r.Y>=0?'bY':'bYn'}" style="width:${yPct}%"></div><span>${r.Y>=0?'+':''}${(r.Y*100).toFixed(0)}</span></div>`;
  rowsEl.insertAdjacentHTML('beforeend',`<div class="rrow"><div class="chip ${CC[r.i]}">${r.frame}</div>
    <div><div style="margin-bottom:3px;">${tag} <span class="small">${isAxis?'頭(1着)':'2着候補'}${r.byOdds?' ・実オッズ':''}</span></div>${inner_html}</div>
    <div class="myo" style="color:${isAxis?'#5a3fb0':(r.Y>=0?'#1c7a38':'#c0392b')}">${isAxis?(r.power/maxP*100).toFixed(0):(r.Y>=0?'+':'')+(r.Y*100).toFixed(0)}</div></div>`);});
 const legs=buys.map(b=>b.frame).join('・');const combos=buys.length*4,cost=combos*100;
 // ---- 期待値(EV)判定の表示 ----
 let evHtml='';
 if(evList.length){
   const lines=evList.map(e=>`<div style="font-size:12px;padding:1px 0;">${axisFrame}-${e.frame}：オッズ${e.o.toFixed(1)} × 推定${(e.p*100).toFixed(1)}% → EV <b style="color:${e.ev>=0?'#1c7a38':'#c0392b'}">${e.ev>=0?'+':''}${(e.ev*100).toFixed(0)}%</b></div>`).join('');
   const highOdds=evBuys.filter(e=>e.o>=15).length;
   const rec=evBuys.length
     ? `EV試算プラス：${evBuys.map(e=>axisFrame+'-'+e.frame).join('、')}`+(highOdds?`　⚠ <b style="color:#a02525;">高オッズ艇が含まれます＝モデルが穴を過大評価している可能性大。鵜呑み禁物。</b>`:'')
     : `EV試算プラスの買い目なし。`;
   evHtml=`<div style="background:#eef7ff;border:1px solid #b8d4ef;border-radius:8px;padding:10px;margin-bottom:10px;">
     <div style="font-weight:800;color:#12263a;margin-bottom:4px;">📊 期待値(EV)の試算 ＜実験中・未較正＞</div>
     ${lines}<div style="margin-top:5px;font-size:12.5px;">${rec}</div>
     <div style="font-size:11px;color:#a02525;margin-top:4px;">⚠ 確率は未較正の暫定モデル。EVプラスが高オッズ艇に偏るのは「穴の過大評価」の典型で、これは買い推奨ではありません。数百件記録して較正するまでは<b>参考値</b>として見てください。</div></div>`;
 } else {
   evHtml=`<div style="font-size:12px;color:#9a6a10;background:#fdf3e0;border-radius:8px;padding:8px 10px;margin-bottom:10px;">📊 EV試算：ライブオッズ未取得のため計算不可（下は推定妙味による目安）。</div>`;
 }
 // ---- 実戦判定（バックテスト最適ルール：1着確率≥しきい値 → 2連単1点[1着力1位→2位]、賭け金=資金管理）----
 const buyThr=nz('buyThr',80), stake=calcStake();
 const p1st=res[pRank[0]].frame, p2nd=res[pRank[1]].frame;
 let actionHtml;
 if(headProb>=buyThr){
   actionHtml=`<div class="verdict" style="margin-bottom:10px;">✅ 【買い】2連単 <span style="font-size:26px;">${p1st}-${p2nd}</span> を1点／賭け金 <b>¥${stake.toLocaleString()}</b><br><span style="font-size:12px;font-weight:600;">1着確率 ${headProb.toFixed(0)}% ≥ ${buyThr}%（最適ルールの買い条件クリア。買い目＝1着力1位→2位）</span></div>`;
 } else {
   actionHtml=`<div class="verdict" style="margin-bottom:10px;background:#fdecec;color:#a02525;border-color:#e07272;">🚫 【見送り】1着確率 ${headProb.toFixed(0)}% ＜ ${buyThr}%（買い条件を満たさない＝賭けない）</div>`;
 }
 document.getElementById('verdict').innerHTML=`${actionHtml}${evHtml}<div style="opacity:.75;font-size:14px;">【参考】妙味フォーメーション：${axis.frame} → ${legs} → 全（${combos}点${cost.toLocaleString()}円）</div>`;
 const spec=buys.filter(b=>b.Y<HON).length;const roi=document.getElementById('roiNote');
 if(cCls==='cLow')roi.innerHTML=`⚠ <b>1着信頼度が低いレース。</b>頭自体が飛ぶ危険が高いので、買う前に「勝負するか見送るか」を先に判断してください。`;
 else if(spec>0)roi.innerHTML=`⚖️ 網に<b>「○投機カバー」が${spec}艇</b>（根拠薄・オッズ頼み）。的中率は上がるが回収率は75%側へ。`;
 else roi.innerHTML=`✅ 買い目は全て<b>「◎本命妙味」（裏付けあり）</b>。一番濃い狙い方です。`;
 document.getElementById('expl').innerHTML=`1着力順：${pRank.map(i=>res[i].frame+'号艇').join(' > ')}。頭＝${axis.frame}号艇、2着に ${legs} を流します。<br><span class="small">結果は記録シートへ。当たり外れ両方を残して通算回収率で検証を。</span>`;
 document.getElementById('resultCard').style.display='block';
}
// ===== 資金管理 =====
function nz(id,d){const v=parseFloat(document.getElementById(id).value);return isNaN(v)?d:v;}
function calcStake(){
  const bank=nz('bank',30000);
  if(document.getElementById('stakeMethod').value==='pct'){
    return Math.max(100, Math.round(bank*nz('stakePct',1)/100/100)*100);
  }
  return Math.max(100, Math.round(nz('stakeFixed',1000)/100)*100);
}
function loadSess(){
  let s={start:nz('bank',30000),cur:nz('bank',30000)};
  try{const j=localStorage.getItem('brSess'); if(j) s=JSON.parse(j);}catch(e){}
  return s;
}
function saveSess(s){try{localStorage.setItem('brSess',JSON.stringify(s));}catch(e){}}
function renderSess(){
  const s=loadSess();
  document.getElementById('curBank').textContent=s.cur.toLocaleString();
  const pnl=s.cur-s.start;
  document.getElementById('sessPnl').textContent=(pnl>=0?'+':'')+pnl.toLocaleString();
  const stop=nz('stopLoss',10000), msg=document.getElementById('stopMsg');
  if(pnl<=-stop){ msg.innerHTML='🛑 <b style="color:#a02525;">損切りライン到達。今日はやめましょう。</b>'; }
  else { msg.innerHTML=`損切りまであと ${(stop+pnl).toLocaleString()} 円`; }
}
function logResult(hit){
  const s=loadSess(), stake=calcStake();
  if(hit){ const pay=parseFloat(prompt('受け取った配当（円）を入力：','')); if(isNaN(pay))return; s.cur+=(pay-stake); }
  else { s.cur-=stake; }
  saveSess(s); renderSess();
}
function resetSession(){ const s={start:nz('bank',30000),cur:nz('bank',30000)}; saveSess(s); renderSess(); }
initSelectors();
buildRows([1,2,3,4,5,6].map(blankRow));
renderSess();
</script>
</body>
</html>
'''

@app.get("/")
def index():
    # トップ=今日の高オッズEV買い目（自動一覧）。手動1レース判定は /highodds、妙味は /myoumi。
    return today_page()


@app.get("/myoumi")
def myoumi_page():
    return HTMLResponse(INDEX_HTML)


# ================= 両モデル ダッシュボード（GitHubの台帳をサーバー側取得）=================
GH_RAW = "https://raw.githubusercontent.com/fujita-maker/boat-race-ai/main/data/"
_VEN = {1:"桐生",2:"戸田",3:"江戸川",4:"平和島",5:"多摩川",6:"浜名湖",7:"蒲郡",8:"常滑",9:"津",
        10:"三国",11:"びわこ",12:"住之江",13:"尼崎",14:"鳴門",15:"丸亀",16:"児島",17:"宮島",
        18:"徳山",19:"下関",20:"若松",21:"芦屋",22:"福岡",23:"唐津",24:"大村"}


def _gh_ledger(name):
    try:
        r = requests.get(GH_RAW + name + "?t=" + str(int(time.time())), headers=UA, timeout=15)
        if r.status_code != 200:
            return None
        return list(_csv.DictReader(r.text.splitlines()))
    except Exception:
        return None


def _gh_json(name):
    try:
        r = requests.get(GH_RAW + name + "?t=" + str(int(time.time())), headers=UA, timeout=15)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:
        return None


# =====================================================================
# v65 (2026-09-07): 進入（スタート展示のコース）を扱う仕組み
#   背景: 3連単モデルの最大特徴量は「コース」(_CBASE)。進入が枠なりでないレースでは
#   前提そのものが変わるため、進入を見ないで判定すると別のレースを予想しているのと同じ。
#   過去249日(2026-01-01〜09-06・38,534R)の実測:
#     ・本番が枠なりでないレース = 19.3%（場によって1.4%〜27.9%）
#     ・展示進入と本番進入が全艇一致 = 87.8%（展示が枠なり→本番も枠なり 92.4%）
#   dec40混戦の買い(170日・2,052件)を進入で層別すると:
#     ・本番が枠なり     ROI 100.3%(1,637件)
#     ・本番が進入崩れ   ROI  70.2%(  415件)  ← 構造的に負ける
#   ただし「朝の段階で前づけ率から荒れそうなレースを外す」は回収率が改善しない(検証済)。
#   効くのは展示進入を見てからの足切りだけ。→ dec40_lane（下記）。
# =====================================================================
_MZ_CACHE = {"t": 0.0, "d": None}

# 前づけ率マスタの内蔵コピー(gzip+base64)。2026-01-01〜09-06 の249日・1,630選手から作成。
# data/maezuke_master.json がリポジトリに無くても動くようにするための同梱データ。
# リポジトリに data/maezuke_master.json を置けばそちらが優先される(月次Actionで更新できる)。
_MZ_EMBED = (
    "H4sIADh6nmoC/2V9y8o2yXHmrYhvNYZXojIzIg+98I0II6SRsBvJLZBktBBeqH1kbOyVF54B441hmAFZ2Bgf7+anJfsunFkR8US8UdCLr+Ovys"
    "pDnCOefH/28Z3f+/wHP/n47KNetX/9Wl+/xsfr46eff/HdH/4U1LL/+8Y38ETfT/z2D374nW//4Fuff/Hjz7/7vW/96Ns/+d7HZ9c3Lq6vjx//"
    "zo8+/+L73/r+x2e0Ka+P3/38i/3A//zejz8+q/t/z58/2n//7KNymx+ffXM/1MurVP6t10edQ0il1lcpfZPaVekm0aQXrZvCpO/th65xk8Z1k2"
    "odL25CqTeF19ojVSGxvNcaSLMIidqLzwxaueJDTUhDSGW9xnVTuMs055nBEpIuhuZezBDSkik0fvVyU3rRadJ+Twa3SRHbisuQ0fd8X3Ueyt77"
    "8NASkk2qv9Y9eC26llpsW2qpPs9CN0m386K9L1VJ+j3aL5Z7gbXpB9trsRCaPrNnXu+9q6SvzfJq8hDrDGZ/7f0Qkj5U97aQfI5l5jzGnqeQOu"
    "thbUoXijJC3w81eWjoinkPVWR906a596U1Ien6VrXzq9PmQLZVc+lQrCdal66v7alfsr6lI9W9CTLQkhnsb+yx7yW369KH9tTbEJJOis85XEJq"
    "fn5tCklH35SuD7Ev5tLR7WSGnUwrOlTdT9UmJGOhatvXynIuJiFVnXzZY5GM1cK0jKTTGnuTmYSkY1Xb9ka66L0NTQYneaY4gza+fFZVSdU5lO"
    "VF1il0fk1ZM7tAsMxJGeZqPoNefE5VKDJ2u7njPuU2wtmItLVRwY5D3gNXEbbYlMI8oqwkndTWcEWYvU0V+MmvJQ+tgrXoyazACrItdJXAMF1I"
    "UUbuochkGSJCpfp2ioojPfdyT6oKaYGN5dipqgrYMyB5pum2jE1q8jkT9715S6ZpfHA4T8duHI5hCkn1YIGwkXELN7xIxUVSVA6Rn0O5ZCzSL7"
    "b16voQZw4iMi3bVXDJjEEdporJOOjselPS9P2UebLt1MTRGFNtPTjloW7cSaaFqI/MVAQ+Kya4NIpzlc5qyFh9+CkPnfsRSVELZOZg7e27ipAG"
    "NkYtBKmZFL0nJFOF56BZXjRVODqOwhTfPGpHSMuGJxzFUmm+YMtYlVo52yU7wabUWjFNxKbCmO2kWe1U2U+tKZTpO1+LkFbQYPJeIbensh4uPS"
    "hIfcpGJ9tULjr8cSHkgNik4j6g+zS46uQLm5Lmappg2XZxnc5colRYRWVbyFeX9Zhc3LzcheTOQGehBAWpEzWxOG6MsCmrWPCxelWGogZNLgqS"
    "TVDKMlPMaooLNtTk5HxN9sDU8Wim2NnM9W3z5D2Vpro2qeuLuuvc8TlTyIc0ZFIqYHt7MXPVyOBHVmmq9x7IFLoLfSF9qruZF5vO3Vl0yt6Ze3"
    "BLjr63sGTlRlP2h/9FG7JKHB3fQ3Qfq7dVOpuGZJO44xCJSDAkrry6vrfgvYp7wPN6HIyZklvXyjxVUM+KVbZmCwwk22mi20zz8RxZY7IJ862K"
    "ZFLrCvspUzCrdBhI5rl6kJD7vQ4Hc5hB7eaguNXtb75xF1IPbu89rW6269YLMhb80MN8Smp+zMIf3UT+KAZiIXHQFTLVEvhDZ19GEFMlTTj2ev"
    "bdtMDNyPdO9HqFSEKeqiaV2wzJTFVV0O0O6EOqdo4ut6FWUNwyBzO02xQuEoq76LyE8gg3ehtBzcnGm6o4x6P7Zxb0rEaUYTdVgXhqkxiuL+lQ"
    "I3FWh1cGi9Y5K52uiqGcyEUEp5uZXWS83U1XWNjQzcryMLe69ytoHfmcGV5Xe73X7Ox3M8ZH1zclURAKIZlYHtkVQ9Xnw0fvJpd7eBGKbhLXIf"
    "N9xrPRoSw0qya9XQWzHrMhQUE3Kay+M/AETc91SGE3d6qvFQTz3q1xlTAHFlILzLeERBhrTKHMpA1HubIqGuXBVsPcTOfHAUmt5mwMGOfmw3PW"
    "mcMk9Q41Ze4mqYVMzwyT1LBCk9TDD7JbQ8WynN0SB3zU6vxQ9Cn9Yu+vKaObDN6ByRCSDjWwwjayiRsUohcxlyPaa1EWA0JYMXcyIzfNpxtqsG"
    "8LY2NF11amZeH0IFOIA7IK7TfMsJ8NFI4fJr8NYj/MQPeONcK5JXMShlnMCbdoRL9V1PkwK8q+zcMUDQ5xcA7Eh2UxSsPkoydLSnIPa8jWmADP"
    "gYmagTxpDHEcBgwknM9hFnI7CTJzi9C2sRcvbJhgdqzO5PLwqKjRsdw1XPpQd2GS9ZrT7OZlXg+9NoPwThLKw6udZlSPY1Z1qJHd+2ny7OZ/Xg"
    "/dOmF6D9deQgopEuHaCYFGiDYh0BCvqbbxpOLEVk0TuGPFRZZmdfssJm6aCB4Pq+p7I5yVPjVDTCNDtRIUt2xNcwnXzbKMBcNZm42yHp2woN2M"
    "1TSPvEDLTItUwdcTZhZaepqEn4PWTaaQKtIVmjivqb7gNDltJt9TUyStdOX0aS65C81k9530NZPuwx46TbPOA+HZtCj4TvTJnEwHVHDt5BhmyS"
    "aYNT5jiY2bPab6ZPfMJ6/QmRM+OXzB2Wfwf5XkTrnKhAXL4ZiHL3opRYOsc6Y6BdM5yMbNQdm8TFNDAy7CNPd+h/5iEiZUDiY+w5xEqU4Lp28Z"
    "kRmYO+AadE4/5a4PLQ8idafMAfd0xFyBq1QiVszrKYndWxTGhiKCazhNEy0f3NWeTn0hSwleWFfIoLFQKKuYBYcf4cR6OvzrGikduExb9WVO2L"
    "osAJ54yjySAj5exfPxqsCWKbCTdJUVLvM1ziaTvjgfJFVg2+ubRQjxTJU0wxRkcHPkC85mwYkAYy/TVg27YMrKE1FLtVXzlM+KeTXW0TmHf6u5"
    "Eyt8teCPdEudLtNWd75ClmPaakFZLNNW+0WSiVr+4DiCRYd6pDCWuiN0ZIKUZF7FBBchHzf8gyvwqLzIYfIiFIsfLv+CptsflJlyS9naZTFHU9"
    "O83rITOnTI0CnzmeI7GUglmeJbA/wIFwk+30LMsSyRsjrlk+/sBsHe68EQ63vjscemMHszrb2g5ggMaXquDTCk6bnaIBPmbt0iLlw0Rp4pshgd"
    "EmeRkJcFFqoqMCbLPLAj0CqXKLScVetTHdOyh6InI0cIr6xblL9mEDnxBtaKMZtsoClNVLzWaoGvZGdW3CwZ3dTo/ZSSxkPNrGywl0Vj8FbpMj"
    "1qRZtNqUhvChttUnu3L5tCKOiJ4GxSf0/Qbcpw7VSUtJJxpst0ZvOniquiWw1siuX8LcjfpJZU2CZRyoBvEmOLhZM3qSeG3KQRSENIK+VO6bLc"
    "Cmz4JlUUSGw9tSU3gqzgKzGIfNHczMmvLh9EsnZo7nKTAmM12Zp2pTLYJpWUpNukwEZ6hqamw7SQqSF1DjfJKqALMzXNjYQ0Xaa6kenapOJ+St"
    "Gnaip2bFJL9mqTyHMuuqmUyzKbFKLs26JskqX0j9TJ8FErN3mKPUhcss8cKlhNSU9WQhFGA8JNYdcOXb83PMPCStIjO0V6liNDxqhKDoku09RI"
    "wm9ScSnX9yxhZEXeTdE8ydE9evg9uMmko3Mq3mxSD1wjy+khI6xzN+V9ayh9cbnnRcLf5tvuTV4y0eGldX0kxzSbFESAZNeh8heYdHT3PnXs8e"
    "A+hNO+mBnCnCaLgcq3iGmTdPvuYq2SKOyCTMuc4hMs61A9ZHFlojNWo+W9kCKb8t7K/tMmhYSmionpd2TbNimk6XTXzU9GyWyTonqVfTCVT2H4"
    "ZTUL2YWCqN6ksliq/FSOhj6UE/ibRMk0ETpLXMLLFbwXe3G6YhNxLmYGThVSTqKYGbifkrHgOht/FPOci7V6bFJzW6EjZe9ikzpIS8cemdcLHO"
    "7pkzL2t4CMihmBoz5YVlNDjuIOozYp9gU0IYUgm2U5ZhfMd9mUmTLlm7SyFS0tflBm2lpKmW1STmlukjtxU0aPiQVdjiUW4Hdt0kqVEyrkacgl"
    "qzF9f1f/ZCjT9/d5yRRM3yNVs0mc8h2b1IM7KGdojvnRvzo8x8hbhld9X5Cj26TqGW5lXKZUsN0kznzkqX+bKMc6r5JWYAfZhx4iPpKJdi9t6D"
    "y7d4moAimdUrFjk7pLgI4U080yc6scshUDNmk9xBcpiYlZQW8PM+NlBK9YZU4199lQ0qFy1xmhwUv7wjYhFrD0meD7VZnBvLLeLmhVWdAD0Xsn"
    "JbVQV5AvmipHfWWTekpdbFIIUHSzVJeXw6Si3svyzOeQySPl4UJhunzAdy6Lk7dRVnA29ehNbyNQ3CTNpB3dOu7l1OuhD+sVihsyFtro3JOosT"
    "PLXqQU027Sw8dC/50LRb1Ct4BwaUVjg8UeVE11I5lNNXjwotlqadlLrSV0c+gczF3v1tyzSXEHLyFNbzokfXGF4WXyNfQHyJGhVRCFn03SlqOL"
    "sB50D8KsVXPOB/mLMxXvNmll41fhrw+J7zeleM5BpA69iUhDkHcnwhjVFrNZss2tP6ZlCn3CvldV6PU4oEpZSEwoi8RsjCjJSsHK6C4j9WLyVA"
    "l+cpeJQ5lD8NFWifL5Jo0Hk6LBo+Mpc95deCrXEKnJpLiljotNorfCCaFp0/21yiPHnZVnjpGq6fep3UVU+0Nn1TfnXQ7LNP5JrapM9CABumZT"
    "+S7QpvEnIlFrHD3SK+qposw1ISUxCS2eXx0l2/86aqoxbVJ0HGR4NHE5/weVP/WDqYJE6Ga9zbi+NsPGyFOoUyOZUIMyF62J/taT3WIljdQluk"
    "kzdfQR2mBd75gqP4tRMV017zrSLhU6BmmXbqFqhXZfZgrrclWh+7JCoVIPfk2PVJU9VuhAvR9C262fVlN9X04/zhCKVhGOp96U1LLHiLZbt4Ro"
    "u53wGNuV+0momdb28BzNuSedLHvcTG0j9U7o1703WV/MFehNmqmdm9DVe3hG/OSGKh3bqmtLKe1N0q6uowvFbW2VU+8QtZo6QzZlhbnLRFVDbz"
    "fC1FwzFT0sGblJsaVEX8ydPJvUs5FrzasZXSkrx0NoPz5NLSyUmtKMmxRaN+09SlWJTeKsMxvFblyZO43UCLJJocFOP7hCJVmmpR538ai6cQnd"
    "bfqUO5Z6hOy9FJJsaKaR3Y+wrugykZ5sSKcgX9hMI7uxbCj5LfOT0U59LKMEgdZPXW6OlG2ASu5mFpqpZDR8blLI/FQdvud0TesjlaU3aaY29k"
    "1aKU9L1tR9++/inbVRUkGD0Od9Z8CU1FLhcZMesW8buXd4kwI8QqUHyrtiJ8xfd6vWzF9H3ZvQWn6GVylApdEZfD6nOilVDAk96acXWh8aD9ad"
    "IcchEVeD1kfk1JCNcRFeoUCj7LXCtC59ilIP6ybxY/Jw6xEnNVX85U56yarXTDUGouvKXOL98/CY6KopAU7w6sFwdIUNvHR0TubPO/GriTUBZ1"
    "N99JkajzYpFL3ELyDz813boKv/LjDJi2oxbn0qsk6wGFDNVDh7z/Rortqk4V7wpU9NR+SInQREAJ4BIUnTzX+gkKSR9BzVmpMaBEsDz4cq5biZ"
    "aojylBKylE1JM6fg6Wl8gFw4/C3cRmZ8rMGAgGUAUmmTWgjM5IONchYK+Ab3KQzfcO+oKHBCr1jxOcwccVMsA4iDSWa1vNwCYARXsCnKAL4R1L"
    "KyAVbCdQbAEh42kHWFFzAgjZzNB6LCRZ9oPUTFckce0BPH8rM+VR+nzz1Vgzdp5HQL4BkdNsPxGQg4yAzXRNaJYiyhZ9Z9ElJAAIpjwWknFHEZ"
    "e9NDJlu2xsxWB3v3kYMn6jPlvaivh2SOK1WpiUbudNikIGKqHkaucBJAI+7HAzRy6xUljRC764szRBw6r+UlVZnDDEeonDVDP5AqRbNGnlAis0"
    "bDd3SG7Lbu1gyZAd0IWChkqYFSAVhis+Qja0xme061Rcw+LU4ZW1LTU+5qs6xnBSFQTba8liMxv0Fgbm64x+Yr6HOZAV855c7XI+AGTGZCDBnY"
    "v2Kb7MgZJBk4lIhlq4CcYQv9AJxhhEZcPIci5QlGesma7TYpAErF0WaLXdCHSIbBKSe8Fk+bY4WYdKyOoF/nqVYHmB8CAmcrUh3IAhccMdeSwH"
    "KbVLOlAHDH89NsRgfwnk3i5FOzpamO8hBF5ICfMNRMLbGbtB6H1a4crXGLbRSywmYeNHw9DnmqqUN5E9uUzXu0A21Sz6VnRuLKuoXJQEcnN6cs"
    "2wLuSfQCh9jJGBRlZhNvIIwGKrxMj/IjU8+JbaYQxuqpwr4Iqm8TVgI8E7BJLkdcUizKZlvgczG3x1KYc+UW8CVXaIAveRqY33JZ8iJwCnB42O"
    "DbFxweAznJueuLLeePAXOqCLm4c84kAfl0Iif74njOK3ay6iRWDjQYFgd1UjaL0zvGAhwWxp+R4bIGGmJYHAtZeXCurwIg5dUlR0hht+aVOouI"
    "AxLDeHS23LUBPJQbUJ49x/zASLkHx/ORtwFsyjP3gE0RtmE97CBb+BOYe5FfV6CLXj07gwzrgiRDN2OCRr1NKrkNoKOujDQlUFmA8W3SSE3fmx"
    "SjvvvIupmF24uUScAuIKoABMtrQIBghUmU3ExNAFc1w/lTr49Mc6+UMCiblEE2m9Szd9EDNlN0G8BVgIwS0FX35JVUc3dHNx0McAkBhFUMrbtJ"
    "zzmYyq2KbtqU0D2qy3mDPwuJvIWgK6W8w6sIaC4wIMBcQGJsUuh0ZyVxmIFsDMW8oT71yBt29sK8yEDnkoDwBGTY8H1B808TpBF1VA8MYUP9Te"
    "fqe+u9uZOAA0PDDmBgx7Qr15ou3YpTGr8A+UIL4yZxVn+991z96X29d0NuZ74m172PDIPYJM6nbh3liEv7GLnDoA/PD146trtAqhgATBvImgOY"
    "tk9PmWXWHHD2oCCnLG4+Jw6H3EV5xt5tHWrmlFGf68FAy2NXVU3Lq6t6MCveUaKvxXS47Mt6lOX6CulwPZk1ctw9rqi/SEgxyTeF1HIfIrBxRw"
    "31LiROvfab1HNeFhA6T6eMa2VPGrA6RhwHWN1dNZexonMtVs4xdHATgKHbMdTS9wKsWpdYAj5KrMmoVz6xUR8l/wE3mTTYG5WTSABAtzmr6tjD"
    "FyMadKBp3rDzmwThEvUM3N19VYqSSthP+Zy5yHeCXPaztVw6GOojlwuWfjTOVZXRQveHDjVyB8BoM+niYQrb8BM06MrV1kFhUl1JQQ/pJlB/7+"
    "wboW4g9S7A93AvxI7dHz7RiE2Xok8Gt/fW6k0JrUGk741csB+8sls2euzJkp0yzetR3eg1F24HuidZNfbonNCIm5QvaaARNa+MNAKUUlypEW5m"
    "UUUEmCGa6Ak4Q7RTAmbouQ/DFJ7KiISfwBR6cmxMdxbELxwzJ44AMrRrHDYlw7U3KWS4pLEFSESviDkWsWHF6Hp3Jffoet+kEjhdJqqadrtxr6"
    "mUlvN6Y1EyQBHFqBtsajYI8pq5HWteLbV4AsV43DjRxTMqS1nMfOt9kaegGYvNAfjEW7/oUy3dS7FJHnAspfQcp8y3/LfMtHhLjsRdE5kIQ3HR"
    "rCX3swPquAz3sUkteQvzLdktUzeN2g39SwBEejIL6EfXMI5+tNgM4EdmjN68A1IafmfjfPCz9VylAR7S2x0Afix2nwtNynBEmm9N6bIc8uhWKg"
    "MTZVXyoThdgbVJPdfapqlHhzfMZ1sLUJJoqgJI0lsuJz+a84CSdL8UKMmDJ9KHOgbv+rkR2hbkNWhHuE0RIykqZnZKTbOzu64ipfR0NQ059hFx"
    "uoEf734V8QoN/Hiq/KoJDf1IF9IAQD965WMChF19rGgVlRQzw11IEZIjK5xXDomBktzqUILRCaAQ3HPgJlGimbNnnTbnyN6QgSvvO150a+Z6vw"
    "iG5roeamCVHPMBb+kRAvCW3tI3w4VvJqmLc1M6MJjuxgCD6ekQgDDvSShpealPxgIuE5cmEHCZ7iGst6TyEJLn7ESJAb15Z3SVxLkQsd4ulNOn"
    "BtK34jMAvYl7o2hdK6kngDedjQDexE0Bm0TpVsRNymhwAngzkhbyauI6rUrpXqBN4lwUX7gBAqpu1SjRssL6XKE5rDf0SSYfEekSjy6/F1H14W"
    "ote6LAeLoVX62n+3U2aXoeQoTHYZ9QNCv2usgHY6NhUVJNhexF7fE9otyAA9gn6mmAeDrbAuJ5Z690qHxFAznEEx2YbxBPZQeuCQNJwHh6S/ji"
    "DEQmwDztJgBylGczS7t4pusFCcDPgcbx9Wx/AfBzOJf2mhsbgAX1IiWwoEEI3pIRcvi951SvgUFDF/XqKwelAIN6RWQ9q39AfnppbL1daqikmY"
    "OhFW6wUm9szdBHrZszS1b7AIh6cLnecrayheY9A9W5SRwcR5GoOXKlHAhRt2NAiKJC4ABRhUhvyqO3BpDRIJwRIMpKemQ4V9Do4vk7PlRNDwMM"
    "CgeDrytllBhg0GXFUwYaFF0gm5QVGQMgiiZLBkIUHYGbNNPlfQzQKM6LARqFT8MAjWJn+Co19ZgxUKNIlfMV8EJ3qM/XWztjE1J/j/gYmFGUuz"
    "fJutVY2/j5CtdXDplUzV0TDBQpLn1ioEjhwGxSvqmJDTN6bqtcsj6zA7f7LHtVI1ZNVtNKcl03qYZknrzYWrq+lQ1FWjQwZGBILRRgQEhvpJ/M"
    "3Lx1uF6bNJGkqEpZnhjSFZOb3yWbh+sAOjiUWgLLMTCl8EoZmFLco7FJPWhzmTtlt2eTIj/KcdHKgsNX8nn5ilcR6mmx93QOpYTOZxk7Xv5ZZO"
    "rMqfN5k9x4KKtHKGqVmXPIzJBMql8p+mEAT49bIu/19uDGx6WGDJQp6nh8xTtVlIX6eLCxVfvQisxAmaL9jO36awQffMX2Ej3U4Xf86ZrNvty3"
    "KOp7lHQhO/LU3CAG8vSeu4413q/e2pSMD2CAUVFTZYBRfeoz33TL1/Q2GGXtSe+dHgwkKvwbBhQVYegmDXdd9Jhn8D5Zx1oP1Y5Aw3SHmpvjzi"
    "8ZO9zxpny2PAa1t/LFXwywarV0MQOZ2szV4PJ2vdQlJM/BL6XUBLljx6aO1+hC8er+1LE55foYyFR4mYxr0G0HAFW1GgADqYpGBQZS1eWjxGvn"
    "hMcAVcU9Gwyoal+vO6vAJd46x/oeZ10JrCrrRUEMqGqTFgQGKnWqEAOTekyRGCxgUg9WQb4VEkD2DKUrvzYpozM3KWE/NmWkqxEYUFb03DGgrN"
    "b7wgUxynBSzB/I6lpN4HEG3vU0DsmKGyUQ/ybl+8fZEbDmUXOJt1PquaAMqrEaAwELXA4DAWu3d2xK8RybaGqAYuN7LUsHQLEuQwDFduvRZgfF"
    "mmkouBZhvoaONLO2A0rWIms2kKzDcrm8XZmp77XkhTNwswxh4FiulSnggnxLAWzSSPktBpYW0Q6XHu506nI2uBXdma/na6W4hJ59luNCGn/hg7"
    "2HK0tk8j176gzkrCXIuYwrhT8M4KxbtfIIbLh4k4noc8fNFtX5gM2SoOfYYbPWxbZJIXZQRTI8sJqyA4hyqroWwNECKMzA0c6Jg5kt3WPEwNHa"
    "bfWbwtnGAVmLez03yREEYlOBtcWNY1xC1NNlUivn4BhYW1xNsUmhkiHTXME5VcZb9NAci3M0AUQuNbDGchD80Pfme4WAy1pZZqrfpNCVUJA3Fv"
    "e/xptzhlByuZiBxa0G59ukfAkUA57rElrf2vaVtLKXBHguWg4Z8Fw0jHItNRXMuMaqRZP1vGW/lpB6ltpaRmqj51pyOzzXiP2SkwdkF/qlopJh"
    "95tsUr4+bZNadngA9S12cwnHXwWZsjUOENNp1pmVC0C97lIC1Iu0KgPVCxsNUC+CdwaC99zQpdNsbl2HUvpz8PF+GS7XNlMilIHprVacYoB60Y"
    "nEAPUiE7FJNaVs2XG+lj7iSg/PAFBfd1XqW01EjplGgnQzoL7nzv6iY60su5WvlKbjGoIqZYa3H+BQUvAPlZKbuzeJE66RgRG+u69l0bF0MnVW"
    "8z1vzIAI740Xv6qGn11QD9HxwN344+1SSplUuIhN5a1zuuiZgRAOYoO7fBDpATSMC5O4RuiZ8ozZtvu2DFnNKA+eGTVdE8xADXsuB6hh635igI"
    "YZBz9CbkD5aoxUyGaght0prCMyt7wYsWjiIAFbHLZm1hwEA258nCYdioKtlDVPznE4QMloLmSAki2AqLE5U+xifSuKy+6tK8e71WxecQ2G2+H8"
    "cJaHt8qOi3IGDTBlbdrgGm7HF2MGkLLnfwykfOOqVP/D5Bl0mv3HgSwLz+0q2Urg94JcowCmfNKwog3xe0H2I1TsvxckJUj2XwuyKLldI2WLGU"
    "BmtEhvUmz4utfXQrfokrWUkgptm1RzDAEAtOc5HACNaA8A6Ns461M9G+dWMvKOW3mkFFpoPO2yDbjUH15aA5zNVlNrPlLgpl0NtUrvtW4GbBqX"
    "XWxST1c6M5DUh/Fkq8xSdmNhYKuBduXWrgQ05dZKjg6ArQ7LC6lH0eHt7f46WV/jxylHAHbR0Uf2n9vbDUc60/d2L24hupNmpE0qyQkFSrv6ay"
    "2pcGC0AU5lYLSBKmNgtNHpwY7RRvQKjHY4LFqh40W+yFeOyQDSxjVq7CBtJCgat+zVN85XKjKw3BUnz/39umNu4cbSpW+la9EZQG5/pj8yK/6z"
    "WC5rKGQ5B/XQSyYTeMMnyNF0Tt07HGHcqnG63wQ5dQYeqC59a6WLLhg/zHV0mWzcyL9dxy1gE8RcAMHtSmlQTvYCwF2sTMwAcLuP2OJFecpAYy"
    "YUEQPT7ZlxYLrdEwKm225SZkC6cfEaA9IdSZSiHSC6PR3RZn8cwxzJCQbI2+19e4AcOIK89WhWSX3v3N46JWR9MKOudBelah8D9l0Ye2WWtBA0"
    "VYgdTf7WTJjrTQqwxHumAILjwiIGEHwLvGgc4MCPq9KFEn/lqQqJ0r0y7DhwZE0BBEeuDzhwtxgAfcNTAOYbzjQg365w8EturtOptOyKAfINDQ"
    "DEd3woQ2kZiG+U2Jnefv5KSDXYdxmqhsqGzLPWB8URV1PfovcfF2IKF4voptRHhgsIcA95gQAPY4e8jZxKyH9K4hbwb3+r1ZxbBfwbJUtHf1sf"
    "NwP9bRdSMsDfrkwB/kYGEdhv5wF01hF2m648NpWUnATw2wCnDNz3lgJdG375y9k5/sCPPuRamnRoT5NJbB9B3yo7gIhooyQTX3nkcDusRDEAfP"
    "vI3N7L8kwhnJRqDn6fz34FiSkkQe0tb522t3ynJRXtEHGLb4EQP4ZFWLaX9x9AYuDDN4OQPuNsLcUswMPPbuhb/Hir5/3pIacnu9Hn45mVd35c"
    "eQ9hDLVe4cDw9dr26/dfHz/+ybe/+/nv/e63vvOj7337+/r7uz/7KOdHeM+9ZR/1/FXWen20+4d5Ny9+0E3juQeUv/a/dnljvD7G/dfYtCm08v"
    "pY93Njv3v02vnNu00s91cOjPajyGfmfr00+XP/Jd9ph3h/qO6I9qN0mdGhyqeu8+yUt86fS76wn63ysb3TH7XIa+dP+diZV20yxT2FKl+ra2/K"
    "Fz8826C/MPzZ13791//+X3/+D7/+q//31V/+89e+/ptf++ZXf/xHX/39H376+f/59V/8yf/41d/87f6nT1/+6acv/9f+h08//8WnL//x0x/8x6"
    "cv//XTz///V3/0d5++/LP93Kc/+Pdf/8svvvrlX/7qL/7vV7/437/x+tpXf/Jv//lPv/zVX/3yDFG/3n/jtz5+/78BZKkR4kh5AAA="
)


def _maezuke_embedded():
    try:
        return json.loads(gzip.decompress(base64.b64decode(_MZ_EMBED)).decode("utf-8"))
    except Exception:
        return None


def _maezuke_master():
    """選手別の内寄せ率(前づけ率)マスタ。1時間キャッシュ。
    優先順: data/maezuke_master.json (GitHub) → app.py 内蔵コピー。
    どちらも読めなければ None（進入リスク表示だけが消える。買い判定には影響しない）。"""
    now = time.time()
    # 重要: 取得に失敗した場合もタイムスタンプを更新してキャッシュする。
    #   失敗時にキャッシュしないと、レースごとに毎回GitHubへ取りに行ってしまい
    #   /final の生成が最大288回のHTTPリクエストになり Internal Server Error になる(2026-09-07に発生)。
    if _MZ_CACHE["t"] and now - _MZ_CACHE["t"] < 3600:
        return _MZ_CACHE["d"]
    _MZ_CACHE["t"] = now          # 先に更新して、以降1時間は必ず1回だけにする
    d = None
    try:
        d = _gh_json("maezuke_master.json")
    except Exception:
        d = None
    if not d:
        d = _maezuke_embedded()   # app.py 内蔵コピー
    _MZ_CACHE["d"] = d
    return d


def _lane_map(race):
    """展示進入(スタート展示のコース)。{枠番: コース} を返す。未取得なら値がNone。
    公式の直前情報は締切のおよそ10〜13分前に出る。"""
    pr = ((race.get("preview") or {}).get("racers") or {})
    out = {}
    for f in range(1, 7):
        v = (pr.get(str(f)) or pr.get(f) or {}).get("course_number")
        try:
            out[f] = int(v) if v else None
        except (TypeError, ValueError):
            out[f] = None
    return out


def _lane_known(race):
    lm = _lane_map(race)
    return all(lm.get(f) for f in range(1, 7))


def _lane_map_result(race):
    """本番の進入(レース結果に載るコース)。{枠番: コース}。レース確定後にしか入らない。"""
    rr = ((race.get("result") or {}).get("racers") or {})
    out = {}
    for f in range(1, 7):
        v = (rr.get(str(f)) or rr.get(f) or {}).get("course_number")
        try:
            out[f] = int(v) if v else None
        except (TypeError, ValueError):
            out[f] = None
    return out


def _lane_real(race, key_frame, honmei_frame):
    """精算時に本番進入を記録する。展示(スタート展示)と本番は約12%のレースで食い違う
    (過去249日実測: 全艇一致87.8%。展示枠なり→本番も枠なり92.4% / 展示崩れ→本番も崩れ84.1%)。
    本番進入は締切後・スタート直前にしか決まらないので、事前に知る方法は無い＝残余リスクの記録。"""
    lm = _lane_map_result(race)
    if not all(lm.get(f) for f in range(1, 7)):
        return None
    inv = {c: f for f, c in lm.items()}
    if len(inv) != 6:
        return None
    out = {"known": True, "text": "-".join(str(inv[c]) for c in range(1, 7)),
           "wakunari": all(lm[f] == f for f in range(1, 7))}
    try:
        X = int(key_frame); out["key_out"] = lm[X] > X; out["key_in"] = lm[X] < X
    except (TypeError, ValueError):
        out["key_out"] = out["key_in"] = False
    try:
        P = int(honmei_frame); out["honmei_moved"] = lm[P] != P
    except (TypeError, ValueError):
        out["honmei_moved"] = False
    return out


def _lane_text(race):
    """進入隊形を『1-2-4-3-5-6』の形（内側コース順の枠番）で返す。未取得なら空。"""
    lm = _lane_map(race)
    if not all(lm.get(f) for f in range(1, 7)):
        return ""
    inv = {}
    for f, c in lm.items():
        inv[c] = f
    if len(inv) != 6:
        return ""
    return "-".join(str(inv[c]) for c in range(1, 7))


def _shinnyu_risk(race, key_frame=None, honmei_frame=None):
    """出走表段階(朝)で分かる進入リスク。選手別の内寄せ率から算出。
    返り値: {"race": 隊形が崩れる確率, "key_out": キーが外に出される確率,
             "honmei_move": 本命が動く確率, "max": 上2つの大きい方, "names": [前づけ常習者]}
    ※ 検証では『これで朝に足切りしても回収率は上がらない』。表示・注意喚起のための情報。"""
    m = _maezuke_master()
    if not m:
        return None
    g = float(m.get("global_inside_rate") or 0.05)
    rm = m.get("racers") or {}
    ents = []
    _collect_with_key(race, "national_win_rate", ents)
    by = {}
    for e in ents:
        n = e.get("entry_number")
        if n:
            by[int(n)] = e

    def p(f):
        e = by.get(f) or {}
        v = rm.get(str(e.get("number")))
        return float(v[0]) if v else g

    def anyof(frames):
        q = 1.0
        for f in frames:
            q *= (1 - p(f))
        return 1 - q
    names = []
    for f in range(2, 7):
        if p(f) >= 0.20:
            names.append("%d号%s(%.0f%%)" % (f, (by.get(f) or {}).get("name") or "", p(f) * 100))
    out = {"race": anyof(range(2, 7)), "names": names,
           "key_out": (anyof(range(int(key_frame) + 1, 7)) if key_frame else None),
           "honmei_move": None}
    if honmei_frame:
        hf = int(honmei_frame)
        hm = anyof(range(hf + 1, 7))
        if hf > 1:
            hm = 1 - (1 - hm) * (1 - p(hf))
        out["honmei_move"] = hm
    cands = [v for v in (out["key_out"], out["honmei_move"]) if v is not None]
    out["max"] = max(cands) if cands else out["race"]
    return out


def _shinnyu_label(r):
    if not r:
        return "—"
    v = r.get("max") or 0
    if v >= 0.35:
        return "高"
    if v >= 0.20:
        return "中"
    return "低"


_LANE_BC = {1: ("#ffffff", "#222", "#999"), 2: ("#222222", "#fff", "#222"), 3: ("#d7263d", "#fff", "#d7263d"),
             4: ("#1f5fbf", "#fff", "#1f5fbf"), 5: ("#f2c500", "#222", "#c9a400"), 6: ("#1c9a4a", "#fff", "#1c9a4a")}


def _lane_order(txt):
    """'1-2-4-3-5-6' → [1,2,4,3,5,6]（内側コース順の艇番）。読めなければ None。"""
    try:
        o = [int(x) for x in str(txt or "").split("-")]
    except ValueError:
        return None
    return o if sorted(o) == [1, 2, 3, 4, 5, 6] else None


def _lane_vis(txt, label="進入", kind=None, note=""):
    """v284: 進入をひと目で分かる形で出す。kind: None=展示から自動判定 / "real_same" / "real_changed"。
    1〜6コースに入った艇番を艇の色の四角で並べ、枠番と違うコースに入った艇は赤枠＋下に▲。"""
    o = _lane_order(txt)
    if not o:
        return ""
    moved = [f for i, f in enumerate(o) if f != i + 1]
    chips = ""
    for i, f in enumerate(o):
        bg, fg, bd = _LANE_BC[f]
        mv = f != i + 1
        chips += ('<span style="display:inline-block;text-align:center;margin-right:%dpx;vertical-align:top">' % (6 if moved else 3)
                  + '<span style="display:inline-block;width:22px;height:22px;line-height:22px;border-radius:4px;'
                  'font-weight:800;font-size:14px;background:%s;color:%s;border:%s">%d</span>'
                  '<span style="display:block;font-size:9px;line-height:11px;color:%s">%s</span></span>') % (
            bg, fg, ("1px solid %s;box-shadow:0 0 0 2px #fff,0 0 0 4px #e0301e" % bd if mv else "1px solid %s" % bd), f,
            ("#e0301e" if mv else "#8a97a5"), ("▲%dコ" % (i + 1) if mv else "%dコ" % (i + 1)))
    if kind == "real_changed":
        tag = ('<span style="display:inline-block;background:#b23b3b;color:#fff;font-weight:800;border-radius:6px;'
               'padding:2px 8px;font-size:13px">⚠ 本番で進入が変わった（%d艇）</span>') % len(moved)
        box = "background:#fdecec;border:2px solid #b23b3b"
    elif kind == "real_same":
        tag = '<span style="color:#5c6b7a;font-size:12px;font-weight:700">本番も展示どおり</span>'
        box = "background:#f4f6f8;border:1px solid #d5dbe1"
    elif not moved:
        tag = ('<span style="display:inline-block;background:#1c7a38;color:#fff;font-weight:800;border-radius:6px;'
               'padding:2px 8px;font-size:13px">枠なり</span>')
        box = "background:#eef8f1;border:1px solid #b7dfc3"
    else:
        tag = ('<span style="display:inline-block;background:#e67e00;color:#fff;font-weight:800;border-radius:6px;'
               'padding:2px 8px;font-size:14px">⚠ 進入崩れ %d艇動いた</span>') % len(moved)
        box = "background:#fff1dc;border:2px solid #e67e00"
    return ('<div style="%s;border-radius:8px;padding:5px 8px;margin-top:5px;text-align:left">'
            '<div style="margin-bottom:3px"><b style="font-size:13px;margin-right:6px">%s</b>%s</div>'
            '<div style="white-space:nowrap">%s</div>%s</div>') % (
        box, label, tag, chips, ('<div style="font-size:11px;margin-top:2px">%s</div>' % note) if note else "")


def _lane_line(uv):
    """レースカードに出す進入の1行。uv_json の lane 情報から作る(買い/見送りに関係なく毎レース表示)。"""
    ln = (uv or {}).get("lane") or {}
    X = ((uv or {}).get("key") or {}).get("frame")
    P = (uv or {}).get("honmei")
    if not ln:
        return ('<div class="tsub" style="margin-top:4px">進入 —'
                '<span style="color:#8a97a5">（この判定より前のデータのため記録なし）</span></div>')
    if not ln.get("known"):
        return ('<div style="margin-top:5px;font-size:13px;border:1px dashed #c9ced4;border-radius:8px;padding:4px 8px">'
                '<b>進入</b> <b style="color:#8a6d1f">&#9203; 展示待ち</b>'
                '<span style="color:#b8860b;font-size:11px">（展示進入が出る前に判定＝枠なり前提の計算）</span></div>')
    txt = ln.get("text") or ""
    if ln.get("wakunari"):
        return _lane_vis(txt, "展示進入") or ('<div class="tsub" style="margin-top:4px">進入 '
                '<b style="color:#1c7a38">%s</b> <span style="color:#1c7a38">枠なり</span></div>') % txt
    notes = []
    if ln.get("key_out"):
        notes.append('<span style="color:#b23b3b">キー%s号艇が外へ回された＝この賭けの前提が崩れる型'
                     '（過去ROI66%%）</span>' % X)
    elif ln.get("key_in"):
        notes.append('<span style="color:#1c7a38">キー%s号艇が内に入った＝キーに有利な型'
                     '（過去ROI101%%）</span>' % X)
    if ln.get("honmei_moved"):
        notes.append('<span style="color:#b23b3b">本命%s号艇が動いた＝並びが読めない型'
                     '（過去ROI約50%%）</span>' % P)
    if not notes:
        notes.append('<span style="color:#5c6b7a">キー・本命は枠番どおり</span>')
    _v = _lane_vis(txt, "展示進入", note="／".join(notes))
    if _v:
        return _v
    return ('<div class="tsub" style="margin-top:4px">進入 <b style="color:#b8860b">%s</b> '
            '<span style="color:#b8860b">枠なり崩れ</span>　%s</div>') % (txt, "／".join(notes))


def _midev_line(uv):
    """中オッズEV(記録のみ)の1行。買い目が立った時だけ出す。"""
    mv = (uv or {}).get("midev") or {}
    pk = mv.get("picks") or []
    if _MIDEV_DISPLAY:
        pk = midev_shadow_picks(mv, _MIDEV_DISPLAY)
    if not pk:
        return ""
    body = " / ".join('<span class="combo">%s</span>(%s倍・EV%s)' % (p.get("combo"), p.get("odds"), p.get("ev"))
                      for p in pk)
    tail = ""
    if mv.get("hit") is not None and str(mv.get("hit")) != "":
        tail = ('　<span class="res-hit">的中（払戻%s円）</span>' % f"{int(_fnum(mv.get('ret'))):,}"
                if str(mv.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
    if _MIDEV_DISPLAY:
        return ('<div class="tsub" style="margin-top:2px"><b style="color:%s">C案 %s</b>' % (
                    ("#1c7a38", "買い") if _C_LIVE else ("#8a97a5", "（記録のみ）")) +
                '<b></b>'
                '<span style="color:#8a97a5">（%s の1点×%s円）</span>'
                '　%s</div>') % (dict(_MIDEV_SHADOWS)[_MIDEV_DISPLAY], _MIDEV_UNIT, body)
    tags = "".join('　<span style="background:#e8ecf1;color:#5c6b7a;border-radius:6px;padding:0 6px;'
                   'font-size:11px">影:%s</span>' % lab
                   for nm, lab in _MIDEV_SHADOWS if midev_shadow_picks(mv, nm))
    return ('<div class="tsub" style="margin-top:2px">中オッズEV<span style="color:#8a97a5">（記録のみ・'
            '%s〜%s倍かつEV≥%s を%s点×%s円）</span>　%s%s%s</div>') % (
        int(_MIDEV_LO), int(_MIDEV_HI), _MIDEV_EV, len(pk), _MIDEV_UNIT, body, tail, tags)


def _fplan_line(uv):
    """v100: F案(改良モデル×市場の合成EV)の1行。買い目が立った時だけ出す。"""
    fv = (uv or {}).get("fplan") or {}
    pk = fv.get("picks") or []
    if not pk and fv.get("status") == "候補" and fv.get("cand"):   # v163
        body = " / ".join('<span class="combo">%s</span>(判定時%s倍)' % (p.get("combo"), p.get("odds")) for p in fv["cand"])
        return ('<div class="tsub" style="margin-top:2px"><b style="color:%s">F案 候補</b>'
                '<span style="color:#8a97a5">（締切約%g〜%g分前に決定・判定時より3割以上下がっていない組だけ買う）</span>　%s</div>') % (
            _F_COLOR, _G_HI, _G_LO, body)
    if not pk:
        return ""
    body = " / ".join('<span class="combo">%s</span>(%s倍・合成EV%.2f)' % (p.get("combo"), p.get("odds"), _fnum(p.get("ev")))
                      for p in pk)
    tail = ""
    if fv.get("hit") is not None and str(fv.get("hit")) != "":
        tail = ('　<span class="res-hit">的中（払戻%s円）</span>' % f"{int(_fnum(fv.get('ret'))):,}"
                if str(fv.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
    return ('<div class="tsub" style="margin-top:2px"><b style="color:%s">F案%s</b>'
            '<span style="color:#8a97a5">（改良モデル×市場の合成EV&ge;%.2f・%d点×%s円）</span>　%s%s</div>') % (
        _F_COLOR, (" 買い" if _F_LIVE else "（記録のみ）"), _F_EV, len(pk), f"{_F_UNIT:,}", body, tail)


def _form_watch_note(gv):
    """v120: E案が買いでも、記録のみの見送り候補に当たっていれば注意書きを付ける（判定は変えない）。"""
    ws = []
    if gv.get("watch_a"):
        ws.append("見送り候補A（1号艇%s・2〜6号艇のA級%s人）" % (gv.get("cls1") or "-", gv.get("nA")))
    if gv.get("watch_loc"):
        ws.append("見送り候補B（当地勝率1位の%s号艇が2着候補の外）" % gv.get("watch_loc"))
    if not ws:
        return ""
    return ('<div style="margin-top:4px;font-size:12px;color:#b8860b">&#9888;&#65039; %s'
            '<span style="color:#8a97a5">　※記録のみ。過去の成績が悪い形（1号艇A級 25.2%%・A級4人以上 的中0）。'
            '買うかは判断してください</span></div>') % "／".join(ws)


# v249(2026-12-02 藤田「過小評価キーのところの黄色い枠、実弾の案とM案の当てやすいだけを出して欲しい」):
#   カードの黄色い枠には、進入（展示・本番）・オッズの荒れ具合（本命オッズ）・実弾の案（今は E案・O案）・M案だけを出す。
#   記録のみ・検証中・止めた案（A/B/≥55・C・F・G・I・J・K・L・P など）と1号艇の値段の行は出さない。何も無いレースは枠ごと出さない。False で元に戻る。
_UVBOX_LIVE_ONLY = True


def _form_line(uv):
    """v95: E案フォーメーションの1行。買いのときは緑で買い目を出す。"""
    gv = (uv or {}).get("form") or {}
    if not gv.get("second"):
        return ""
    body = " / ".join('<span class="combo">%s</span>(%s倍)' % (p.get("combo"), p.get("odds"))
                      for p in (gv.get("picks") or []))
    tail = ""
    if gv.get("hit") is not None and str(gv.get("hit")) != "":
        tail = ('　<span class="res-hit">的中（払戻%s円）</span>' % f"{int(_fnum(gv.get('ret'))):,}"
                if str(gv.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
    if gv.get("flag"):
        return ('<div class="tsub" style="margin-top:4px;background:%s;border:1px solid %s;'
                'border-radius:8px;padding:6px 8px">'
                '<span style="background:%s;color:#fff;border-radius:6px;padding:1px 8px;'
                'font-size:12px;font-weight:800;margin-right:6px">E案 買い</span>'
                '<b style="color:%s">8点平均EV %.2f</b>'
                '<span style="color:#5c6b7a">（板の最人気%.1f倍・買い目の最低%.1f倍）</span>'
                '<span style="color:#5c6b7a">（1着＝1号艇／2着＝%s号艇／3着＝%s の%d点×%s円）</span>'
                '　%s%s%s</div>') % (_FORM_BG, _FORM_COLOR, _FORM_COLOR, _FORM_COLOR_D,
                                  _fnum(gv.get("ev1")), _fnum(gv.get("board_min")),
                                  _fnum(gv.get("min_odds")),
                                  "・".join(str(x) for x in gv["second"]),
                                  ("総合力上位3艇" if gv.get("picks_all") else "残り全部〈v141より前の判定〉"),   # v142b
                                  len(gv.get("picks") or []),
                                  f"{_FORM_UNIT:,}", body, tail, _form_watch_note(gv))
    # v106: EVの条件だけで見送ったレース(形・板・最低オッズは満たす)は「EV条件なし版(記録のみ)」の対象と明示
    _noev = bool(gv.get("picks")) and _fnum(gv.get("min_odds")) >= _FORM_MIN_ODDS
    _noev_s = ('　<span style="background:%s;color:%s;border:1px solid %s;border-radius:6px;padding:0 6px;font-size:11px">'
               'EV条件なし版では対象（記録のみ）</span>' % (_FORM_BG, _FORM_COLOR, _FORM_COLOR)) if _noev else ""
    return ('<div class="tsub" style="margin-top:2px">'
            '<span style="color:%s;font-weight:700">E案</span> 見送り'
            '<span style="color:#8a97a5">（%s）</span>%s%s</div>') % (
        _FORM_COLOR, gv.get("reason", ""), _noev_s, tail)


def _mkt1_line(uv):
    """v94: 市場が1号艇1着をいくらに見ているか(合成単勝オッズ)とモデルとの差を1行で。"""
    kv = (uv or {}).get("mkt1") or {}
    if not kv.get("flag"):
        return ""
    col = "#1c7a38" if kv.get("buy") else "#8a97a5"
    return ('<div class="tsub" style="margin-top:2px">1号艇1着の値段 '
            '<b>%.2f倍</b>（市場%.1f%% / モデル%.1f%%）'
            '<span style="color:%s;font-weight:700">　EV %.2f</span>'
            '<span style="color:#8a97a5">（記録のみ）</span></div>') % (
        float(kv.get("syn") or 0), float(kv.get("mkt_p1") or 0),
        float(kv.get("model_p1") or 0), col, float(kv.get("ev") or 0))


def _fav_line(r, plain=False):
    """v91: そのレースの『本命オッズ』＝割れ具合を1行で出す。判定時の記録から作るだけ。
    帯の意味(台帳8/28〜9/19の実額実測): <8倍=ガチガチ(C案53%)／8〜25倍=C案の土俵(119%・大穴3本抜き100%)
    ／25〜40倍=A案B案の死に帯(A案0/24・B案16%)／≥40倍=大荒れ確定(C案51%・大穴3本抜き0%)。"""
    fo = _fav_odds(r)
    if fo is None:
        return ""
    if plain:   # v249: 止めた案の名前を出さず、荒れ具合だけ
        lab, col = (("ガチガチ（本命が堅い）", "#8a97a5") if fo < 8 else ("中くらいに割れている", "#1c7a38") if fo < 25
                    else ("荒れ気味（激戦）", "#b8860b") if fo < 40 else ("大荒れ", "#b23b3b"))
        return ('<div class="tsub" style="margin-top:2px">オッズの荒れ具合：本命 <b>%.1f</b> 倍'
                '<span style="color:%s;font-weight:700">　%s</span>'
                '<span style="color:#8a97a5">（8倍未満＝堅い／8〜25倍＝割れ／25〜40倍＝荒れ気味／40倍以上＝大荒れ）</span></div>') % (fo, col, lab)
    if fo < 8:
        lab, col = "ガチガチ", "#8a97a5"
    elif fo < 25:
        lab, col = "中くらい割れ＝C案の土俵", "#1c7a38"
    elif fo < 40:
        lab, col = "激戦（A案B案の死に帯）", "#b8860b"
    else:
        lab, col = "大荒れ確定（今はどの案も根拠なし）", "#b23b3b"
    return ('<div class="tsub" style="margin-top:2px">本命オッズ <b>%.1f</b> 倍'
            '<span style="color:%s;font-weight:700">　%s</span>'
            '<span style="color:#8a97a5">（記録のみの目安。実弾の判定には使っていません）</span></div>') % (fo, col, lab)


def _lane_real_line(uv):
    """レース確定後に、本番の進入を1行で。展示と違っていた場合だけ目立たせる。"""
    lr = (uv or {}).get("lane_real") or {}
    if not lr.get("known"):
        return ""
    X = ((uv or {}).get("key") or {}).get("frame")
    P = (uv or {}).get("honmei")
    if not lr.get("changed"):
        return ('<div class="tsub" style="margin-top:2px">本番進入 <b>%s</b> '
                '<span style="color:#8a97a5">＝展示どおり</span></div>') % lr.get("text")   # 変化なしは小さいまま
    notes = []
    if lr.get("key_out"):
        notes.append('<span style="color:#b23b3b">キー%s号艇が外へ</span>' % X)
    elif lr.get("key_in"):
        notes.append('<span style="color:#1c7a38">キー%s号艇が内へ</span>' % X)
    if lr.get("honmei_moved"):
        notes.append('<span style="color:#b23b3b">本命%s号艇が動いた</span>' % P)
    tail = ("　" + "／".join(notes)) if notes else ""
    _v = _lane_vis(lr.get("text"), "本番進入", kind="real_changed",
                   note="判定後に変わったので事前には防げない型（全体の約12%）" + tail)
    if _v:
        return _v
    return ('<div class="tsub" style="margin-top:2px">本番進入 <b style="color:#b23b3b">%s</b> '
            '<span style="color:#b23b3b">＝展示から変化（判定後に変わったので事前には防げない型・全体の約12%%）</span>'
            '%s</div>') % (lr.get("text"), tail)


_UV_DERIVED = ("dec40_stable", "dec40_in", "dec40_in_ev", "dec_in_ev12")
# v80/v81: 既存フィールドから合成する派生バケット(旧行のdecisionで代用しない)

_UV_LIVE_IDX = (1, 3, 4, 5)   # 8点並び(P-Q-X/Q-P-X/P-R-X/P-X-Q/Q-X-P/P-X-R/X-P-Q/X-Q-P)のうち実弾4点


def _uv_live4(u):
    """uv_json から「実際に買う4点」を取り出す。点数構成はv58→v59→v62で変わっているが
    combos の生成順は不変なので、位置で拾えば全期間を同じ土俵に揃えられる。"""
    pa = u.get("picks_all") or []
    pk = u.get("picks") or []
    src = pa if len(pa) == 8 else pk
    if len(src) == 4:
        return src
    if len(src) in (6, 8):
        return [src[i] for i in _UV_LIVE_IDX]
    return []


def _uv_ev1(u):
    """実弾4点の1点あたり期待値(モデルP×判定時オッズの平均)。取れなければ None。
    現行の basket_ev8 は「買わない4点も含めた8点」のEVなので別物。"""
    live = _uv_live4(u)
    if len(live) != 4:
        return None
    tot = 0.0
    for q in live:
        o = _fnum(q.get("odds")); pr = _fnum(q.get("P"))
        if not o:
            return None
        tot += pr * o
    return tot / 4.0


def _uv_base(u):
    """過小評価キーの土台ゲート(gap>=3・モーター2連率>=40・全国2連率>=5・買い目最大オッズ>=15)。
    ※6点記録の時期(v59)は1着2点のオッズが台帳に無く最大オッズを過小評価しうる(29行のみ)。"""
    k = u.get("key") or {}
    if (_fnum(k.get("gap")) < 3 or _fnum(k.get("motor2")) < 40
            or _fnum(k.get("nat2")) < 5):
        return False
    pa = u.get("picks_all") or []
    pk = u.get("picks") or []
    ods = [_fnum(q.get("odds")) for q in (pa if len(pa) == 8 else pk)]
    ods = [o for o in ods if o]
    return bool(ods and max(ods) >= 15)


# v84: 「買い目の組み方」を点単位で見直す影バケット。
#   実弾は形で4点決め打ち(Q-P-X / P-X-Q / Q-X-P / P-X-R)しており、その点のオッズを見ていない。
#   ライブ458レース1,832点の実測:
#     ・的中50本は全て150倍以下に入っていた。150倍超の324点(=324,000円)は的中ゼロ。
#       150倍以下だけ買うと 回収率111.7%→135.7%、大穴3本抜き89.2%→108.3%、前後半とも改善。
#     ・1点ごとのEV(モデルP×判定時オッズ)≥1.5 で選ぶと 600点・186.2%・抜3 118.5%。
#       同じ点数をランダムに抜いた場合(3,000回)の95%点163.3%を上回る(p=0.010)。
#   いずれも記録のみ。実弾の4点構成は変えない。
_UVP_UNIT = 1000.0   # 1点あたりの賭け金(undervalue_pick 内の _UV_UNIT と同じ値)
_UVP_ODDS_CAP = 150.0
_UVP_EV_FLOOR = 1.5

# v85(2026-09-19 藤田指示「③に今日から変更して」): 実弾の買い目を「形で4点」から
#   「4点のうち オッズ≤150倍 かつ 1点のEV(モデルP×判定時オッズ)≥1.5 の点だけ」に変更。
#   ライブ458レース1,832点を買い方ごとに再精算した実測:
#     現行4点 : 買458R/1832点/的中50/的中率10.9%/回収率111.7%/大穴3本抜き89.2%/収支+214,400円
#     ③      : 買240R/ 396点/的中15/的中率 6.2%/回収率282.2%/大穴3本抜き179.6%/収支+721,400円
#     投資は1/5以下(1日83,273円→18,000円)、最大DDは284,900円→133,100円。
#   代償: 的中率が下がるぶん連敗が伸びる。最大53連敗・平均16.1回・中央値10回
#         (現行は41回/9.5回/6回)。日数換算で最大4.9日ぶん当たらない。
#         ただし偶然の95%点は84連敗なので、53連敗自体は異常ではない。
#   注意: 2条件を重ねて選んでいるぶん選択バイアスが乗っている。前向きの成績で要確認。
#   ゲート計算(odds_ok の max_odds、basket_ev8、pgap)は従来どおり8点ベースのまま＝
#   「買うレースの集合」は変えない。変わるのは「そのレースで何点買うか」だけ。
#   None にすれば従来の4点固定に戻る。
_UV_LEG_ODDS_CAP = 150.0
# v144(2026-09-28 藤田指示「150倍以下の4点に実践も切り替えたい」): 1点EV≥1.5 の条件を外し、150倍以下だけにする。
#   実弾台帳 A案 130R(9/6〜9/27): 今(150倍以下∧EV1.5) 86R 的中7・回収237.5%・大穴3本抜き 前半15%/後半0%
#   → 150倍以下の4点 130R 的中25(19.2%)・回収137.0%・収支+177,000・大穴3本抜き 前半48%/後半62%。
#   150倍超の点は前の4点でも的中ゼロ(当たり25本はすべて150倍以下)。B案(同じ買い目)も 150倍以下4点 114.7%。
#   数本の大当たりに頼らない形を優先。EVフロアに戻すなら 1.5 を入れる。
_UV_LEG_EV_FLOOR = None
# v179(2026-10-11 藤田「進めてほしい」): A案は1点ごとに自モデルのEV（確率×判定時オッズ）が1.0以上2.5未満の点だけ買う。
#   根拠(実戦台帳 9/1〜10/10・A案248R・確定払戻・1点1,000円): EV<1.0 の点 前60%/後22%、EV≥2.5 の点 138点 的中0。
#   EV1.0〜2.5だけ 前(〜9/20)178%・後(9/21〜)138%（今の買い方 111%/83%）。v168+v174 に重ねると 130%→222%・138%→228%、投資約45%減。
#   E案でも同じ向き（EV≥2.5 は205点で的中1）。⚠ 同じ期間で選んだ帯。前向きで確認。[[boat-race-ae-multiangle-1011]]
#   _UV_LEG_EV_FLOOR=None・_UV_LEG_EV_CAP=None で v178 と同じ動きに戻る。
_UV_LEG_EV_FLOOR = 1.0
_UV_LEG_EV_CAP = 2.5
# v188(2026-10-22 藤田「A案とE案の精度を上げるには？溜まってる実践データで検証して」):
#   v179 の EV1.0〜2.5 の帯は前向き(10/11〜10/21)で 31R 的中1・回収19.7% と崩れた（同じ期間で選んだ帯だった）。
#   ゲート通過151R(9/1〜10/21・公式払戻・1点1,000円)で買い方を比べた:
#     今(v179)                         443点 的中R 14.5% 回収177.7%（9月200%／10/1-10 259%／10/11-21 20%）
#     裏/逆を除く・150倍以下・EV2.5未満  766点 的中R 32.0% 回収153.9%（9月182%／10/1-10 174%／10/11-21 63%）
#   → EVの下限(1.0)と15倍の下限を外す。EV2.5未満・150倍以下・1着(裏)/2着(逆)を除く は残す。
#   10/11〜の的中10本はすべて EV1.0未満か15倍未満の点で、今の帯が全部外していた。
#   全レース(9/23〜・3連単37万点)では15倍未満も15〜150倍と回収は同じ(72〜78%)＝下限を置く理由が無い。
#   ⚠ A案自体が10/11〜は8点全部でも38.5%。どの買い方でも負けている期間なので引き続き前向きで確認。[[boat-race-ae-precision-1022]]
_UV_LEG_EV_FLOOR = None
# v156(2026-10-01 藤田指示「A案のデータが溜まってきてる これを元に回収率・的中率を上げる方法を探して」):
#   候補8点のうち「1着(裏)」「2着(逆)」だけを外し、15倍以上150倍以下の点を買う（従来は形で4点を外し150倍以下）。
#   A案192R(8/30〜9/29・公式払戻): 従来の実際の買い目 175R 的中14.9%・98% → 新ルール 192R 平均4.9点・
#   的中19.3%・124.9%（大穴3本抜き95.6%・前半120.9%/後半129.2%）。
#   点の形ごと: 1着(裏) 191点 回収3% / 2着(逆) 152点 14%、15倍未満の点 200点 59%（前後とも悪い）。[[boat-race-aplan-legs-1001]]
_UV_LEG_ODDS_MIN = 15.0
_UV_LEG_ODDS_MIN = None   # v188: 15倍の下限を外す（上のv188の説明）
_UV_DROP_V156 = ("1着(裏)", "2着(逆)")
# v201(2026-10-29 藤田「I案 A案 もっと回収率 的中率上げる方法ないかな？実践の記録に基づいて調べて」):
#   A案は「3着(本命逆)」「3着(3番手)」も買わない（B案も同じ足を使うが記録のみ）。picks_all には8点とも残る。
#   根拠: A案の実戦 272R（8/28〜10/28・ゲート通過・公式払戻・1点1,000円）、今の買い方で点ごとに:
#     3着(本命逆) 272点 回収69%（大穴3本抜き15%／〜9/20 70%・9/21〜10/10 72%・10/11〜 64%）
#     3着(3番手)  272点 回収75%（26%／86%・94%・16%）
#   外すと 1410点 105.8%（大穴3本抜き81%／132%・100%・75%）→ 946点 116.1%（79%／151%・101%・90%）。[[boat-race-ai-improve-1029]]
_UV_DROP_V156 = ("1着(裏)", "2着(逆)", "3着(本命逆)", "3着(3番手)")
# v168(2026-10-06 藤田「溜まってる実践データを元にA案の改良何かあるかな？」):
#   A案（安定型）を「一般戦」かつ「キーの全国2連率40%未満」のレースだけ実際に買う。それ以外は判定・記録・精算は続けるが買わない。
#   A案194R(9/6〜10/4・v156の買い方・公式払戻・1点1,000円):
#     残す 114R 的中27R(23.7%)・回収171.6%・大穴3本抜き111.0%（〜9/18 176% / 9/19〜30 148% / 10/1〜 214%）
#     外す  80R 的中 9R(11.3%)・回収 68.0%（〜9/18 57% / 9/19〜30 97% / 10/1〜 0%＝11R全敗）
#   しきい値は 34〜46 のどこで切っても単調（低いほど良い）。A案の前提「強いのに不人気」と合う
#   （キーの全国2連率が高い＝もう人気・G戦は全員強く市場が正確）。並べ替え検定 p≈0.05。
#   ⚠ 同じ194Rで選んだ。前向きで確かめる。[[boat-race-aplan-gate-1006]]
#   _A_GATE_NAT2_MAX=None と _A_GATE_IPPAN_ONLY=False で v167 と同じ動きに戻る。
_A_GATE_NAT2_MAX = 40.0
_A_GATE_IPPAN_ONLY = True
# v201: キーが1号艇のレースは A案を買わない（判定時の a_gate に key1 を書く＝過去の行は書き換えない）。
#   根拠: A案の実戦 272R。キー1号艇 45R 回収57.9%（〜9/20 40%・9/21〜10/10 95%・10/11〜 25%）、
#   3着2種を外した買い方では 45R 46.9%（56%・41%・42%＝3期間とも半分以下）。
#   両方入れると 224R 790点 回収129.8%（大穴3本抜き86%／170%・111%・101%）。False で v200 と同じ。[[boat-race-ai-improve-1029]]
_A_SKIP_KEY1 = True
# v176(2026-10-10): v168〜v175 は判定時の台帳(uv_json)に a_gate を書いていなかったため、
#   判定後のカード・通知・集計ではゲートが一度も効いていなかった（10/6〜10/9 のゲート外7Rが「買い」表示）。
#   → 判定時に a_gate を保存する。保存の無い過去行は従来どおり（過去の実績は書き換えない）。
def _a_gate_ng0(u):
    """v168: A案のゲート（一般戦・キー全国2連率<40）に落ちたレースなら True。記録の無い過去行は False。"""
    g = (u or {}).get("a_gate") if isinstance(u, dict) else None
    return bool(isinstance(g, dict) and g.get("ok") is False)


# ============ v174(2026-10-09 藤田「A案の精度をもっと上げたい」→「それで買い目のapp.py作成して」) ============
#   v173 の目印「同じ場の今日それまでの1号艇1着が60%以上（2R以上）」に当たるレースは、A案を実際に買わない。
#   根拠: v168ゲート通過131R(9/6〜10/8)のうち該当25Rは的中0（前半・後半とも0）。外すと 160.5%→198.1%・
#         大穴3本抜き 108.1%→133.5%・的中30本は減らない。[[boat-race-aplan-precision-1009]]
#   判定時に記録した a_vrate だけを見る（記録の無い過去行・v173より前の行は従来どおり買い）。
#   カード・通知・結果待ち・結果表示・集計はすべて _a_gate_ng を通るので、ここで一緒に外れる。
#   _A_VENUE_SKIP=False で v173（記録のみ）に戻る。
_A_VENUE_SKIP = True


def _a_venue_ng(u):
    v = (u or {}).get("a_vrate") if isinstance(u, dict) else None
    return bool(_A_VENUE_SKIP and isinstance(v, dict) and v.get("flag"))


# ============ v222(2026-11-14 藤田「A案は記録のみにして」) ============
#   A案を実弾から記録のみにする。判定・買い目・台帳への記録・精算は今までどおり続ける。
#   判定時に a_gate["live"]=_A_LIVE を書き、False の行は _a_gate_ng が True を返す＝カードの「買い」・通知・①②・
#   今日の実弾合計・精算表示から外れる。live を書いていない過去の行（v221まで）は従来どおり実弾として数える（過去の実績は書き換えない）。
#   ④の表には「A案（記録のみ）」の行で、もし買っていたらの数字を出す（金額の合計には入れない）。True で v221 と同じ。
_A_LIVE = False


def _a_rec_only(u):
    """v222: 判定時に記録のみ（a_gate.live=False）と書かれた行なら True。"""
    g = (u or {}).get("a_gate") if isinstance(u, dict) else None
    return bool(isinstance(g, dict) and g.get("live") is False)


def _a_gate_ng(u):
    """A案を実際には買わないなら True（v168ゲート落ち または v174 場の1号艇率60%以上 または v222 記録のみ）。"""
    return _a_gate_ng0(u) or _a_venue_ng(u) or _a_rec_only(u)


def _a_rule_ng(u):
    """v222: 記録のみかどうかを除いた、A案の買い方の決まり（ゲート・場の1号艇率）だけで見送りなら True。"""
    return _a_gate_ng0(u) or _a_venue_ng(u)


def _exh_top2(boats):
    """v174: 展示タイム1〜2位の枠（展示が出ていなければ None）。"""
    try:
        ex = [(float(b.get("ex")), int(b.get("frame"))) for b in boats if b.get("ex")]
    except Exception:
        return None
    if len(ex) < 6:
        return None
    ex.sort()
    return [f for _, f in ex[:2]]


# ============ v173(2026-10-09 藤田「A案が1日単位で当たらなさそう/当たりそうと途中で判断できないか」→「進めて」) ============
#   同じ場の「今日それまでのレース」で1号艇が何本1着だったかを A案のカードに出し、
#   1号艇1着が60%以上（2R以上終わってから）なら「見送り候補」として記録だけする。買い方は変えない。
#   根拠: A案 9/6〜10/8 203R。それまでの1号艇1着 34%未満 46R 的中21.7%・回収299% ／ 60〜80% 45R 的中2.2%・回収4%
#         （34%未満 vs 60%以上 Fisher p=0.016）。全レース20,278R(6/1〜10/8)でも、朝から1号艇が負けている場は
#         その後も1号艇が勝ちにくい(−3〜5pt・6〜7月と8〜10月の両方で同じ向き)。[[boat-race-aplan-intraday-1009]]
#   ⚠ A案側の差は出来すぎの可能性が高い（各帯40〜60R）。2〜3週間（目安100R）記録してから実弾に使うか決める。
#   使うのは締切が15分以上前のレースの結果だけ（判定の時点で確実に分かっているもの）。
_AV_START = "20261009"   # この日から通算を数える
_AV_LAG = 15             # 分
_AV_MIN_N = 2
_AV_HI = 0.60


def _hm_min(x):
    try:
        h, m = str(x or "").split(":")[:2]
        return int(h) * 60 + int(m)
    except Exception:
        return None


def _venue_w1(day_rows, jcd, closed_at):
    """同じ日の行から、同じ場で締切が _AV_LAG 分以上前のレースの (1号艇1着の数, 確定したレース数)。"""
    tgt = _hm_min(closed_at)
    w = n = 0
    if tgt is None:
        return 0, 0
    for r in day_rows:
        if str(r.get("jcd")) != str(jcd) or r.get("status") != "settled":
            continue
        wc = str(r.get("win_combo") or "")
        c = _hm_min(r.get("closed_at"))
        if not wc or c is None or c > tgt - _AV_LAG:
            continue
        n += 1
        w += 1 if wc.split("-")[0] == "1" else 0
    return w, n


def _a_vrate(u, day_rows, r):
    """判定時に記録した値があればそれ、無ければ台帳から作る。{"w","n","flag"}"""
    v = (u or {}).get("a_vrate") if isinstance(u, dict) else None
    if isinstance(v, dict) and "n" in v:
        return v
    w, n = _venue_w1(day_rows, r.get("jcd"), r.get("closed_at"))
    return {"w": w, "n": n, "flag": bool(n >= _AV_MIN_N and w / n >= _AV_HI)}
_UVP_FILTERS = (
    ("uvp_o150", "オッズ150倍以下の点だけ買う", lambda q: _fnum(q.get("odds")) <= _UVP_ODDS_CAP),
    ("uvp_ev15", "1点のEV≥1.5の点だけ買う",
     lambda q: _fnum(q.get("P")) * _fnum(q.get("odds")) >= _UVP_EV_FLOOR),
    ("uvp_both", "150倍以下 かつ 1点のEV≥1.5",
     lambda q: _fnum(q.get("odds")) <= _UVP_ODDS_CAP
     and _fnum(q.get("P")) * _fnum(q.get("odds")) >= _UVP_EV_FLOOR),
)


def uvp_result(r, u, name):
    """実弾4点のうち条件を満たす点だけ買った場合の (点数, 投資, 払戻)。対象外は (0,0,0)。"""
    if u.get("dec40") != "買い" and u.get("dec_stable") != "買い":
        return 0, 0.0, 0.0
    live = _uv_live4(u)
    if len(live) != 4 or any(not _fnum(q.get("odds")) for q in live):
        return 0, 0.0, 0.0
    f = dict((n, fn) for n, _, fn in _UVP_FILTERS).get(name)
    if f is None:
        return 0, 0.0, 0.0
    win = r.get("win_combo") or ""
    pts = [q for q in live if f(q)]
    if not pts:
        return 0, 0.0, 0.0
    stake = _UVP_UNIT * len(pts)
    ret = sum(_UVP_UNIT * _fnum(q.get("odds")) for q in pts if q.get("combo") == win)
    return len(pts), stake, ret


def _uv_key_inner(u):
    """キー艇の枠が2〜3か。base1,012レースの実測で的中率 内枠14.2% vs 外枠(4-6)6.1%。
    モデル予測Pで層別しても差が残る＝モデルが外枠キーの2・3着確率を過大評価している。"""
    return (u.get("key") or {}).get("frame") in (2, 3)


def _uv_dec(u, field):
    """uv_json から各バケットの判定を取り出す。
    v80: 'dec40_stable'(B案≥40混戦 ∧ A案安定型)は新しい記録項目を足さず、既存の
         dec40 と dec_stable から合成する派生バケット。両方は 2026-08-28 の台帳開始時から
         記録されているので、過去の全レースに遡って集計できる(0件から貯め直す必要がない)。
         A案とB案は同じ undervalue_pick の買い目を共有するため、これは券を増やす話ではなく
         「1枚の券に両ゲートが掛かったレースだけを抜き出した部分集合」の成績。
    """
    if field == "dec40_stable":
        d40 = u.get("dec40"); dst = u.get("dec_stable")
        if d40 is None or dst is None:
            return None          # 旧行(両フィールドが無い)は集計から除外
        return "買い" if (d40 == "買い" and dst == "買い") else "見送り"
    # v81: キーの枠と「実弾4点のEV」による派生バケット。どちらも判定時の記録から合成できる。
    if field in ("dec40_in", "dec40_in_ev", "dec_in_ev12"):
        if not (u.get("key") or {}).get("frame"):
            return None
        inner = _uv_key_inner(u)
        if field == "dec40_in":
            d40 = u.get("dec40")
            if d40 is None:
                return None
            return "買い" if (d40 == "買い" and inner) else "見送り"
        ev1 = _uv_ev1(u)
        if ev1 is None:
            return None
        if field == "dec40_in_ev":
            d40 = u.get("dec40")
            if d40 is None:
                return None
            return "買い" if (d40 == "買い" and inner and ev1 >= 1.0) else "見送り"
        # dec_in_ev12: 混戦ゲートを使わない別系統(土台ゲートのみ＋内枠＋4点EV>=1.2)
        return "買い" if (_uv_base(u) and inner and ev1 >= 1.2) else "見送り"
    return u.get(field)


def _uv_dec_or_decision(u, field):
    """判定を取り出す。従来フィールドが無い旧行は decision で代用するが、
    派生バケットは合成元が無い＝集計対象外(None)にする(旧行が買い側に混入しないように)。"""
    d = _uv_dec(u, field)
    if d is None and field not in _UV_DERIVED:
        d = u.get("decision")
    return d


def _fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


# v91 (2026-09-20 藤田「丸亀3Rみたいな激戦＝オッズが全体的に高いレースを予測して買いに繋げたい」):
#   レースの「割れ具合」は、判定時にすでに台帳へ記録している **本命オッズ**
#   ＝的中率重視モデルの確率1位の組(picks_json の最大Pの組)の3連単オッズ で測れる。
#   市場がどれだけ本命薄と見ているかの一次指標で、台帳開始(2026-08-28)から全行にあり遡って集計できる。
#   実測(tri_render_ledger 8/28〜9/19・精算済・**実際に賭けた金額と実配当**ベース):
#     C案(10〜50倍×EV≥1.5の全点) を本命オッズで層別
#       <8倍     216R ROI  52.9% (大穴3本抜き 21.6%)  ← ガチガチ。C案の土俵ではない
#       8〜25倍  649R ROI 118.8% (100.2%)・的中56・95%区間[85,156]・前半122/後半117
#       25〜40倍 129R ROI  74.3% ( 41.9%)
#       ≥40倍     83R ROI  50.8% (  0.0%)             ← 大荒れ確定。的中3本が全部大穴
#     A案・B案は 25〜40倍が死に帯: 安定型 0/24・kp8 0/36・B案 3/67(ROI16.3%・大穴3本抜き0%)。
#     ≥40倍のA/Bは見かけ394%/437%だが大穴3本抜きで21%/0%＝いつもの偽物の形。
#   ＝「激戦レース」で分があるのはC案(中オッズEV)の側で、しかも中くらい割れた8〜25倍まで。
#   ※判定時オッズと実配当の差も実測: 的中78本で判定時オッズ換算475,060円→実配当384,511円＝**80.9%**。
#     EVを判定時オッズで測ると約2割過大になる(EV≥1.5は実質1.2前後)。帯を問わず82〜91%で一定。
#   ここでは全部「記録のみ」のバケットとして並走させる。実弾・判定・精算は一切変えない。
def _fav_odds(r):
    """判定時の『本命オッズ』。的中率重視モデルの確率1位の組の3連単オッズ。無ければ None。"""
    try:
        pj = json.loads(r.get("picks_json") or "[]")
    except Exception:
        return None
    if not pj:
        return None
    top = max(pj, key=lambda p: _fnum(p.get("P")))
    o = _fnum(top.get("odds"))
    return o if o > 0 else None


_UVFAV_FILTERS = (
    ("uvfav_b_lt25", "B案(&ge;40混戦)のうち本命オッズ&lt;25倍だけ", "dec40", 0.0, 25.0),
    ("uvfav_b_2540", "B案のうち本命オッズ25〜40倍だけ(死に帯・切る候補)", "dec40", 25.0, 40.0),
    ("uvfav_a_lt25", "A案(安定型)のうち本命オッズ&lt;25倍だけ", "dec_stable", 0.0, 25.0),
    ("uvfav_a_2540", "A案のうち本命オッズ25〜40倍だけ(死に帯・切る候補)", "dec_stable", 25.0, 40.0),
)


def uvfav_result(r, u, field, lo, hi):
    """A案/B案を本命オッズ帯で切った派生バケットの (対象か, 投資, 払戻)。
    買い目・賭け金はA/Bと同一で、レースを帯で選ぶだけ＝券を増やす話ではない。"""
    if u.get(field) != "買い" or _fnum(u.get("total")) <= 0:
        return False, 0.0, 0.0
    if r.get("status") != "settled":
        return False, 0.0, 0.0
    fo = _fav_odds(r)
    if fo is None or not (lo <= fo < hi):
        return False, 0.0, 0.0
    return True, _fnum(u.get("total")), _fnum(r.get("uv_ret"))


def _dash_stats(rows):
    s = [r for r in rows if r.get("status") == "settled"]
    stake = sum(_fnum(r.get("stake")) for r in s)
    ret = sum(_fnum(r.get("ret")) for r in s)
    races = {}
    for r in s:
        k = (r.get("date"), r.get("jcd"), r.get("rno"))
        races[k] = races.get(k, 0) or (1 if _fnum(r.get("hit")) else 0)
    rn = len(races); rh = sum(races.values())
    # 日別累積純益
    by = {}
    for r in s:
        by[r.get("date")] = by.get(r.get("date"), 0.0) + (_fnum(r.get("ret")) - _fnum(r.get("stake")))
    cum = []; c = 0.0
    for d in sorted(by):
        c += by[d]; cum.append(c)
    return dict(picks=len(s), races=rn, rhit=rh, rhitpct=(rh/rn*100 if rn else 0),
                stake=stake, ret=ret, net=ret-stake, roi=(ret/stake*100 if stake else 0), cum=cum)


def _yen(n):
    n = round(n)
    return ("−¥" if n < 0 else "¥") + "{:,}".format(abs(int(n)))


def _spark(cumA, cumB):
    W, H, pad = 640, 150, 30
    allv = list(cumA) + list(cumB) + [0.0]
    if len(allv) <= 1:
        return '<div class="tsub" style="padding:8px">データがたまると累積収支グラフが出ます。</div>'
    mn, mx = min(allv), max(allv); rng = (mx - mn) or 1
    idx = max(len(cumA), len(cumB), 2)
    def X(i): return pad + (W - pad - 8) * (0 if idx < 2 else i/(idx-1))
    def Y(v): return 12 + (H - pad) * (1 - (v - mn)/rng)
    def line(pts, col):
        if not pts:
            return ""
        d = " ".join(("M" if i == 0 else "L") + "%.1f %.1f" % (X(i), Y(v)) for i, v in enumerate(pts))
        return '<path d="%s" fill="none" stroke="%s" stroke-width="2.4"/><circle cx="%.1f" cy="%.1f" r="3.5" fill="%s"/>' % (d, col, X(len(pts)-1), Y(pts[-1]), col)
    z = Y(0)
    return ('<svg viewBox="0 0 %d %d" width="100%%" style="max-width:%dpx">'
            '<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="#dbe2ea" stroke-dasharray="4 4"/>'
            '<text x="%d" y="%.1f" text-anchor="end" font-size="10" fill="#8a97a5">0</text>'
            '%s%s</svg>') % (W, H, W, pad, z, W-8, z, pad-5, z+4,
                             line(cumA, "#3a5bd0"), line(cumB, "#1c7a38"))


def _dash_table(rows, kind):
    s = [r for r in rows if r.get("status") == "settled"][-16:][::-1]
    if not s:
        return '<div class="tsub" style="padding:6px">まだ記録がありません。</div>'
    h = '<table><tr><th>日</th><th>場</th><th>R</th><th>買い目</th><th>結果</th><th>払戻</th></tr>'
    for r in s:
        win = _fnum(r.get("hit"))
        d = str(r.get("date", "")); md = d[4:6] + "/" + d[6:8] if len(d) >= 8 else d
        ven = _VEN.get(int(r.get("jcd", 0)) if str(r.get("jcd", "")).isdigit() else 0, r.get("jcd"))
        act = ""
        if kind == "hit" and r.get("actual") and not win:
            act = ' <span class="tsub">(' + str(r.get("actual")) + ')</span>'
        h += ('<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td>'
              '<td class="%s">%s%s</td><td>%s</td></tr>') % (
            md, ven, r.get("rno"), r.get("combo"),
            "hit" if win else "miss", "的中" if win else "—", act,
            _yen(_fnum(r.get("ret"))) if win else "—")
    return h + "</table>"


_DASH_CSS = """
*{box-sizing:border-box}body{margin:0;background:#eef1f4;color:#12263a;
font-family:-apple-system,"Hiragino Kaku Gothic ProN",sans-serif;padding:16px}
h1{font-size:19px;margin:0 0 2px}.sub{color:#5b6b7d;font-size:12.5px;margin-bottom:14px}
.bar{margin-bottom:12px}.bar a{background:#3a5bd0;color:#fff;text-decoration:none;border-radius:8px;padding:8px 14px;font-size:13px;font-weight:700}
.bar a.g{background:#e7edf5;color:#12263a;margin-left:8px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}
@media(max-width:720px){.grid{grid-template-columns:1fr}}
.card{background:#fff;border:1px solid #dbe2ea;border-radius:14px;padding:16px}
.card h2{font-size:15px;margin:0 0 2px;display:flex;align-items:center;gap:8px}
.dot{width:10px;height:10px;border-radius:50%}
.tag{font-size:11px;color:#5b6b7d;font-weight:600}
.kpis{display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px;margin-top:12px}
.kpi{background:#f4f7fa;border:1px solid #dbe2ea;border-radius:10px;padding:10px}
.kpi .lab{font-size:11px;color:#5b6b7d}.kpi .val{font-size:20px;font-weight:800;margin-top:2px}
.good{color:#129b63}.bad{color:#c0392b}
.small{font-size:11.5px;color:#5b6b7d;margin-top:8px}
.chartwrap{background:#fff;border:1px solid #dbe2ea;border-radius:14px;padding:16px;margin-top:14px}
.legend{font-size:12px;color:#5b6b7d;margin-bottom:6px}
.legend b{display:inline-block;width:12px;height:3px;border-radius:2px;vertical-align:middle;margin-right:5px}
table{width:100%;border-collapse:collapse;margin-top:8px;font-size:12px}
th,td{border-bottom:1px solid #dbe2ea;padding:6px;text-align:right;white-space:nowrap}
th:first-child,td:first-child,th:nth-child(2),td:nth-child(2){text-align:left}
.hit{color:#1c7a38;font-weight:700}.miss{color:#8a97a5}.tsub{color:#8a97a5}
.err{color:#7a5b12;font-size:12px}
details summary{cursor:pointer;color:#3a5bd0;font-size:12.5px;margin-top:8px}
"""


def _card(title, color, tag, rows):
    if rows is None:
        st = None
    else:
        st = _dash_stats(rows)
    if st is None:
        inner = '<div class="err">台帳がまだありません。ワークフローが1回動くと表示されます。</div>'
        return ('<div class="card"><h2><span class="dot" style="background:%s"></span>%s '
                '<span class="tag">%s</span></h2>%s</div>' % (color, title, tag, inner)), []
    roic = "good" if st["roi"] >= 100 else "bad"
    netc = "good" if st["net"] >= 0 else "bad"
    kind = "hit" if "的中" in title else "ho"
    kpis = ('<div class="kpis">'
            '<div class="kpi"><div class="lab">レース数(買い)</div><div class="val">%s</div></div>'
            '<div class="kpi"><div class="lab">的中率(レース)</div><div class="val">%.1f%%</div></div>'
            '<div class="kpi"><div class="lab">回収率</div><div class="val %s">%.1f%%</div></div>'
            '<div class="kpi"><div class="lab">投資</div><div class="val" style="font-size:15px">%s</div></div>'
            '<div class="kpi"><div class="lab">払戻</div><div class="val" style="font-size:15px">%s</div></div>'
            '<div class="kpi"><div class="lab">純益</div><div class="val %s" style="font-size:15px">%s</div></div>'
            '</div>') % (st["races"], st["rhitpct"], roic, st["roi"],
                         _yen(st["stake"]), _yen(st["ret"]), netc, _yen(st["net"]))
    sub = '<div class="small">精算 %d点 / 的中レース %d/%d</div>' % (st["picks"], st["rhit"], st["races"])
    tbl = '<details><summary>最近の買い目を見る</summary>%s</details>' % _dash_table(rows, kind)
    html = ('<div class="card"><h2><span class="dot" style="background:%s"></span>%s '
            '<span class="tag">%s</span></h2>%s%s%s</div>' % (color, title, tag, kpis, sub, tbl))
    return html, st["cum"]


@app.get("/dashboard")
def dashboard():
    ho = _gh_ledger("ho_ledger.csv")
    hit = _gh_ledger("hit_ledger.csv")
    cardA, cumA = _card("高オッズEV", "#3a5bd0", "1-4/1-5・オッズ≥20・EV≥1.2", ho)
    cardB, cumB = _card("的中(見送り)", "#1c7a38", "GBM上位2点・自信度上位20%", hit)
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y-%m-%d %H:%M")
    html = ('<!doctype html><html lang="ja"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta http-equiv="refresh" content="300">'
            '<title>競艇AI ダッシュボード</title><style>%s</style></head><body>'
            '<h1>&#128675; 競艇AI ダッシュボード</h1>'
            '<div class="sub">高オッズEV と 的中(見送り) の前向き記録。GitHubの台帳から取得。'
            '控除率25%%の壁を越えられるかを実測で追う道具です。更新: %s（5分ごと自動）</div>'
            '<div class="bar"><a href="/dashboard">&#8635; 最新に更新</a>'
            '<a class="g" href="/today">今日の買い目予想</a>'
            '<a class="g" href="/trifecta">&#127919; 3連単 的中率重視</a>'
            '<a class="g" href="/highodds">手動で1レース判定</a></div>'
            '<div class="grid">%s%s</div>'
            '<div class="chartwrap"><div class="legend">'
            '<span><b style="background:#3a5bd0"></b>高オッズ 累積収支</span>&nbsp;&nbsp;'
            '<span><b style="background:#1c7a38"></b>的中 累積収支</span>'
            '&nbsp;&nbsp;<span class="tsub">（0円ラインより上＝プラス）</span></div>%s</div>'
            '</body></html>') % (_DASH_CSS, now, cardA, cardB, _spark(cumA, cumB))
    return HTMLResponse(html)


# ==================== /today 予想生成をRender常駐で自動化（cron非依存）====================
# daily-predict(GitHub cron)が飛んでも /today が固まらないよう、Render常駐スレッドが約20分ごとに
# 当日の未開催レースを再評価して買い目を作り直す。表示はこのRender生成を優先し、無ければGitHubにフォールバック。
import threading as _threading_today  # noqa
_TODAY_CACHE = {"hd": None, "generated_at": None, "races": None}
_today_lock = _threading_today.Lock()


def generate_today_picks():
    now = _tri_now()
    hd = now.strftime("%Y%m%d")
    day0 = now.date()
    try:
        data = fetch_openapi(hd)
    except Exception:
        return 0
    if not data:
        return 0
    out = []
    for jcd in range(1, 25):
        for rno in range(1, 13):
            rc = find_race(data, jcd, rno)
            if rc is None:
                continue
            ex, tri = _payouts(rc)
            if ex is not None:      # 確定済み=未開催でない
                continue
            closed = _tri_parse_closed(_tri_closed_at(rc), day0)
            if closed is None:
                continue
            if (closed - now).total_seconds() <= 0:   # 締切済みは出さない
                continue
            boats = extract_boats(rc)
            power = predict_power(boats)
            conf, gap = _conf_gap(power)
            if conf < 0.12 or gap < 0.30:   # 安いゲートで先に弾く(オッズ取得を節約)
                continue
            odds_map = fetch_exacta_odds(jcd, rno, hd)
            if not odds_map:
                continue
            res = highodds_pick(boats, odds_map, 20.0, 1.20, 0.05, 0.12, 0.30, 2, {"1-4", "1-5"})
            if res["decision"] != "買い" or not res.get("picks"):
                continue
            out.append({"jcd": jcd, "rno": rno,
                        "closed_at": closed.strftime("%Y-%m-%dT%H:%M:00+09:00"),
                        "ho": {"decision": "買い",
                               "picks": [{"combo": p["combo"], "odds": p["odds"], "EV": p["EV"]} for p in res["picks"]]}})
    with _today_lock:
        _TODAY_CACHE["hd"] = hd
        _TODAY_CACHE["generated_at"] = now.strftime("%Y-%m-%d %H:%M")
        _TODAY_CACHE["races"] = out
    return len(out)


def _today_loop():
    while True:
        try:
            if 8 <= _tri_now().hour <= 23:
                generate_today_picks()
        except Exception as e:
            print("[today-gen]", e, flush=True)
        time.sleep(1200)


@app.get("/api/today/gen")
def api_today_gen():
    """手動で当日の買い目を今すぐ再生成する。"""
    n = generate_today_picks()
    return {"ok": True, "buys": n, "generated_at": _TODAY_CACHE.get("generated_at")}


@app.get("/today")
def today_page():
    now_dt = dt.datetime.now(dt.timezone(dt.timedelta(hours=9)))
    hd_today = now_dt.strftime("%Y%m%d")
    now = now_dt.strftime("%Y-%m-%d %H:%M")
    d = None
    with _today_lock:
        if _TODAY_CACHE.get("hd") == hd_today and _TODAY_CACHE.get("races") is not None:
            d = {"hd": _TODAY_CACHE["hd"], "generated_at": _TODAY_CACHE.get("generated_at"),
                 "races": list(_TODAY_CACHE["races"])}
    if d is None:
        d = _gh_json("today_picks.json")
    head = ('<!doctype html><html lang="ja"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta http-equiv="refresh" content="600">'
            '<title>今日の高オッズEV買い目</title><style>%s'
            '.rowsec{background:#fff;border:1px solid #dbe2ea;border-radius:14px;padding:14px;margin-top:14px}'
            '.pill{display:inline-block;padding:2px 8px;border-radius:12px;font-size:11px;font-weight:700;color:#fff}'
            '.pbuy{background:#3a5bd0}'
            '.combo{font-weight:700;font-size:15px}</style></head><body>'
            '<h1>&#127919; 今日の高オッズEV買い目</h1>'
            '<div class="sub" style="margin-top:-6px">条件＝1号艇軸(1-4/1-5)・オッズ≥20倍・EV≥1.2 のみ表示</div>') % _DASH_CSS
    bar = ('<div class="bar"><a href="/today">&#8635; 最新に更新</a>'
           '<a class="g" href="/trifecta">&#127919; 3連単 的中率重視</a>'
           '<a class="g" href="/final">&#128337; 締切5分前 自動判定</a>'
           '<a class="g" href="/undervalue">&#127775; 過小評価キー</a>'
           '<a class="g" href="/dashboard">成績ダッシュボード</a>'
           '<a class="g" href="/highodds">手動で1レース判定</a></div>')
    if d is None:
        body = ('<div class="sub">まだ今日の予想がありません。Render常駐が約20分ごとに自動生成します'
                '（起動直後は数分お待ちを）。更新: %s</div>' % now)
        return HTMLResponse(head + bar + body + "</body></html>")
    gen = d.get("generated_at", "?"); hd = d.get("hd", "")
    races = d.get("races") or []

    def _hhmm(r):
        ca = str(r.get("closed_at") or "")
        return ca.split("T")[1][:5] if "T" in ca else ca[:5]
    now_hm = now_dt.strftime("%H:%M")
    # 高オッズEVが「買い」かつ締切がまだ先のレースだけ抽出し、締切順に
    buys = [r for r in races if r.get("ho") and r["ho"].get("decision") == "買い"
            and r["ho"].get("picks") and _hhmm(r) > now_hm]
    buys.sort(key=lambda r: str(r.get("closed_at") or "z"))

    def ven(j):
        try:
            return _VEN.get(int(j), j)
        except Exception:
            return j

    def render_rows(rows):
        h = ('<table><tr><th>締切</th><th>場</th><th>R</th>'
             '<th style="text-align:left">買い目（オッズ / EV）</th></tr>')
        for r in rows:
            ca = str(r.get("closed_at") or "")
            ct = ca[11:16] if len(ca) >= 16 else ca
            ps = " / ".join('<span class="combo">%s</span> <span class="tsub">%sx&nbsp;EV%s</span>'
                            % (p["combo"], p["odds"], p["EV"]) for p in r["ho"]["picks"])
            h += ('<tr><td>%s</td><td>%s</td><td>%s</td>'
                  '<td style="text-align:left"><span class="pill pbuy">買い</span> %s</td></tr>') % (
                  ct, ven(r["jcd"]), r["rno"], ps)
        return h + "</table>"

    ho_n = len(buys)
    sub = ('<div class="sub">%s の未開催レース。高オッズEVモデルの「買い」%d件。'
           '予想生成: %s（Render常駐が約20分ごとに自動生成・締切済みは自動で除外）。'
           '<br><span class="tsub">※オッズは生成時点の値。締切直前が最終値なので、賭ける直前に「手動で1レース判定」で再確認を。'
           '控除率25%%の壁は不変で、これは勝ちを保証しません。実弾ゼロで通算回収率を測る道具です。</span>'
           '更新: %s</div>') % (hd, ho_n, gen, now)
    if not buys:
        table = ('<div class="rowsec"><div class="tsub">今のところ高オッズEVの「買い」推奨はありません'
                 '（全レース見送り）。時間をおくと更新されます。</div></div>')
    else:
        table = '<div class="rowsec">' + render_rows(buys) + '</div>'
    legend = ('<div class="small">高オッズEV＝焼き込み条件付きロジットで各艇のP(1着)を出し、'
              '1号艇軸の 1-4/1-5 に絞って オッズ≥20倍 かつ EV(=P×オッズ)≥1.2 の点だけを「買い」。1レース最大2点。</div>')
    return HTMLResponse(head + bar + sub + table + legend + "</body></html>")


# ==================== 🎯 3連単 的中率重視モデル（既存とは別建て）====================
# 半年超(13か月・54,831R)ウォークフォワードBTの最適設定を適用:
#   自信度「上位約5%」ゲート(=conf≥0.18, 学習データ95分位) / 上位5点 / 1レース総額1000円。
#   BTのOOS実績: 的中率≒48% / 回収率≒83%(均等), 確率比例で≒85%。※どれも100%未満(控除率25%の壁)。
# 買い目の順位付けは本サイト共通の焼き込みモデル(logit)→Plackett-Luceで120通り。
import itertools as _it
_TRI_PERMS = list(_it.permutations([1, 2, 3, 4, 5, 6], 3))  # 120通り
TRI_CONF_GATE = 0.18   # 自信度ゲート（学習データ95分位＝上位約5%のレースだけ買う＝見送り多め）
TRI_N = 5              # 買い目数（BTバランス最適）
TRI_TOTAL = 1000.0     # 1レース総額


def trifecta_probs_pl(power):
    """{frame:P(1着)} → 120通り {(i,j,k):P}（Plackett-Luce, 正規化）。"""
    out = {}
    for (i, j, k) in _TRI_PERMS:
        pi = power.get(i, 0.0); pj = power.get(j, 0.0); pk = power.get(k, 0.0)
        d1 = 1.0 - pi; d2 = 1.0 - pi - pj
        out[(i, j, k)] = pi * (pj / d1) * (pk / d2) if (d1 > 1e-9 and d2 > 1e-9) else 0.0
    s = sum(out.values()) or 1.0
    return {c: v / s for c, v in out.items()}


def fetch_trifecta_odds(jcd, rno, hd):
    """boatrace.jp から3連単オッズ(120通り)best-effort。失敗時 None。
    2連単(odds2tf)と同じ row-major 構造を3連単(odds3t)へ拡張。"""
    url = f"https://boatrace.jp/owpc/pc/race/odds3t?rno={rno}&jcd={jcd:02d}&hd={hd}"
    try:
        r = requests.get(url, headers=UA, timeout=15); r.raise_for_status()
    except Exception:
        return None
    soup = BeautifulSoup(r.text, "lxml")
    vals = []
    for c in soup.select("td.oddsPoint"):
        t = c.get_text(strip=True).replace(",", "")
        try:
            vals.append(float(t))
        except ValueError:
            vals.append(None)
    if len(vals) < 120:
        return None
    vals = vals[:120]
    # 各1着(列)の (2着,3着) を昇順で20通り。cellは20行×6列の row-major。
    pairs_by_first = {f: [(j, k) for j in range(1, 7) if j != f
                          for k in range(1, 7) if k != f and k != j] for f in range(1, 7)}
    odds = {}; idx = 0
    for row_i in range(20):
        for first in range(1, 7):
            j, k = pairs_by_first[first][row_i]
            odds[(first, j, k)] = vals[idx]; idx += 1
    return {f"{a}-{b}-{c}": v for (a, b, c), v in odds.items()}


def _tri_stars(conf):
    if conf >= 0.28: return 5
    if conf >= 0.23: return 4
    if conf >= 0.18: return 3
    if conf >= 0.13: return 2
    return 1


def _tri_reason(boats, power, top):
    bynum = {b["frame"]: b for b in boats}
    h = max(power.items(), key=lambda kv: kv[1])[0]
    hb = bynum.get(h, {})
    feats = []
    if int(hb.get("course") or h) == 1: feats.append("イン(1コース)")
    if _num(hb.get("nat"), 0) >= 6.0: feats.append(f"全国勝率{hb.get('nat')}")
    if hb.get("st") is not None and _num(hb.get("st"), 9) <= 0.16: feats.append(f"ST{hb.get('st')}")
    if hb.get("ex") is not None: feats.append(f"展示{hb.get('ex')}")
    seconds = sorted({c[1] for c, _ in top}); thirds = sorted({c[2] for c, _ in top})
    return (f"{h}号艇を本命（{'・'.join(feats) if feats else '総合評価が最上位'}）。"
            f"2着候補は{'・'.join(map(str, seconds))}号艇、3着候補は{'・'.join(map(str, thirds))}号艇。"
            f"上位の的中確率が近いため{len(top)}点に分散。自信度が基準を超えたレースのみ購入(それ以外は見送り)。")


def trifecta_pick(boats, odds_map):
    power = predict_power(boats)
    conf, gap = _conf_gap(power)
    honmei = max(power.items(), key=lambda kv: kv[1])[0]
    ranked = sorted(trifecta_probs_pl(power).items(), key=lambda kv: kv[1], reverse=True)
    if conf < TRI_CONF_GATE:
        return {"decision": "見送り", "stars": _tri_stars(conf), "conf": round(conf, 4),
                "gap": round(gap, 4), "honmei": honmei, "picks": [], "total": 0,
                "reason": f"自信度{conf*100:.1f}%が基準{TRI_CONF_GATE*100:.0f}%未満。的中率重視は本命が堅いレースだけ買う設計のため見送り。"}
    each = max(100, round(TRI_TOTAL / TRI_N / 100) * 100)   # 200円
    top = ranked[:TRI_N]
    picks = []; hit_sum = 0.0
    for (combo, p) in top:
        cs = f"{combo[0]}-{combo[1]}-{combo[2]}"
        o = odds_map.get(cs) if odds_map else None
        picks.append({"combo": cs, "P": round(p, 4), "hit_pct": round(p * 100, 1),
                      "odds": o, "stake": each, "payout": (int(round(each * o)) if o else None)})
        hit_sum += p
    return {"decision": "買い", "stars": _tri_stars(conf), "conf": round(conf, 4), "gap": round(gap, 4),
            "honmei": honmei, "picks": picks, "total": each * len(picks),
            "hit_sum_pct": round(hit_sum * 100, 1), "reason": _tri_reason(boats, power, top)}


# ---- 中オッズEV（記録のみの影バケット・2026-09-07 追加）----
# ユーザ着眼「20〜40倍くらいの中オッズなら結構当たるのでは」を前向きに検証する枠。
# 過去249日(38,512R)の実測では、中オッズ狙いそのものには妙味が無い:
#   モデルP帯別の回収率(全120組を1点買い) = P<0.5%(大穴):55.6% / 1-2%(≒70倍):73.4%
#   / 2-3%(≒40倍):74.1% / 3-5%(≒26倍):77.3% / 5-8%(≒16倍):76.2% / 12%+(≒7倍):86.8%
#   ＝控除率25%の壁(75%)がほぼそのまま出る。的中率が上がるぶん配当が下がるだけで回収率は動かない。
#   人気順の帯で買っても 1位81.5% / 3-8位76.5% / 11-20位72.5% と全部100%割れ。
#   唯一はっきりした歪みは「大穴が割高・本命が割安」で、方向はむしろ中オッズより本命寄り。
# ただし上記は全て「オッズを見ずに選ぶ」検証。過去に3連単オッズ盤が存在しないため、
# 「市場オッズがモデルより高い組だけ買う(EV)」は歴史的に検証不能だった＝唯一の未検証軸。
# ライブ10日の断片(的中率重視5点のオッズ記録3,361組)では
#   10〜50倍かつEV≥1.5 → 回収率102.7%(n=814・的中38) と出たが、的中38本では完全にノイズ域。
# よってここでは実弾に入れず、影バケットとして毎日記録して母数を貯める。
_MIDEV_LO, _MIDEV_HI = 10.0, 50.0   # 買う市場オッズの帯
_MIDEV_EV = 1.5                     # 期待値フロア(較正後P × オッズ)
_MIDEV_N = 5                        # 最大点数
# v91(2026-09-20 藤田指示「1点千円」): 200 → 1000。
#   実際に賭けている額は1点1,000円で、コードの200円は実態と5倍ずれていた。
#   画面の投資/払戻/収支が実際の1/5で表示されていたのを是正する(回収率・的中率は比率なので不変)。
#   ※v89として一度用意したが GitHub へ未反映だったため、v90(オッズ板保存)の上に再適用。
#   ⚠ _MIDEV_DAILY_MAX(1日10レース上限)は _MIDEV_DISPLAY 経路では効いていない
#     (_midev_today_block_disp は「上限なし・締切順」、_cpk も live を見ない)。
#     現行の gap>=0.5 は1日9〜25レース(平均12.8)なので、1日9,000〜25,000円になる。
_MIDEV_UNIT = 1000                  # 1点あたりの実際の賭け金
# 1日に実弾で買う上限レース数。これが無いと危険:
#   ライブ実測では EV≥1.5 の条件は「判定レースの約半分」で成立する。120通り全部から探す本番では
#   1日50〜70レース＝1日3〜5万円規模になり、まだ勝ちが証明されていない賭けに月100万円級を投じることになる。
#   そこで「その日の早い者勝ちで上限レースまでを実弾、それ以降は記録のみ」にして、
#   1日の上限を _MIDEV_DAILY_MAX × _MIDEV_N × _MIDEV_UNIT = 10,000円 に固定する。
#   上限を超えた分も台帳には残るので、検証用の母数は減らない。
_MIDEV_DAILY_MAX = 10

# モデルP の較正テーブル（2026-09-07・249日/4,621,440組で実測）。
#   trifecta_probs_pl が出す確率は実際の的中率より 11〜18% 高く出る（過大申告）:
#     P 1-2%帯 実測/予測=0.885 / 2-3%:0.872 / 3-4%:0.926 / 4-5%:0.912 / 5-6%:0.881
#     / 6-8%:0.883 / 8-10%:0.890 / 10-15%:0.864 / 15%+:0.816
#   EV = P×オッズ なので、較正しないと期待値も同じ倍率で水増しされる（EV1.5 は実質1.3程度）。
#   ここでは較正後のPで判定し、生のEVも併記して後から比較できるようにする。
_P_CALIB = ((0.005, 1.00), (0.01, 1.00), (0.02, 0.885), (0.03, 0.872), (0.04, 0.926),
            (0.05, 0.912), (0.06, 0.881), (0.08, 0.883), (0.10, 0.890), (0.15, 0.864))
_P_CALIB_TAIL = 0.816


def calib_p(p):
    """モデルの3連単確率を実測ベースに引き戻す。"""
    try:
        p = float(p)
    except (TypeError, ValueError):
        return 0.0
    for hi, mul in _P_CALIB:
        if p <= hi:
            return p * mul
    return p * _P_CALIB_TAIL


def midev_pick(boats, odds_map):
    """中オッズ(10〜50倍)かつモデル期待値の高い組を最大5点。記録専用・実弾ではない。"""
    if not odds_map:
        return {"decision": "見送り", "picks": [], "total": 0, "reason": "オッズ未取得"}
    power = predict_power(boats)
    tri = trifecta_probs_pl(power)
    cands = []
    for ijk, p in tri.items():
        cs = f"{ijk[0]}-{ijk[1]}-{ijk[2]}"
        o = odds_map.get(cs)
        if not o:
            continue
        try:
            o = float(o)
        except (TypeError, ValueError):
            continue
        if not (_MIDEV_LO <= o <= _MIDEV_HI):
            continue
        pc = calib_p(p)
        ev = pc * o                 # 較正後の期待値（判定に使う）
        ev_raw = p * o              # 生のモデルEV（比較用に記録）
        if ev < _MIDEV_EV:
            continue
        cands.append({"combo": cs, "P": round(p, 4), "Pc": round(pc, 4), "odds": o,
                      "ev": round(ev, 2), "ev_raw": round(ev_raw, 2), "stake": _MIDEV_UNIT})
    cands.sort(key=lambda x: x["ev"], reverse=True)
    picks = cands[:_MIDEV_N]
    if not picks:
        return {"decision": "見送り", "picks": [], "total": 0,
                "reason": f"{int(_MIDEV_LO)}〜{int(_MIDEV_HI)}倍で較正後EV≥{_MIDEV_EV}の組が無いため見送り。"}
    return {"decision": "買い", "picks": picks, "total": _MIDEV_UNIT * len(picks),
            "reason": (f"{int(_MIDEV_LO)}〜{int(_MIDEV_HI)}倍かつ較正後EV≥{_MIDEV_EV}の組を"
                       f"EV上位{len(picks)}点。記録のみ(実弾ではない)。")}


# v78(2026-09-18 藤田指示「並行して検証したい」): D案＝回収率が一番良い帯として見つけた
#   「市場オッズ10〜15倍 × 較正EV≥1.2 の較正EV上位3点」を C案と並行で記録・精算する。1点200円(v157から1点1,000円)。
#   検証(2026 1-9月・ポセイドン最終オッズ 29日): ROI約103%・大穴3本抜き93.6%・的中率約9%・最大連敗約41。
#     C案midev(10-50倍)より回収率・変動・連敗すべて上。ただし大穴3本抜き93.6%＝まだ100%未満＝利益は未実証。
#     詳細は project doc [[boat-race-bestroi-lowmid-0918]]。前向きに実配当で確認する枠。
# v158(2026-10-01 藤田「D案とF案も実際のデータが溜まってる。レースをさらに絞れば回収率上がるのでは？」):
#   D案を 10〜15倍 → 12〜13.9倍 に絞る。
#   根拠（ポセイドン最終オッズで作り直し 8/20〜9/30・公式配当・1点1,000円）:
#     10〜15倍 611点 117.3%（前半 91.9%・後半 141.4%）→ 12〜13.9倍 262点 128.5%（大穴3本抜き112.6%・前半111.6%・後半144.6%）。
#     実弾記録 9/18〜9/29（判定時オッズ）: 12〜14倍 85点・的中11・144.2%（大穴3本抜き89.4%）／10〜12倍 53.6%／14〜15倍 58.1%。
#     週別6週のうち5週で94%以上（1週は的中0）。
#   ⚠ 12〜14倍が良い理由ははっきりしない。帯は実弾記録を見たあとに選んだ（前半の作り直しでも同じ向きは確認）。週次検証で前向きに確かめる。
_DROI_LO, _DROI_HI = 12.0, 13.9
_DROI_EV = 1.2
_DROI_N = 3
# v157(2026-10-01 藤田指示「D案を1点1,000円に修正」): 200円→1,000円。v156までの台帳の行は1点200円のまま(各買い目の stake に記録済み)。
_DROI_UNIT = 1000
# v170(2026-10-07 藤田「G案とD案もう買い目に出さなくて良いよ」): D案は記録のみに戻す（判定・精算・台帳は続ける）。
#   True に戻せば v169 と同じ（実弾の枠・カードの買い目・結果行に出る）。
_D_LIVE = False


def bestroi_pick(boats, odds_map):
    """D案(並行検証): 市場オッズ10〜15倍 かつ 較正EV(=calib_p×オッズ)≥1.2 の較正EV上位3点。1点_DROI_UNIT円(v157〜1,000円)。"""
    if not odds_map:
        return {"decision": "見送り", "picks": [], "total": 0, "reason": "オッズ未取得"}
    power = predict_power(boats)
    tri = trifecta_probs_pl(power)
    cands = []
    for ijk, p in tri.items():
        cs = f"{ijk[0]}-{ijk[1]}-{ijk[2]}"
        o = odds_map.get(cs)
        if not o:
            continue
        try:
            o = float(o)
        except (TypeError, ValueError):
            continue
        if not (_DROI_LO <= o <= _DROI_HI):
            continue
        pc = calib_p(p)
        ev = pc * o
        if ev < _DROI_EV:
            continue
        cands.append({"combo": cs, "P": round(p, 4), "Pc": round(pc, 4), "odds": o,
                      "ev": round(ev, 2), "stake": _DROI_UNIT})
    cands.sort(key=lambda x: x["ev"], reverse=True)
    picks = cands[:_DROI_N]
    if not picks:
        return {"decision": "見送り", "picks": [], "total": 0,
                "reason": f"{_DROI_LO:g}〜{_DROI_HI:g}倍で較正EV≥{_DROI_EV}の組が無いため見送り。"}
    return {"decision": "買い", "picks": picks, "total": _DROI_UNIT * len(picks),
            "reason": (f"{_DROI_LO:g}〜{_DROI_HI:g}倍で較正EV≥{_DROI_EV}の較正EV上位{len(picks)}点(D案・1点{_DROI_UNIT}円)。")}


# ============ v100(2026-09-21 藤田指示「混ぜた確率でEV≥1.00を実践で行く」): F案＝改良モデル×市場の合成EV ============
#   背景: 今のモデル(predict_power→Plackett-Luce)は「1着の強さ」を2着・3着に使い回すため、
#     2着・3着で本命(特に1コース)を大きく過大評価していた(2026/1〜9・40,692R実測:
#     1コースの2着 予測58.5%→実際38.1%、3着 64.8%→31.8%)。
#   改良モデル: 着順ごとに別の式(条件付きロジット)で、今のスコア＋コース別補正＋12要素。
#     学習 1/1〜5/31(23,127R)・検証 6/1〜9/20(17,565R)で、実際の結果に付ける確率が今のモデルの×1.22。
#   合成: 市場の確率(3連単オッズの逆数を正規化)と対数で重み付け合成。重みは 8/20〜9/4 の最終オッズで決定
#     (改良モデル0.205 / 市場0.853)。検証 9/5〜9/20 でも崩れず。
#   買い方: 10〜150倍 かつ 合成EV(合成確率×オッズ)≥1.00 の組を全部、1点1,000円。点数の上限なし。
#     最終オッズでの32日実測: 1,271点(1日約40点)・的中41・回収率195.2%(前半184%/後半244%)・95%区間87〜248%。
#   ⚠ 検証は「最終オッズ」。実際は締切5〜10分前のオッズで判定する。判定時オッズでの検証は
#     commit-odds3t.yml で data/odds3t/ に貯めてから行う。係数はここに固定(学習し直すときは丸ごと差し替える)。
#   A〜E案の判定には使っていない(それらは今のモデルで条件を調整してきたため)。
#   詳細は project doc [[boat-race-model-upgrade-results-0921]]。
_F_NEW = ["nat2", "nat3", "loc3", "mot3", "boat2", "avgst", "ex_rel", "st_rel", "fl", "age", "wt", "cls"]
_F_ZP = {"nat2": [33.014976, 13.916647], "nat3": [49.661723, 16.718355], "loc3": [44.407578, 24.814433], "mot3": [47.987748, 15.613981], "boat2": [31.973989, 10.954146], "avgst": [0.160273, 0.030005], "ex_rel": [0.0, 0.051446], "st_rel": [-0.0, 0.081788], "fl": [0.145436, 0.362577], "age": [38.972983, 10.711521], "wt": [52.06638, 2.711014], "cls": [0.548594, 0.307498]}
_F_W = {
    1: [1.119728, 0.378347, 0.468870, 0.381099, 0.047261, -0.708148, 0.089964, -0.294929, 0.056549, -0.047882, 0.020134, -0.129659, -0.017598, -0.038043, -0.062511, -0.090141, 0.024366, -0.021794],
    2: [0.994770, 1.228571, 1.175194, 0.934527, 0.808832, 0.396147, -0.143609, -0.063505, 0.042820, -0.063621, 0.006910, -0.054353, 0.047410, -0.019946, -0.037072, -0.001717, 0.053080, -0.015217],
    3: [0.985629, 1.514337, 1.605853, 1.555598, 1.537601, 1.394488, -0.344109, 0.133104, 0.041327, -0.058322, 0.002869, -0.020649, 0.083621, -0.016039, -0.030364, -0.005353, 0.026958, -0.023572],
}   # 並び: [今のスコア(log P1着), 2〜6コース(1コース基準), *_F_NEW]
_F_BLEND = (0.205022, 0.853015)   # (改良モデル, 市場)
_F_LO, _F_HI = 10.0, 150.0
_F_EV = 1.00
_F_UNIT = 1000
# v101(2026-09-21 藤田指示「B案を記録のみのバケットにして」): B案(≥40混戦)は実弾から外し記録のみ。
#   判定・買い目・精算の記録はそのまま続く(比較できるように)。A案は実弾のまま(買い目はB案と共通)。
_B_LIVE = False
# v124(2026-09-23 藤田指示「そうして」＝F案を記録のみ・B案を実弾に戻す): B案の買い目は A案と共通で、
#   v85 の「オッズ150倍以下 かつ 1点EV≥1.5」の点だけ（_UV_LEG_ODDS_CAP/_UV_LEG_EV_FLOOR）。
#   根拠: uvp_both 8/28〜9/22 266R・的中16・実払戻で253.2%（大穴3本抜き132.3・上位3日除外109.9・日95%下限92.3）。
#   ただし閾値1.5は同じ期間で選んだ。条件を決めた後(9/19〜)は26R・的中1・99.4%。[[boat-race-uvp-both-vs-f-0923]]
_B_LIVE = True
# v151(2026-10-01 藤田相談「どうしたらいいかな」→ B案を記録のみへ): 実弾466R・86.3%（−123,318円）。
#   9/21以降は53R・的中0。買い方を変えても（8点全部なら8/28〜223R 79.0%）100%に届かず、優位性が見えない。
#   A案と同じ買い目なので、A案に「買い」が出たレースは引き続き買う。判定・記録・精算は継続。[[boat-race-ab-review-1001]]
_B_LIVE = False
# v107(2026-09-21 藤田指示「C案を実弾から外して記録のみに」): 条件を決めた後(9/19〜)26連敗、
#   判定後に払戻が判定時オッズの約0.77倍へ下がる、最終オッズ30日で104%(前半59.7%)。記録と精算は継続。
_C_LIVE = False
# ⚠ 2026-09-21 検証のやり直しで、上の「195.2%」は 8/28・8/29 の壊れたオッズファイル(保存オッズが実払戻の約1.3倍)に
#   依存していたと判明。2日を除き実払戻で精算すると 30日 124.3%(前半7.3%/後半244.4%・95%区間47〜225%)、
#   合成の重みを決め直すと改良モデル0.057/市場0.991＝市場に上乗せできる情報はほぼ無い。
#   よって F案は「記録のみ」で開始し、判定時オッズで前向きに確かめる。実弾にするときは True にするだけ。
_F_LIVE = True    # v101(2026-09-21 藤田指示「F案を実際に買う枠に」): 実弾に切り替え
# v124(2026-09-23): F案を記録のみに戻す。実弾34R・54.2%、買い目の99%が「モデル確率÷市場確率≥2」＝モデルの過大評価に乗っている。
#   [[boat-race-fplan-filters-0923]]。判定・記録・精算は継続。
_F_LIVE = False
# v159(2026-10-02 藤田指示「F案を記録から実際に買うに戻して」): 実弾に戻す。買い目は v158 のまま
#   （合成EV≥1.00・10〜150倍・1点1,000円・展示で1号艇3位以下なら1号艇頭の組を外す）。
#   参考: 9/21〜10/1 v158適用 202R・530点・的中22・135.0%（大穴3本抜き80.5%）。ただし v158 の条件は同じデータで決めた。
#   [[boat-race-f-improve-1002]]
_F_LIVE = True
# v200b(2026-10-29 藤田「F案は買い目じゃなくって記録だけにした方がいいよね？」): 記録のみに戻す。
#   土台の改良モデルが市場に情報を足していない（[[boat-race-fplan-why-1026]]）うえ、v200の「1点だけのレース」も同じデータで見つけた線。
#   _F_EVAL=True で締切5分前の決定（v163〜v200の買い方）はそのまま回し、前向きの成績を記録する。実弾に戻すときは _F_LIVE=True。
_F_LIVE = False
_F_EVAL = True
_F_CLS = {"A1": 1.0, "A2": 0.66, "B1": 0.33, "B2": 0.0}
_F_COLOR = "#0b5cad"     # 濃い青（文字・枠線）
_F_BG = "#eef5fc"        # 薄い青（背景）


# v108: 「判定まで／決定まで あと○分○秒」を1秒ごとに更新する。締切13分前(判定窓の入口)を過ぎたら「判定中…」。
# v109(2026-09-21 藤田「G案はここの枠をずっと見とかないといけない？」):
#   E案・F案・G案で新しく「🟢 買い」が出たら、ブラウザの通知と音で知らせる。
#   画面は60秒ごとに自動更新されるので、決定から1分以内に届く。タブを開いておけば別の作業中でも鳴る。
#   すでに知らせた買いはブラウザに覚えておき、二重に鳴らさない。
_NOTIFY_BAR = (
    '<div class="fcard" style="border-color:#1c7a38;background:#f4fbf6;padding:8px 12px">'
    '<span class="tsub"><b>&#128276; 買いの通知</b>：E案・F案・I案で新しく「&#128994; 買い」が出たら、通知と音でお知らせします'
    '（この画面のタブを開いたままにしておいてください。60秒ごとに自動更新）。</span>　'
    '<button id="ntfBtn" onclick="ntfEnable()" style="padding:4px 12px;border-radius:8px;border:1px solid #1c7a38;'
    'background:#1c7a38;color:#fff;font-weight:700;cursor:pointer">通知をオンにする</button>'
    '　<span id="ntfState" class="tsub"></span>'
    '<br><span class="tsub">&#128241; <b>スマホ通知（v138）</b>：I案・E案・F案・O案・P案3BOX（大荒れ狙い・展示1号艇1〜3位×A級3人以上のときだけ）・I案2着広げ・波乱BOX（👑A級勝負）の「買い」は、画面を閉じていても ntfy アプリに届きます（A案はv222から記録のみのため通知なし／E・I・波乱BOXは判定時＝締切およそ7〜13分前、F・J案は締切およそ4〜6分前・v165／O案は判定時に「買い見込み」・締切約5分前に確定、P案は判定時に買い目・v212）。'
    '確認は <a href="/api/push/test">テスト通知を送る</a>。</span></div>')
_NOTIFY_SCRIPT = (
    "<script>(function(){"
    "var day=(new Date()).toISOString().slice(0,10),KEY='seenBuys-'+day;"
    "function seen(){try{return JSON.parse(localStorage.getItem(KEY)||'[]')}catch(e){return []}}"
    "function save(a){try{localStorage.setItem(KEY,JSON.stringify(a))}catch(e){}}"
    "function on(){try{return localStorage.getItem('ntfOn')==='1'}catch(e){return false}}"
    "function beep(){try{var c=new (window.AudioContext||window.webkitAudioContext)();"
    "[0,0.25].forEach(function(t){var o=c.createOscillator(),g=c.createGain();o.frequency.value=880;"
    "o.connect(g);g.connect(c.destination);g.gain.value=0.25;o.start(c.currentTime+t);o.stop(c.currentTime+t+0.18);});}catch(e){}}"
    "function state(){var b=document.getElementById('ntfBtn'),s=document.getElementById('ntfState');if(!b)return;"
    "if(on()&&window.Notification&&Notification.permission==='granted'){b.textContent='通知オン（止める）';"
    "b.style.background='#fff';b.style.color='#1c7a38';s.textContent='';}"
    "else{b.textContent='通知をオンにする';b.style.background='#1c7a38';b.style.color='#fff';"
    "s.textContent=(window.Notification&&Notification.permission==='denied')?'ブラウザで通知がブロックされています（アドレスバー左の設定から許可してください）':'';}}"
    "window.ntfEnable=function(){if(on()){try{localStorage.setItem('ntfOn','0')}catch(e){}state();return;}"
    "if(!window.Notification){alertless();return;}"
    "Notification.requestPermission().then(function(p){if(p==='granted'){try{localStorage.setItem('ntfOn','1')}catch(e){}"
    "save(cur());beep();new Notification('通知をオンにしました',{body:'新しい買いが出たらお知らせします'});}state();});};"
    "function alertless(){var s=document.getElementById('ntfState');if(s)s.textContent='このブラウザは通知に対応していません';}"
    "function cur(){var a=[];document.querySelectorAll('.buyrow[data-k]').forEach(function(e){a.push(e.getAttribute('data-k'))});return a;}"
    "var now=cur(),old=seen(),fresh=now.filter(function(k){return old.indexOf(k)<0});"
    "if(on()&&window.Notification&&Notification.permission==='granted'&&fresh.length){"
    "beep();fresh.forEach(function(k){var p=k.split('|');"
    "new Notification('🟢 買い '+p[0]+'　'+p[1],{body:p[2]+'　（'+p[3]+'）',requireInteraction:true});});}"
    "save(old.concat(fresh));state();})();</script>")

# v152: /final の新しい見た目（オレンジ×ブラウン×クリーム）。上部ダッシュボードと折りたたみ。
_HX_CSS = """
body.hx{background:#f7f0e6;color:#2b1b12;padding:0;font-family:"BIZ UDPGothic","Hiragino Kaku Gothic ProN",sans-serif}
.hx-head{background:#e8661a;color:#2b1b12;border-bottom:6px solid #4a2c1a;padding:14px 24px;display:flex;flex-wrap:wrap;align-items:center;gap:14px 28px}
.hx-h1{font-size:20px;font-weight:800}.hx-sub{font-size:12px;color:#5a2e12}
.hx-kpis{display:flex;flex-wrap:wrap;gap:6px 24px;flex:1 1 auto;justify-content:flex-end}
.hx-kpis div{display:flex;flex-direction:column}.hx-kpis span{font-size:11px;color:#5a2e12}
.hx-kpis b{font-size:22px;font-family:ui-monospace,Menlo,monospace}.hx-kpis b.hx-minus{color:#fff}.hx-kpis b.hx-plus{color:#2b1b12;background:#fff3e6;border-radius:6px;padding:0 6px}
.hx-nav{display:flex;flex-wrap:wrap;gap:8px}.hx-nav a{color:#2b1b12;background:#f9c9a3;text-decoration:none;border-radius:8px;padding:10px 12px;font-size:13px;font-weight:700}
.hx-nav a.hx-btn{background:#4a2c1a;color:#fff}
.hx-main{padding:16px 24px 40px;max-width:1400px;margin:0 auto}
.hx-sec{margin-top:22px}.hx-sec h2{font-size:20px;margin:0 0 10px}.hx-sec h2 small{font-size:12px;font-weight:400;color:#7a6352;margin-left:8px}
.hx-list{background:#fffdf9;border:1px solid #e8dccb;border-radius:12px;overflow:hidden}
.hx-row{display:grid;grid-template-columns:96px 130px 110px 1fr 120px;gap:12px;align-items:center;padding:12px 16px;border-top:1px solid #f1e7da}
.hx-row:first-child{border-top:0}.hx-skiprow{background:#f3eee8;color:#7a6a5c}.hx-skiprow .hx-race{color:#7a6a5c}.hx-ex{grid-column:1/-1;margin-top:-6px}.hx-ex>div{margin-top:0!important}.hx-buy{background:#fdebdc}
.hx-time b{display:block;font-size:19px;font-family:ui-monospace,Menlo,monospace}.hx-time .cd{font-size:12px;font-weight:700;color:#b0321e}
.hx-race{font-size:16px;font-weight:800}.hx-combos{font-size:14px;line-height:1.7}.hx-note{font-size:12px;color:#7a6352}
.hx-pl{font-size:12px;color:#7a6352;margin-right:4px}.hx-mono{font-family:ui-monospace,Menlo,monospace;font-weight:700}.hx-odds{font-size:11px;color:#7a6352;margin-left:2px}
.hx-amt{text-align:right;display:flex;flex-direction:column;gap:2px}.hx-amt b{font-family:ui-monospace,Menlo,monospace;font-size:16px}
.hx-st-buy{color:#c4500f;font-weight:800;font-size:13px}.hx-st-cand{color:#9a5b00;font-weight:800;font-size:13px}
.hx-chip{display:inline-block;color:#fff;font-size:12px;font-weight:800;padding:3px 8px;border-radius:6px;margin:1px 4px 1px 0}
.hx-wgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:10px}
.hx-wcard{background:#fffdf9;border:1px solid #e8dccb;border-radius:12px;padding:12px 14px}
.hx-wtop{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:6px}.hx-wtop span{font-size:12px;color:#7a6352}
.hx-wline{font-size:13px;line-height:1.7}.hx-wsum{font-size:13px;color:#7a6352;margin-top:4px}
.hx-tablewrap{background:#fffdf9;border:1px solid #e8dccb;border-radius:12px;overflow-x:auto}
table.hx-table{margin:0;font-size:14px}table.hx-table th{background:#f1e7da;color:#5a4334;font-size:12px;padding:9px 12px;border:0}
table.hx-table th:first-child,table.hx-table th:last-child{text-align:left}table.hx-table td{padding:10px 12px;border-bottom:1px solid #f1e7da;font-family:ui-monospace,Menlo,monospace}
table.hx-table td:first-child{font-family:inherit;white-space:normal;min-width:200px}
.hx-sq{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px}.hx-n{font-size:11px;color:#7a6352;margin-left:6px;font-family:inherit}
td.hx-cum{display:flex;align-items:center;gap:8px}.hx-bar{position:relative;width:140px;height:10px;background:#f1e7da;border-radius:5px;flex:none}
.hx-band{position:absolute;top:0;height:10px;background:#f2c9a6;border-radius:5px}.hx-100{position:absolute;left:50%;top:-3px;width:2px;height:16px;background:#2b1b12}
.hx-dot{position:absolute;top:-1px;width:12px;height:12px;margin-left:-6px;border-radius:6px}
.hx-z{font-weight:800;font-size:13px;color:#5a4334}.hx-zA{color:#8a5a00}.hx-zN{color:#2e5aac}
tr.hx-trA td{background:#fff3d6}.hx-r10{font-size:11px;color:#b8860b;font-weight:800}
.hx-wait{color:#8a6d1f;font-weight:800}.hx-go{color:#c4500f;font-weight:800}.hx-skip{color:#8a7a6b;font-weight:800}
table.hx-plan th,table.hx-plan td{text-align:left!important}table.hx-plan td{font-family:inherit;white-space:normal}
.hx-empty{padding:14px 16px;color:#7a6352;font-size:13px;background:#fffdf9;border:1px solid #e8dccb;border-radius:12px}
.hx-fold{background:#fffdf9;border:1px solid #e8dccb;border-radius:10px;margin-top:8px}
.hx-fold>summary{list-style:none;cursor:pointer;padding:14px 16px;font-size:15px;color:#2b1b12;display:flex;gap:12px;align-items:baseline;min-height:20px}
.hx-fold>summary::before{content:"▸";color:#c4500f}.hx-fold[open]>summary::before{content:"▾"}
.hx-fold>summary span{font-size:12px;color:#7a6352}.hx-foldin{padding:0 12px 12px}
body.hx .fcard{border-color:#e8dccb;background:#fffdf9}body.hx .bar{display:none}
@media(max-width:760px){.hx-head{padding:12px 14px}.hx-main{padding:12px 12px 30px}
.hx-row{grid-template-columns:72px 1fr auto;grid-template-areas:"t r a" "c c c" "x x x"}
.hx-row .hx-ex{grid-area:auto;grid-column:1/-1}.hx-row .hx-time{grid-area:t}.hx-row .hx-race{grid-area:r}.hx-row .hx-amt{grid-area:a}.hx-row>div:nth-child(3){grid-area:c}.hx-row .hx-combos{grid-area:x}
.hx-kpis{justify-content:flex-start}.hx-kpis b{font-size:18px}}
"""
# v280: スマホ幅の6艇の表（1艇2段・棒は2段目いっぱい）とカードの余白
_SP_CSS = """
@media(max-width:760px){
body.hx .hx-main{padding-left:12px;padding-right:12px}
body.hx .hx-foldin{padding:0 8px 10px}
body.hx .fcard{padding:14px 10px 12px}
body.hx .hx-row>div,body.hx .fcard>div{min-width:0}
body.hx .hx-row{grid-template-columns:72px minmax(0,1fr) auto}
body.hx .b6w{display:block!important}
body.hx table.b6{display:block;width:100%!important}
body.hx table.b6>tbody{display:grid;grid-template-columns:44px 30px 148px minmax(38px,1fr) minmax(32px,auto)}
body.hx table.b6 tr{display:contents}
body.hx table.b6 th,body.hx table.b6 td{border:0!important;padding:2px!important;min-width:0;font-family:inherit;background:inherit}
body.hx table.b6 td:nth-child(-n+5){border-top:1px solid #e9e3d7!important;padding:5px 2px!important;display:flex;align-items:center;gap:3px}
body.hx table.b6 td:nth-child(3){display:block}
body.hx table.b6 td:nth-child(4){flex-direction:column;justify-content:center;align-items:flex-end;gap:0;line-height:1.2}
body.hx table.b6 td:nth-child(5){justify-content:flex-end}
body.hx table.b6 th:nth-child(6){order:1;grid-column:1/-1;white-space:normal!important;margin-top:8px;padding:7px 2px 3px!important;border-top:1px solid #d8cfbe!important}
body.hx table.b6 td:nth-child(6){order:2;grid-column:1/-1;display:grid;grid-template-columns:24px minmax(0,1fr);align-items:center;white-space:normal!important;padding:3px 2px!important}
body.hx table.b6 td:nth-child(6)::before{width:18px;height:18px;line-height:18px;border:1px solid;border-radius:4px;text-align:center;font-weight:800;font-size:11px}
body.hx table.b6 tr:nth-child(2)>td:nth-child(6)::before{content:"1";background:#fff;color:#222;border-color:#b7bec6}
body.hx table.b6 tr:nth-child(3)>td:nth-child(6)::before{content:"2";background:#222;color:#fff;border-color:#222}
body.hx table.b6 tr:nth-child(4)>td:nth-child(6)::before{content:"3";background:#e23b3b;color:#fff;border-color:#e23b3b}
body.hx table.b6 tr:nth-child(5)>td:nth-child(6)::before{content:"4";background:#2f6fd6;color:#fff;border-color:#2f6fd6}
body.hx table.b6 tr:nth-child(6)>td:nth-child(6)::before{content:"5";background:#f2d21b;color:#222;border-color:#d9bb12}
body.hx table.b6 tr:nth-child(7)>td:nth-child(6)::before{content:"6";background:#2e9e4f;color:#fff;border-color:#2e9e4f}
body.hx table.b6 td:nth-child(6)>div{grid-column:2;white-space:normal!important;margin-top:1px!important}
body.hx .spx{display:none}
body.hx table.b6 .abw{display:flex!important;width:100%}
body.hx table.b6 .abb{flex:1 1 auto;width:auto!important;max-width:none!important;min-width:0}
body.hx .fcard .ft-sec>table,body.hx .fcard .ft-sec .ft-real{width:100%;font-size:12px;line-break:strict}
body.hx .fcard .ft-sec>table th,body.hx .fcard .ft-sec>table td{white-space:normal;padding:6px 3px;overflow-wrap:anywhere}
body.hx .fcard .ft-sec>table td:nth-child(2),body.hx .fcard .ft-sec>table td:nth-child(3),body.hx .fcard .ft-sec>table td:nth-child(4){overflow-wrap:normal;word-break:keep-all}
body.hx .fcard .ft-sec>table:not(.b6) th:nth-child(3),body.hx .fcard .ft-sec>table:not(.b6) th:nth-child(4){white-space:nowrap}
}
"""
# v152: 折りたたみの開閉を60秒ごとの自動更新でも保つ（このブラウザだけに記録。使えない時は何もしない）
_HX_FOLD_SCRIPT = (
    "<script>(function(){var K='hxfold';var o={};try{o=JSON.parse(localStorage.getItem(K)||'{}')}catch(e){}"
    "document.querySelectorAll('details.hx-fold').forEach(function(d){var k=d.getAttribute('data-k');"
    "if(o[k])d.open=true;d.addEventListener('toggle',function(){o[k]=d.open;try{localStorage.setItem(K,JSON.stringify(o))}catch(e){}});});})();</script>")

_CD_SCRIPT = (
    "<script>(function(){function f(){var n=Date.now();"
    "document.querySelectorAll('.cd[data-t]').forEach(function(e){"
    "var d=Math.round((+e.getAttribute('data-t')-n)/1000);"
    "if(d<=0){e.textContent=e.getAttribute('data-done')||'判定中…';e.style.color=e.getAttribute('data-done')?'#b8860b':'#1c7a38';return;}"
    "var m=Math.floor(d/60),s=d%60;e.textContent='あと'+m+'分'+(s<10?'0':'')+s+'秒';});}"
    "f();setInterval(f,1000);})();</script>")


def _f_nan(v):
    try:
        f = float(v)
        return f if f == f else float("nan")
    except (TypeError, ValueError):
        return float("nan")


def f_model_probs(rc, boats):
    """v100: 改良モデルの3連単120通り確率 {"i-j-k": p}。取れなければ None。"""
    try:
        entries = []
        _collect_with_key(rc, "national_win_rate", entries)
        ent = {int(e.get("entry_number", 0)): e for e in entries if e.get("entry_number")}
        prevs = []
        _collect_with_key(rc, "exhibition_time", prevs)
        prv = {int(p.get("entry_number", 0)): p for p in prevs if p.get("entry_number")}
        power = predict_power(boats)
        bf = {b["frame"]: b for b in boats}
        if len(bf) != 6 or len(ent) < 6:
            return None
        raw = {k: [] for k in _F_NEW}
        for n in range(1, 7):
            e = ent.get(n, {}); p = prv.get(n, {})
            st = p.get("start_timing")
            if st is None:
                st = e.get("average_start_timing")
            raw["nat2"].append(_f_nan(e.get("national_top_2_percent")))
            raw["nat3"].append(_f_nan(e.get("national_top_3_percent")))
            raw["loc3"].append(_f_nan(e.get("local_top_3_percent")))
            raw["mot3"].append(_f_nan(e.get("motor_top_3_percent")))
            raw["boat2"].append(_f_nan(e.get("boat_top_2_percent")))
            raw["avgst"].append(_f_nan(e.get("average_start_timing")))
            raw["ex_rel"].append(_f_nan(p.get("exhibition_time")))
            raw["st_rel"].append(_f_nan(st))
            raw["fl"].append(_f_nan(e.get("flying_count")))
            raw["age"].append(_f_nan(e.get("age")))
            raw["wt"].append(_f_nan(e.get("weight")))
            raw["cls"].append(_F_CLS.get(e.get("rank_number_source") or "B1", 0.33))
        for k in ("ex_rel", "st_rel"):      # レース内の平均との差にする(場ごとの水準差を消す)
            vals = [v for v in raw[k] if v == v]
            m = (sum(vals) / len(vals)) if vals else 0.0
            raw[k] = [(v - m) if v == v else float("nan") for v in raw[k]]
        X = []
        for i, n in enumerate(range(1, 7)):
            c = int(bf[n].get("course") or n)
            row = [float(np.log(max(power.get(n, 0.0), 1e-12)))]
            row += [1.0 if c == cc else 0.0 for cc in range(2, 7)]
            for k in _F_NEW:
                v = raw[k][i]; mu, sd = _F_ZP[k]
                row.append(((v - mu) / sd) if v == v else 0.0)
            X.append(row)
        X = np.asarray(X)
        U = {s: X @ np.asarray(_F_W[s]) for s in (1, 2, 3)}

        def _sm(u, excl):
            m = np.array([k not in excl for k in range(6)])
            e = np.exp(u - u[m].max()) * m
            return e / e.sum()
        p1 = _sm(U[1], ())
        out = {}
        for a in range(6):
            p2 = _sm(U[2], (a,))
            for b in range(6):
                if b == a:
                    continue
                p3 = _sm(U[3], (a, b))
                for c in range(6):
                    if c in (a, b):
                        continue
                    out[f"{a+1}-{b+1}-{c+1}"] = float(p1[a] * p2[b] * p3[c])
        s = sum(out.values()) or 1.0
        return {k: v / s for k, v in out.items()}
    except Exception as _e:
        print("[F案] model error", _e, flush=True)
        return None

# ============ v108(2026-09-21 藤田指示「実際に買う枠にしたい」): G案＝締切前に売れた中オッズの1点 ============
#   根拠(後知恵): 判定時10〜50倍で、判定→締切に3割以上下がった組のうち下がり幅最大の1点が
#     1,226R・的中93・121.2%(前半114.3%/後半126.6%・大穴3本抜き113.2%・上位3日除外107.0%・日単位95%区間99〜144%)。
#     [[boat-race-trifecta-swing-0921]] / 仮説台帳H4。
#   実戦版: 判定時(締切約11〜13分前)の3連単オッズを基準として記録し、締切 _G_LO〜_G_HI 分前にもう一度取って比べる。
#     基準で10〜50倍だった組のうち、そこから _G_DROP 以上下がった組の中で下がり幅最大の1点を1,000円。無ければ見送り。
#   ⚠ 後知恵の121%は「判定→締切」の動き。実戦で取れるのはその前半(判定→締切約5分前)だけなので、成績は未検証。
#   スケジューラは150秒間隔。窓を3分(6.5〜3.5分前)取っているので、判定済みのレースは必ず1回決定の機会がある。
# v170(2026-10-07 藤田「G案とD案もう買い目に出さなくて良いよ」): G案は記録のみに戻す（判定・決定・精算・台帳は続ける）。True に戻せば v169 と同じ。
_G_LIVE = False
_G_LO, _G_HI = 3.5, 6.5
_G_LATE = 1.5                 # これより締切に近づいても決定できていなければ「時間切れ」で見送り
_G_BASE_LO, _G_BASE_HI = 10.0, 50.0
_G_DROP = 0.30
_G_UNIT = 1000
_G_COLOR = "#c25400"          # 濃いオレンジ
_G_BG = "#fff5ea"


def _g_start(odds_map):
    """判定時に呼ぶ。10〜50倍の組のオッズを基準として記録し、状態を「候補」にする。"""
    base = {}
    for k, v in (odds_map or {}).items():
        try:
            o = float(v)
        except (TypeError, ValueError):
            continue
        if _G_BASE_LO <= o <= _G_BASE_HI:
            base[k] = o
    if not base:
        return {"status": "見送り", "reason": "判定時に10〜50倍の組が無い", "base": {}}
    return {"status": "候補", "base": base}


def _g_decide(gv, odds_now, now_s):
    """締切4〜6分前に呼ぶ。基準から一番下がった組が3割以上なら買い。"""
    base = gv.get("base") or {}
    gv = dict(gv)
    gv["t1"] = now_s
    if not odds_now:
        gv.update(status="見送り", reason="締切前のオッズが取れなかった")
        return gv
    best = None
    _chs = []                      # v121: 全組の下落率（③お金の集中・H6r用）
    _t1 = {}
    for c, o0 in base.items():
        try:
            o1 = float(odds_now.get(c) or 0)
        except (TypeError, ValueError):
            o1 = 0
        if o1 <= 0 or not o0:
            continue
        ch = o1 / float(o0) - 1.0
        _chs.append(ch); _t1[c] = o1
        if best is None or ch < best[1]:
            best = (c, ch, float(o0), o1)
    if best is None:
        gv.update(status="見送り", reason="比べられる組が無い")
        return gv
    gv["maxdrop"] = round(best[1], 3)
    gv["top"] = {"combo": best[0], "odds0": best[2], "odds": best[3]}
    gv.update(_g_filters(best, _chs, _t1))
    if best[1] <= -_G_DROP:
        _pk = [{"combo": best[0], "odds0": best[2], "odds": best[3], "drop": round(best[1], 3), "stake": _G_UNIT}]
        _why = "%s が %.1f倍→%.1f倍（%d%%下落）" % (best[0], best[2], best[3], round(-100 * best[1]))
        # v122: 元のG案の買いは g0_picks に必ず残す（記録のみ・比較用）
        gv["g0_picks"] = _pk
        _ng = []
        if _G_REQ_CONC and not gv.get("g_conc"):
            _ng.append("③お金が1点に集中していない（2番目との差%.1fpt＜%dpt）"
                       % (100 * (gv.get("gap") or 0), round(100 * _G_CONC_GAP)))
        if _G_REQ_NON1 and not gv.get("g_non1"):
            _ng.append("②1号艇が頭")
        if _ng:
            gv.update(status="見送り", reason=_why + " だが " + "・".join(_ng) + "（元のG案なら買い）")
        else:
            gv.update(status="買い", reason=_why, picks=_pk)
    else:
        gv.update(status="見送り", reason="一番下がった %s でも %d%%（3割に届かず）" % (best[0], round(-100 * best[1])))
    return gv


# ============ v121(2026-09-23 藤田指示「③と②両方で進めて」): G案の絞り込み2つを記録のみで並走 ============
#   事前登録: 仮説台帳 H7/H8（[[boat-race-gplan-filters-0923]]）。後知恵版G 1,898R（判定時→最終）で
#     ③お金の集中（1番下がった組と2番目の差≥10pt）: 1,024R・的中84・117.1%（G全体111.8%）・大穴3本抜き107.9・上位3日除外101.6・95%下限96.1
#     ②1号艇以外が頭: 224R・的中20・160.8%・95%下限87.5（的中本数不足）
#   本番は「判定時→締切約5分前」で測るので、ここで同じ測り方で前向きに確かめる。G案の買い判定は変えない。
_G_CONC_GAP = 0.10
# v122(2026-09-23 藤田指示「今のG案を②③のG案にしたい」): 実際の買いを ③かつ② を満たすものだけにする。
#   元のG案（3割以上下落の最大1点）は gplan.g0_picks / g0_hit / g0_ret に記録のみで残す。
#   後知恵版1,898Rでの③かつ②: 142R・的中14・183.0%・大穴3本抜き126.0・上位3日除外92.3・95%下限76.2（採用基準は未達・藤田判断で実弾化）。
_G_REQ_CONC = True
_G_REQ_NON1 = True


def _g_filters(best, chs, t1):
    """v121: G案の決定時に③（お金の集中）・②（頭の艇番）とH6r用の数字を付ける。記録のみ。"""
    try:
        rest = sorted(chs)[1:] if len(chs) > 1 else []
        drop2 = rest[0] if rest else None
        gap = (drop2 - best[1]) if drop2 is not None else None
        _sc = sorted(chs); _n = len(_sc)
        med = ((_sc[_n // 2] if _n % 2 else (_sc[_n // 2 - 1] + _sc[_n // 2]) / 2.0) if _n else None)
        head = int(str(best[0]).split("-")[0])
        return {"t1odds": t1, "drop2": (round(drop2, 3) if drop2 is not None else None),
                "gap": (round(gap, 3) if gap is not None else None),
                "med": (round(med, 3) if med is not None else None), "head": head,
                "g_conc": bool(gap is None or gap >= _G_CONC_GAP), "g_non1": head != 1,
                "rel": (round(best[1] - med, 3) if med is not None else None)}
    except Exception as _e:
        print("[v121 g_filters]", _e, flush=True)
        return {}


def _g_filter_tag(gv):
    """v121: カード用の小さな表示（③・②）。"""
    if "g_conc" not in gv:
        return ""
    c = ('<span style="color:#1c7a38">③集中○</span>' if gv.get("g_conc") else '<span style="color:#8a97a5">③集中×</span>')
    g2 = ("（2番目 %d%%下落・差%dpt）" % (round(-100 * gv["drop2"]), round(100 * gv["gap"]))
          if gv.get("drop2") is not None else "（2番目なし）")
    n = ('<span style="color:#1c7a38">②%s号艇頭○</span>' % gv.get("head") if gv.get("g_non1")
         else '<span style="color:#8a97a5">②1号艇頭×</span>')
    return '　<span style="font-size:11px">[記録のみ] %s%s・%s</span>' % (c, g2, n)


def _g_line(uv, closed_hm=None):
    """カード内のG案の1行。"""
    gv = (uv or {}).get("gplan") or {}
    stt = gv.get("status")
    if not stt:
        return ""
    lab = '<b style="color:%s">G案</b>' % _G_COLOR
    if not _G_LIVE:   # v170: 記録のみ
        lab += '<span style="color:#8a97a5">（記録のみ）</span>'
    if stt == "候補":
        return ('<div class="tsub" style="margin-top:2px">%s 候補（判定時10〜50倍の組 %d通りを監視中・締切%s〜%s分前に決定）</div>'
                % (lab, len(gv.get("base") or {}), ("%g" % _G_HI), ("%g" % _G_LO)))
    if stt == "買い":
        pk = (gv.get("picks") or [{}])[0]
        tail = ""
        if gv.get("hit") is not None and str(gv.get("hit")) != "":
            tail = ('　<span class="res-hit">的中（払戻%s円）</span>' % f"{int(_fnum(gv.get('ret'))):,}"
                    if str(gv.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
        return ('<div class="tsub" style="margin-top:2px">%s <b style="color:%s">決定：買い</b>　'
                '<span class="combo">%s</span>（%s倍→%s倍・%d%%下落）1点×%s円%s%s</div>'
                % (lab, ("#1c7a38" if _G_LIVE else "#8a97a5"), pk.get("combo"), pk.get("odds0"), pk.get("odds"), round(-100 * _fnum(pk.get("drop"))),
                   f"{_G_UNIT:,}", tail, _g_filter_tag(gv)))
    return '<div class="tsub" style="margin-top:2px">%s 見送り<span style="color:#8a97a5">（%s）</span>%s</div>' % (
        lab, gv.get("reason", ""), _g_filter_tag(gv) if gv.get("g0_picks") else "")

# ============ v146(2026-10-01 藤田指示「A・Bなし_1号艇頭15倍未満 もう実際買う新しい案で出してほしい」): J案 ============
#   対象: 波乱の目・拡張版(1号艇モーター≤20%)で展示1号艇3位以下、かつ A・Bなし(風4m未満・6艇の全国勝率のばらつき1.3未満)のレース。
#   買い方: 1号艇が1着の3連単のうち、締切約5分前(G案と同じ決定窓 _G_LO〜_G_HI 分前)のオッズが15倍未満の組を全部、1点1,000円。
#   検証(2026-10-01・[[boat-race-box-noab-search-1001]]):
#     8/20〜9/30 の締切時(最終)オッズで選ぶと 73R・250点・投資250,000円・払戻337,000円・的中31R(42.5%)・回収率134.8%(大穴3本抜き117.2%)。
#     ただし8月16R 89.1%／9月57R 144.8%。オッズの無い1/1〜8/19は推定約87%。締切直前オッズで選んだ版(9/23〜14R)は94.3%。
#     理屈: モーター2連率が悪いと1号艇が売れなくなるが、荒れない条件(A・Bなし)では1号艇がそのまま勝つ＝1号艇頭の本命目が割安。
#   ⚠ 採用基準(100R・的中30本・大穴3本抜き90%・上位3日除外100%・日単位95%下限100%)は未達のまま、藤田判断で実弾化。
#   波乱BOX(👑A級勝負だけ)とは対象レースが重ならない(A・Bなし⇔AかB)ので二重買いはない。
# v217(2026-11-12 藤田「J案をなくした方がいいと思う」): J案をやめる。台帳9/23〜11/11の実弾 55R・的中14・投資174,000・払戻119,800
#   回収68.9%（10月65.5%／11月78.4%・最大1本抜き59.8%）。判定・通知・画面・①②・④から外れる。過去の記録はそのまま（通算表に「終了」で残す）。
_J_LIVE = False
_J_ODDS_MAX = 15.0
_J_UNIT = 1000
_J_COLOR = "#2e5aac"          # 藍
_J_BG = "#eef3fc"


def _j_start(rr20, odds_map):
    """判定時に呼ぶ。拡張版(≤20%)・展示1号艇3位以下・A・Bなしなら「候補」。判定時の1号艇頭の安い目(30倍未満)も参考に記録。"""
    try:
        if not (rr20 and rr20.get("flag") and rr20.get("ex_skip") is False and _box_zone(rr20) == "N"):
            return {}
    except Exception:
        return {}
    t0 = {}
    for k, v in (odds_map or {}).items():
        try:
            o = float(v)
        except (TypeError, ValueError):
            continue
        if str(k).startswith("1-") and 0 < o < 30:
            t0[k] = o
    return {"status": "候補", "t0odds": t0}


def _j_decide(jv, odds_now, now_s):
    """締切約4〜6分前に呼ぶ。1号艇頭の3連単で _J_ODDS_MAX 倍未満の組を全部買う。"""
    jv = dict(jv)
    jv["t1"] = now_s
    if not odds_now:
        jv.update(status="見送り", reason="締切前のオッズが取れなかった")
        return jv
    picks = []
    for k, v in odds_now.items():
        try:
            o = float(v)
        except (TypeError, ValueError):
            continue
        if str(k).startswith("1-") and 0 < o < _J_ODDS_MAX:
            picks.append({"combo": k, "odds": o, "odds0": (jv.get("t0odds") or {}).get(k), "stake": _J_UNIT})
    picks.sort(key=lambda p: p["odds"])
    if not picks:
        lo = min((float(v) for k, v in odds_now.items() if str(k).startswith("1-") and _fnum(v) > 0), default=None)
        jv.update(status="見送り", reason="1号艇頭で%g倍未満の組が無い（最安 %s倍）" % (_J_ODDS_MAX, ("%g" % lo) if lo else "—"))
        return jv
    jv.update(status="買い", picks=picks,
              reason="1号艇頭で%g倍未満の%d点（%s〜%s倍）" % (_J_ODDS_MAX, len(picks), "%g" % picks[0]["odds"], "%g" % picks[-1]["odds"]))
    return jv


def _j_settle(jv, win_combo, pay):
    """精算。締切後まで「候補」のままなら時間切れの見送り。"""
    jv = dict(jv or {})
    if not jv:
        return jv
    if jv.get("status") == "候補":
        jv.update(status="見送り", reason="決定の時刻に判定が回らなかった（時間切れ）")
    if jv.get("status") == "買い" and jv.get("picks"):
        h = 0; ret = 0.0
        for p in jv["picks"]:
            if p.get("combo") == win_combo:
                h = 1; ret += (p.get("stake", 0) or 0) * (pay / 100.0)
        jv["hit"] = h; jv["ret"] = int(ret)
    elif jv.get("status") == "見送り" and jv.get("skip_picks"):   # v161: 見送った目の仮の結果（紙の数字）
        h = 0; ret = 0.0
        for p in jv["skip_picks"]:
            if p.get("combo") == win_combo:
                h = 1; ret += (p.get("stake", 0) or 0) * (pay / 100.0)
        jv["skip_hit"] = h; jv["skip_ret"] = int(ret)
    return jv


def _j_fmt(picks, win=None):
    return " / ".join(
        ('<span class="combo%s">%s</span><span class="tsub">(%s倍)</span>'
         % (" res-hit" if (win and p.get("combo") == win) else "", p.get("combo"), "%g" % _fnum(p.get("odds"))))
        for p in (picks or []))


def _j_line(uv):
    """カード内のJ案の1行。"""
    jv = (uv or {}).get("jplan") or {}
    stt = jv.get("status")
    if not stt:
        return ""
    lab = '<b style="color:%s">J案</b>' % _J_COLOR
    if stt == "候補":
        return ('<div class="tsub" style="margin-top:2px">%s 候補（A・Bなし→締切%g〜%g分前のオッズで1号艇頭%g倍未満を全部買う）</div>'
                % (lab, _G_HI, _G_LO, _J_ODDS_MAX))
    if stt == "買い":
        tail = ""
        if str(jv.get("hit", "")) != "":
            tail = ('　<span class="res-hit">的中（払戻%s円）</span>' % f"{int(_fnum(jv.get('ret'))):,}"
                    if str(jv.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
        return ('<div class="tsub" style="margin-top:2px">%s <b style="color:#1c7a38">決定：買い</b>　%s　%d点×%s円%s</div>'
                % (lab, _j_fmt(jv.get("picks")), len(jv.get("picks") or []), f"{_J_UNIT:,}", tail))
    return '<div class="tsub" style="margin-top:2px">%s 見送り<span style="color:#8a97a5">（%s）</span></div>' % (lab, jv.get("reason", ""))


# ============ v256(2026-12-06 藤田「これを実践で試す　買い目に出して」): S案（AIモデル・荒れ型A級1人） ============
#   出走表＋直前情報＋選手の過去成績（コース別1着率・今節成績・実際のST・モーター直近）から、2025〜26年の10.7万Rで学習した
#   ランキングモデル（LightGBM×5本の平均・s_model.py／data/s_model.json.gz）で6艇の着順確率→3連単120通りの確率を出す。
#   買う条件: モデルの1号艇1着確率≤30% かつ A級（A1・A2）が6人中1人 かつ モデル1位の艇の1着確率≤40%
#   買い目: モデル上位3点の3連単・1点1,000円（均等）。判定時（締切約10〜13分前）に決める。オッズは使わない。
#   根拠（公式の確定払戻・学習に使っていない期間）: 7/1〜9/22 154R 123.3%（上位3本除く93.3%）／9/23〜12/5 111R 122.9%（92.4%）
#     ／3〜6月（2025年だけで学習した別モデル）165R 129.7%（107.7%）。条件を少しずらしても117〜124%。1日約2R。最大21R連敗。
#   ⚠ 条件の線は3期間を見て決めたので、手つかずの確認期間は残っていない。止める目安: 実弾100Rで上位3本除く回収率90%未満。
#   選手の過去成績は data/s_state.json.gz（12/5まで）から、openapi の日別データで毎日足していく（/var/data に保存）。
_S_LIVE = True
_S_UNIT = 1000
_S_COLOR = "#00796b"   # 青緑
_S_BG = "#e6f4f1"
_S_NAME = "S案"
_S_DIR = os.environ.get("TRI_DATA_DIR") or ("/var/data" if os.path.isdir("/var/data") else "/tmp")
_S_STATE_DISK = os.path.join(_S_DIR, "s_state_live.json.gz")
# v256b: Render は /app/data にディスクが重なっていて、リポジトリの data/ が見えない → モデルと初期状態は smodel/ に置く
_S_PKG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "smodel")
_S_CATCHUP_MAX = 14
_S = {"model": None, "state": None, "err": "", "saved": 0.0, "lock": threading.Lock(), "last_err": ""}
try:
    import s_model as _SM
except Exception as _se:
    _SM = None
    _S["err"] = "import: %s" % _se


def _s_load_state():
    import gzip as _gz
    best = None
    for pth in (_S_STATE_DISK, os.path.join(_S_PKG_DIR, "s_state.json.gz")):
        try:
            with _gz.open(pth, "rt", encoding="utf-8") as f:
                st = json.load(f)
            if best is None or int(st.get("last_date") or 0) > int(best.get("last_date") or 0):
                best = st
        except Exception:
            continue
    return best


def _s_save_state(force=False):
    import gzip as _gz
    if not force and time.time() - _S["saved"] < 600:
        return
    try:
        tmp = _S_STATE_DISK + ".tmp"
        with _gz.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(_S["state"], f)
        os.replace(tmp, _S_STATE_DISK)
        _S["saved"] = time.time()
    except Exception as e:
        print("[S state save]", e, flush=True)


def _s_apply_day(st, data, d_int):
    n = 0
    progs = (data or {}).get("programs", data) if isinstance(data, dict) else {}
    stad = (progs or {}).get("stadiums") or {}
    items = []
    for sk, sv in (stad.items() if isinstance(stad, dict) else []):
        for rk, rv in ((sv or {}).get("races") or {}).items():
            try:
                items.append((int(sk), int(rk), rv))
            except (TypeError, ValueError):
                continue
    for jcd, rno, rv in sorted(items, key=lambda x: (x[0], x[1])):
        try:
            if _SM.update_state(st, rv, d_int, jcd, rno):
                n += 1
        except Exception as e:
            print("[S apply]", d_int, jcd, rno, e, flush=True)
    return n


def _s_ensure(hd, today_data=None):
    """モデルと選手の状態を用意し、昨日までの日と今日の確定済みレースを足す。"""
    if _SM is None:
        return False
    with _S["lock"]:
        try:
            if _S["model"] is None:
                for pth in (os.path.join(_S_PKG_DIR, "s_model.json.gz"),):
                    if os.path.exists(pth):
                        _S["model"] = _SM.load_model(pth)
                        break
            if _S["state"] is None:
                _S["state"] = _s_load_state()
            if _S["model"] is None or _S["state"] is None:
                _S["err"] = "モデルか状態ファイルが読めない"
                return False
            st = _S["state"]
            hd_i = int(hd)
            last = int(st.get("last_date") or 0)
            d = dt.date(last // 10000, last // 100 % 100, last % 100)
            end = dt.date(hd_i // 10000, hd_i // 100 % 100, hd_i % 100)
            k = 0
            while d < end and k < _S_CATCHUP_MAX:   # 前回の途中の日（last）から昨日まで
                ds = d.strftime("%Y%m%d")
                if not st.get("_done", {}).get(ds):
                    try:
                        _s_apply_day(st, fetch_openapi(ds), int(ds))
                        st.setdefault("_done", {})[ds] = 1
                        _SM.prune_state(st, int(ds))
                    except Exception as e:
                        _S["last_err"] = "catchup %s: %s" % (ds, e)
                        break
                d += dt.timedelta(days=1); k += 1
            if today_data is not None:
                _s_apply_day(st, today_data, hd_i)
            if len(st.get("_done") or {}) > 30:
                st["_done"] = {x: 1 for x in sorted(st["_done"])[-30:]}
            _s_save_state()
            _S["err"] = ""
            return True
        except Exception as e:
            _S["err"] = "%s: %s" % (type(e).__name__, e)
            print("[S ensure]", e, flush=True)
            return False


_S_V283 = True
_S_R_MAX = 6          # v283: 実弾は1〜6Rだけ（7〜12Rは記録だけ）


def _s_missing(rc):
    """v283: S案のモデルに要る直前情報のうち、そろっていない項目名。欠場などで1艇だけ無いのは許す。"""
    pv = (rc or {}).get("preview") or {}
    pr = pv.get("racers") or {}
    num = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)
    out = []
    for nm, k in (("展示タイム", "exhibition_time"), ("展示ST", "start_timing"), ("チルト", "tilt_adjustment"), ("進入", "course_number")):
        if sum(1 for f in range(1, 7) if num((pr.get(str(f)) or {}).get(k))) < 5:
            out.append(nm)
    for nm, k in (("風速", "wind_speed"), ("波高", "wave_height")):
        if not num(pv.get(k)):
            out.append(nm)
    return out


def _s_fill(rc, hd, jcd, rno):
    """v283: openapi にまだ無い直前情報を、公式の直前情報ページの値で埋めたコピーを返す（S案だけが使う。元の rc は変えない）。"""
    if rc is None or not _s_missing(rc):
        return rc
    s = (fetch_beforeinfo(hd, jcd, rno) or {}).get("s") or {}
    if not s:
        return rc
    import copy as _copy
    rc2 = _copy.deepcopy(rc)
    pv = rc2.get("preview")
    if not isinstance(pv, dict):
        pv = rc2["preview"] = {}
    pr = pv.get("racers")
    if not isinstance(pr, dict):
        pr = pv["racers"] = {}
    for f in range(1, 7):
        d = pr.get(str(f))
        if not isinstance(d, dict):
            d = pr[str(f)] = {"entry_number": f}
        for k, q in (("start_timing", "st"), ("tilt_adjustment", "tilt"), ("weight_adjustment", "wadj")):
            if d.get(k) in (None, "") and (s.get(q) or {}).get(f) is not None:
                d[k] = s[q][f]
    for k, q in (("wind_speed", "wind"), ("wave_height", "wave")):
        if pv.get(k) in (None, "") and s.get(q) is not None:
            pv[k] = s[q]
    return rc2


def _s_v283(v, miss, rno):
    """v283: 情報がそろわない・7〜12R は、買いの条件に合っても見送り（同じ3点は skip_picks に記録だけ）。"""
    v["v283"] = 1
    if miss:
        v["miss"] = miss
    if v.get("status") != "買い":
        return v
    if miss:
        why = "直前情報がそろわない（%s）" % "・".join(miss); v["inc"] = 1
    elif int(rno) > _S_R_MAX:
        why = "条件は合うが%dR（1〜%dRだけ買い・同じ3点を記録だけ）" % (int(rno), _S_R_MAX); v["r7"] = 1
    else:
        return v
    v.update(status="見送り", skip_picks=v.get("picks") or [], picks=[], reason=why)
    return v


def _s_pick(rc, hd, jcd, rno, odds_map, data=None):
    """v256: S案の判定（判定時に1回）。"""
    if not _S_LIVE or _SM is None:
        return {}
    try:
        if not _s_ensure(hd, data):
            return {"status": "見送り", "reason": "モデル準備エラー（%s）" % _S.get("err"), "picks": []}
        if _S_V283:
            rc = _s_fill(rc, hd, jcd, rno)
        with _S["lock"]:
            pred = _SM.predict_race(_S["model"], _S["state"], rc, int(hd), int(jcd), int(rno))
        v = _SM.s_judge(pred, rc)
        if _S_V283 and pred:
            v = _s_v283(v, _s_missing(rc), rno)
        om = odds_map or {}
        for key in ("picks", "skip_picks"):
            for p in v.get(key) or []:
                o = om.get(p["combo"])
                p["odds"] = (round(float(o), 1) if o else None)
                p["stake"] = _S_UNIT
        if pred:
            nex = sum(1 for r_ in pred["rows"] if r_.get("ext") is not None)
            v["n_ex"] = nex
        v["bi_filled"] = bool((rc or {}).get("_bi_filled"))
        v["model"] = getattr(_S["model"], "version", "")
        return v
    except Exception as e:
        print("[S pick]", e, flush=True)
        return {"status": "見送り", "reason": "計算エラー（%s）" % e, "picks": []}


def _s_line(uv):
    """カード内のS案の1行。"""
    sv = (uv or {}).get("splan") or {}
    stt = sv.get("status")
    if not stt:
        return ""
    lab = '<b style="color:%s">S案（AI）</b>' % _S_COLOR
    if stt == "買い":
        tail = ""
        if str(sv.get("hit", "")) != "":
            tail = ('　<span class="res-hit">的中（払戻%s円）</span>' % f"{int(_fnum(sv.get('ret'))):,}"
                    if str(sv.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
        return ('<div class="tsub" style="margin-top:4px;background:%s;border:1px solid %s;border-radius:8px;padding:6px 8px">'
                '<span style="background:%s;color:#fff;border-radius:6px;padding:1px 8px;font-size:12px;font-weight:800;margin-right:6px">S案 買い</span>'
                '%s　%d点×%s円<span style="color:#5c6b7a">（%s）</span>%s</div>'
                % (_S_BG, _S_COLOR, _S_COLOR, _j_fmt(sv.get("picks")), len(sv.get("picks") or []), f"{_S_UNIT:,}", sv.get("reason", ""), tail))
    return '<div class="tsub" style="margin-top:2px">%s 見送り<span style="color:#8a97a5">（%s）</span></div>' % (lab, sv.get("reason", ""))


def _push_s(hd, jcd, rno, closed_hm, sv, mins_left=None):
    """v256: S案の買いが決まった瞬間に1回だけ通知。"""
    if not _PUSH_TOPIC or not _S_LIVE or (sv or {}).get("status") != "買い":
        return
    k = (hd, str(jcd), str(rno), "S")
    if k in _push_sent:
        return
    _push_sent.add(k)
    pk = sv.get("picks") or []
    place = "%s%sR" % (_VEN.get(int(jcd), str(jcd)), rno)
    lines = [sv.get("reason", "")]
    lines += ["3連単 %s（%s倍）%s円" % (p.get("combo"), ("%g" % _fnum(p.get("odds"))) if p.get("odds") else "—", f"{int(p.get('stake') or 0):,}") for p in pk]
    lines.append("合計 %s円　締切 %s%s" % (f"{int(sum(_fnum(p.get('stake')) for p in pk)):,}", closed_hm,
                                          ("（あと約%d分）" % max(1, int(mins_left))) if mins_left is not None else ""))
    _push_async("🟢 S案（AI）買い　%s（締切%s）" % (place, closed_hm), "\n".join(lines), ["green_circle"], key=k)


@app.get("/api/splan/status")
def api_splan_status():
    st = _S.get("state") or {}
    return {"live": _S_LIVE, "import_ok": _SM is not None, "model": getattr(_S.get("model"), "version", None),
            "n_trees": len(getattr(_S.get("model"), "trees", []) or []), "state_last_date": st.get("last_date"),
            "racers": len(st.get("hist") or {}), "err": _S.get("err"), "last_err": _S.get("last_err"), "disk": _S_STATE_DISK,
            "pkg_files": (sorted(os.listdir(_S_PKG_DIR)) if os.path.isdir(_S_PKG_DIR) else None)}



# ============ v206(2026-11-12 藤田「進入が枠なり崩れになるとレースが乱れる」→「実践データで検証して」→
#              「後付けでいいからそのレースがあたるようにして。4点ボックスなども任せる」): O案（進入崩れ×1号艇本命） ============
#   対象: 判定時の展示進入が「枠なり崩れ」で、1号艇は1コースに残ったレース。
#   決定: 締切約4〜6分前（G・J・F案と同じ決定窓・同じオッズ取得）の3連単オッズから、市場の1号艇1着率（120組の1/オッズを合計1に直して1号艇頭を足す）が
#         35%以上45%未満なら買い。外なら見送り。
#   買い目: 1号艇頭 → 2着＝市場の3着内率で1号艇を除く上位3艇、3着＝同じく上位4艇（2着と同じ艇は除く）＝9点・1点1,000円（1レース9,000円）。
#   根拠（実践データ 9/23〜11/11・台帳＋締切前オッズ時系列・[[boat-race-shinnyu-kuzure-oplan-1112]]）:
#     ・崩れレースは「荒れる」と思われて1号艇が売れなくなるが、1コースに残った1号艇の1着は市場43.7%→実際51.1%（枠なり時より割安幅が大きい）。
#       逆に崩れで6コースへ押し出された艇は1着0.51倍・3着内0.78倍と買われすぎ。崩れレースは万舟が減り（16.7→13.0%）中穴決着が増える。
#     ・5分前オッズで選ぶと 182R・的中46.7%・回収122.6%（大穴3本抜き109.0%・前半130.8/後半113.8・月別 9月127/10月124/11月115・
#       95%区間 97〜151%・最高配当87.8倍＝大穴頼みではない）。同じ条件の枠なりレースは895Rで71.3%＝崩れでだけ効く。
#     ・216通りの総当たりから選んだので、崩れラベルを入れ替えた帰無分布で確認: p=0.03（95%点111.1%に対し実データ113.8%）。
#   ⚠ 正直な注意: 帯（35〜45%）の両隣は100%前後（30-40%で100.5%／40-50%で98.9%）＝見出しの122%は上振れ込み。実力は100〜110%程度と見る。
#     選ぶオッズの時刻にも敏感（15分前84%／10分前108%／7分前109%／5分前123%）＝必ず決定窓（締切約5分前）で決める。
#   見送り側も30〜50%帯なら同じ9点を紙の数字（skip_picks）で記録して前向きに確かめる。
#   v206b(同日 藤田「それはつまらない」「50倍以上を狙いたい」): 9点のうち決定時オッズ30倍以上の目だけ買う（平均3.8点）。
#     182R・的中21本(11.5%)・回収147.1%・大穴3本抜き114.4%・前168/後123・的中配当23〜88倍（9本が50倍以上）。
#     50倍以上だけにすると158R・的中9本・前270/後32で崩れる＝50倍だけは不採用。30倍以上が「高配当寄りで続く」上限。
#     ⚠ O案を作ったのと同じデータで線を引いているので、実力は見出しより低い前提。
#   v206c(同日 藤田「100倍以上も当てたい。予算2万円・1点1,000円・的中率重視」): 20点以内で100倍以上を当てる型は
#     どれも回収60〜68%・100倍決着の捕捉は最大2割＝不採用。的中率重視なら9点全部が最良（47%・123%）→ _O_ODDS_MIN=0 に戻す。
#   止める目安: v206以降の実弾が100Rに達して回収率（大穴3本抜き）90%未満なら記録のみに戻す（_O_LIVE=False）。
_O_LIVE = True
# v215(2026-11-12 藤田「O案もP案と同じ扱いで検証中を記載して実際の清算はしないよ」):
#   O案は判定・決定・通知・記録はそのまま続けるが「検証中」扱い。今日の実弾合計・①②・このレースで買う合計に入れず、
#   ④の表には P案と同じく「O案（検証中）」の行で出す。通知のタイトルにも（検証中）。False で v214 と同じ（実弾）。
# v234(2026-11-22 藤田「O案を検証中から買い目にして実際に買っていく」):
#   O案を実弾に戻す（_O_KENSHO=False）。今日の実弾合計・①②・このレースで買う合計・④の実弾行に入る。通知の（検証中）も外れる。
#   ロジック（進入崩れ×1号艇1コース×市場1号艇1着35〜45%→1号艇頭9点・1点1,000円・締切約5分前に決定）は v206c のまま変えない。
#   検証中の前向き成績（11/12〜11/21）: 24R・的中11（45.8%）・投資216,000→払戻243,700・112.8%・上位3本除く53.0%。
#   止める目安（変えない）: 実弾が100Rに達して上位3本除く回収率90%未満なら、検証中（True）か記録のみ（_O_LIVE=False）に戻す。
_O_KENSHO = False
_O_UNIT = 1000
_O_P1_LO, _O_P1_HI = 0.35, 0.45
_O_PAPER_LO, _O_PAPER_HI = 0.30, 0.50
_O_N2, _O_N3 = 3, 4
_O_ODDS_MIN = 0.0    # v206c(藤田「的中率を重視に」): 9点全部に戻す。v206b(30倍以上だけ)にするなら 30.0
# ============ v238(2026-11-27 藤田「O案とP案をもっと回収率を上げる方法」) ============
#   O案: 9点のうち締切約5分前のオッズで15倍未満の目は買わない（平均7.2点）。レースの選び方・2着3着の選び方は変えない。
#   検証（9/23〜11/26・崩れ×1号艇1コース×5分前の市場1号艇1着35〜45%・233R・公式払戻・1点1,000円）:
#     今（9点）   的中46.4% 回収117.2% 上位3本除く106.5% 収支+36.1万 最大の下げ-12.6万 前128/後110/新108
#     15倍未満切り 的中33.0% 回収128.7% 上位3本除く115.3% 収支+48.1万 最大の下げ-11.7万 前137/後126/新116
#     9点を1点ずつ見ると 15倍未満は回収36〜87%、15倍以上は111〜155%。崩れ×1号艇1コースの全レースでも1号艇頭の15倍未満は66〜79%・15倍以上は88〜94%。
#     本番の実弾（11/12〜11/25・39R）に当てはめると 105.3% → 111.5%。
#   ⚠ 的中率は約46% → 約33%に下がる（v206c の「的中率重視」とは逆向き）。戻すときは _O_V238 = False。
_O_V238 = True
if _O_V238:
    _O_ODDS_MIN = 15.0
# ============ v252(2026-12-02 藤田「1点1,000円の均等配分 目印あり×10倍以上 で進めて」) ============
#   O案は「目印」があるときだけ買い、9点のうち締切約5分前のオッズで10倍以上の目を買う（1点1,000円・均等）。
#   目印＝①展示タイムで1号艇が1位（同タイムは1号艇を上位） か ②判定時（締切約10〜13分前）→決定時（約5分前）に
#         市場の1号艇1着率が+1pt超上がった（1号艇が買われた）。どちらも無ければ見送り。
#   検証（9/23〜12/02・崩れ×1号艇1コース×5分前の市場1号艇1着率35〜45%・公式払戻・[[boat-race-oplan-kaizen-1202]]）:
#     v238（全レース・15倍以上） 252R 的中31.3% 回収120.9% 上位3除く108.5% 前137/後126/新116/最新22
#     v252（目印あり・10倍以上）  148R 的中48.6% 回収132.1% 上位3除く114.2% 前162/後124/新123/最新64
#     目印なし104Rは 回収98.4%・上位3除く73.3%。11/27〜（目印を決めた後）でも 目印あり1号艇1着62%／なし17%。
#     実弾の台帳（11/12〜）: 目印あり45R 93.8%／なし17R 45.4%。
#   ⚠ 線（+1pt・10倍）は同じデータで選んだ。比べる時刻を15分前にすると弱くなる。止める目安は変えない。
#   戻すときは _O_V252 = False（v238と同じ）。
_O_V252 = True
_O_MK_DP = 0.01
if _O_V252:
    _O_ODDS_MIN = 10.0
# ============ v253(2026-12-05 藤田「これをO案にして買い目の検証中にして　今のO案は買い目に出さない」) ============
#   O案を「荒れやすい崩れレース × 3連単BOX上位5個 × 締切約5分前200〜500倍の目だけ」に作り替え、検証中（お金に数えない）にする。
#   旧O案（市場1号艇1着35〜45%×1号艇頭・目印×10倍以上）は買い目に出さない（_O_V253=False で v252 に戻る）。
#   対象: 展示進入が枠なり崩れ・1号艇1コース（今までのO案の候補と同じ）のうち、次の3つのうち2つ以上＝荒れやすい
#     ①1号艇の全国勝率が6艇中3位以下（同率は1号艇を上）②締切約5分前の市場の1号艇1着率40%未満 ③A級（A1・A2）3人以上
#   買い目: 3艇BOX20通りのうち、締切約5分前に200〜500倍の目だけを数え、その目の市場確率（1/オッズ）の合計が大きい順に5個。
#     その5個のBOXの200〜500倍の目を全部・1点1,000円（平均約18点）。
#   検証（11/12〜12/04・崩れレースの荒れやすい202R・公式の最終オッズ・[[boat-race-araru-box-200-500-1205]]）:
#     的中16 回収158.0% 大穴1本抜き124.5% 3本抜き93.5% 前半(11/12〜21)235.9% 後半(11/22〜)113.9%。
#     BOX1個78%／3個133%／5個158%／10個142%／帯の目全部136%。同じ帯を全レースで買うと65.8%（崩れレースでだけ効く見立て）。
#   ⚠ 荒れやすい条件・帯・BOX数は同じデータで選んだ。実力は見出しより低い前提。100Rで3本抜き90%未満なら止める。
_O_V253 = True
_O_AR_LO, _O_AR_HI = 200.0, 500.0
_O_AR_NBOX = 5
_O_AR_P1 = 0.40
_O_AR_NAT_RANK = 3
_O_AR_NA = 3
if _O_V253:
    _O_KENSHO = True
_O_COLOR = "#00796b"          # 青緑
_O_BG = "#e8f5f2"


def _o_ar_card(rc):
    """v253: (1号艇の全国勝率の順位, A級の人数)。取れなければ (None, None)。"""
    try:
        bs = extract_boats(rc) or []
        nat = {}; na = 0
        for b in bs:
            f = int(b.get("frame"))
            nat[f] = float(b.get("nat") or 0)
            if str(b.get("cls") or "") in ("A1", "A2"):
                na += 1
        if 1 not in nat or len(nat) < 6:
            return None, None
        rk = 1 + sum(1 for f, v in nat.items() if f != 1 and v > nat[1])
        return rk, na
    except Exception:
        return None, None


def _o_ar_picks(odds_map):
    """v253: 3艇BOXのうち200〜500倍の目の市場確率の合計が大きい順に5個 → その帯の目を全部。(picks, boxes)。"""
    od = {}
    for k, v in (odds_map or {}).items():
        o = _fnum(v)
        if o and o > 0 and len(str(k).split("-")) == 3:
            od[str(k)] = o
    L = []
    for s in itertools.combinations("123456", 3):
        inb = ["-".join(p) for p in itertools.permutations(s)]
        inb = [c for c in inb if c in od and _O_AR_LO <= od[c] < _O_AR_HI]
        if inb:
            L.append(("".join(s), inb, sum(1.0 / od[c] for c in inb)))
    L.sort(key=lambda z: -z[2])
    L = L[:_O_AR_NBOX]
    seen = set(); out = []
    for _s, inb, _p in L:
        for c in inb:
            if c not in seen:
                seen.add(c)
                out.append({"combo": c, "odds": od[c], "stake": _O_UNIT})
    out.sort(key=lambda p: p["odds"])
    return out, [z[0] for z in L]


def _o_ar_judge(ov, p1):
    """v253: 荒れやすい条件の数と中身。(数, 文字)。"""
    n = 0; why = []
    rk = ov.get("nat1rank"); na = ov.get("nA")
    if rk is not None and int(rk) >= _O_AR_NAT_RANK:
        n += 1; why.append("1号艇の勝率%d位" % int(rk))
    if p1 is not None and p1 < _O_AR_P1:
        n += 1; why.append("市場の1号艇1着%.0f%%" % (p1 * 100))
    if na is not None and int(na) >= _O_AR_NA:
        n += 1; why.append("A級%d人" % int(na))
    return n, "・".join(why)


def _o_mkt(odds_map):
    """3連単オッズから市場の 1着率・3着内率（艇ごと）を出す。120組のうち100組以上ないときは None。"""
    q = {}
    for k, v in (odds_map or {}).items():
        try:
            o = float(v)
        except (TypeError, ValueError):
            continue
        if o > 0 and len(str(k).split("-")) == 3:
            q[str(k)] = 1.0 / o
    if len(q) < 100:
        return None
    s = sum(q.values())
    p1 = {str(b): 0.0 for b in range(1, 7)}; p3 = {str(b): 0.0 for b in range(1, 7)}
    for k, v in q.items():
        a = k.split("-")
        p1[a[0]] = p1.get(a[0], 0.0) + v / s
        for b in a:
            p3[b] = p3.get(b, 0.0) + v / s
    return p1, p3


def _o_combos(odds_map, p3):
    oth = [b for b, _ in sorted(p3.items(), key=lambda kv: -kv[1]) if b != "1"]
    out = []
    for a in oth[:_O_N2]:
        for b in oth[:_O_N3]:
            if a == b:
                continue
            c = "1-%s-%s" % (a, b)
            out.append({"combo": c, "odds": _fnum((odds_map or {}).get(c)) or None, "stake": _O_UNIT})
    out.sort(key=lambda p: (p["odds"] or 9e9))
    return out, oth


def _o_start(lane, odds_map, rc=None):
    """判定時に呼ぶ。展示進入が枠なり崩れ・1号艇が1コースなら「候補」。判定時の市場1号艇1着率も参考に記録。
    v252: 展示で1号艇の順位（ex1）も持たせる。"""
    try:
        if not lane or not lane.get("known") or lane.get("wakunari"):
            return {}
        txt = str(lane.get("text") or "")
        if not txt.startswith("1-"):
            return {}
    except Exception:
        return {}
    m = _o_mkt(odds_map)
    out = {"status": "候補", "lane": txt, "p1_0": (round(m[0]["1"], 4) if m else None)}
    if _O_V253:   # v253: 荒れやすい崩れレース×BOX上位5個×200〜500倍
        out["v253"] = 1
        rk, na = _o_ar_card(rc) if rc is not None else (None, None)
        out["nat1rank"] = rk; out["nA"] = na
        if m:
            try:
                n, why = _o_ar_judge(out, m[0]["1"])
                pk0, bx0 = _o_ar_picks(odds_map)
                out.update(pre=("買い" if (n >= 2 and pk0) else "見送り"), picks0=pk0, boxes0=bx0, ar_n0=n)
            except Exception:
                pass
        return out
    if _O_V252 and rc is not None:
        try:
            rk, _c1 = _p_ex1_cls1(rc)
            if rk is not None:
                out["ex1"] = rk
        except Exception:
            pass
    if m:   # v211: 判定時のオッズでの見込み（確定は締切約5分前）。検証では10分前のオッズで決めても182R 107.8%（5分前122.6%）
        try:
            pk0, oth0 = _o_combos(odds_map, m[1])
            pk0 = [p for p in pk0 if (p.get("odds") or 0) >= _O_ODDS_MIN]   # v238: 見込みの目も同じ切り方
            x0 = m[0]["1"]
            out.update(pre=("買い" if _O_P1_LO <= x0 < _O_P1_HI else "見送り"), picks0=pk0, order0=oth0)
        except Exception:
            pass
    return out


def _o_decide(ov, odds_now, now_s):
    """締切約4〜6分前に呼ぶ。市場の1号艇1着率が 35〜45% なら 1号艇頭の9点を買う。"""
    ov = dict(ov)
    ov["t1"] = now_s
    m = _o_mkt(odds_now)
    if not m:
        ov.update(status="見送り", reason="締切前のオッズが取れなかった")
        return ov
    p1, p3 = m
    x = p1.get("1", 0.0)
    ov["p1"] = round(x, 4)
    if _O_V253 and ov.get("v253"):
        n, why = _o_ar_judge(ov, x)
        ov["ar_n"] = n
        if n < 2:
            ov.update(status="見送り", reason="荒れやすい条件が%d/3（%s）・2つ以上で買う" % (n, why or "なし"))
            return ov
        picks, bx = _o_ar_picks(odds_now)
        ov["boxes"] = bx
        if not picks:
            ov.update(status="見送り", reason="荒れやすい（%s）が、%g〜%g倍の目が無い" % (why, _O_AR_LO, _O_AR_HI))
            return ov
        ov.update(status="買い", picks=picks,
                  reason="進入崩れ・荒れやすい（%s）→ 3連単BOX %s の%g〜%g倍の目%d点"
                         % (why, "・".join("{%s}" % "・".join(b) for b in bx), _O_AR_LO, _O_AR_HI, len(picks)))
        return ov
    picks, oth = _o_combos(odds_now, p3)
    ov["order"] = oth
    ov["all9"] = [p["combo"] for p in picks]   # 参考: 絞る前の9点
    picks = [p for p in picks if (p.get("odds") or 0) >= _O_ODDS_MIN]
    if not (_O_P1_LO <= x < _O_P1_HI):
        ov.update(status="見送り", reason="市場の1号艇1着率 %.1f%%（買うのは%d〜%d%%）" % (x * 100, int(_O_P1_LO * 100), int(_O_P1_HI * 100)))
        if _O_PAPER_LO <= x < _O_PAPER_HI:
            ov["skip_picks"] = picks   # 紙の数字（前向き確認用）
        return ov
    if _O_V252:
        _e1 = ov.get("ex1"); _p0 = ov.get("p1_0")
        _dp = (x - float(_p0)) if _p0 is not None else None
        _mk_ex = (_e1 is not None and int(_e1) == 1)
        _mk_buy = (_dp is not None and _dp > _O_MK_DP)
        ov["mk"] = ("展示1位" if _mk_ex else "") + ("・" if (_mk_ex and _mk_buy) else "") + ("買われた" if _mk_buy else "")
        if _dp is not None:
            ov["dp1"] = round(_dp, 4)
        if not (_mk_ex or _mk_buy):
            ov.update(status="見送り", skip_picks=picks,
                      reason="目印なし（展示で1号艇%s・判定時→決定時の1号艇1着率 %s）"
                             % (("%d位" % int(_e1)) if _e1 is not None else "の順位不明",
                                ("%+.1fpt" % (_dp * 100)) if _dp is not None else "不明"))
            return ov
    if not picks:
        ov.update(status="見送り", reason="条件は合ったが、9点の中に%g倍以上の目が無い" % _O_ODDS_MIN)
        return ov
    ov.update(status="買い", picks=picks,
              reason="進入崩れ・1号艇1コース・市場の1号艇1着率%.1f%% → 1号艇頭、2着%s・3着%s の9点のうち%g倍以上の%d点"
                     % (x * 100, ",".join(oth[:_O_N2]), ",".join(oth[:_O_N3]), _O_ODDS_MIN, len(picks))
                     + (("・目印 %s" % ov.get("mk")) if (_O_V252 and ov.get("mk")) else ""))
    return ov


# ============ v235b(2026-11-26 藤田「今日のO案買いが全て反映されてない」) ============
#   （見込みだけの的中は res-hit を使わない＝カードの「🎯 的中」の印・緑枠は実弾の的中だけ）
#   v235（11/23）の「買い見込み」の結果表示・取り消し通知が、その後の v236/v237 で main から消えていたので入れ直す。
#   - 精算で見込みの9点（picks0）にも pre_hit / pre_ret を付ける（台帳の過去行は書き換えず、表示時に確定配当で出す）
#   - カード: 「見込みは買い → 決定は見送り」＋見込みの9点と結果／9点が入れ替わったときは見込み側も併記
#   - 結果欄: 「O案の買い見込み 的中／不的中（実弾外）」
#   - ④通算: 「O案を買い見込みの通知で買った場合（参考）」行
#   - 通知: 見込みを通知したレースが決定で見送りになったら「⬜ O案 取り消し（見送りに決定）」を1回
#   実弾の数え方（締切約5分前の決定）は変えない。_O_PRE_SHOW = False で v237 と同じ。
_O_PRE_SHOW = True


def _o_pre_res(ov, win_combo=None, pay=None):
    """v235b: 見込みの9点（判定時オッズ）の結果。(投資, 的中0/1, 払戻) か None（見込みが買いでない・未確定）。"""
    ov = ov or {}
    if ov.get("pre") != "買い" or not ov.get("picks0"):
        return None
    stake = sum(_fnum(p.get("stake")) or _O_UNIT for p in ov["picks0"])
    if str(ov.get("pre_hit", "")) != "":
        return stake, int(ov.get("pre_hit") or 0), _fnum(ov.get("pre_ret"))
    if not win_combo:
        return None
    try:
        pay = float(pay)
    except (TypeError, ValueError):
        pay = 0.0
    h = 0; ret = 0.0
    for p in ov["picks0"]:
        if p.get("combo") == win_combo:
            h = 1
            ret += (_fnum(p.get("stake")) or _O_UNIT) * ((pay / 100.0) if pay > 0 else _fnum(p.get("odds")))
    return stake, h, int(ret)


def _o_pre_settle(ov, win_combo, pay):
    """v235b: 精算時に見込み9点の結果を記録する。"""
    if not _O_PRE_SHOW or not ov:
        return ov
    rr = _o_pre_res(dict(ov, pre_hit=""), win_combo, pay)
    if rr:
        ov = dict(ov, pre_hit=rr[1], pre_ret=rr[2])
    return ov


def _o_pre_html(ov, win_combo=None, pay=None):
    """v235b: カードに出す見込み側の1行（見込み→見送り／9点入れ替わり のときだけ）。"""
    if not _O_PRE_SHOW:
        return ""
    ov = ov or {}
    if ov.get("pre") != "買い" or not ov.get("picks0"):
        return ""
    stt = ov.get("status")
    if stt == "買い":
        if set(p.get("combo") for p in ov.get("picks") or []) == set(p.get("combo") for p in ov["picks0"]):
            return ""
        head = "買い見込みの%s（判定時・決定で入れ替わった）" % ("目" if ov.get("v253") else "9点")
    elif stt == "見送り":
        head = "<b>見込みは買い → 決定は見送り</b>（実弾外）"
    else:
        return ""
    tail = ""
    rr = _o_pre_res(ov, win_combo, pay)
    if rr:
        _est = (str(ov.get("pre_hit", "")) == "" and _fnum(pay) <= 0)
        tail = ('　<span class="res-hit">見込みなら的中（払戻%s円%s）</span>' % (f"{int(rr[2]):,}", "・判定時オッズで推定" if _est else "") if rr[1] == 1
                else '　<span class="res-miss">見込みでも不的中</span>')
    return ('<div class="tsub" style="margin-top:2px;color:#5c6b7a">└ %s　%s%s</div>'
            % (head, _j_fmt(ov["picks0"], win_combo), tail))


def _o_line(uv, r=None):
    """カード内のO案の1行。v235b: r（台帳の行）を渡すと見込み側の結果も出す。"""
    ov = (uv or {}).get("oplan") or {}
    stt = ov.get("status")
    if not stt:
        return ""
    _w = (r or {}).get("win_combo") if (r or {}).get("status") == "settled" else None
    _pre = _o_pre_html(ov, _w, (r or {}).get("payout"))
    lab = '<b style="color:%s">O案</b>' % _O_COLOR
    if stt == "候補" and ov.get("v253"):
        return ('<div class="tsub" style="margin-top:2px">%s（検証中） 候補（進入崩れ %s・1号艇1コース → 締切約5分前に「荒れやすい」2つ以上なら'
                '3連単BOX上位%d個の%g〜%g倍の目%s）</div>'
                % (lab, ov.get("lane", ""), _O_AR_NBOX, _O_AR_LO, _O_AR_HI,
                   ("・今の見込み %s %d点" % (ov.get("pre", ""), len(ov.get("picks0") or []))) if ov.get("pre") else ""))
    if stt == "候補":
        return ('<div class="tsub" style="margin-top:2px">%s 候補（進入崩れ %s・1号艇1コース → 締切%g〜%g分前のオッズで市場の1号艇1着率が%d〜%d%%%sなら1号艇頭9点%s）</div>'
                % (lab, ov.get("lane", ""), _G_HI, _G_LO, int(_O_P1_LO * 100), int(_O_P1_HI * 100),
                   ("・目印（展示1号艇1位か1号艇が買われた）あり" if _O_V252 else ""), ("のうち%g倍以上" % _O_ODDS_MIN) if _O_ODDS_MIN > 0 else ""))
    if stt == "買い":
        tail = ""
        if str(ov.get("hit", "")) != "":
            tail = ('　<span class="res-hit">的中（払戻%s円）</span>' % f"{int(_fnum(ov.get('ret'))):,}"
                    if str(ov.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
        if ov.get("v253"):
            return ('<div class="tsub" style="margin-top:2px">%s <b style="color:#1c7a38">決定：買い（検証中・金額に数えない）</b>　BOX %s　%s　%d点×%s円%s</div>'
                    % (lab, "・".join("{%s}" % "・".join(b) for b in ov.get("boxes") or []), _j_fmt(ov.get("picks")),
                       len(ov.get("picks") or []), f"{_O_UNIT:,}", tail)) + _pre
        return ('<div class="tsub" style="margin-top:2px">%s <b style="color:#1c7a38">決定：買い</b>　%s　%d点×%s円%s</div>'
                % (lab, _j_fmt(ov.get("picks")), len(ov.get("picks") or []), f"{_O_UNIT:,}", tail)) + _pre
    return ('<div class="tsub" style="margin-top:2px">%s 見送り<span style="color:#8a97a5">（%s）</span></div>' % (lab, ov.get("reason", ""))) + _pre


def _push_o_pre(hd, jcd, rno, closed_hm, ov, mins_left=None):
    """v211: O案の「買い見込み」を判定時（締切約10〜13分前）に1回だけ通知。確定は締切約5分前の通知。"""
    if not _PUSH_TOPIC or not _O_LIVE or _V258_REC or (ov or {}).get("status") != "候補" or (ov or {}).get("pre") != "買い":
        return
    k = (hd, str(jcd), str(rno), "O0")
    if k in _push_sent:
        return
    _push_sent.add(k)
    pk = ov.get("picks0") or []
    place = "%s%sR" % (_VEN.get(int(jcd), str(jcd)), rno)
    if ov.get("v253"):
        lines = ["進入崩れ（%s）・荒れやすい%d/3 → 買い見込み（検証中）" % (ov.get("lane", ""), int(ov.get("ar_n0") or 0)),
                 "3連単BOX %s の%g〜%g倍の目 %d点（1点1,000円）" % ("・".join("{%s}" % "・".join(b) for b in ov.get("boxes0") or []), _O_AR_LO, _O_AR_HI, len(pk))]
        lines += ["%s（%g倍）" % (p.get("combo"), _fnum(p.get("odds"))) for p in pk]
        lines.append("⚠ 検証中＝実際の金額には数えない。確定は締切約5分前　締切 %s%s"
                     % (closed_hm, ("（あと約%d分）" % max(1, int(mins_left))) if mins_left is not None else ""))
        _push_async("🟩 O案（検証中） 買い見込み　%s（締切%s）" % (place, closed_hm), "\n".join(lines), ["green_square"], key=k)
        return
    lines = ["進入崩れ（%s）・1号艇1コース・今の1号艇1着率%.0f%%（35〜45%%）→ 買い見込み" % (ov.get("lane", ""), _fnum(ov.get("p1_0")) * 100)]
    lines += ["3連単 %s（%s倍）" % (p.get("combo"), ("%g" % _fnum(p.get("odds"))) if p.get("odds") else "—") for p in pk]
    lines.append("確定は締切約5分前（オッズが動くと見送りに変わることあり）　締切 %s%s"
                 % (closed_hm, ("（あと約%d分）" % max(1, int(mins_left))) if mins_left is not None else ""))
    _push_async("🟩 O案%s 買い見込み　%s（締切%s）" % ("（検証中）" if _O_KENSHO else "", place, closed_hm), "\n".join(lines), ["green_square"], key=k)


def _push_o_cancel(hd, jcd, rno, closed_hm, ov):
    """v235b: 「買い見込み」を通知したレースが、締切約5分前の決定で見送りになったら1回だけ取り消しを通知。"""
    if not _PUSH_TOPIC or not _O_LIVE or _V258_REC or not _O_PRE_SHOW or (ov or {}).get("status") != "見送り" or (ov or {}).get("pre") != "買い":
        return
    if (hd, str(jcd), str(rno), "O0") not in _push_sent:
        return   # 見込みを通知していないレースには送らない
    k = (hd, str(jcd), str(rno), "OX")
    if k in _push_sent:
        return
    _push_sent.add(k)
    place = "%s%sR" % (_VEN.get(int(jcd), str(jcd)), rno)
    lines = ["締切約5分前のオッズで見送りに決定（%s）" % (ov.get("reason") or ""),
             "買い見込みの買い目は買わないでください　締切 %s" % closed_hm]
    _push_async("⬜ O案 取り消し（見送りに決定）　%s（締切%s）" % (place, closed_hm), "\n".join(lines), ["white_large_square"], key=k)


def _push_p(hd, jcd, rno, closed_hm, pv, mins_left=None, final=False):
    """v212(藤田「P案とO案はntfyに告知が来るようにして」): P案（検証中）の通知。
    判定時（締切約10〜13分前）に仮の買い目で1回。締切約5分前の決定で買い目が仮と変わったときだけもう1回。"""
    if not _PUSH_TOPIC or not _P_EVAL or not pv:
        return
    if final:
        if pv.get("status") != "買い":
            return
        if not pv.get("ex_late") and list(pv.get("boxes") or []) == list(pv.get("boxes0") or []):
            return   # 仮と同じなら2回目は送らない
        k = (hd, str(jcd), str(rno), "P1"); bx = pv.get("boxes"); head = "🟪 %s買い目が変わった" % _P_FULL
        note = "締切約5分前のオッズで決定（判定時の仮の買い目から変更）"
        if pv.get("ex_late"):   # v276: 判定時は展示の順位か級別が無くて保留 → 取れて買いに決まった（これが1回目の通知）
            head = "🟪 %s買い" % _P_FULL; note = "展示の順位が取れたので買いに決定（買い目はこのまま変えない）"
    else:
        if pv.get("status") != "候補" or not pv.get("boxes0"):
            return
        if _P_V236 and pv.get("ex1") is not None and int(pv.get("ex1")) > _P_EX1_MAX:
            return   # v236: 展示で1号艇4位以下は見送り見込み＝通知しない
        if _P_FAVMIN and pv.get("fav0") is not None and _fnum(pv.get("fav0")) < _P_FAVMIN:
            return   # v270: 一番人気8倍未満は見送り見込み＝通知しない
        if _p_v276_skip(pv):
            return   # v276: A級が少ない・展示の順位がまだ＝通知しない（取れて買いになれば決定時に通知）
        k = (hd, str(jcd), str(rno), "P0"); bx = pv.get("boxes0"); head = "🟪 %s買い" % _P_FULL
        note = ("判定時のオッズで確定した買い目（締切前に変えない・20倍未満と500倍以上は締切約5分前に外す）" if _P_V259 else "判定時のオッズでの買い目（締切約5分前に変わったときだけもう一度通知）")
    if k in _push_sent:
        return
    _push_sent.add(k)
    place = "%s%sR" % (_VEN.get(int(jcd), str(jcd)), rno)
    lines = ["大崩れ（展示進入 %s・%d艇が動いた）" % (pv.get("lane", ""), int(pv.get("nmove") or 0)),
             "3連単 %s（%s・1点1,000円）" % (_p_bx(bx), "3BOXから20倍未満を除く" if _P_V224 else "6点から20倍未満を除く"), note,
             ("締切 %s%s" if _P_LIVE else "⚠ 検証中＝実際の金額には数えない案　締切 %s%s") % (closed_hm, ("（あと約%d分）" % max(1, int(mins_left))) if mins_left is not None else "")]
    _push_async("%s　%s（締切%s）" % (head, place, closed_hm), "\n".join(lines), ["purple_square"], key=k)


def _push_iw(hd, jcd, rno, closed_hm, v, mins_left=None):
    """v251: I案2着広げ（実弾）の買いが出たら1回だけ通知。"""
    if not _PUSH_TOPIC or not (_IW_EVAL and _IW_LIVE) or (v or {}).get("status") != "買い" or not v.get("picks"):
        return
    k = (hd, str(jcd), str(rno), "IW")
    if k in _push_sent:
        return
    _push_sent.add(k)
    pk = v.get("picks") or []
    place = "%s%sR" % (_VEN.get(int(jcd), str(jcd)), rno)
    lines = ["頭%s → 2・3着{%s} のBOX %d点" % (str(v.get("axis", "")).split("-")[0], ",".join(v.get("cand") or []), len(pk))]
    lines += ["3連単 %s（%s倍）" % (p.get("combo"), ("%g" % _fnum(p.get("odds"))) if p.get("odds") else "—") for p in pk]
    lines.append("合計 %s円　締切 %s%s" % (f"{int(sum(_fnum(p.get('stake')) for p in pk)):,}", closed_hm,
                                       ("（あと約%d分）" % max(1, int(mins_left))) if mins_left is not None else ""))
    _push_async("🟢 I案2着広げ 買い　%s（締切%s）" % (place, closed_hm), "\n".join(lines), ["green_circle"], key=k)


def _push_o(hd, jcd, rno, closed_hm, ov, mins_left=None):
    """v206: O案の買いが決まった瞬間(締切約4〜6分前)に1回だけ通知。"""
    if not _PUSH_TOPIC or not _O_LIVE or _V258_REC or (ov or {}).get("status") != "買い":
        return
    k = (hd, str(jcd), str(rno), "O")
    if k in _push_sent:
        return
    _push_sent.add(k)
    pk = ov.get("picks") or []
    place = "%s%sR" % (_VEN.get(int(jcd), str(jcd)), rno)
    if ov.get("v253"):
        lines = ["進入崩れ（%s）・荒れやすい%d/3 → 3連単BOX %s の%g〜%g倍の目%d点"
                 % (ov.get("lane", ""), int(ov.get("ar_n") or 0), "・".join("{%s}" % "・".join(b) for b in ov.get("boxes") or []), _O_AR_LO, _O_AR_HI, len(pk))]
    else:
        lines = ["進入崩れ（%s）・1号艇1コース → 1号艇頭%d点" % (ov.get("lane", ""), len(pk))]
    lines += ["3連単 %s（%s倍）" % (p.get("combo"), ("%g" % _fnum(p.get("odds"))) if p.get("odds") else "—") for p in pk]
    lines.append(("合計 %s円（⚠ 検証中＝実際の金額には数えない）　締切 %s%s" if _O_KENSHO else "合計 %s円　締切 %s%s") % (f"{len(pk) * _O_UNIT:,}", closed_hm,
                                          ("（あと約%d分）" % max(1, int(mins_left))) if mins_left is not None else ""))
    _push_async("🟩 O案%s 買い　%s（締切%s）" % ("（検証中）" if _O_KENSHO else "", place, closed_hm), "\n".join(lines), ["green_square"], key=k)



# ============ v207(2026-11-12 藤田「このロジックで検証していく。実際に買いに表示して欲しいけど（検証中）と表記にして
#              実際の金額カウントには入れないで。④ 実弾の案 成績表には表記して」): P案（大崩れ×3艇BOX×3組・検証中） ============
#   対象: 判定時の展示進入で、枠番と違うコースに入った艇が3艇以上（大きな崩れ）。
#   決定: 締切約4〜6分前（G/J/F/O案と同じ決定窓）の3連単オッズで、6艇を「市場の3着内率」順に1〜6番手に並べる（1号艇も含む）。
#   買い目: 3艇BOXを3組 {1・2・4番手} {1・3・4番手} {3・4・5番手} ＝18点・1点1,000円（1レース18,000円）。
#   出どころ: 11/11の大崩れ15Rに当てはめて 4,560通りから一番当たった形（15R中11的中・228%）。
#     ⚠ 結果を見てから選んだ形。11/11以外の482Rでは的中30.1%・回収66.0%（9月57%/10月73%/11月49%）。
#     → 実弾にはしない。カードと④成績表に「（検証中）」で出すだけで、今日の実弾合計・①②・このレースで買う合計には入れない。通知も送らない。
#   戻すときは _P_EVAL = False。
_P_EVAL = True
_P_UNIT = 1000
_P_MOVE_MIN = 3
_P_BOXES = ((0, 1, 3), (0, 2, 3), (2, 3, 4))   # 0始まりの番手（=1・2・4番手 / 1・3・4番手 / 3・4・5番手）
# ============ v218(2026-11-12 藤田「11月だけでP案の回収率を最大限に上がる方法を検証して」→「さらに買い目も工夫していいよ　とにかく回収率をめっちゃ上げて」) ============
#   検証（台帳9/23〜11/12の展示進入崩れ497R・決定=締切5分前オッズ・精算=確定配当）:
#     ・動いた艇の数: 5艇以上は3〜4艇より毎月30〜40pt良い（全部の形で同じ向き）。
#     ・BOXの形を自由に探すと過学習（学習月で200%超 → 残りの月で15〜78%）。形は簡単なものだけ比べた。
#     ・5艇以上104R: 今の3組18点＋20倍未満切り 100.9%（9月59/10月110/11月115）
#                   → {1・2・4番手}の1組だけ＋20倍未満切り 平均4.9点 的中18R 回収116.3%（9月104.5/10月109.0/11月141.2）。大きい配当3本を除くと84.9%。
#   ⚠ 件数が少ない（104R・的中18）。{1・2・4番手}は探して見つけた形（今の3組の1組目なので選び直しではない）。検証中のまま・お金には数えない。
#   v217までの記録は消さず、④の数字・通算は新しい決まりで計算し直して出す（_p_v218）。戻すときは _P_V218 = False。
_P_V218 = True
if _P_V218:
    _P_MOVE_MIN = 5
    _P_BOXES = ((0, 1, 3),)
_P_CUT = 20.0      # v218: 決定時オッズで20倍未満の点は買わない
# v238(2026-11-27 藤田「O案とP案をもっと回収率を上げる方法」): P案は決定時オッズで500倍以上の点も買わない。
#   検証（9/23〜11/26・5艇以上崩れ×展示1号艇1〜3位・93R・公式払戻）: 500倍以上の点は208点で的中0。
#     今 平均16.9点 的中25 回収128.2% 上位3本除く81.8% 収支+44.4万 ／ 500倍以上も切る 平均14.7点 的中25 回収147.8% 上位3本除く94.3% 収支+65.2万
#     前103→118／後177→207／新99→112。20万円以上の当たり4本（200〜500倍）は全部残る。
#   全レースでも5分前の板で500倍以上の3連単は回収44〜54%（ほかの帯は64〜76%）＝超大穴は買われすぎ。300倍で切るのは全体では根拠がないので切らない。
#   戻すときは _P_V238 = False。
_P_V238 = True
_P_CUT_HI = 500.0
# v265(2026-12-10 藤田「BOX18点で良い」): オッズで切らずに3BOX18点を全部買う。
#   検証（9/23〜12/8・5艇以上崩れ×展示1号艇1〜3位・判定時の3着内順・公式払戻）:
#     BOX18点全部 112R 的中31 回収104% 上位3除く57% 収支+7.8万／直近30日 42R 的中12 回収191% 上位3除く66% 収支+69.0万／12/2〜 10R 的中2 46%
#     20倍未満切り（判定時）は 的中23 103%＝低いオッズの切りは効いていない。500倍以上切り（判定時）は114%（+17万）だが藤田は全部買いを選んだ。
#   ⚠ 目安（100R以上・上位3除く90%超）未達。見直し: v265から実弾50Rで回収80%未満なら切りの形（判定時500倍以上切り）を比べ直す。
#   戻すときは _P_V265 = False。
_P_V265 = True
if _P_V265:
    _P_V238 = False
    _P_CUT = 0.0
# v219(2026-11-12 藤田「この3個のBOXを買えばいいんじゃない？」→ 記録だけ並べて比べる案に「OK それで進めて」):
#   P案の同じレースで「3BOX版」{1・2・4番手}{1・4・6番手}{3・4・5番手}・20倍未満切りも記録だけ取る（画面の買い目は1BOXのまま）。
#   検証104R: 3BOX版 平均17点 的中28 回収111.4% 収支+20.0万（9月75/10月107/11月149・大きい3本除く71.4%・最大の下げ-42.1万）
#            1BOX   平均5点  的中18 回収116.3% 収支+8.3万（大きい3本除く84.9%・最大の下げ-10.1万）。
#   追加の2BOXは20通りから上位を選んだ形＝良く見えやすい。2〜4週間の前向きの数字で比べて決める。戻すときは _P_BOX3_ON = False。
_P_BOX3_ON = True
_P_BOX3 = ((0, 1, 3), (0, 3, 5), (2, 3, 4))
# v224(2026-11-16 藤田「P案（検証中）は要らなくて　P案3BOX版（検証中）で表示して」):
#   P案の買い目そのものを3BOX版にする（判定・決定・通知・①・④・通算すべて）。1BOX版は出さない＝別記録の box3 は取らない。
_P_V224 = True
if _P_V224:
    _P_BOXES = _P_BOX3
    _P_BOX3_ON = False
# ============ v271(2026-12-13 藤田「4BOX 24点全部に切り替えて」) ============
#   P案の買い目に {2・3・5番手}（0始まり (1,2,4)）のBOXを足して4BOX 24点にする。オッズでは切らない（v265のまま）。
#   {2・3・5番手}は 9/23〜12/12 の全11,645Rで「最終50倍以上で決まった3艇の番手」が一番多かった形（{2・3・4}と同数271回）。P案の結果から選んだ形ではない。
#   検証（P案の条件＝5艇以上崩れ×展示1号艇1〜3位×一番人気8倍以上・96R・締切10分前の板で並びを作り直し・公式払戻・1点1,000円）:
#     3BOX18点 投資172.8万 回収197.1万 的中27(28%) 回収114.1% 上位3本除く59.4% 最大の下げ-47.0万 最大連敗13
#     4BOX24点 投資230.4万 回収286.4万 的中35(37%) 回収124.3% 上位3本除く83.3% 最大の下げ-60.8万 最大連敗7
#     前半9/23〜11/15 111%→108%（ほぼ同じ）／後半11/16〜12/12 120%→159%。⚠ 差は後半に寄っている。
#   見直し: v271から実弾30Rで回収80%未満なら3BOXに戻す（_P_V271=False）。
_P_V271 = True
if _P_V271:
    _P_BOXES = _P_BOX3 + ((1, 2, 4),)
_P_COLOR = "#7b5ea7"          # 藤色
_P_BG = "#f3effa"
# v251(2026-12-02 藤田「P案とI案2着広げも実弾にして main に上げてよい」): P案3BOX（大荒れ狙い）と I案2着広げを実弾にする。
#   今日の実弾合計・①②・このレースで買う合計・③④の実弾行・通知に入る。買う決まり・買い目・金額は変えない。False で検証中に戻る。
#   実弾化の時点の成績（台帳）: P案 12R 的中3・回収311%・上位3本除外0%／I案2着広げ 17R 的中6・回収104%・上位3本除外20%（目安の100R・90%には未達）。
_P_LIVE = True
_IW_LIVE = True
# v254(2026-12-05 藤田「I案も検証中にして買い目に出さないで」): I案2着広げを実弾から検証中に戻す（お金に数えない・通知なし）。
#   買い目の表・黄色い枠には出さず、判定・記録・精算と④の表（I案2着広げ（検証中））だけ続ける。
#   検証（[[boat-race-iplan-atama-1205]]）: 19R 93.4%（頭1号艇12R 147.9%／頭1号艇以外7R 0%）。I案（新I案）は v228 から記録のみのまま。
_IW_LIVE = False
_IW_HIDE_BUY = True
_V258_REC = True   # v258: P4・PN・O案・I案2着広げは記録のみ（④の表・買い目・通知に出さない）
_P_TAG = "" if _P_LIVE else "（検証中）"
_P_NAME = "P案3BOX版" if _P_V224 else "P案"   # v224: 画面・通知での名前
_P_FULL = _P_NAME + _P_TAG                     # 例「P案3BOX版（検証中）」
_P_RULE = ("3着内順{1・2・4}{1・4・6}{3・4・5番手}の3BOX・20倍未満は買わない" if _P_V224
           else "3着内順1・2・4番手のBOX・20倍未満は買わない")
# ============ v236(2026-11-25 藤田「一番の目的は大荒れのレースで大荒れで高オッズを当てるのが目的」→「そうして」) ============
#   P案3BOX版（大荒れ狙い・検証中）は「展示で1号艇1〜3位」のときだけ買い。展示で1号艇4位以下は見送り（同じ買い目を rec4 に記録だけ）。
#   あわせて中穴狙いの「2頭流し×1号艇B級」（市場3着内順 1・2番手→1〜4番手→1〜4番手・20倍未満切り）を nag に記録だけ取る。
#   検証（9/23〜11/24・5艇以上崩れ・oddsts 締切約5分前・公式払戻）:
#     3BOX 全部 120R 112.3%（上位3除く76.3%）／展示1号艇1〜3位 92R 130.5%（83.5%・前半99/後半168）／4位以下 28R 52.5%（13.0%）
#     4艇以上崩れでも同じ向き（1〜3位 86.8%・4位以下 46.0%）。レースを広げると負ける（全レース63%・3艇以上66%・4艇以上75%）。
#     2頭流し×1号艇B級 65R 124.8%（上位3除く98.4%）。展開読みの3BOX・固め/中荒れ/大荒れの3段BOXは全部負け（57〜79%）。
#   ⚠ 12通りから選んだ条件・92R。前向きの記録で確かめる。お金には数えない（今まで通り）。
#   ④・通算の3本（本体・4位以下の記録・2頭流しの記録）は v236 以降の記録だけ数える。戻すときは _P_V236 = False。
_P_V259 = True   # v259: 判定時の仮の買い目をそのまま決定にする
_P_V236 = True
_P_EX1_MAX = 3          # v236: 展示で1号艇がこの順位以内なら買い
_P_FAVMIN = 8.0         # v270: 判定時に一番人気の3連単がこの倍率未満なら見送り（記録だけ）。0で無効
if _P_V236:
    _P_FULL = "P案3BOX（大荒れ狙い）" if _P_LIVE else "P案3BOX（大荒れ狙い・検証中）"
    _P_RULE = "展示で1号艇1〜3位のときだけ・" + _P_RULE
if _P_V238:
    _P_RULE = _P_RULE.replace("20倍未満は買わない", "20倍未満と500倍以上は買わない")
if _P_V265:
    _P_RULE = _P_RULE.replace("・20倍未満は買わない", "の3連単18点を全部（オッズで切らない・v265〜）")
if _P_V271:   # v271: 4BOX 24点
    _P_RULE = _P_RULE.replace("{3・4・5番手}の3BOX", "{3・4・5}{2・3・5番手}の4BOX").replace("18点を全部（オッズで切らない・v265〜）", "24点を全部（オッズで切らない・v271〜）")
# v276(2026-12-16 藤田「1、2、3 で進めてほしい」): A級3人以上だけ買う・展示の順位が取れなければ見送る（どちらも同じ買い目を記録だけ）。v276より前の記録には当てない。
_P_V276 = True
_P_A_MIN = 3            # A級（A1・A2）がこの人数以上のときだけ買い
if _P_V276:
    _P_RULE = "A級%d人以上・" % _P_A_MIN + _P_RULE
_PN_COLOR = "#5b7fa8"   # v236: 2頭流しの記録の色


def _p_ex1_cls1(rc):
    """v236: (展示で1号艇の順位 or None, 1号艇の級別)。"""
    rk = None; c1 = None
    try:
        e = _ex_rank1(rc)
        rk = int(e["rank"]) if e else None
    except Exception:
        rk = None
    try:
        for b in extract_boats(rc):
            if int(b.get("frame")) == 1:
                c1 = b.get("cls")
    except Exception:
        pass
    return rk, c1


def _p_v276_skip(pv):
    """v276: 見送りなら (記録のキー, 理由)、買ってよければ None。v276 の印がない記録は今まで通り（None）。"""
    if not _P_V276 or not (pv or {}).get("v276"):
        return None
    if pv.get("ex1") is None:
        return "noex", "展示で1号艇の順位が取れない（取れたときだけ買い）"
    na = pv.get("nA")
    if na is None:
        return "a2", "6艇の級別が取れない（A級%d人以上のときだけ買い）" % _P_A_MIN
    if int(na) < _P_A_MIN:
        return "a2", "A級が%d人（%d人以上のときだけ買い）" % (int(na), _P_A_MIN)
    return None


def _p_nag(order, odds_now):
    """v236: 2頭流し 1・2番手 → 1〜4番手 → 1〜4番手（12点）から20倍未満を除く。"""
    top4 = order[:4]; out = []
    for a in order[:2]:
        for b in top4:
            for c in top4:
                if len({a, b, c}) < 3:
                    continue
                cb = "%s-%s-%s" % (a, b, c)
                o = _fnum((odds_now or {}).get(cb)) or 0
                if o >= _P_CUT:
                    out.append({"combo": cb, "odds": o, "stake": _P_UNIT})
    out.sort(key=lambda p: p["odds"])
    return out


def _p_nmove(txt):
    try:
        a = str(txt or "").split("-")
        if len(a) != 6:
            return None
        return sum(1 for i, b in enumerate(a) if int(b) != i + 1)
    except Exception:
        return None


def _p_order(odds_map):
    """v207b: 市場の3着内率で6艇を並べ、3艇BOX×3組を返す。取れなければ (None, None)。"""
    m = _o_mkt(odds_map)
    if not m:
        return None, None
    order = [b for b, _ in sorted(m[1].items(), key=lambda kv: -kv[1])]
    if len(order) < 6:
        return None, None
    return order, ["".join(order[i] for i in t) for t in _P_BOXES]


def _p_start(lane, odds_map=None, rc=None):
    """判定時に呼ぶ。展示進入で3艇以上がコースを動いていれば「候補」。
    v207b: 判定時のオッズでの仮の並び・仮のBOXも持たせる（画面で先に見せるため。決定は締切前のオッズ）。
    v236: 展示で1号艇の順位（ex1）と1号艇の級別（cls1）も持たせる。"""
    try:
        if not lane or not lane.get("known") or lane.get("wakunari"):
            return {}
        nm = _p_nmove(lane.get("text"))
        if nm is None or nm < _P_MOVE_MIN:
            return {}
        pv = {"status": "候補", "lane": str(lane.get("text")), "nmove": nm}
        if _P_V224:
            pv["v224"] = 1   # v224: 3BOX版の記録
        if _P_V236:
            pv["v236"] = 1
            if rc is not None:
                rk, c1 = _p_ex1_cls1(rc)
                if rk is not None:
                    pv["ex1"] = rk
                if c1:
                    pv["cls1"] = c1
        if _P_V276:
            pv["v276"] = 1
            pv["nA"] = _o_ar_card(rc)[1] if rc is not None else None
        try:
            o0, b0 = _p_order(odds_map)
            if o0:
                pv.update(order0=o0, boxes0=b0)
        except Exception:
            pass
        try:   # v270: 判定時の一番人気の3連単の倍率
            _fv = [float(v) for v in (odds_map or {}).values() if _fnum(v) > 0]
            if len(_fv) >= 100:
                pv["fav0"] = round(min(_fv), 1)
        except Exception:
            pass
        return pv
    except Exception:
        return {}


def _p_decide(pv, odds_now, now_s):
    """締切約4〜6分前に呼ぶ。市場の3着内率で6艇を並べ、3艇BOXを3組（18点）。v271: 4組（24点）。"""
    pv = dict(pv)
    pv["t1"] = now_s
    if _P_V224:
        pv["v224"] = 1   # v224: 買い目は3BOX版
    m = _o_mkt(odds_now)
    if not m:
        pv.update(status="見送り", reason="締切前のオッズが取れなかった")
        return pv
    p3 = m[1]
    order = [b for b, _ in sorted(p3.items(), key=lambda kv: -kv[1])]
    if len(order) < 6:
        pv.update(status="見送り", reason="6艇そろっていない")
        return pv
    if _P_V259:   # v259: 判定時の並び（仮の買い目）で決める。締切約5分前の並びは late に記録だけ
        o0 = list(pv.get("order0") or [])
        if len(o0) >= 6:
            try:
                lb = [[order[i] for i in t] for t in _P_BOXES]; ls = set(); lp = []
                for bx in lb:
                    for pm in itertools.permutations(bx, 3):
                        c = "-".join(pm)
                        if c in ls:
                            continue
                        ls.add(c)
                        o = _fnum((odds_now or {}).get(c)) or 0
                        if o >= _P_CUT and not (_P_V238 and o >= _P_CUT_HI):
                            lp.append({"combo": c, "odds": o, "stake": _P_UNIT})
                lp.sort(key=lambda q: q["odds"])
                pv["late"] = {"order": order, "boxes": ["".join(b) for b in lb], "picks": lp}
            except Exception as _e:
                print("[P案 late]", _e, flush=True)
            order = o0
            pv["v259"] = 1
    boxes = [[order[i] for i in t] for t in _P_BOXES]
    seen = set(); picks = []; cut = []
    for bx in boxes:
        for pm in itertools.permutations(bx, 3):
            c = "-".join(pm)
            if c in seen:
                continue
            seen.add(c)
            q = {"combo": c, "odds": _fnum((odds_now or {}).get(c)) or None, "stake": _P_UNIT}
            if (_P_V218 and _P_CUT and (q["odds"] or 0) < _P_CUT) or (_P_V238 and (q["odds"] or 0) >= _P_CUT_HI):
                cut.append(q)   # v218: 20倍未満（オッズ不明も）は買わない／v238: 500倍以上も買わない
            else:
                picks.append(q)
    picks.sort(key=lambda p: (p["odds"] or 9e9))
    if _P_BOX3_ON:   # v219: 3BOX版（記録のみ）
        try:
            b3 = [[order[i] for i in t] for t in _P_BOX3]; s3 = set(); p3 = []
            for bx in b3:
                for pm in itertools.permutations(bx, 3):
                    c = "-".join(pm)
                    if c in s3:
                        continue
                    s3.add(c)
                    o = _fnum((odds_now or {}).get(c)) or 0
                    if o >= _P_CUT:
                        p3.append({"combo": c, "odds": o, "stake": _P_UNIT})
            p3.sort(key=lambda p: p["odds"])
            pv["box3"] = {"boxes": ["".join(b) for b in b3], "picks": p3}
        except Exception as _e:
            print("[P案3BOX]", _e, flush=True)
    if _P_V218:
        pv["v218"] = 1
        pv["cut_picks"] = cut
    if _P_V265:
        pv["v265"] = 1
    bxs = "".join("{%s}" % "".join(b) for b in boxes)
    if _P_V236 and pv.get("v236"):
        try:   # v236: 2頭流し×1号艇B級（記録のみ）
            if str(pv.get("cls1") or "") in ("B1", "B2"):
                npk = _p_nag(order, odds_now)
                if npk:
                    pv["nag"] = {"picks": npk, "heads": order[:2], "top4": order[:4]}
        except Exception as _e:
            print("[P案 2頭流し]", _e, flush=True)
        rk = pv.get("ex1")
        if rk is not None and int(rk) > _P_EX1_MAX:   # v236: 展示で1号艇4位以下は見送り（同じ買い目を記録だけ）
            if picks:
                pv["rec4"] = {"picks": picks, "boxes": ["".join(b) for b in boxes]}
            pv.update(status="見送り", order=order, boxes=["".join(b) for b in boxes],
                      reason="展示で1号艇%d位（%d位以内のときだけ買い・4位以下は記録だけ）" % (int(rk), _P_EX1_MAX))
            return pv
    if _P_FAVMIN and pv.get("fav0") is not None and _fnum(pv.get("fav0")) < _P_FAVMIN:   # v270: 荒れそうにない＝見送り（同じ買い目を記録だけ）
        if picks:
            pv["fav8"] = {"picks": picks, "boxes": ["".join(b) for b in boxes]}
        pv.update(status="見送り", order=order, boxes=["".join(b) for b in boxes],
                  reason="一番人気の3連単が%g倍（判定時）＝荒れそうにない（%g倍以上のときだけ買い・同じ買い目を記録だけ）" % (_fnum(pv.get("fav0")), _P_FAVMIN))
        return pv
    _s276 = _p_v276_skip(pv)
    if _s276:   # v276: A級が少ない・展示の順位が取れない＝見送り（同じ買い目を記録だけ）
        if picks:
            pv[_s276[0]] = {"picks": picks, "boxes": ["".join(b) for b in boxes]}
        pv.update(status="見送り", order=order, boxes=["".join(b) for b in boxes], reason=_s276[1] + "・同じ買い目を記録だけ")
        return pv
    if not picks:
        pv.update(status="見送り", order=order, boxes=["".join(b) for b in boxes], skip_picks=cut,
                  reason="3着内順 %s → BOX %s の全部が%g倍未満%s" % ("-".join(order), bxs, _P_CUT, ("か%g倍以上" % _P_CUT_HI) if _P_V238 else ""))
        return pv
    pv.update(status="買い", picks=picks, order=order, boxes=["".join(b) for b in boxes],
              reason="3着内順 %s → BOX %s（%d点%s）" % ("-".join(order), bxs, len(picks),
                                                    ("・%g倍未満%s%d点は買わない" % (_P_CUT, ("と%g倍以上" % _P_CUT_HI) if _P_V238 else "", len(cut))) if cut else ""))
    return pv


def _p_v265_pay3(pv, r):
    """v265: そのレースの3連単の払戻（100円あたり）。P案に無ければ同じ行のF案の記録から。取れなければ None。"""
    try:
        if pv.get("pay3"):
            return float(pv["pay3"])
        s_ = (r or {}).get("uv_json") or ""
        if '"pay3"' in s_:
            v = ((json.loads(s_).get("fplan") or {}).get("pay3"))
            if v:
                return float(v)
    except Exception:
        pass
    return None


def _p_v265_full(pv, r=None):
    """v265: 切っていた点も戻して3BOX18点全部買った形で数え直す（表示・集計用・台帳は書き換えない）。"""
    try:
        nv = dict(pv)
        allp = list(pv.get("picks") or []) + [dict(q, stake=_P_UNIT) for q in (pv.get("cut_picks") or [])]
        nv["picks"] = sorted(allp, key=lambda q: (_fnum(q.get("odds")) or 9e9))
        nv["v265_full"] = 1
        if str(pv.get("hit", "")) != "":
            wc = str((r or {}).get("win_combo") or "")
            hp = [q for q in allp if q.get("combo") == wc]
            if not hp:
                nv["hit"] = 0; nv["ret"] = 0
            elif str(pv.get("hit")) != "1":
                pay = _p_v265_pay3(pv, r)
                if pay is None:   # 払戻が見つからないときは決定時オッズで代わりに数える
                    pay = (_fnum(hp[0].get("odds")) or 0) * 100.0
                nv["hit"] = 1; nv["ret"] = int(_P_UNIT * pay / 100.0)
        return nv
    except Exception as _e:
        print("[P案 v265]", _e, flush=True)
        return pv


def _p_v218(pv, r=None):
    """v218: v217までのP案の記録を新しい決まり（5艇以上・{1・2・4番手}BOX・20倍未満切り）で数え直す（表示用・台帳は書き換えない）。
    当てはまらなければ {} を返す。"""
    pv = pv or {}
    if _P_V236 and pv and not pv.get("v236"):
        return {}   # v236: 展示条件のない前の記録は数えない（④・通算は v236 以降だけ）
    if _P_V265 and pv and pv.get("v224") and not pv.get("v265") and pv.get("status") == "買い" and pv.get("cut_picks"):
        pv = _p_v265_full(pv, r)
    if not _P_V218 or not pv or pv.get("v218") or pv.get("v224"):
        return pv
    if _P_V224:
        return {}   # v224: v218より前の記録は3BOX版の数え直しができない（点ごとのオッズが無い）ので数えない
    try:
        nm = int(pv.get("nmove") or 0)
    except Exception:
        nm = 0
    if nm < _P_MOVE_MIN:
        return {}
    if pv.get("status") != "買い" or not pv.get("order") or len(pv.get("order")) < 6:
        return {}
    order = list(pv["order"]); om = {p.get("combo"): p.get("odds") for p in (pv.get("picks") or [])}
    boxes = [[order[i] for i in t] for t in _P_BOXES]
    picks = []
    for bx in boxes:
        for pm in itertools.permutations(bx, 3):
            c = "-".join(pm)
            o = _fnum(om.get(c)) or 0
            if o >= _P_CUT:
                picks.append({"combo": c, "odds": o, "stake": _P_UNIT})
    nv = dict(pv, v218=1, recalc=1, boxes=["".join(b) for b in boxes], picks=picks)
    if not picks:
        nv["status"] = "見送り"
        return nv
    if str(pv.get("hit", "")) != "":
        wc = str((r or {}).get("win_combo") or "")
        h = 1 if any(p["combo"] == wc for p in picks) else 0
        nv["hit"] = h; nv["ret"] = int(_fnum(pv.get("ret"))) if h else 0
    return nv


def _p_bx(boxes):
    """v207b: ['124','134','345'] → '1-2-4 BOX ／ 1-3-4 BOX ／ 3-4-5 BOX'"""
    return " ／ ".join("%s BOX" % "-".join(sorted(str(b))) for b in (boxes or []))


def _p_line(uv):
    """カード内のP案（検証中）の1行。
    v207b(2026-11-12 藤田「検証中でも買いなのか見送りなのか出して欲しい」):
      どのレースでも P案の答え（買い／見送り／判定待ち）を言葉で出し、買いは艇番のBOXで見せる。金額に数えないのは今まで通り。"""
    if not _P_EVAL:
        return ""
    pv = (uv or {}).get("pplan") or {}
    stt = pv.get("status")
    lab = '<b style="color:%s">%s</b>' % (_P_COLOR, _P_FULL)   # v224: P案3BOX版（検証中）
    dv = '<div class="tsub" style="margin-top:2px">'
    if not stt:
        ln = (uv or {}).get("lane") or {}
        if not ln.get("known"):
            return '%s%s 判定待ち<span style="color:#8a97a5">（展示進入がまだ）</span></div>' % (dv, lab)
        nm = _p_nmove(ln.get("text"))
        why = "枠なり" if (ln.get("wakunari") or nm == 0) else ("大崩れでない：動いたのは%d艇・%d艇以上で買い" % (nm or 0, _P_MOVE_MIN))
        return '%s%s <b style="color:#8a97a5">→ 見送り</b><span style="color:#8a97a5">（%s）</span></div>' % (dv, lab, why)
    sub = _p_sub_html(pv)   # v236: 記録だけの行（4位以下の3BOX・2頭流し）
    if stt == "候補" and _P_V236 and pv.get("ex1") is not None and int(pv.get("ex1")) > _P_EX1_MAX:
        return ('%s%s <b style="color:#8a97a5">→ 見送り見込み</b><span style="color:#8a97a5">（大崩れ %s・%d艇が動いた／展示で1号艇%d位＝%d位以内のときだけ買い・同じ買い目を記録だけ取る）</span>%s</div>'
                % (dv, lab, pv.get("lane", ""), int(pv.get("nmove") or 0), int(pv["ex1"]), _P_EX1_MAX, sub))
    if stt == "候補" and _P_FAVMIN and pv.get("fav0") is not None and _fnum(pv.get("fav0")) < _P_FAVMIN:   # v270
        return ('%s%s <b style="color:#8a97a5">→ 見送り見込み</b><span style="color:#8a97a5">（大崩れ %s／一番人気の3連単が%g倍＝荒れそうにない・%g倍以上のときだけ買い）</span>%s</div>'
                % (dv, lab, pv.get("lane", ""), _fnum(pv.get("fav0")), _P_FAVMIN, sub))
    if stt == "候補" and _p_v276_skip(pv):   # v276
        _hold = pv.get("ex1") is None or pv.get("nA") is None
        return ('%s%s <b style="color:#8a97a5">→ %s</b><span style="color:#8a97a5">（大崩れ %s／%s）</span>%s</div>'
                % (dv, lab, "保留（まだ買わない）" if _hold else "見送り見込み", pv.get("lane", ""),
                   _p_v276_skip(pv)[1] + ("・締切約5分前にもう一度確認" if _hold else ""), sub))
    if stt == "候補":
        pre = ""
        if pv.get("boxes0"):
            pre = '　<span style="color:%s">%s：%s</span>' % (_P_COLOR, "買い目（判定時のオッズで確定）" if _P_V259 else "判定時のオッズでの仮の買い目", _p_bx(pv.get("boxes0")))
        exn = ("／展示で1号艇%d位" % int(pv["ex1"])) if pv.get("ex1") is not None else ("／展示の順位は決定時に確認" if _P_V236 else "")
        return ('%s%s <b style="color:%s">→ 買い（大崩れ %s・%d艇が動いた%s＝見送り条件なし）</b>'
                '　%s（%s）%s%s</div>'
                % (dv, lab, _P_COLOR, pv.get("lane", ""), int(pv.get("nmove") or 0), exn,
                   ("買い目は判定時に確定（締切前にオッズが動いても変えない・20倍未満と500倍以上は締切約5分前のオッズで外す）" if (_P_V259 and pv.get("boxes0"))
                    else "買い目は締切%g〜%g分前のオッズで決定" % (_G_HI, _G_LO)), _P_RULE, pre, sub))
    if stt == "買い":
        tail = ""
        if str(pv.get("hit", "")) != "":
            tail = ('　<span class="res-hit">的中（払戻%s円・検証のみ）</span>' % f"{int(_fnum(pv.get('ret'))):,}"
                    if str(pv.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
        b3 = pv.get("box3") or {}; t3 = ""
        if _P_BOX3_ON and b3.get("picks"):   # v219: 3BOX版（記録のみ）
            r3 = ""
            if str(b3.get("hit", "")) != "":
                r3 = ("　的中 払戻%s円" % f"{int(_fnum(b3.get('ret'))):,}") if str(b3.get("hit")) == "1" else "　不的中"
            t3 = ('<br><span style="color:#8a97a5">　└ 3BOX版（記録のみ）%s　%d点%s</span>'
                  % (_p_bx(b3.get("boxes")), len(b3["picks"]), r3))
        return ('%s%s <b style="color:%s">決定：買い</b>　<b>%s</b>　%d点×%s円（検証中・金額は数えない）'
                '<span style="color:#8a97a5">　3着内順 %s</span>%s%s</div>'
                % (dv, lab, _P_COLOR, _p_bx(pv.get("boxes")), len(pv.get("picks") or []), f"{_P_UNIT:,}",
                   "-".join(pv.get("order") or []), tail, t3 + sub))
    return '%s%s <b style="color:#8a97a5">決定：見送り</b><span style="color:#8a97a5">（%s）</span>%s</div>' % (dv, lab, pv.get("reason", ""), sub)


def _p_sub_html(pv):
    """v236: P案の記録だけの行（展示1号艇4位以下の3BOX／2頭流し×1号艇B級）。"""
    if not _P_V236:
        return ""
    out = ""
    for key, name, col in (("rec4", "展示1号艇4位以下の3BOX（記録のみ）", "#8a97a5"),
                           ("fav8", "一番人気8倍未満で見送った3BOX（記録のみ）", "#8a97a5"),
                           ("a2", "A級%d人未満で見送った24点（記録のみ）" % _P_A_MIN, "#8a97a5"),
                           ("noex", "展示の順位が取れず見送った24点（記録のみ）", "#8a97a5"),
                           ("nag", "2頭流し×1号艇B級（中穴狙い・記録のみ）", _PN_COLOR)):
        sb = (pv or {}).get(key) or {}
        if not sb.get("picks"):
            continue
        rs = ""
        if str(sb.get("hit", "")) != "":
            rs = ("　的中 払戻%s円" % f"{int(_fnum(sb.get('ret'))):,}") if str(sb.get("hit")) == "1" else "　不的中"
        if key == "nag":
            what = "%s → %s → %s" % ("・".join(sb.get("heads") or []), "・".join(sb.get("top4") or []), "・".join(sb.get("top4") or []))
        else:
            what = _p_bx(sb.get("boxes"))
        out += ('<br><span style="color:%s">　└ %s %s　%d点（20倍未満は除く）%s</span>'
                % (col, name, what, len(sb["picks"]), rs)).replace("（20倍未満は除く）", "" if key in ("a2", "noex") else "（20倍未満は除く）")
    return out



# ============ v208(2026-11-12 藤田「3連単で的中率を上げるなら2着を広げる　これで試して」): I案2着広げ（検証中） ============
#   I案（v154）が「買い」のレースだけ、1着＝I案の軸の頭 a に固定し、2着・3着を {b, c1, c2}（軸の2着 b とI案の3着候補2艇）の
#   BOX にした3連単6点を出す。I案本体（3連単2点＋2連単1点）は変えない。
#   分析: 実践47R(10/2〜11/11)で 1着=a 42.6% に対し 2着=b 23.4% ＝外れの主因は2着。1着a・2着bが合えば3着は全部合っていた。
#     実践47R: 今 的中12.8%・回収80.3% → 6点版 的中23.4%・回収69.4%（最終オッズで精算）。過去222R(1/1〜9/20): 30.2%・123.8%。
#   ⚠ 的中は上がるが回収は下がる見込み。P案と同じく（検証中）表示のみで、今日の実弾合計・①②・このレースで買う合計には入れない。通知なし。
#   戻すときは _IW_EVAL = False。
_IW_EVAL = True
_IW_UNIT = 1000
_IW_COLOR = "#00695c"
_IW_BG = "#e3f2ef"


def _iw_from_ib(ib, odds_map):
    """判定時に呼ぶ。I案が買いなら a頭・2-3着{b,c1,c2}BOX の6点。"""
    try:
        ib = ib or {}
        if ib.get("status") != "買い" or not ib.get("axis"):
            return {}
        a, b = str(ib["axis"]).split("-")[:2]
        cs = [str(x.get("combo")).split("-")[2] for x in (ib.get("picks") or [])
              if x.get("type", "3連単") == "3連単" and str(x.get("combo", "")).count("-") == 2]
        cand = [b] + [c for c in cs if c not in (a, b)]
        if len(cand) < 3:
            return {}
        picks = []
        for x, y in itertools.permutations(cand[:3], 2):
            c = "%s-%s-%s" % (a, x, y)
            picks.append({"combo": c, "odds": _fnum((odds_map or {}).get(c)) or None, "stake": _IW_UNIT})
        picks.sort(key=lambda q: (q["odds"] or 9e9))
        return {"status": "買い", "picks": picks, "axis": "%s-%s" % (a, b), "cand": cand[:3],
                "reason": "I案の頭 %s 固定 → 2・3着 {%s} のBOX（%d点）" % (a, ",".join(cand[:3]), len(picks))}
    except Exception as _e:
        print("[I案2着広げ]", _e, flush=True)
        return {}


def _iw_line(uv):
    v = (uv or {}).get("ibwide") or {}
    if v.get("status") != "買い":
        return ""
    tail = ""
    if str(v.get("hit", "")) != "":
        tail = ('　<span class="res-hit">的中（払戻%s円%s）</span>' % (f"{int(_fnum(v.get('ret'))):,}", "" if _IW_LIVE else "・検証のみ")
                if str(v.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
    return ('<div class="tsub" style="margin-top:2px"><b style="color:%s">I案2着広げ%s</b> '
            '<span style="color:%s">%s</span>　頭%s → 2・3着{%s}　%s　%d点×%s円%s</div>'
            % (_IW_COLOR, ("" if _IW_LIVE else "（検証中）"), _IW_COLOR, ("&#128994; 買い" if _IW_LIVE else "金額は数えない"), str(v.get("axis", "")).split("-")[0], ",".join(v.get("cand") or []),
               _j_fmt(v.get("picks")), len(v.get("picks") or []), f"{_IW_UNIT:,}", tail))



# ============ v209(2026-11-12 藤田「波乱の目・拡張版が小さい当たりは取れて大きな当たりは外れる。実際のデータで検証して、改善策も」
#              →「30倍未満／10倍未満こっちのがいいのでは？」): 波乱BOXの安い目を買わない ============
#   判定時（締切約10〜13分前）のオッズで、3連単BOXのうち30倍未満・2連単BOXのうち10倍未満の点を買わない。BOXの艇・残りの点は変えない。
#   検証（台帳9/23〜11/11・実際に買った波乱BOX 50R・最終オッズで精算）:
#     今 30点 的中58.0%（うちガミ18R）回収120.4%（前140/後93）
#     → 外す版 平均21.8点 的中28.0%（ガミ1R）回収142.4%（前163/後114）。判定時(10分前)のオッズで外しても144.8%。
#     外すのは安い目だけなので大きい当たりは1本も減らない。的中で減るのはガミ（当たっても投資割れ）。
#   ⚠ 候補186R全体（買わない条件のレースも含む）では、どこで切っても65%前後で変わらない＝改善はA級勝負・1〜9Rの50Rの中だけ。件数も少ない。
#   外した点は box["cut_picks"] に残して紙の数字（cut_hit/cut_ret）で前向きに確かめる。戻すときは _RBOX_CUT = False。
_RBOX_CUT = True          # v224: True のまま（v210の「4艇で決まる確率」をここで出すため）
_RBOX_CUT_DROP = False    # v224: 安い目を外さない＝BOXは全部買う（True で v209 に戻る）
_RBOX_CUT_TRI = 30.0
_RBOX_CUT_EX = 10.0
# ============ v225(2026-11-16 藤田「安い目の3連単BOX24点は組みたくないから買う方法を考えて　50倍以上を狙って行きたいから」) ============
#   3連単BOX（1号艇を含む上位4艇・24点）は、判定時（締切約10〜13分前）のオッズで50倍以上の点だけ買う。2連単BOX 6点は全部買う（変えない）。
#   検証（台帳9/23〜11/15・今の実弾条件＝A級勝負×1〜9R×展示1号艇3位以下×4艇で決まる確率50%以上 25R・確定オッズで精算・3連単だけ）:
#     24点全部     的中17 回収166.2%（前半278/後半103）上位3本抜き59.7%
#     30倍以上     平均16.8点 的中8 回収216.8%（387/122）64.2%
#     50倍以上     平均13.6点 的中7 回収258.1%（476/137）70.5%  ← 採用
#     80倍以上     平均10.0点 的中4 回収241.1%（529/63）33.0%   100倍以上 254.8%（531/78）0.0%
#     5分前のオッズで50倍以上 257.8%（448/145）＝判定時でほぼ同じ。
#   ⚠ 25R・的中7本と少ない。実弾条件の外（展示3位以下の全部199R）では どの切り方も60%前後＝良くなるのは条件の中だけ。
#   11/16までの記録は当時の買い方のまま（v224＝全部買った）。外した点は cut_picks に残して紙の数字で確かめる。
#   戻すときは _RBOX_V225 = False（v224の全部買いに戻る）。
_RBOX_V225 = True
# ============ v237(2026-11-25 藤田「24点全部買いに戻す」) ============
#   波乱BOXの3連単BOX 24点を全部買いに戻す（v225の「判定時50倍以上だけ」をやめる）。2連単BOX 6点・買う条件（A級勝負×1〜9R×展示1号艇4位以下×4艇確率50%）は変えない。
#   検証（[[boat-race-rarebox-3box-4box-1125]]・今の買い条件・公式払戻）:
#     9/23〜 5分前オッズあり27R: 全部買い 183.7%・上位3本除く62.7% ／ 50倍以上だけ 244.9%・54.3%（大当たり頼みが強くなる）。
#     1/1〜11/24 158R: 2連単6＋3連単24 全部 161.0%・上位3本除く122.8%（3連単4艇BOXだけ157.7%・3艇BOXは88〜110%で採用しない）。
#   11/16〜11/24 の記録は当時の買い方（50倍以上だけ）のまま数える。戻すときは _RBOX_V237 = False。
_RBOX_V237 = True
if _RBOX_V237:
    _RBOX_V225 = False
if _RBOX_V225:
    _RBOX_CUT_DROP = True
    _RBOX_CUT_TRI = 50.0
    _RBOX_CUT_EX = 0.0     # 2連単は外さない
_RBOX_TAG = "v225" if _RBOX_V225 else "v209"
# v210(2026-11-12 藤田「外れのレースを購入しなければ良い。そこの選別ができるか試して」→「いや最新版にして」):
#   判定時のオッズで「BOXの4艇（3連単BOXの艇）だけで1〜3着が決まる」市場の確率を出し、50%未満なら波乱BOXを買わない。
#   検証（台帳9/23〜11/11・今の買う条件＝A級勝負・1〜9R・v209の買い目・締切10分前オッズ）:
#     39R 回収173.8% → 50%以上 27R 的中37% 回収230.0%（前296/後161）／50%未満 12R 回収57.0%（前44/後84）。
#     買わない条件の候補136Rでも 50%以上58.4%／未満21.1%と同じ向き。
#   ⚠ ランダムに27R選んでも約8%は230%以上になる（p=0.078）。境目55%では逆転する。大きい配当2本を除くと90.3%。偶然の可能性が残る。
#   記録の無いレース（v210より前・オッズが取れない）は今までどおり買う。戻すときは _RBOX_P4 = False。
_RBOX_P4 = True
_RBOX_P4_MIN = 0.50
_RBOX_P4_FROM = "20261112"


def _rbox_ex_from_tri(tri):
    """2連単オッズが取れないときの近似: 3連単の1/オッズを合計1に直して1-2着ごとに足し、控除25%で倍率に戻す。"""
    q = {}
    for k, v in (tri or {}).items():
        o = _fnum(v)
        if o > 0 and str(k).count("-") == 2:
            q[str(k)] = 1.0 / o
    S = sum(q.values())
    if not S:
        return {}
    ex = {}
    for k, v in q.items():
        a, b, _ = k.split("-")
        ex["%s-%s" % (a, b)] = ex.get("%s-%s" % (a, b), 0.0) + v / S
    return {k: round(0.75 / v, 1) for k, v in ex.items() if v > 0}


def _rbox_cut(rr, tri_map, ex_map=None):
    """v209: 波乱BOX(box2/box4)から安い目を外す。オッズが無い点・オッズ自体が取れないときは外さない。"""
    try:
        if not _RBOX_CUT or not rr or not rr.get("flag"):
            return rr
        tri_ok = bool(tri_map) and len(tri_map) >= 100
        exm = ex_map if (ex_map and len(ex_map) >= 20) else (_rbox_ex_from_tri(tri_map) if tri_ok else {})
        rr = dict(rr)
        for bk, src, lim in (("box2", exm, _RBOX_CUT_EX), ("box4", (tri_map if tri_ok else {}), _RBOX_CUT_TRI)):
            if not _RBOX_CUT_DROP:   # v224: 外さない（BOXは全部買う）
                break
            if not lim:   # v225: 0＝その券種は外さない
                continue
            bx = dict(rr.get(bk) or {})
            if not bx.get("picks") or not src:
                continue
            keep = []; cut = []
            for p in bx["picks"]:
                o = _fnum(src.get(p.get("combo")))
                p2 = dict(p, odds0=(o or None))
                (cut if (o and o < lim) else keep).append(p2)
            bx["picks"] = keep; bx["cut_picks"] = cut; bx["cut_rule"] = "%g倍未満を外す（%s）" % (lim, _RBOX_TAG)
            rr[bk] = bx
        if tri_ok:   # v210: BOXの4艇だけで1〜3着が決まる市場の確率
            b4 = {str(b) for b in ((rr.get("box4") or {}).get("boats") or [])}
            q = {str(k): 1.0 / _fnum(v) for k, v in tri_map.items() if _fnum(v) > 0 and str(k).count("-") == 2}
            S = sum(q.values())
            if S and len(b4) == 4:
                rr["mkt_p4"] = round(sum(v for k, v in q.items() if set(k.split("-")) <= b4) / S, 4)
        return rr
    except Exception as _e:
        print("[v209 rbox cut]", _e, flush=True)
        return rr


# ============ v255(2026-12-06 藤田「波乱の目をこれにして買い目にして」) ============
#   波乱BOX（実弾）の新ルール。判定時（締切約10〜13分前）の3連単オッズを使う。
#     買う条件: 波乱の目（≤20%）× 展示で1号艇3位以下（ex_skip False）× 市場の1号艇1着確率≤30%
#               （3連単120点の1/オッズを合計1に直し、1号艇が頭の組を足した値）
#     買い目  : 新モデル（pw2）1着率 ÷ 市場1着率 が大きい順に4艇 → 3連単BOX 24点・1点1,000円。2連単BOXは買わない。
#   検証（[[boat-race-haran-zure4-shibori-1206]]・10/29〜12/5・pw2あり48R・最終オッズ）:
#     的中26（54%）回収169%・上位3本除く100%・収支+79.3万・最大落ち込み−21.5万・1日平均1.3R。
#   ⚠ 48Rと少ない（実弾化の目安100R未満）。最初の3分の1は50%前後。同じ条件で今までのBOXだと50〜65%。
#   v255より前に判定した行（v255キーなし）は今までのルールのまま。戻すときは _V255 = False。
_V255 = False   # v257: 前のルールに戻した。v255キーがある行（12/6のv255判定）は取り消し扱い
_V255_FROM = "20261206"
_V255_P1_MAX = 0.30


def _rbox_zure(rr, tri_map, pw2, hd=None):
    """v255: 波乱BOXをズレ上位4艇のBOXに作り替え、買う条件(v255.ok)を付ける。"""
    try:
        if not _V255 or not rr or not rr.get("flag"):
            return rr
        if hd and str(hd) < _V255_FROM:
            return rr
        rr = dict(rr)
        q = {}
        for k, v in (tri_map or {}).items():
            o = _fnum(v)
            if o > 0 and str(k).count("-") == 2:
                q[str(k)] = 1.0 / o
        S = sum(q.values())
        info = {"ok": False, "p1": None, "boats": None, "pw_ok": bool(pw2)}
        if S and len(q) >= 100:
            s1 = {b: 0.0 for b in range(1, 7)}
            for k, v in q.items():
                s1[int(k.split("-")[0])] += v / S
            info["p1"] = round(s1[1], 4)
            if pw2:
                pw = {int(a): _fnum(b) for a, b in pw2.items()}
                ratio = {b: pw.get(b, 0.0) / max(s1[b], 1e-3) for b in range(1, 7)}
                boats = sorted(range(1, 7), key=lambda b: -ratio[b])[:4]
                info["boats"] = boats
                info["ratio"] = {str(b): round(ratio[b], 2) for b in range(1, 7)}
                rr["box4_old"] = rr.get("box4")
                rr["box2_old"] = rr.get("box2")
                rr["box4"] = {"label": "3連単BOX(ズレ上位4艇・v255)", "type": "3連単", "boats": boats,
                              "picks": [{"combo": f"{a}-{b}-{c}", "stake": _RARE_UNIT, "type": "3連単"}
                                        for a in boats for b in boats for c in boats if len({a, b, c}) == 3]}
                rr["box2"] = {"label": "2連単BOX（v255で買わない）", "type": "2連単", "boats": [], "picks": []}
                info["ok"] = bool(rr.get("ex_skip") is False and s1[1] <= _V255_P1_MAX)
        info["reason"] = ("買い" if info["ok"] else
                          ("見送り（オッズ・新モデルが取れず）" if info["boats"] is None else
                           ("見送り（展示で1号艇%s位）" % rr.get("ex_rank1") if rr.get("ex_skip") is not False else
                            "見送り（市場の1号艇1着%.0f%%＞30%%）" % (info["p1"] * 100))))
        rr["v255"] = info
        return rr
    except Exception as _e:
        print("[v255 zure]", _e, flush=True)
        return rr


# ============ v147(2026-10-01 藤田指示「見送りBで実践での買い目で出して」): K案 ============
#   全レースが対象。締切約4〜6分前(G案・J案と同じ決定窓・同じオッズ取得)に次の順で決める。
#     ① 混戦: 3連単の人気上位5組の平均オッズが15.7倍以上(本命不在)。満たさなければ見送り。
#     ② 見送りB:
#        R1 市場がポセイドン上位5組に付けている確率(5組の1/オッズ ÷ 120組の1/オッズ)が12%以上 → 見送り(AIと市場が同じ見方＝妙味なし)
#        R2 風4m以上 または 波5cm以上 → 見送り(荒れ水面)
#        R3 6艇の展示タイムの最大−最小が0.20秒以上 → 見送り
#     ③ 買い: ポセイドン(前夜取得)のAI確率上位5組の3連単を1点1,000円(1レース5,000円)。
#   検証(2026-10-01・[[boat-race-skip-definition-1001]]・8/20〜9/30 最終オッズ):
#     混戦1,287R 全部買う 91.9% → 見送りB後 419R・的中12.6%・回収133.7%(大穴3本抜き105.6%・上位3日除外105.6%・
#     前146.6/後116.8・日単位95%区間94〜178%)。閾値を片側の期間で選び直しても反対側で124%/118%。
#     ⚠ 混戦判定とR1は最終オッズで測った値。実戦は締切約5分前のオッズで決めるので数字はずれる。採用基準は5項目中4項目。
_K_LIVE = False   # v160(2026-10-03 藤田「K案とL案全然ダメな気がする」): 記録のみに戻す。実弾 10/1〜10/2 27R・131点・的中2・回収42.4%
_K_EVAL = True    # v160: 判定・精算・記録は続ける（前向き検証用）
_K_AVG5_MIN = 15.7
_K_MKT5_MAX = 0.12
_K_WIND = 4.0
_K_WAVE = 5.0
_K_EXW = 0.20
_K_N = 5
_K_UNIT = 1000
_K_COLOR = "#6a3d9a"          # 紫
# v148(2026-10-01 藤田指示「K案が買うレースはK案、K案が見送るレースはH2 これで実際に買い目で出して」):
#   混戦かつ R2・R3 に当たらず、R1（AIと市場が同じ見方）だけで見送るレースは、代わりにH2の4点
#   （1着1号艇・2着キー艇の内隣・3着全。キー艇が3〜6号艇のときだけ）を1点1,000円で買う。kplan.mode="H2"。
#   根拠（9/20〜9/29の台帳・最終オッズ・[[boat-race-h2-poseidon-1001]]）: R1側のH2 58R 233.6%（大穴3本抜き70.4%）、
#   役割分担108R 183.4%（大穴3本抜き100.7%）。10日分・的中15本前後で、条件は結果を見て決めた（後知恵）。
_K_H2_LIVE = True
# v156(2026-10-01 藤田「H2とポセイドン5組を過去のレースで検証して」→ H2を止める):
#   8/20〜9/30を最終オッズで再現: H2 269R 89.2%（前半57.2%・後半135.4%・大穴3本抜き51.2%）。
#   良かったのは条件を決めた9/21以降だけ。ポセイドン5組は418R 132.6%（大穴3本抜き104.4%）。[[boat-race-kplan-h2-check-1001]]
_K_H2_LIVE = False
# v155(2026-10-01 藤田指示「K案とJ案が直前すぎて購入できないから、もう少し早めに買い目と買いを出して」):
#   J案・K案・L案を、締切約4〜6分前ではなく「判定時（締切約10〜13分前・展示が出た直後）」のオッズで決める。
#   判定時にオッズが取れなかったときだけ、従来どおり締切約4〜6分前に決める。
#   検証(9/23〜9/30・oddsts): K案 締切10分前で決定 ポセイドン107R 143.0%・H2 70R 166.8%
#   （5分前で決定 100R 110.7%・61R 188.4%）。J案・L案は件数が少なく差は判断できない。
_JKL_AT_JUDGE = True
_K_BG = "#f4effa"
_POS_PROB_CACHE = {}


def _pos_probs(hd):
    """ポセイドン(前夜取得)のAI確率 {"jcd_R": {"a-b-c": 確率%}}。当日分は取れなければ10分後に再取得。"""
    hd = str(hd)
    ent = _POS_PROB_CACHE.get(hd)
    now_t = time.time()
    if ent is None or (ent[0] is None and now_t - ent[1] > 600):
        out = None
        js = _gh_json("poseidon/%s.json" % hd)
        if isinstance(js, dict) and js:
            out = {}
            for k, v in js.items():
                if not isinstance(v, dict):
                    continue
                d = {}
                for c, x in v.items():
                    p = _fnum(x[0] if isinstance(x, list) else x)
                    if p > 0:
                        d[str(c)] = p
                if d:
                    out[str(k)] = d
        ent = (out, now_t)
        _POS_PROB_CACHE[hd] = ent
    return ent[0]


def _k_decide(kv, rc, odds_now, pos, now_s, h2=None):
    """K案の決定。pos はそのレースのポセイドン確率 {"a-b-c": %}。h2 は台帳の H2 記録（v148: R1だけで見送るときに使う）。"""
    kv = dict(kv or {})
    kv["t1"] = now_s
    od = {}
    for k, v in (odds_now or {}).items():
        try:
            o = float(v)
        except (TypeError, ValueError):
            continue
        if o > 0:
            od[str(k)] = o
    if len(od) < 100:
        kv.update(status="見送り", reason="締切前のオッズが取れなかった")
        return kv
    low5 = sorted(od.values())[:5]
    avg5 = sum(low5) / len(low5)
    kv["avg5"] = round(avg5, 1)
    if avg5 < _K_AVG5_MIN:
        kv.update(status="見送り", reason="混戦でない（人気上位5組の平均%.1f倍＜%g倍）" % (avg5, _K_AVG5_MIN))
        return kv
    if not pos:
        kv.update(status="見送り", reason="ポセイドンの予想が取れなかった")
        return kv
    top = [c for c, _ in sorted(pos.items(), key=lambda x: -x[1])[:_K_N]]
    inv_all = sum(1.0 / o for o in od.values())
    mkt5 = sum(1.0 / od[c] for c in top if c in od) / inv_all if inv_all else 0.0
    kv["mkt5"] = round(mkt5, 4)
    pv = (rc or {}).get("preview") or {}
    w = _fnum(pv.get("wind_speed")) if pv.get("wind_speed") is not None else None
    wv = _fnum(pv.get("wave_height")) if pv.get("wave_height") is not None else None
    exs = []
    try:
        exs = [_fnum(b.get("ex")) for b in extract_boats(rc) if _fnum(b.get("ex")) > 0]
    except Exception:
        exs = []
    exw = (max(exs) - min(exs)) if len(exs) >= 5 else None
    kv.update(wind=w, wave=wv, exw=(round(exw, 2) if exw is not None else None))
    ng = []
    if mkt5 >= _K_MKT5_MAX:
        ng.append("R1 市場もポセイドン上位5に%.1f%%（AIと市場が同じ見方）" % (100 * mkt5))
    if (w is not None and w >= _K_WIND) or (wv is not None and wv >= _K_WAVE):
        ng.append("R2 荒れ水面（風%sm・波%scm）" % ("%g" % w if w is not None else "?", "%g" % wv if wv is not None else "?"))
    if exw is not None and exw >= _K_EXW:
        ng.append("R3 展示タイムの幅%.2f秒" % exw)
    if ng:
        # v148: R1だけで見送り（R2・R3には当たらない）＝AIと市場が同じ見方の混戦 → H2の4点を買う
        _r1_only = (len(ng) == 1 and ng[0].startswith("R1"))
        h2p = [p.get("combo") for p in ((h2 or {}).get("picks") or []) if p.get("combo")] if (h2 or {}).get("flag") else []
        if _K_H2_LIVE and _r1_only and h2p:
            picks = [{"combo": c, "odds": od.get(c), "pos": round(pos.get(c, 0), 2), "stake": _K_UNIT} for c in h2p]
            kv.update(status="買い", mode="H2", picks=picks,
                      reason="混戦（平均%.1f倍）でAIと市場が同じ見方（市場%.1f%%）→ ポセイドンの代わりにH2（1着1号艇・2着%s号艇・3着全）%d点"
                             % (avg5, 100 * mkt5, (h2 or {}).get("second"), len(picks)))
            return kv
        kv.update(status="見送り", reason="混戦（平均%.1f倍）だが " % avg5 + "・".join(ng) + ("（H2の対象でもない）" if _r1_only else ""))
        return kv
    picks = [{"combo": c, "odds": od.get(c), "pos": round(pos.get(c, 0), 2), "stake": _K_UNIT} for c in top]
    kv.update(status="買い", picks=picks,
              reason="混戦（平均%.1f倍）・市場%.1f%%・風%sm・波%scm・展示幅%s秒 → ポセイドン上位%d組"
                     % (avg5, 100 * mkt5, "%g" % w if w is not None else "?", "%g" % wv if wv is not None else "?",
                        ("%.2f" % exw) if exw is not None else "?", len(picks)))
    return kv


def _k_line(uv):
    """カード内のK案の1行（買いのときだけ目立たせる）。"""
    kv = (uv or {}).get("kplan") or {}
    stt = kv.get("status")
    if not stt:
        return ""
    lab = '<b style="color:%s">K案%s</b>' % (_K_COLOR, "（H2）" if kv.get("mode") == "H2" else "")
    if stt == "候補":
        return ('<div class="tsub" style="margin-top:2px">%s 候補（締切%g〜%g分前に 混戦かどうか・見送りB を判定）</div>'
                % (lab, _G_HI, _G_LO))
    if stt == "買い":
        tail = ""
        if str(kv.get("hit", "")) != "":
            tail = ('　<span class="res-hit">的中（払戻%s円）</span>' % f"{int(_fnum(kv.get('ret'))):,}"
                    if str(kv.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
        return ('<div class="tsub" style="margin-top:2px">%s <b style="color:#1c7a38">決定：買い</b>　%s　%d点×%s円%s'
                '<br><span style="font-size:11px">%s</span></div>'
                % (lab, _j_fmt(kv.get("picks")), len(kv.get("picks") or []), f"{_K_UNIT:,}", tail, kv.get("reason", "")))
    if "混戦（平均" not in str(kv.get("reason", "")):   # 混戦でない・データ無しの見送りはカードに出さない
        return ""
    return '<div class="tsub" style="margin-top:2px">%s 見送り<span style="color:#8a97a5">（%s）</span></div>' % (lab, kv.get("reason", ""))


def _push_k(hd, jcd, rno, closed_hm, kv, mins_left=None):
    """v147: K案の買いが決まった瞬間に1回だけ通知。"""
    if not _PUSH_TOPIC or not _K_LIVE or (kv or {}).get("status") != "買い":
        return
    k = (hd, str(jcd), str(rno), "K")
    if k in _push_sent:
        return
    _push_sent.add(k)
    pk = kv.get("picks") or []
    place = "%s%sR" % (_VEN.get(int(jcd), str(jcd)), rno)
    _h2m = (kv.get("mode") == "H2")
    lines = [("混戦（人気上位5組の平均%s倍）・AIと市場が同じ見方 → H2（1着1号艇・2着キー艇の内隣・3着全）%d点" % (kv.get("avg5"), len(pk))) if _h2m
             else ("混戦（人気上位5組の平均%s倍）→ ポセイドン上位%d組" % (kv.get("avg5"), len(pk)))]
    lines += ["3連単 %s（%s倍）" % (p.get("combo"), ("%g" % _fnum(p.get("odds"))) if p.get("odds") else "—") for p in pk]
    lines.append("合計 %s円　締切 %s%s" % (f"{len(pk) * _K_UNIT:,}", closed_hm,
                                          ("（あと約%d分）" % max(1, int(mins_left))) if mins_left is not None else ""))
    _push_async("🟣 K案%s 買い　%s（締切%s）" % ("（H2）" if _h2m else "", place, closed_hm), "\n".join(lines), ["purple_circle"], key=k)


# ============ v150(2026-10-01 藤田指示「L案も実際の買い目に追加して」): L案＝C案の目 × 過小評価キー「買い」× 混戦でない ============
#   C案(中オッズEV・記録のみ)の買い目が出て、同じレースで過小評価キーのどれか(A案・B案・影の判定を含む14種)が「買い」なら「候補」。
#   締切約4〜6分前(J案・K案と同じ決定窓・同じオッズ取得)に、人気上位5組の平均が15.7倍未満(混戦でない)ならC案の目を1点1,000円で買う。
#   根拠（8/20〜9/30の台帳・最終オッズ・[[boat-race-bucket-combo-1001]]）: C案×過小評価キー買い 313R・的中9.6%・125.3%
#   （大穴3本抜き90.3%・前半139.2%/後半122.1%）。そのうち混戦でない 243R・143.0%（大穴3本抜き95.8%）、混戦 70R・74.9%。
#   ⚠ 多数の組み合わせから選んだ一番良いもの（後知恵）・的中30本程度。週次検証 H13 で前向きに確かめる。
_L_LIVE = False   # v160(2026-10-03): 記録のみに戻す。実弾 10/1〜10/2 30R・55点・的中0。元の根拠（C案×過小評価キー）が前半151%→後半78%に崩れていた
_L_EVAL = True    # v160: 判定・精算・記録は続ける
_L_AVG5_MAX = 15.7            # これ以上は混戦として見送り
_L_UNIT = 1000
_L_COLOR = "#a0522d"          # 茶
_L_BG = "#fbf1ea"
_L_DECS = ("dec40", "dec55", "dec_stable", "dec_kp6", "dec_kp7", "dec_kp8", "dec_m50", "dec_m60", "dec_conf20",
           "dec40_ex", "dec40_calm", "dec40_ev12", "dec40_ev13", "dec40_lane")


def _l_start(uv, mv):
    """判定時に呼ぶ。C案の買い目＋過小評価キーのどれかが買いなら「候補」。"""
    try:
        if not _L_EVAL or (mv or {}).get("decision") != "買い":
            return {}
        src = [p.get("combo") for p in (mv.get("picks") or [])
               if p.get("combo") and str(p.get("type", "3連単")) == "3連単"]
        decs = [d for d in _L_DECS if (uv or {}).get(d) == "買い"]
        if not src or not decs:
            return {}
        return {"status": "候補", "src": src, "decs": decs,
                "t0odds": {p.get("combo"): p.get("odds") for p in (mv.get("picks") or []) if p.get("combo")}}
    except Exception:
        return {}


def _l_decide(lv, odds_now, now_s):
    """締切約4〜6分前の決定。混戦でなければC案の目を買う。"""
    lv = dict(lv or {})
    lv["t1"] = now_s
    od = {}
    for k, v in (odds_now or {}).items():
        try:
            o = float(v)
        except (TypeError, ValueError):
            continue
        if o > 0:
            od[str(k)] = o
    if len(od) < 100:
        lv.update(status="見送り", reason="締切前のオッズが取れなかった")
        return lv
    low5 = sorted(od.values())[:5]
    avg5 = sum(low5) / len(low5)
    lv["avg5"] = round(avg5, 1)
    if avg5 >= _L_AVG5_MAX:
        lv.update(status="見送り", reason="混戦（人気上位5組の平均%.1f倍≧%g倍）のため見送り" % (avg5, _L_AVG5_MAX))
        return lv
    t0 = lv.get("t0odds") or {}
    picks = [{"combo": c, "odds": od.get(c), "odds0": t0.get(c), "stake": _L_UNIT} for c in (lv.get("src") or [])]
    if not picks:
        lv.update(status="見送り", reason="C案の買い目が無い")
        return lv
    lv.update(status="買い", picks=picks,
              reason="C案の目×過小評価キー買い（%s）・混戦でない（平均%.1f倍）→ C案の%d点"
                     % ("・".join(lv.get("decs") or []), avg5, len(picks)))
    return lv


def _l_line(uv):
    """カード内のL案の1行。"""
    lv = (uv or {}).get("lplan") or {}
    stt = lv.get("status")
    if not stt:
        return ""
    lab = '<b style="color:%s">L案</b>' % _L_COLOR
    if stt == "候補":
        return ('<div class="tsub" style="margin-top:2px">%s 候補（C案の目 %s・締切%g〜%g分前に混戦でないか判定）</div>'
                % (lab, " / ".join(lv.get("src") or []), _G_HI, _G_LO))
    if stt == "買い":
        tail = ""
        if str(lv.get("hit", "")) != "":
            tail = ('　<span class="res-hit">的中（払戻%s円）</span>' % f"{int(_fnum(lv.get('ret'))):,}"
                    if str(lv.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
        return ('<div class="tsub" style="margin-top:2px">%s <b style="color:#1c7a38">決定：買い</b>　%s　%d点×%s円%s'
                '<br><span style="font-size:11px">%s</span></div>'
                % (lab, _j_fmt(lv.get("picks")), len(lv.get("picks") or []), f"{_L_UNIT:,}", tail, lv.get("reason", "")))
    return '<div class="tsub" style="margin-top:2px">%s 見送り<span style="color:#8a97a5">（%s）</span></div>' % (lab, lv.get("reason", ""))


def _push_l(hd, jcd, rno, closed_hm, lv, mins_left=None):
    """v150: L案の買いが決まった瞬間に1回だけ通知。"""
    if not _PUSH_TOPIC or not _L_LIVE or (lv or {}).get("status") != "買い":
        return
    k = (hd, str(jcd), str(rno), "L")
    if k in _push_sent:
        return
    _push_sent.add(k)
    pk = lv.get("picks") or []
    place = "%s%sR" % (_VEN.get(int(jcd), str(jcd)), rno)
    lines = ["C案の目×過小評価キー買い・混戦でない（人気上位5組の平均%s倍）" % lv.get("avg5")]
    lines += ["3連単 %s（%s倍）" % (p.get("combo"), ("%g" % _fnum(p.get("odds"))) if p.get("odds") else "—") for p in pk]
    lines.append("合計 %s円　締切 %s%s" % (f"{len(pk) * _L_UNIT:,}", closed_hm,
                                          ("（あと約%d分）" % max(1, int(mins_left))) if mins_left is not None else ""))
    _push_async("🟤 L案 買い　%s（締切%s）" % (place, closed_hm), "\n".join(lines), ["brown_circle"], key=k)

# ============ v185 M案（本命型・1-2着固定＋3着に5:3:2）============
_M_EVAL = True      # 判定・精算・記録
_M_LIVE = False     # 記録のみ（実弾にしない）
_M_TARGET = 0.40    # 当たる確率の目標
_M_K2 = 4           # ★★: この点数以内で目標に届く
_M_KMAX = 6         # ★: この点数以内で目標に届く（これを超えると見送り）
_M_TOTAL = 10000    # 1レースの合計金額
_M3_TARGET = 0.35   # v185c: 3点版（上位3点で当たる確率35%以上）
_M3_LIVE = True     # v185c: 藤田「実際の買いにしてね」→ 3点版は実弾（スマホ通知あり）
# v216(2026-11-12 藤田「M案3点版を全て1点5千円にして欲しい。過去の数字もそれで修正したら回収率も変わるから変更して」):
#   3点版は確率比例（合計10,000円）をやめ、3点とも1点5,000円（1レース15,000円）。
#   過去の記録（台帳）は書き換えず、表示・集計のときに _m3_norm() で「全部5,000円で買っていたら」に直して数える
#   （当たった点の払戻＝元の払戻 ÷ 元の金額 × 5,000円）。None にすると v215 と同じ（確率比例）。
_M3_UNIT = 5000
# v221(2026-11-13 藤田「入れて」): M案3点版は「上位3点がすべて1号艇の頭」のときだけ買う。
#   根拠(台帳10/18〜11/11・モデル学習外・公式払戻): 今のM3 70R 106.0% → 3点とも1号艇頭 54R 111.2%（10/18〜29 103%・10/30〜 120%）。
#   混在12R 99.4%／1号艇頭なし4R 54.2%。モデルは1号艇頭の1点目を予測7.7%→実際10.8%、他艇頭を6.7%→4.8%（他艇の頭を買いかぶる）。
#   ⚠ 54Rの数字。外したレースも t3["h1skip"]=True で記録に残し、前向きで比べる。False で v220 と同じ。
_M3_HEAD1 = True
# ============ v245(2026-11-30 藤田「M案で選んでるレースが良くない気がする　本当に最近当たらない確率が上がってる　見直しが必要」) ============
#   M案3点版は「展示タイムで1号艇が3位以下」のときだけ買う（1〜2位は記録のみ・t3["exskip"]=True）。
#   根拠（openapi 9/1〜11/29 で作り直し・公式払戻・1点5,000円）:
#     今のM3 193R 的中48.2% 回収91.6%（期間別 85/110/80%）→ 展示3位以下 48R 的中60.4% 回収120.6%（131/108/126%・大穴3本抜き93.7%）。
#     先週 11/23〜29: 14R中4本 → 展示3位以下 2R中2本、1〜2位 12R中2本。外れは展示で1号艇が良く見えるレース（市場が1号艇を買いすぎる）。
#     通年（1/1〜）では 3位以下 154R 100.5%・1〜2位 573R 80.0%。
#   実践データのモデル（v240）で選び直しても 35%以上・1号艇頭 789R 82.1%／40%以上 267R 93.3% で、今のM案モデルより良くならない。
#   v239 の新M案（同じ条件・1点2,000円）は止める（_MX_LIVE=False）。False にすると v244 と同じ。
_M3_EXGATE = True
_M3_EXRANK = 3
# ============ v260(2026-12-08 藤田「2位だけ外す（1位＋3位以下）これで新しい案で買い目で今から出るようにして」) ============
#   M案3点版は「展示タイムで1号艇が2位」のときだけ見送る（1位・3位以下は買う）。金額は今まで通り1点5,000円×3点。
#   根拠（実際の台帳 tri_render_ledger.csv.gz 10/18〜12/8・確率35%以上×3点とも1号艇頭・公式払戻＋未精算7本は最終オッズ）:
#     展示1位 52R 回収128.7%（上位3本除く98.0%）／2位 24R 57.1%（26.9%）／3位以下 27R 112.3%（74.4%）
#     1位＋3位以下 79R 的中56% 回収123.1%・上位3本除く100.8%（3期間 121/124/125%）。100R未満・台帳を見て切った条件＝目安未達。
#   見直し: 実弾50Rまでに上位3本除く90%未満なら v245（3位以下だけ）に戻す。
_M3_V260 = True
# ============ v267(2026-12-13 藤田「M案3点版の買い目を「補正した期待値1.0以上の点だけ」にして1点5000円で作成して」) ============
#   M案3点版（レースの選び方は今まで通り）の上位3点のうち「補正した確率 × 判定時オッズ ≥ 1.0」の点だけを1点5,000円で買う。
#   1点も残らない（またはオッズが取れない）レースは見送り（t3["evskip"]=True・記録のみ）。3点全部は t3["picks_all"] に残して前向きで比べる。
#   補正: モデルは上位の目を低く見ている。1/1〜9/22（オッズ期間の外）1,962R の「実際の的中÷モデル確率」= 1点目1.215／2点目1.237／3点目1.169。
#   根拠（openapi で M3 を作り直し・oddsts 締切10分前の板・公式払戻・1点5,000円）9/23〜12/12:
#     3点全部 130R 108.4%（上位3本除く94.6%）→ 補正EV1.0以上の点だけ 118R 的中30% 回収128.2%・上位3本除く102.7%
#     （前半9/23〜11/10 117%・後半11/11〜12/12 150%・月別 114/114/118/232%）。⚠ M3が好調な期間だけの数字・前向きの記録なし。
#   見直し: 実弾50Rまでに上位3本除く90%未満なら 3点全部（_M3_EVSEL=False）に戻す。
_M3_EVSEL = True
_M3_EVCAL = (1.215, 1.237, 1.169)
_M3_EVMIN = 1.0


def _m3_exok(ex1):
    """v245/v260: M案3点版を展示順位で買ってよいか。"""
    if not _M3_EXGATE:
        return True
    if not isinstance(ex1, int):
        return False
    if _M3_V260:
        return ex1 == 1 or ex1 >= _M3_EXRANK
    return ex1 >= _M3_EXRANK
# ============ v239(2026-11-30 藤田「今の３点M案もそのまま残して　新しいM案を実際の買い目で出して」) ============
#   新M案＝M案3点版の買いのうち「展示タイムで1号艇が3位以下」のレースだけ。買い目は3点版と同じ上位3点・1点 _MX_UNIT 円。
#   今のM案3点版（1点5,000円）はそのまま実弾で残す＝同じレースでは両方の金額を買う。
#   根拠(openapi 1/1〜11/29・公式払戻・M案3点版を作り直し、台帳10/18〜11/24の80Rと一致):
#     3点版 727R 的中45.4% 回収84.3%（展示1号艇1〜2位 573R 80.0%／3位以下 154R 100.5%・大穴3本抜き90.9%・7期間中5期間100%超）。
#     直近3か月(9/1〜11/29) 3位以下 48R 的中60.4% 回収120.6%（大穴3本抜き93.7%）。通年では100%前後と見る。
#   展示順位は「1号艇より展示タイムが速い艇の数＋1」。t3["ex1"] に記録。v239より前の記録には無いので新M案の成績は v239 から。
_MX_LIVE = False   # v245: 新M案の条件を M案3点版そのものに入れたので、二重買いにならないよう新M案は止める（過去の記録はそのまま）
_MX_UNIT = 2000
_MX_EXRANK = 3   # 展示で1号艇がこの順位以下(3位・4位…)なら買い
_MX_COLOR = "#ad1457"


def _ex1_rank(rc):
    """v239: 展示タイムでの1号艇の順位（1＝最速）。展示がそろっていなければ None。"""
    try:
        P = ((rc or {}).get("preview") or {}).get("racers") or {}
        ex = []
        for k in "123456":
            e = (P.get(k) or P.get(int(k)) or {}).get("exhibition_time")
            if not (isinstance(e, (int, float)) and 6.0 < e < 7.5):
                return None
            ex.append(float(e))
        return 1 + sum(1 for e in ex[1:] if e < ex[0])
    except Exception:
        return None


def _mx_norm(t3, win=None):
    """v239: 新M案の写し（3点版の記録から作る・1点 _MX_UNIT 円・展示で1号艇3位以下のときだけ ok）。"""
    try:
        if not t3 or not t3.get("picks"):
            return {}
        out = _m3_norm(t3, win, unit=_MX_UNIT)
        _r = t3.get("ex1")
        out["ok"] = bool(t3.get("ok") and isinstance(_r, int) and _r >= _MX_EXRANK)
        return out
    except Exception as _e:
        print("[v239 mx norm]", _e, flush=True)
        return {}


def _m3_head1(combos):
    """v221: 3点とも1号艇が頭なら True。"""
    cs = [str(c) for c in combos]
    return bool(cs) and all(c.split("-")[0] == "1" for c in cs)


def _m3_norm(t3, win=None, unit=None):
    """v216: M案3点版の記録を「1点 _M3_UNIT 円」に直した写しを返す（元の記録は変えない）。v239: unit で金額を変えられる（新M案用）。"""
    try:
        _u = unit or _M3_UNIT
        if not _u or not t3 or not t3.get("picks"):
            return t3 or {}
        pk = t3["picks"]
        out = dict(t3, picks=[dict(p, stake=_u) for p in pk])
        if str(t3.get("hit", "")) == "1" and _fnum(t3.get("ret")) > 0:
            hp = None
            if win:
                hp = next((p for p in pk if p.get("combo") == win), None)
            if hp is None:   # 当たった点が分からないときは、払戻÷金額が判定時オッズに一番近い点
                import math as _m
                hp = min(pk, key=lambda p: abs(_m.log(max(1e-9, _fnum(t3.get("ret")) / max(1.0, _fnum(p.get("stake")))))
                                               - _m.log(max(1.0, _fnum(p.get("odds")) or 1.0))))
            out["ret"] = int(round(_fnum(t3.get("ret")) / max(1.0, _fnum(hp.get("stake"))) * _u))
        return out
    except Exception as _e:
        print("[v216 m3 norm]", _e, flush=True)
        return t3 or {}
_M_COLOR = "#6a1b9a"   # 紫
# 着順モデル(Plackett-Luce・段ごとに温度)。2026/1/1〜10/17 の 44,798R で学習。
#   特徴: 枠2〜6, 全国勝率, 当地勝率, モーター2連率, A1, A2, B2, 平均ST, 展示タイム, 展示欠け, 展示ST,
#         1号艇×全国勝率, 1号艇×展示, 1号艇×風, F数, (2着の温度, 3着の温度)
_M_W = [-1.0700, -1.1802, -1.4801, -1.9029, -2.5354, 0.5751, 0.1027, 0.1206, 0.1634, 0.0588, -0.3057,
        -0.2681, -0.4437, -0.0000, -0.0583, -0.1072, 0.0671, 0.0239, -0.1637, -0.4055, -0.7603]


def _m_feats(rc):
    R = (rc or {}).get("racers") or {}
    P = ((rc or {}).get("preview") or {}).get("racers") or {}
    bs = []
    for k in "123456":
        b = R.get(k) or R.get(int(k)) or {}
        p = P.get(k) or P.get(int(k)) or {}
        bs.append((b, p))
    nat = np.array([_fnum(b.get("national_win_rate")) for b, _ in bs], float)
    loc = np.array([_fnum(b.get("local_win_rate")) or _fnum(b.get("national_win_rate")) for b, _ in bs], float)
    mot = np.array([_fnum(b.get("motor_top_2_percent")) for b, _ in bs], float)
    st = np.array([b.get("average_start_timing") if isinstance(b.get("average_start_timing"), (int, float)) else 0.17
                   for b, _ in bs], float)
    ex = [p.get("exhibition_time") for _, p in bs]
    exok = all(isinstance(e, (int, float)) and 6.0 < e < 7.5 for e in ex)
    exd = (np.array(ex, float) - np.mean(ex)) if exok else np.zeros(6)
    exs = np.array([p.get("start_timing") if isinstance(p.get("start_timing"), (int, float)) and -0.2 < p.get("start_timing") < 1
                    else 0.15 for _, p in bs], float)
    rk = [b.get("rank_number") for b, _ in bs]
    X = np.zeros((6, 19))
    for i in range(1, 6):
        X[i, i - 1] = 1
    X[:, 5] = nat - nat.mean()
    X[:, 6] = loc - loc.mean()
    X[:, 7] = (mot - mot.mean()) / 10
    X[:, 8] = [k == 1 for k in rk]
    X[:, 9] = [k == 2 for k in rk]
    X[:, 10] = [k == 4 for k in rk]
    X[:, 11] = (st - st.mean()) * 10
    X[:, 12] = exd * 10
    X[:, 13] = 0 if exok else 1
    X[:, 14] = (exs - exs.mean()) * 10
    X[0, 15] = X[0, 5]
    X[0, 16] = X[0, 12]
    X[0, 17] = _fnum(((rc or {}).get("preview") or {}).get("wind_speed"))
    X[:, 18] = [_fnum(b.get("flying_count")) for b, _ in bs]
    return X, exok


def _m_probs(rc):
    """3連単120通りの確率 {"1-2-3": p}。"""
    X, exok = _m_feats(rc)
    w = np.array(_M_W)
    u = X @ w[:19]
    t = (1.0, math.exp(w[19]), math.exp(w[20]))
    e = [np.exp(u * tt - (u * tt).max()) for tt in t]
    out = {}
    for a in range(6):
        for b in range(6):
            if b == a:
                continue
            for c in range(6):
                if c in (a, b):
                    continue
                p = (e[0][a] / e[0].sum()) * (e[1][b] / (e[1].sum() - e[1][a])) * (e[2][c] / (e[2].sum() - e[2][a] - e[2][b]))
                out["%d-%d-%d" % (a + 1, b + 1, c + 1)] = float(p)
    return out, exok


def _m_pick(rc, odds_map=None):
    """v185b: M案（当てやすいレース）。記録のみ。
    自モデルの3連単を確率の高い順に足していき、合計40%に届くまでの点数が少ないレースほど「当てやすい」。
    4点以内で届くレース＝★★、6点以内＝★。届いた点を確率に比例した金額（合計10,000円・100円単位）で買う。"""
    try:
        P, exok = _m_probs(rc)
    except Exception as e:
        return {"status": "見送り", "reason": "M案の計算でエラー（%s）" % e}
    top = sorted(P.items(), key=lambda t: -t[1])
    sel = []; cum = 0.0
    for c, p in top[:_M_KMAX]:
        sel.append((c, p)); cum += p
        if cum >= _M_TARGET:
            break
    mv = {"exok": exok, "npts": len(sel), "cum": round(cum, 4),
          "top": [{"combo": c, "p": round(p, 4)} for c, p in top[:3]]}
    om = odds_map or {}
    tot = sum(p for _, p in sel)
    picks = []
    for c, p in sel:
        stk = max(100, int(round(_M_TOTAL * p / tot / 100.0)) * 100)
        picks.append({"combo": c, "p": round(p, 4), "odds": om.get(c), "stake": stk})
    if all(p.get("odds") for p in picks):
        mv["ev"] = round(sum(p["stake"] * p["p"] * _fnum(p["odds"]) for p in picks) / sum(p["stake"] for p in picks), 3)
    # v185c: 3点版（確率の高い上位3点・金額は確率に比例・合計10,000円）
    t3 = top[:3]; c3 = sum(p for _, p in t3)
    _h1 = _m3_head1([c for c, _ in t3])   # v221
    _ok3 = (c3 >= _M3_TARGET and exok)
    _ex1 = _ex1_rank(rc)   # v239/v245
    _exok3 = _m3_exok(_ex1)   # v245/v260
    _base3 = (_ok3 and (_h1 or not _M3_HEAD1))
    _pk3 = [{"combo": c, "p": round(p, 4), "odds": om.get(c),
             "stake": (_M3_UNIT or max(100, int(round(_M_TOTAL * p / c3 / 100.0)) * 100))} for c, p in t3]   # v216
    _evsel = {}
    if _M3_EVSEL:   # v267: 補正した期待値1.0以上の点だけ買う
        for _i, _q in enumerate(_pk3):
            _o = _fnum(_q.get("odds"))
            _q["ev"] = round(_q["p"] * _M3_EVCAL[_i] * _o, 3) if _o > 0 else None
        _buy = [dict(_q) for _q in _pk3 if (_q.get("ev") or 0) >= _M3_EVMIN]
        _evsel = {"evsel": True, "picks_all": [dict(_q) for _q in _pk3],
                  "evskip": bool(_base3 and _exok3 and not _buy)}
        _pk3 = _buy
    mv["t3"] = {"cum": round(c3, 4), "ok": (_base3 and _exok3 and bool(_pk3)),   # 展示がそろっているときだけ / v221: 3点とも1号艇頭 / v245: 展示1号艇3位以下
                "head1": _h1, "h1skip": bool(_ok3 and _M3_HEAD1 and not _h1),   # v221: 1号艇頭でないため見送った（記録のみ）
                "exskip": bool(_base3 and not _exok3),   # v245: 展示で1号艇が1〜2位のため見送った（v260〜 2位のため）（記録のみ）
                "ex1": _ex1,   # v239: 展示での1号艇の順位
                "picks": _pk3}   # v216 / v267: 期待値で残した点だけ
    mv["t3"].update(_evsel)   # v267
    if cum < _M_TARGET:
        mv.update(status="見送り", reason="%d点で%.0f%%までしか届かない（当てにくい）" % (len(sel), cum * 100),
                  skip_picks=picks)
        return mv
    mv["tier"] = 2 if len(sel) <= _M_K2 else 1
    mv.update(status="買い", picks=picks,
              reason="%s %d点で当たる確率%.0f%%（確率に比例して合計%s円）" % ("★★" if mv["tier"] == 2 else "★", len(sel), cum * 100,
                                                     f"{sum(p['stake'] for p in picks):,}")
                     + ("・合成EV%.2f" % mv["ev"] if "ev" in mv else ""))
    return mv


# ============ v272/v273(2026-12-15) T案（当てやすい×オッズがつく）v273から実弾 ============
#   M案モデルの3連単確率で「8〜50倍・期待値(確率×判定時オッズ)1.3以上」の目を確率の高い順に最大6点。
#   合計確率25%以上、かつ全部1号艇が頭のレースだけ。1点1,000円。
#   検証（oddsts 締切10分前の板・公式払戻）9/23〜12/14: 226R 的中50本22.1% 回収101.5% 上位3本除く86.2%（直近30日76R 114.9%・95%幅 74〜132%）。
#   条件選びに使っていない 8/20〜9/22（最終オッズ）: 47R 回収77.4%。＝実弾の目安（上位3本除く90%超）に未達。v273で藤田の指示により実弾。
#   見直し: 実弾50Rで回収80%未満なら記録のみに戻す。100Rで上位3本除く90%未満でも記録のみに戻す。条件は途中で変えない。
_T_EVAL = True
_T_LIVE = True      # v273: 実弾（False で記録のみ・通知なし）
_T_OLO, _T_OHI = 8.0, 50.0
_T_EVMIN = 1.3
_T_KMAX = 6
_T_PMIN = 0.25
_T_UNIT = 1000
_T_COLOR = "#ad5a00"
_T_BG = "#fff1e0"


def _t_pick(rc, odds_map=None, probs=None):
    """v272: T案の判定（判定時に1回だけ・後から変えない）。v277: probs で確率の計算を差し替えられる（記録用）。"""
    try:
        P, exok = (probs or _m_probs)(rc)
        if not exok:
            return {"status": "見送り", "reason": "展示がそろっていない"}
        if not odds_map:
            return {"status": "見送り", "reason": "オッズが取れなかった"}
        c = []
        for k, p in P.items():
            o = _fnum(odds_map.get(k))
            if _T_OLO <= o < _T_OHI and p * o >= _T_EVMIN:
                c.append((k, p, o))
        c = sorted(c, key=lambda t: -t[1])[:_T_KMAX]
        cum = sum(p for _, p, _ in c)
        out = {"cum": round(cum, 4), "npts": len(c)}
        if cum < _T_PMIN:
            out.update(status="見送り", reason="%g〜%g倍で割安な目の合計確率%.0f%%＜%.0f%%" % (_T_OLO, _T_OHI, cum * 100, _T_PMIN * 100))
            return out
        if not _m3_head1([k for k, _, _ in c]):
            out.update(status="見送り", reason="1号艇以外が頭の目が入る")
            return out
        out.update(status="買い", picks=[{"combo": k, "p": round(p, 4), "odds": o, "ev": round(p * o, 2), "stake": _T_UNIT} for k, p, o in c],
                   reason="%d点で当たる確率%.0f%%（モデル）・全部%g倍以上" % (len(c), cum * 100, _T_OLO))
        return out
    except Exception as e:
        return {"status": "見送り", "reason": "T案の計算でエラー（%s）" % e}


# ---- v277: 進入の記録（買い目には使わない）----
_T_REC277 = True
# 進入コースも見る着順モデル。2026/1/1〜9/22 で学習（9/23以降は検証用に使っていない）。
#   特徴: _M_W と同じ19個（「1号艇×」の3つは「1コースの艇×」）＋ 展示進入2〜6コース ＋ 2着・3着の温度
_TC_W = [-0.5791, -0.634, -0.857, -1.0646, -1.2062, 0.5982, 0.1014, 0.1261, 0.1586, 0.062, -0.3018, -0.3292, -0.4961, 0.0, -0.0552, -0.1565, 0.1743, -0.0288, -0.1803, -0.742, -0.7952, -0.8802, -1.1475, -1.8256, -0.4625, -0.8283]


def _t_courses(rc):
    """展示の進入コース [1号艇, …, 6号艇]。6艇そろっていなければ None。"""
    P = ((rc or {}).get("preview") or {}).get("racers") or {}
    try:
        c = [int((P.get(str(i)) or P.get(i) or {}).get("course_number") or 0) for i in range(1, 7)]
    except (TypeError, ValueError, AttributeError):
        return None
    return c if sorted(c) == [1, 2, 3, 4, 5, 6] else None


def _tc_probs(rc):
    """v277: 進入コースも見る3連単120通りの確率。進入が分からなければ使わない。"""
    X, exok = _m_feats(rc)
    cs = _t_courses(rc)
    if not cs:
        return {}, False
    wind = X[0, 17]
    in1 = np.array([1.0 if c == 1 else 0.0 for c in cs])
    X[:, 15] = in1 * X[:, 5]
    X[:, 16] = in1 * X[:, 12]
    X[:, 17] = in1 * wind
    cd = np.array([[1.0 if c == k else 0.0 for k in range(2, 7)] for c in cs])
    w = np.array(_TC_W)
    u = np.concatenate([X, cd], axis=1) @ w[:24]
    e = [np.exp(u * tt - (u * tt).max()) for tt in (1.0, math.exp(w[24]), math.exp(w[25]))]
    out = {}
    for a, b, c in itertools.permutations(range(6), 3):
        out["%d-%d-%d" % (a + 1, b + 1, c + 1)] = float(
            (e[0][a] / e[0].sum()) * (e[1][b] / (e[1].sum() - e[1][a])) * (e[2][c] / (e[2].sum() - e[2][a] - e[2][b])))
    return out, exok


def _t_rec277(rc, tv):
    """v277: T案の記録に、展示でコースが動いた艇数を足す（判定・買い目は変えない）。"""
    cs = _t_courses(rc) if (_T_REC277 or _T_V278) else None
    if not cs or not tv:
        return tv
    return dict(tv, nmove=sum(1 for i, c in enumerate(cs, 1) if c != i))


_T_V278 = True   # v278: 展示で _T_MV 艇が動いたレースだけ買う
_T_MV = (2, 4)


_T_V279 = True   # v279: さらに「1号艇の市場1着率50%以上 かつ 展示1〜2位」のレースだけ買う
_T_W1MIN = 0.50
_T_EX1MAX = 2


def _t_w1(odds_map):
    """v279: 3連単オッズから見た1号艇の1着率（控除分をならした割合）。"""
    tot = one = 0.0
    for k, v in (odds_map or {}).items():
        o = _fnum(v)
        if o > 0:
            tot += 1.0 / o
            if str(k).startswith("1-"):
                one += 1.0 / o
    return one / tot if tot > 0 else None


def _t_ex1(rc):
    """v279: 1号艇の展示タイムの順位（同じタイムは上の順位）。6艇そろっていなければ None。"""
    P = ((rc or {}).get("preview") or {}).get("racers") or {}
    ex = [_fnum((P.get(str(i)) or P.get(i) or {}).get("exhibition_time")) for i in range(1, 7)]
    if not all(6.0 < e < 7.5 for e in ex):
        return None
    return 1 + sum(1 for e in ex[1:] if e < ex[0])


def _t_gate(tv, rc=None, odds_map=None):
    """v278/v279: 条件に合わない「買い」を見送りに変える（同じ目は skip_picks に残し、仮の結果だけ付ける）。"""
    if not _T_V278 or (tv or {}).get("status") != "買い":
        return tv
    n = tv.get("nmove")
    out = dict(tv, v278=1)
    ng = []
    if not isinstance(n, int):
        ng.append("展示の進入が取れていない")
    elif n == 0:
        ng.append("枠なり（%d〜%d艇が動いたレースだけ買う）" % _T_MV)
    elif not (_T_MV[0] <= n <= _T_MV[1]):
        ng.append("展示で%d艇が動いた（%d〜%d艇のレースだけ買う）" % ((n,) + _T_MV))
    ok_a = not ng
    if _T_V279:
        w1, e1 = _t_w1(odds_map), _t_ex1(rc)
        ng_b = []
        if w1 is None or w1 < _T_W1MIN:
            ng_b.append("オッズから見た1号艇の1着率%s（%.0f%%以上だけ買う）" % ("不明" if w1 is None else "%.1f%%" % (w1 * 100), _T_W1MIN * 100))
        if e1 is None or e1 > _T_EX1MAX:
            ng_b.append("1号艇の展示%s（%d位以内だけ買う）" % ("順位が不明" if e1 is None else "%d位" % e1, _T_EX1MAX))
        out.update(v279=1, w1=(round(w1, 4) if w1 is not None else None), ex1=e1, ab=[int(ok_a), int(not ng_b)])
        ng += ng_b
    if not ng:
        out["reason"] = "展示で%d艇が動いた%s・%s" % (n, ("・1号艇の市場1着率%.0f%%・展示%d位" % (w1 * 100, e1)) if _T_V279 else "", tv.get("reason", ""))
        return out
    out.update(status="見送り", skip_picks=tv.get("picks") or [], reason="・".join(ng))
    out.pop("picks", None)
    return out


def _tc_pick(rc, odds_map=None):
    """v277: 進入コース版のT案（記録のみ・実弾の合計や通知には入れない）。"""
    if not _t_courses(rc):
        return {"status": "見送り", "reason": "展示の進入が取れていない"}
    return _t_pick(rc, odds_map, probs=_tc_probs)


def _t_line(uv):
    """v272: カード内のT案の1行（記録のみ）。"""
    v = (uv or {}).get("tplan") or {}
    if not v.get("status"):
        return ""
    lab = '<b style="color:%s">T案（検証中）</b> %s' % (_T_COLOR, "" if _T_LIVE else '<span style="color:#8a97a5">記録のみ</span>')
    if v.get("status") != "買い":
        return '<div class="tsub" style="margin-top:2px">%s 見送り<span style="color:#8a97a5">（%s）</span></div>' % (lab, _html_mod.escape(str(v.get("reason", ""))))
    tail = ""
    if str(v.get("hit", "")) != "":
        tail = ('　<span class="res-hit">的中（払戻%s円）</span>' % f"{int(_fnum(v.get('ret'))):,}"
                if str(v.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
    return ('<div class="tsub" style="margin-top:2px">%s <b>買い</b>　%s　%d点×%s円%s<br><span style="font-size:11px">%s</span></div>'
            % (lab, _j_fmt(v.get("picks")), len(v.get("picks") or []), f"{_T_UNIT:,}", tail, v.get("reason", "")))


def _push_t(hd, jcd, rno, closed_hm, sv, mins_left=None):
    """v273: T案の買いが決まった瞬間に1回だけ通知。"""
    if not _PUSH_TOPIC or not _T_LIVE or (sv or {}).get("status") != "買い":
        return
    k = (hd, str(jcd), str(rno), "T")
    if k in _push_sent:
        return
    _push_sent.add(k)
    pk = sv.get("picks") or []
    place = "%s%sR" % (_VEN.get(int(jcd), str(jcd)), rno)
    lines = [sv.get("reason", "")]
    lines += ["3連単 %s（%s倍）%s円" % (p.get("combo"), ("%g" % _fnum(p.get("odds"))) if p.get("odds") else "—", f"{int(p.get('stake') or 0):,}") for p in pk]
    lines.append("合計 %s円　締切 %s%s" % (f"{int(sum(_fnum(p.get('stake')) for p in pk)):,}", closed_hm,
                                          ("（あと約%d分）" % max(1, int(mins_left))) if mins_left is not None else ""))
    _push_async("🟠 T案（検証中）買い　%s（締切%s）" % (place, closed_hm), "\n".join(lines), ["orange_circle"], key=k)


# ==== v205(2026-11-03 藤田「M案3点版をA案のように候補は出せる？」) ====
#   朝（展示前）から「買いになりそうなレース」と買い目を /final に出す。表示だけ。買い・通知・精算・台帳は v185c のまま。
#   基準: 朝は展示の分だけ確率が低く出るので30%以上（9/1〜11/3の検証で実際の買いの88%を朝に拾える）。展示後は今までどおり35%以上。
_M3_MORNING = 0.30


def _m3_top(P):
    """確率上位3点と合計・金額（v185c の t3 と同じ配分）。"""
    t3 = sorted(P.items(), key=lambda t: -t[1])[:3]
    c3 = sum(p for _, p in t3)
    return c3, [{"combo": c, "p": round(p, 4), "stake": (_M3_UNIT or max(100, int(round(_M_TOTAL * p / c3 / 100.0)) * 100))} for c, p in t3]   # v216


def _m_cand(rc):
    """M案3点版の候補。朝の確率30%以上か、展示後35%以上なら dict、それ以外は None。"""
    c0, p0 = _m3_top(_m_probs(dict(rc, preview={}))[0])
    P, exok = _m_probs(rc)
    if not exok:
        if _M3_HEAD1 and not _m3_head1([p["combo"] for p in p0]):   # v221: 1号艇頭の3点でなければ候補にしない
            return None
        return {"c0": c0, "cum": c0, "exok": False, "ok": False, "picks": p0} if c0 >= _M3_MORNING else None
    c1, p1 = _m3_top(P)
    ok = c1 >= _M3_TARGET and (_m3_head1([p["combo"] for p in p1]) or not _M3_HEAD1)   # v221
    _e1 = _ex1_rank(rc)   # v245
    if ok and not _m3_exok(_e1):   # v260
        ok = False
    if _M3_HEAD1 and not _m3_head1([p["combo"] for p in p1]):
        return None
    if c0 < _M3_MORNING and not ok:
        return None
    return {"c0": c0, "cum": c1, "exok": True, "ok": ok, "picks": p1, "ex1": _e1,   # v239
            "exskip": bool(_M3_EXGATE and c1 >= _M3_TARGET and not ok)}   # v245


# ---- v282: P案の朝の候補（表示だけ）----
_P_MORNING = True
_PC_HI, _PC_MID, _PC_LOW, _PC_TOP = 0.40, 0.20, 0.10, 3
# 特徴: 2〜6号艇の [2コース以上内へ入る率の対数, 内へ入るコース数の平均の対数]×5, 4〜6号艇の最大の率, 場の乱れ率, R/12, A級人数, 6号艇A級, 5号艇A級
_PC_W = [-0.14497, 0.04595, 0.09075, 0.02624, -0.06023, 0.0067, 0.15569, 0.02795, 0.45687, 0.50411, 4.68273, 30.56618, -0.19835, -0.18819, 0.32459, -0.11543]
_PC_B = -0.87818
_PC_ST = {"t": 0.0, "d": None}
_PC_DAY = {"k": None, "d": {}}


def _pc_stats():
    """data/maezuke_stats.json（GitHub の最新→無ければデプロイ時のファイル）。3時間キャッシュ（失敗も覚える）。"""
    now_ = time.time()
    if _PC_ST["t"] and now_ - _PC_ST["t"] < 3 * 3600:
        return _PC_ST["d"]
    _PC_ST["t"] = now_
    d = None
    try:
        d = _gh_json("maezuke_stats.json")
    except Exception:
        d = None
    if not (d and d.get("r")):
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "maezuke_stats.json"), encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            d = None
    _PC_ST["d"] = d
    return d


def _pc_prob(rc, jcd, rno, st):
    """(展示で5艇以上動く確率, A級の人数)。出走表が足りなければ (None, None)。"""
    R = (rc or {}).get("racers") or {}
    a = [R.get(str(i)) or R.get(i) or {} for i in range(1, 7)]
    if not all(x.get("number") for x in a) or not st:
        return None, None
    x, jp = [], []
    for i in range(1, 6):
        h = (st.get("r") or {}).get(str(a[i]["number"])) or [0, 0, 0]
        j = (h[1] + 0.16) / (h[0] + 8.0)
        x += [math.log(j + 0.003), math.log((h[2] + 0.24) / (h[0] + 8.0) + 0.003)]
        if i >= 3:
            jp.append(j)
    cl = [int(_fnum(q.get("rank_number")) or 4) for q in a]
    na = sum(1 for c in cl if c in (1, 2))
    v = (st.get("v") or {}).get(str(int(jcd))) or [0, 0]
    x += [max(jp), (v[1] + 0.15) / (v[0] + 10.0), int(rno) / 12.0, na, 1.0 if cl[5] <= 2 else 0.0, 1.0 if cl[4] <= 2 else 0.0]
    z = _PC_B + sum(p * q for p, q in zip(_PC_W, x))
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z)))), na


def _pc_day(data, hd):
    """その日の候補 {(jcd, rno): (確率, 印, A級人数)}。終わったレースも含めて1日分で順位を付ける（途中で△が入れ替わらない）。"""
    st = _pc_stats()
    if not st:
        return {}
    k = (hd, st.get("asof"))
    if _PC_DAY["k"] == k and _PC_DAY["d"]:
        return _PC_DAY["d"]
    al = []
    for jcd in range(1, 25):
        for rno in range(1, 13):
            rc = find_race(data, jcd, rno)
            if rc is None:
                continue
            p, na = _pc_prob(rc, jcd, rno, st)
            if p is not None and na >= _P_A_MIN:
                al.append((p, jcd, rno, na))
    al.sort(key=lambda t: (-t[0], t[1], t[2]))
    out = {}
    for i, (p, jcd, rno, na) in enumerate(al):
        mk = "◎" if p >= _PC_HI else "○" if p >= _PC_MID else "△" if (i < _PC_TOP and p >= _PC_LOW) else ""
        if mk:
            out[(jcd, rno)] = (p, mk, na)
    _PC_DAY["k"], _PC_DAY["d"] = k, out
    return out


def _pc_state(rc, pv, na):
    """(状態のHTML, まだ見込みがあるか, 展示後に条件がそろったか)。pv=判定済みなら台帳の pplan。"""
    gray = '<span class="tsub">%s</span>'
    if pv is not None:
        if pv.get("status") == "買い" or (pv.get("status") == "候補" and not _p_v276_skip(pv)
                                        and not (pv.get("ex1") is not None and int(pv["ex1"]) > _P_EX1_MAX)
                                        and not (_P_FAVMIN and pv.get("fav0") is not None and _fnum(pv.get("fav0")) < _P_FAVMIN)):
            return '<b style="color:#1c7a38">&#128994; 買い</b><span class="tsub">（買い目は①とカード）</span>', True, True
        return gray % "見送り（理由はカードのP案の行）", False, False
    lm = _lane_map(rc)
    if not all(lm.get(f) for f in range(1, 7)):
        return gray % "展示待ち", True, False
    n = sum(1 for f, c in lm.items() if f != c)
    if n < _P_MOVE_MIN:
        return gray % ("見送りの見込み（%s）" % ("枠なり" if n == 0 else "動いたのは%d艇" % n)), False, False
    e1 = _ex1_rank(rc)
    if e1 is None:
        return gray % ("%d艇が動いた・展示タイム待ち" % n), True, False
    if e1 > _P_EX1_MAX:
        return gray % ("見送りの見込み（%d艇が動いたが、展示で1号艇%d位）" % (n, e1)), False, False
    if na is None or na < _P_A_MIN:
        return gray % "見送りの見込み（A級が足りない）", False, False
    return '<b style="color:#1c7a38">買いの見込み</b><span class="tsub">（%d艇が動いた・展示%d位／オッズで最終決定）</span>' % (n, e1), True, True


def _m_line(uv):
    """カード内のM案の1行（記録のみ）。"""
    mv = (uv or {}).get("mplan") or {}
    stt = mv.get("status")
    if not stt:
        return ""
    lab = '<b style="color:%s">M案（当てやすい%s）</b>' % (_M_COLOR, "★★" if mv.get("tier") == 2 else "★")
    t3 = _m3_norm(mv.get("t3") or {})   # v216
    l3 = ""
    if t3.get("ok"):
        tl3 = ""
        if str(t3.get("hit", "")) != "":
            tl3 = ('　<span class="res-hit">的中（払戻%s円）</span>' % f"{int(_fnum(t3.get('ret'))):,}"
                   if str(t3.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
        l3 = ('<br><b style="color:%s">3点版</b>（当たる確率%.0f%%）　%s%s' % (_M_COLOR, _fnum(t3.get("cum")) * 100, " / ".join(
            '<span class="combo">%s</span><span class="tsub">(%s円)</span>' % (p.get("combo"), f"{int(p.get('stake') or 0):,}")
            for p in t3.get("picks") or []), tl3))
    _mx = _mx_norm(mv.get("t3") or {})   # v239
    if _MX_LIVE and _mx.get("ok"):
        tlx = ""
        if str(_mx.get("hit", "")) != "":
            tlx = ('　<span class="res-hit">的中（払戻%s円）</span>' % f"{int(_fnum(_mx.get('ret'))):,}"
                   if str(_mx.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
        l3 += ('<br><b style="color:%s">&#127800; 新M案</b>（展示で1号艇%d位）　%s%s' % (_MX_COLOR, int((mv.get("t3") or {}).get("ex1") or 0), " / ".join(
            '<span class="combo">%s</span><span class="tsub">(%s円)</span>' % (p.get("combo"), f"{int(p.get('stake') or 0):,}")
            for p in _mx.get("picks") or []), tlx))
    if stt == "買い":
        tail = ""
        if str(mv.get("hit", "")) != "":
            tail = ('　<span class="res-hit">的中（払戻%s円）</span>' % f"{int(_fnum(mv.get('ret'))):,}"
                    if str(mv.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
        pk = " / ".join('<span class="combo">%s</span><span class="tsub">(%s倍・%.0f%%・%s円)</span>'
                        % (p.get("combo"), ("%g" % _fnum(p.get("odds"))) if p.get("odds") else "—",
                           _fnum(p.get("p")) * 100, f"{int(p.get('stake') or 0):,}") for p in (mv.get("picks") or []))
        return ('<div class="tsub" style="margin-top:2px">%s <span style="color:#8a97a5">記録のみ</span>　%s%s'
                '<br><span style="font-size:11px">%s</span>%s</div>' % (lab, pk, tail, mv.get("reason", ""), l3))
    return ""


def _push_m3(hd, jcd, rno, closed_hm, mv, mins_left=None):
    """v185c: M案3点版の買いが決まった瞬間に1回だけ通知。"""
    t3 = _m3_norm((mv or {}).get("t3") or {})   # v216
    if not _PUSH_TOPIC or not _M3_LIVE or not t3.get("ok"):
        return
    k = (hd, str(jcd), str(rno), "M3")
    if k in _push_sent:
        return
    _push_sent.add(k)
    pk = t3.get("picks") or []
    place = "%s%sR" % (_VEN.get(int(jcd), str(jcd)), rno)
    lines = ["当たる確率%.0f%%（上位3点）" % (_fnum(t3.get("cum")) * 100)]
    if t3.get("evsel"):   # v267
        lines.append("期待値1.0以上の%d点だけ買う（上位3点のうち）" % len(t3.get("picks") or []))
    lines += ["3連単 %s（%s倍）%s円" % (p.get("combo"), ("%g" % _fnum(p.get("odds"))) if p.get("odds") else "—",
                                     f"{int(p.get('stake') or 0):,}") for p in pk]
    lines.append("合計 %s円　締切 %s%s" % (f"{int(sum(_fnum(p.get('stake')) for p in pk)):,}", closed_hm,
                                          ("（あと約%d分）" % max(1, int(mins_left))) if mins_left is not None else ""))
    _push_async("💜 M案3点版 買い　%s（締切%s）" % (place, closed_hm), "\n".join(lines), ["purple_heart"], key=k)


def _push_mx(hd, jcd, rno, closed_hm, mv, mins_left=None):
    """v239: 新M案（3点版×展示で1号艇3位以下）の買いが決まった瞬間に1回だけ通知。"""
    t3 = (mv or {}).get("t3") or {}
    v = _mx_norm(t3)
    if not _PUSH_TOPIC or not _MX_LIVE or not v.get("ok"):
        return
    k = (hd, str(jcd), str(rno), "MX")
    if k in _push_sent:
        return
    _push_sent.add(k)
    pk = v.get("picks") or []
    place = "%s%sR" % (_VEN.get(int(jcd), str(jcd)), rno)
    lines = ["当たる確率%.0f%%（上位3点）・展示で1号艇%d位" % (_fnum(v.get("cum")) * 100, int(t3.get("ex1") or 0))]
    lines += ["3連単 %s（%s倍）%s円" % (p.get("combo"), ("%g" % _fnum(p.get("odds"))) if p.get("odds") else "—",
                                     f"{int(p.get('stake') or 0):,}") for p in pk]
    lines.append("合計 %s円　締切 %s%s" % (f"{int(sum(_fnum(p.get('stake')) for p in pk)):,}", closed_hm,
                                          ("（あと約%d分）" % max(1, int(mins_left))) if mins_left is not None else ""))
    lines.append("※M案3点版（1点%s円）とは別に買う" % f"{(_M3_UNIT or 0):,}")
    _push_async("🌸 新M案 買い　%s（締切%s）" % (place, closed_hm), "\n".join(lines), ["cherry_blossom"], key=k)


# ============ v154(2026-10-01 藤田指示「B：1号艇がB2級 × A1級がいない これで進めて 今のI案をこれにして実際の買い目にして」) ============
#   新I案：1号艇がB2級で、6艇にA1級が1人もいないレース。判定時(締切約12分前)に自モデル(predict_power)の
#   2連単1位の組(1着-2着)を軸に、3着は自モデルの条件付き確率の上位2艇＝3連単2点×1,000円。
#   根拠(2026/1〜9月の全42,188Rから・公式払戻): 486R・的中13.4%・投資972,000・払戻1,364,200・140.3%
#   (大穴3本抜き102.4%・1〜6月で選んで7〜9月でも 119%→187%)。月別45〜227%(9か月中7か月が100%超え)。
#   ⚠ 約1万通りの絞り込みから残った条件(後知恵の可能性)。[[boat-race-exacta-hit-1001]]
_IB_LIVE = True
# ============ v228(2026-11-16 藤田「I案とA案も記録のみにして　実弾の案 成績表から消して」) ============
#   I案（新I案＝1号艇B2級×A1級なし）を記録のみへ。判定・記録・精算・一覧の表示は続ける（_IB_LIVE は True のまま）。
#   _IB_BUY=False で、カードの「買い」・①②・今日の実弾合計・通知・④実弾の案 成績表から外す。
#   A案（v222から記録のみ）も④実弾の案 成績表から外す。戻すときは _IB_BUY=True／_A_IN_TABLE=True。
_IB_BUY = False
_A_IN_TABLE = False
_IB_UNIT = 1000
# v161(2026-10-03 藤田「I案でもっと回収率上げる方法を考えてみて」): 軸(1着-2着)に1号艇がいないレースは見送り（記録は残す）。
#   根拠(data/hist 1/1〜9/20 + boatraceopenapi 9/21〜10/2・I案条件487R・公式払戻):
#     今のI案  前(1〜6月)330R 116.2%(大穴3本抜き74.4%) / 後(7月〜10/2)157R 184.3%(103.3%)
#     見送り後 前293R 129.5%(82.5%) / 後139R 195.2%(103.7%)。見送る55Rは的中3本(前10.7%・後100.3%)。
#   ⚠ 約25通り試した中で前後とも良くなった1つ（後知恵の可能性）。見送った目も skip_picks に残して前向きに測る。
_IB_NEED1 = True
# v162(2026-10-03 藤田「レースを絞る？他にも考えて」): A2級が1人もいない（全員B級）レースも見送り（記録は残す）。
#   根拠(v161の条件432R・公式払戻): A2あり 前(1〜6月)212R 145.4%(大穴3本抜き80.4%)／後(7月〜10/2)92R 277.2%(139.0%)
#     A2なし 前81R 87.8%／後47R 34.8%。月別でA2なしが100%を超えたのは8か月中3か月。実践期間9/21〜10/2: A2あり10R 211.5%／A2なし7R 47.1%。
#   ⚠ 約30通りの絞り込みから選んだ（後知恵の可能性）。見送った目も skip_picks に残して前向きに測る。
_IB_NEED_A2 = True
# v201(2026-10-29 藤田「I案 A案 もっと回収率 的中率上げる方法ないかな？実践の記録に基づいて調べて」):
#   今の3連単2点に、軸の2連単（1着-2着）1点×1,000円を足す（3点・3,000円）。2連単は3着を外しても当たる。
#   根拠(data/hist 1/1〜9/20 + boatraceopenapi 9/21〜10/28・今のI案の条件で再現 335R・公式払戻):
#     今(3連単2点)        670点 的中率15% 回収178.2%（大穴3本抜き123%／1-6月145%・7/1-9/20 285%・9/21〜 133%）
#     2連単 軸1点だけ      335点 的中率19% 回収137.0%（110%／124%・186%・105%）
#     今＋2連単 軸1点(3点) 1005点 的中率19% 回収164.4%（128%／138%・252%・124%）← 的中率と大穴抜きの回収が両方上がる
#   3着を3艇に広げる(3点)は 143.8%（9/21〜 89%）、3連複に替えると 108%前後で、どちらも悪くなる。
#   ⚠ 実弾(10/2〜32R)では 3連単2点 104.8%・2連単軸 95.0%（的中4本ずつ）。False で v200 と同じ。[[boat-race-ai-improve-1029]]
_IB_EX1 = True
# v206(2026-11-03 藤田「I案をもっと回収率と的中率を上げる方法あるかな？実際のレースで検証して」):
#   軸が 1-x（1号艇が頭）で、1号艇の全国勝率が4.0未満のレースは見送り（記録は残す）。x-1（1号艇が2着）は買う。
#   根拠(data/hist 1/1〜9/20 + boatraceopenapi 9/21〜11/3・今の条件344R・3点・公式払戻):
#     今 的中18.6% 回収164.1%(大穴3本抜き120.3%)／見送り後260R 的中21.9% 197.0%(139.0%)／見送る84R 的中8.3% 62.3%。
#     実弾10/2〜: 見送る側 8R 回収25.3%。1〜6月だけで選んだ境目(3.8)でも7月以降 残す245%・外す69%。
#   ⚠ 約50通りの切り口から選んだ（後知恵の可能性）。見送った目も skip_picks に残して前向きに測る。False で v205 と同じ。
_IB_MIN_NAT = 4.0
_IB_NEED_NAT = True
_IB_COLOR = "#00838f"         # 青緑（旧I案と同じ色）
_IB_BG = "#e8f7f8"


# v164(2026-10-03 藤田「I案は2連単と3連単の予想がないからそれもさっきのロジックで追加して」):
#   頭＝I案の1着艇＋全国2連率1位の艇（同じなら1艇）、2着・3着＝I案の頭を除いた自モデルの強さ上位3艇。
#   2連単＝頭→2着3艇、3連単＝頭→2着3艇→3着は同じ3艇（例 1,4-2,3,6-2,3,6）。見送りルール(v161・v162)は本線と同じ。
#   記録のみ（実弾にしない）。根拠: v162の条件のレースで 2連単 1〜6月89.8%・7〜9/20 88.1%・9/21〜10/2 68.1%、
#   3連単 113.7%・89.3%・72.8%（本線の3連単2点は145.4%・285.2%・211.5%）。[[boat-race-iplan-exacta-form-1003]]
_IB_FORM_LIVE = False


def _ib_form(B, pw, a):
    """v164: I案のフォーメーション（2連単・3連単）。"""
    n2 = {k: _fnum(v.get("n2")) for k, v in B.items() if v.get("n2") is not None}
    N = None
    if len(n2) == 6:
        mx = max(n2.values()); tops = [k for k, v in n2.items() if v == mx]
        N = tops[0] if len(tops) == 1 else None
    heads = [a] if (N is None or N == a) else [a, N]
    cand = sorted([c for c in range(1, 7) if c != a], key=lambda c: -pw[c])[:3]
    ex = [{"type": "2連単", "combo": "%d-%d" % (h, x), "stake": _IB_UNIT} for h in heads for x in cand if x != h]
    tri = [{"type": "3連単", "combo": "%d-%d-%d" % (h, x, y), "stake": _IB_UNIT}
           for h in heads for x in cand if x != h for y in cand if y not in (h, x)]
    _cs = ",".join(map(str, sorted(cand)))
    lab2 = "%s-%s" % (",".join(map(str, sorted(heads))), _cs)
    return {"heads": heads, "n2top": N, "cand": cand, "ex": ex, "tri": tri, "label2": lab2,
            "label3": "%s-%s" % (lab2, _cs), "live": _IB_FORM_LIVE}


def _ib_form_settle(fm, ex_pay, tri_pay):
    """v164: フォーメーションの精算（記録）。ex_pay/tri_pay=(組, 100円あたり払戻) または None。"""
    fm = dict(fm or {})
    for key, src in (("ex", ex_pay), ("tri", tri_pay)):
        if not fm.get(key) or src is None:
            continue
        h = 0; rt = 0.0
        for p in fm[key]:
            if p.get("combo") == src[0]:
                h = 1; rt += _fnum(p.get("stake")) * (float(src[1]) / 100.0)
        fm[key + "_hit"] = h; fm[key + "_ret"] = int(rt)
    return fm


def _ib_pick(boats, odds_map=None):
    """新I案の判定。当てはまれば {"status":"買い","picks":[...]}、当てはまらなければ {}。"""
    try:
        B = {int(b["frame"]): b for b in boats}
        if len(B) != 6 or (B[1].get("cls") != "B2") or any(b.get("cls") == "A1" for b in B.values()):
            return {}
        pw = predict_power(boats)
        pw = {int(k): float(v) for k, v in pw.items()}
        if len(pw) != 6:
            return {}
        ex = sorted(((pw[a] * pw[b] / max(1e-9, 1 - pw[a]), a, b) for a in range(1, 7) for b in range(1, 7) if a != b), reverse=True)
        _, a, b = ex[0]
        rest = [c for c in range(1, 7) if c not in (a, b)]
        rest.sort(key=lambda c: -pw[c] / max(1e-9, 1 - pw[a] - pw[b]))
        picks = []
        for c in rest[:2]:
            cb = "%d-%d-%d" % (a, b, c)
            o = None
            try:
                o = float((odds_map or {}).get(cb)) if (odds_map or {}).get(cb) else None
            except (TypeError, ValueError):
                o = None
            picks.append({"combo": cb, "odds": o, "stake": _IB_UNIT})
        try:
            _fm = _ib_form(B, pw, a)   # v164
        except Exception as _fe:
            print("[I案 form]", _fe, flush=True); _fm = {}
        if _IB_NEED_A2 and not any(bb.get("cls") == "A2" for bb in B.values()):   # v162
            return {"status": "見送り", "picks": [], "skip_picks": picks, "axis": "%d-%d" % (a, b), "form": _fm,
                    "reason": "1号艇B2級・A1級なし／A2級もいない（全員B級）ので見送り（v162・記録のみ）"}
        if _IB_NEED1 and 1 not in (a, b):   # v161
            return {"status": "見送り", "picks": [], "skip_picks": picks, "axis": "%d-%d" % (a, b), "form": _fm,
                    "reason": "1号艇B2級・A1級なし／軸 %d-%d に1号艇がいないので見送り（v161・記録のみ）" % (a, b)}
        if _IB_NEED_NAT and a == 1 and _fnum(B[1].get("nat")) < _IB_MIN_NAT:   # v206
            return {"status": "見送り", "picks": [], "skip_picks": picks, "axis": "%d-%d" % (a, b), "form": _fm,
                    "reason": "1号艇の全国勝率%.2fが%.1f未満で、軸 %d-%d の頭が1号艇なので見送り（v206・記録のみ）"
                              % (_fnum(B[1].get("nat")), _IB_MIN_NAT, a, b)}
        if _IB_EX1:   # v201: 軸の2連単1点
            picks = picks + [{"combo": "%d-%d" % (a, b), "type": "2連単", "odds": None, "stake": _IB_UNIT}]
        return {"status": "買い", "picks": picks, "axis": "%d-%d" % (a, b), "form": _fm,
                "reason": "1号艇B2級・A1級なし → 自モデルの2連単1位 %d-%d を軸に3着上位2艇（%d号艇・%d号艇）" % (a, b, rest[0], rest[1])}
    except Exception as _e:
        print("[新I案]", _e, flush=True)
        return {}


def _ib_is_hit(p, win_combo):
    """v201: I案の1点が当たりか（2連単は3連単の勝ち組の頭2艇で見る）。"""
    c = str(p.get("combo") or ""); w = str(win_combo or "")
    if not c or not w:
        return False
    if p.get("type") == "2連単":
        return w.count("-") == 2 and w.rsplit("-", 1)[0] == c
    return c == w


def _ib_settle(v, win_combo, pay, rc=None):
    """v201: I案の精算。3連単は pay(100円あたり)、2連単は公式の2連単払戻で精算する。"""
    v = dict(v or {})
    if not any(p.get("type") == "2連単" for p in (v.get("picks") or [])):
        return _j_settle(v, win_combo, pay)
    ex_pay = None
    try:
        ex_pay, _tp = _payouts(rc) if rc else (None, None)
    except Exception:
        ex_pay = None
    h = 0; ret = 0.0
    for p in v["picks"]:
        if not _ib_is_hit(p, win_combo):
            continue
        if p.get("type") == "2連単":
            if not ex_pay or ex_pay[0] != p.get("combo"):
                continue
            amt = float(ex_pay[1])
        else:
            amt = float(pay)
        h = 1; ret += (p.get("stake", 0) or 0) * (amt / 100.0)
    if v.get("status") == "買い":
        v["hit"] = h; v["ret"] = int(ret)
    return v


def _ib_fmt(picks, win=None):
    """v201: I案の買い目（2連単は種類を付ける）。"""
    return " / ".join(
        ('<span class="combo%s">%s%s</span>%s'
         % (" res-hit" if (win and _ib_is_hit(p, win)) else "", "2連単 " if p.get("type") == "2連単" else "", p.get("combo"),
            ('<span class="tsub">(%s倍)</span>' % ("%g" % _fnum(p.get("odds")))) if p.get("odds") else ""))
        for p in (picks or []))


def _ib_form_line(v):
    """v164: I案の2連単・3連単フォーメーションの行（記録のみ）。"""
    fm = (v or {}).get("form") or {}
    if not fm.get("ex"):
        return ""
    def _r(k):
        if str(fm.get(k + "_hit", "")) == "":
            return ""
        return ('<span class="res-hit">的中 %s円</span>' % f"{int(_fnum(fm.get(k + '_ret'))):,}") if str(fm.get(k + "_hit")) == "1" else '<span class="res-miss">不的中</span>'
    tag = "" if fm.get("live") else "（記録のみ）"
    return ('<br><span style="font-size:11px">2連単%s <b>%s</b>（%d点）%s　／　3連単%s <b>%s</b>（%d点）%s'
            '　<span style="color:#8a97a5">頭＝I案%s号艇＋全国2連率1位%s</span></span>'
            % (tag, fm.get("label2"), len(fm["ex"]), _r("ex"), tag, fm.get("label3"), len(fm["tri"]), _r("tri"),
               (fm.get("heads") or ["-"])[0], ("%s号艇" % fm["n2top"]) if fm.get("n2top") else "（同着なし）"))


def _ib_line(uv):
    v = (uv or {}).get("ibplan") or {}
    if v.get("status") == "見送り" and v.get("form"):   # v164: 見送りでも予想は出す
        return ('<div class="tsub" style="margin-top:2px"><b style="color:%s">I案</b> <span style="color:#8a97a5">見送り</span>'
                '<br><span style="font-size:11px">%s</span>%s</div>' % (_IB_COLOR, v.get("reason", ""), _ib_form_line(v)))
    if v.get("status") != "買い":
        return ""
    tail = ""
    if str(v.get("hit", "")) != "":
        tail = ('　<span class="res-hit">的中（払戻%s円）</span>' % f"{int(_fnum(v.get('ret'))):,}"
                if str(v.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
    return ('<div class="tsub" style="margin-top:2px"><b style="color:%s">I案</b> <b style="color:#1c7a38">買い</b>　%s　%d点×%s円%s'
            '<br><span style="font-size:11px">%s</span>%s</div>'
            % (_IB_COLOR, _ib_fmt(v.get("picks")), len(v.get("picks") or []), f"{_IB_UNIT:,}", tail, v.get("reason", ""), _ib_form_line(v)))

# ============ v110(2026-09-21 藤田指示「0.1秒以上の時には実際に買う枠に」): I案＝展示で0.1秒以上速い艇の単勝 ============
#   発端: 多摩川9R(9/21) 2号艇が展示6.57で2番手より0.11秒速く、6コースから1着(2-1-6)。
#   263日(40,670R)の実測: 展示で2番手より0.10秒以上速い艇は全体の約5%(1日平均6.8R)。
#     1着率 1号艇64.1% / 2号艇26.6% / 3号艇25.9% / 4号艇22.8% / 5号艇19.3% / 6号艇11.0%（ふだんの同コースの約1.2〜5倍）。
#     ⚠ ただし単勝の回収率は通算77.7%・複勝80.6%（展示はオッズに織り込み済み）。藤田判断で実弾。
#   買い方: その艇の単勝を1点1,000円。判定時(締切約12分前)に展示タイムで判定。同タイム最速は対象外。
_I_LIVE = True
# v153(2026-10-01 藤田指示「I案を一旦なくすね なぜなら単勝は買えない」): I案の単勝を記録のみへ。
#   I2案・I4案（I案の艇を1着にした2連単・3連単）は実弾のまま。判定・記録・精算は継続。[[boat-race-exacta-hit-1001]]
_I_LIVE = False
_I_MARGIN = 0.10
_I_UNIT = 1000
_I_COLOR = "#00838f"          # 青緑
_I_BG = "#e8f7f8"


def i_pick(boats):
    """展示タイムで単独最速かつ2番手より _I_MARGIN 秒以上速い艇がいれば、その艇の単勝。"""
    ex = {}
    for b in boats or []:
        try:
            ex[int(b["frame"])] = float(b.get("ex"))
        except (TypeError, ValueError):
            pass
    if len(ex) < 6:
        return {"flag": False, "reason": "展示タイム未取得"}
    srt = sorted(ex.items(), key=lambda x: x[1])
    (f1, t1), (f2, t2) = srt[0], srt[1]
    margin = round(t2 - t1, 3)
    course = None
    for b in boats:
        if int(b["frame"]) == f1:
            course = b.get("course")
    base = {"boat": f1, "ex": t1, "second": f2, "margin": margin, "course": course}
    if margin < _I_MARGIN - 1e-9:
        return dict(base, flag=False, reason="展示最速%d号艇と2番手の差%.2f秒（0.10秒未満）" % (f1, margin))
    return dict(base, flag=True,
                reason="%d号艇が展示%.2fで2番手(%d号艇)より%.2f秒速い" % (f1, t1, f2, margin),
                picks=[{"combo": str(f1), "type": "単勝", "stake": _I_UNIT}])


# ============ v123(2026-09-23 藤田指示「実際に買う枠にしたい」): I案の艇を1着にした2連単・3連単 3案 ============
#   I2案: 2連単 H→展示2位（1点）／I3案: 2連単 H→全国勝率の上位2艇（2点）／I4案: 3連単 H-勝率上位2-上位3（4点）。1点1,000円。
#   H＝I案の艇（展示で単独最速かつ2番手より0.10秒以上速い）。I案が立ったレースだけ。
#   実弾8R(9/21〜22): I2 261.2%・I3 146.9%・I4 125.6%（いずれも的中1〜2本）。
#   ⚠ 2026-01-01〜09-22の1,780Rでは I2 67.8%・I3 77.1%・I4 66.0%（単勝78.2%より下）。藤田判断で実弾。
#   [[boat-race-iplan-formation-0923]]
_IX_LIVE = True
# v154(2026-10-01 藤田指示「今のI案をこれ(1号艇B2級×A1なし)にして実際の買い目にして 前のI案は記録だけにして」):
#   旧I案(単勝)・I2案・I4案は記録のみ。判定・記録・精算は継続。新しいI案は _IB_ 系（下）。
_IX_LIVE = False
_IX_UNIT = 1000
# v131(2026-09-23 藤田指示): 旧I2(H→展示2位)と旧I3(H→勝率上位2)を1つにまとめて「I2案」(2連単 H-展示2位・勝率上位2、重複は1点)、
#   I4案は「3連単 H-勝率上位2-全」(8点)に変更。表示は 1-2,5,6 ／ 1-2,6-全 の形。
_IX_PLANS = (("I2", "I2案", "2連単 H→展示2位・勝率上位2"), ("I4", "I4案", "3連単 H→勝率上位2（横並びなら当地込み上位3）→全・v149からHが全国勝率5〜6位かつ展示差0.13秒未満のときだけ"))


# v143(2026-09-28 藤田指示「差が小さいときは2着を3艇に広げる＋当地も見る、を実際のI案にして」):
#   I4案の2着は通常どおり全国勝率の上位2艇。ただし残り5艇の全国勝率2位と3位の差が _I4_GAP 未満なら、
#   (全国勝率＋当地勝率)/2（当地が0なら全国だけ）で並べた上位3艇に広げる（8点→12点）。
#   根拠(claude/boat-race-i4-second-choice-0928): 1/1〜9/27 I案1,812R で 今 的中18.9%・回収76.6%（大穴3本抜き61.9）
#   → 21.1%・81.1%（67.9）、平均9.1点。1〜5月 80.6→87.4、6〜9月 69.6→70.1。まだ100%未満。
#   きっかけの平和島12R(9/28・全艇A1)は 差0.09 → 5・1・4号艇 → 2-4-3 的中していた。I2案(2連単)は変えない。
_I4_GAP = 0.2
# v149(2026-10-01 藤田指示「I4を無理くり100以上に」→「進めて」): I4案は
#   「Hの全国勝率が6艇中5〜6位（格下）」かつ「展示で2番手との差が0.13秒未満（0.10〜0.12秒）」のときだけ買う。
#   根拠([[boat-race-i4-force-1001]]・1/1〜9/30 I案1,832Rの再現): この条件 303R・的中32・120.1%（1〜5月120.7／6〜9月119.1・大穴3本抜き47.9%）、
#   外れる側1,529R 73.8%。⚠ 1,420通りの総当たりから選んだ条件で、月別は6〜342%（1/9 平和島2R 1,166,500円などの大当たり頼み）。
#   I4の買いは1日約6.7R→約1.1Rに減る。I2案(2連単)・I案(単勝)は変えない。外れたレースのI4は作らない(ixplan.i4_skip に理由)。
_I4_GATE = True
_I4_NATRANK_MIN = 5
_I4_MARGIN_MAX = 0.13


def _ix_from(H, ex2, wr3, i4sec=None):
    """v131: I2案(2連単 H-[展示2位＋勝率上位2]・重複は1点) と I4案(3連単 H-[勝率上位2]-全)。
    v143: i4sec を渡すと I4案の2着はそれを使う（勝率が横並びのとき3艇に広げる用）。"""
    H = int(H)
    ex2 = [int(x) for x in (ex2 or [])][:1]
    wr3 = [int(x) for x in (wr3 or [])][:3]
    sec = []
    for b in ex2 + wr3[:2]:
        if b != H and b not in sec:
            sec.append(b)
    sec.sort()
    top2 = sorted(int(x) for x in i4sec) if i4sec else sorted(wr3[:2])
    out = {"v": 2, "boat": H, "ex2": ex2, "wr3": wr3}
    if i4sec:
        out["i4_wide"] = sorted(int(x) for x in i4sec)   # v143
    if sec:
        out["I2"] = {"picks": [{"combo": "%d-%d" % (H, b), "type": "2連単", "stake": _IX_UNIT} for b in sec]}
    if top2:
        out["I4"] = {"picks": [{"combo": "%d-%d-%d" % (H, a, c), "type": "3連単", "stake": _IX_UNIT}
                               for a in top2 for c in range(1, 7) if c not in (H, a)]}
    return out


def _ix_upgrade(xv):
    """v131: 旧形式(I2/I3 別々)の記録を「まとめて表示」するだけ。買い目・当否は変えない。
    I2＝旧I2＋旧I3 の2連単(同じ組は1点)。当否は旧の結果をそのまま引き継ぐ。
    I4＝すでに判定済みのレースは旧4点のまま(実際に買った買い目を書き換えない)。"""
    if not xv or xv.get("v") == 2 or not xv.get("boat"):
        return xv
    try:
        out = dict(xv); out["v"] = 2
        o2 = xv.get("I2") or {}; o3 = xv.get("I3") or {}
        picks = []; seen = set()
        for p in (o2.get("picks") or []) + (o3.get("picks") or []):
            if p.get("combo") not in seen:
                seen.add(p.get("combo")); picks.append(p)
        picks.sort(key=lambda p: p.get("combo"))
        if picks:
            n2 = {"picks": picks}
            h2, h3 = str(o2.get("hit", "")), str(o3.get("hit", ""))
            if h2 != "" or h3 != "":
                n2["hit"] = 1 if "1" in (h2, h3) else 0
                n2["ret"] = int(max(_fnum(o2.get("ret")), _fnum(o3.get("ret"))))
            out["I2"] = n2
        out.pop("I3", None)
        return out
    except Exception:
        return xv


def _ix_fmt(k, v):
    """v131: 表示用。I2 → 1-2,5,6 ／ I4 → 1-2,6-全（旧4点の記録は 1-2,6-2,4,6 の形）。"""
    ps = [p.get("combo", "") for p in (v or {}).get("picks") or []]
    if not ps:
        return ""
    H = ps[0].split("-")[0]
    sec = []; thr = []
    for c in ps:
        x = c.split("-")
        if len(x) >= 2 and x[1] not in sec:
            sec.append(x[1])
        if len(x) >= 3 and x[2] not in thr:
            thr.append(x[2])
    sec.sort(); thr.sort()
    s = "%s-%s" % (H, ",".join(sec))
    if thr:
        full = all(len([t for t in range(1, 7) if str(t) not in (H, b)]) ==
                   len([c for c in ps if c.split("-")[1] == b]) for b in sec)
        if not full:
            return "・".join(ps)   # 旧4点など流しでない記録は買い目をそのまま並べる
        s += "-全"
    return s


def ix_pick(boats, iv):
    """v123: I案が立ったとき、その艇を1着にした I2/I3/I4 の買い目を作る。"""
    try:
        if not (iv or {}).get("flag"):
            return {}
        H = int(iv.get("boat"))
        ex, nat = {}, {}
        for b in boats or []:
            f = int(b["frame"])
            try:
                ex[f] = float(b.get("ex"))
            except (TypeError, ValueError):
                pass
            try:
                nat[f] = float(b.get("nat") or 0)
            except (TypeError, ValueError):
                nat[f] = 0.0
        oth = [f for f in range(1, 7) if f != H]
        ex2 = sorted([f for f in oth if f in ex], key=lambda f: ex[f])
        wr = sorted(oth, key=lambda f: (-nat.get(f, 0), f))
        # v143: 全国勝率2位と3位の差が小さい(横並び)なら、当地込みの上位3艇を2着にする
        i4sec = None
        if len(wr) >= 3 and nat.get(wr[1], 0) - nat.get(wr[2], 0) < _I4_GAP:
            loc = {}
            for b in boats or []:
                try:
                    loc[int(b["frame"])] = float(b.get("loc") or 0)
                except (TypeError, ValueError):
                    loc[int(b["frame"])] = 0.0
            mix = lambda f: (nat.get(f, 0) + loc[f]) / 2.0 if loc.get(f, 0) > 0 else nat.get(f, 0)
            i4sec = sorted(oth, key=lambda f: (-mix(f), f))[:3]
        out = _ix_from(H, ex2[:1], wr[:3], i4sec)
        if _I4_GATE and out.get("I4"):   # v149: 格下(全国勝率5〜6位)×展示差0.13秒未満のときだけI4を買う
            nrank = 1 + sum(1 for f in oth if nat.get(f, 0) > nat.get(H, 0))
            try:
                mg = float((iv or {}).get("margin"))
            except (TypeError, ValueError):
                mg = None
            if not (nrank >= _I4_NATRANK_MIN and mg is not None and mg < _I4_MARGIN_MAX):
                out.pop("I4", None)
                out["i4_skip"] = "I4は見送り（Hの全国勝率%d位・展示差%s秒。買うのは勝率%d〜6位かつ差%.2f秒未満のときだけ）" % (
                    nrank, ("%.2f" % mg) if mg is not None else "?", _I4_NATRANK_MIN, _I4_MARGIN_MAX)
            else:
                out["i4_gate"] = "格下(全国勝率%d位)が展示で%.2f秒差の最速" % (nrank, mg)
        return out
    except Exception as _e:
        print("[v123 ix_pick]", _e, flush=True)
        return {}


def _ix_settle(xv, ex_pay, tri_pay):
    """v123: I2/I3/I4 の精算。ex_pay/tri_pay=(組, 100円あたり払戻) または None。"""
    for k, _, _ in _IX_PLANS:
        v = xv.get(k)
        if not v or not v.get("picks"):
            continue
        h = 0; rt = 0.0; ok = True
        for p in v["picks"]:
            src = tri_pay if p.get("type") == "3連単" else ex_pay
            if src is None:
                ok = False; break
            if p.get("combo") == src[0]:
                h = 1; rt += _fnum(p.get("stake")) * (float(src[1]) / 100.0)
        if ok:
            v["hit"] = h; v["ret"] = int(rt)
    return xv


def _ix_line(uv):
    """v123: カード内の I2/I3/I4 の行。"""
    xv = (uv or {}).get("ixplan") or {}
    if not xv:
        return ""
    h = ""
    for k, lab, desc in _IX_PLANS:
        v = xv.get(k) or {}
        if not v.get("picks"):
            continue
        tail = ""
        if str(v.get("hit", "")) != "":
            tail = ('　<span class="res-hit">的中（払戻%s円）</span>' % f"{int(_fnum(v.get('ret'))):,}"
                    if str(v.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
        h += ('<div class="tsub" style="margin-top:2px"><b style="color:%s">%s %s</b>　%s：<span class="combo">%s</span>（%d点×%s円）%s</div>'
              % (_I_COLOR, lab, "買い" if _IX_LIVE else "（記録のみ）", desc,
                 _ix_fmt(k, v), len(v["picks"]), f"{_IX_UNIT:,}", tail))
    if xv.get("i4_skip"):   # v149
        h += '<div class="tsub" style="margin-top:2px;color:#8a97a5">%s</div>' % xv["i4_skip"]
    elif xv.get("i4_gate") and (xv.get("I4") or {}).get("picks"):
        h += '<div class="tsub" style="margin-top:2px;color:%s;font-size:11px">I4を買う理由：%s</div>' % (_I_COLOR, xv["i4_gate"])
    return h


# ==== v129(2026-09-23 藤田指摘「結果がもう出てるのに反映されるのが遅い」) ====
#   精算は boatraceopenapi(GitHub上のJSON) の結果を待っていたが、あちらは公式より10〜30分遅れる。
#   締切から1分過ぎても結果が無いレースは、公式の結果ページ(raceresult)を直接読んで先に精算する。
#   後で openapi に結果が載ったら突き合わせ、食い違っていれば精算をやり直す(_settle_src で管理)。
_RES_CACHE = {}
_OFFICIAL_TIMEOUT = (6, 25)   # v183: 公式ページ(接続6秒・読み25秒)。国外からは応答が遅いだけで、待てば返る
_RES_ERR = {}   # v140: 公式結果ページの最後の取得状況 (hd,jcd,rno) -> (時刻, 内容)
_RES_NAMES = {"3連単": "trifecta", "3連複": "trio", "2連単": "exacta", "2連複": "quinella",
              "拡連複": "quinella_place", "単勝": "win", "複勝": "place"}


def fetch_result_official(hd, jcd, rno):
    """公式 raceresult ページの払戻 → openapi と同じ形の payouts dict。3連単が取れなければ None。"""
    key = (str(hd), int(jcd), int(rno))
    ent = _RES_CACHE.get(key)
    # v140: 取れなかったときの待ちを50秒→15秒に短縮(結果が出たらすぐ拾う)
    if ent and (ent[1] is not None or time.time() - ent[0] < 15):
        return ent[1]
    pay = None
    err = ""
    try:
        url = "https://boatrace.jp/owpc/pc/race/raceresult?rno=%d&jcd=%02d&hd=%s" % (int(rno), int(jcd), hd)
        # v183: 8秒では毎回 ReadTimeout（10/15 settle_status で結果待ち全件）。25秒待ち＋www付きで1回やり直す。
        try:
            rq = requests.get(url, headers=UA, timeout=_OFFICIAL_TIMEOUT)
        except requests.exceptions.Timeout:
            rq = requests.get(url.replace("://boatrace.jp", "://www.boatrace.jp"), headers=UA, timeout=_OFFICIAL_TIMEOUT)
        if rq.status_code == 200:
            pay = _parse_result_payouts(rq.text)
            if not pay:
                err = "まだ結果なし(3連単が読めない)"
        else:
            err = "HTTP %d" % rq.status_code
    except Exception as e:
        pay = None
        err = "通信エラー %s" % type(e).__name__
    _RES_CACHE[key] = (time.time(), pay)
    _RES_ERR[key] = (time.strftime("%H:%M:%S"), err) if not pay else (time.strftime("%H:%M:%S"), "OK")
    return pay


def _parse_result_payouts(html):
    soup = BeautifulSoup(html, "lxml")
    out = {}
    cur = None
    for tr in soup.find_all("tr"):
        cells = [td.get_text("", strip=True) for td in tr.find_all(["td", "th"])]
        if not cells:
            continue
        if cells[0] in _RES_NAMES:
            cur = _RES_NAMES[cells[0]]
            cells = cells[1:]
        elif any(c in _RES_NAMES for c in cells):
            cur = None
            continue
        if cur is None:
            continue
        combo = None; amt = None
        for c in cells:
            c2 = c.replace(" ", "")
            if combo is None and re.fullmatch(r"[1-6](?:[-=][1-6]){0,2}", c2):
                combo = c2
            m = re.fullmatch(r"[¥￥]([\d,]+)", c2)
            if amt is None and m:
                amt = int(m.group(1).replace(",", ""))
        if combo and amt:
            out.setdefault(cur, []).append({"combination": combo, "amount": amt, "label": None})
    tri = out.get("trifecta") or []
    if not tri or not re.fullmatch(r"[1-6]-[1-6]-[1-6]", tri[0]["combination"]) or len(set(tri[0]["combination"].split("-"))) != 3:
        return None
    ordered = {}
    for k in ("trifecta", "trio", "exacta", "quinella", "quinella_place", "win", "place"):
        if out.get(k):
            ordered[k] = out[k]
    return ordered


# v157(2026-10-01 藤田指摘「蒲郡8R すでに結果が出てるのに結果待ちに残り続ける」):
#   openapi(github.io)は配信の都合で結果の反映が遅れることがあり、その間は公式ページ頼みになっていた。
#   同じ openapi を raw.githubusercontent.com からも取る(1回で全レース分・45秒キャッシュ)。
#   どちらかに結果が載っていれば、すぐ精算する。
_OPENAPI_RAW = "https://raw.githubusercontent.com/boatraceopenapi/api/gh-pages/docs/v1/{y}/{hd}.json"
_raw_cache = {}


def fetch_openapi_raw(hd):
    now_ = time.time()
    ent = _raw_cache.get(hd)
    if ent and now_ - ent[0] < 45:
        return ent[1]
    data = _oapi_fresh(hd)   # v182: SHA指定（キャッシュを通らない）
    try:
        if data is not None:
            raise StopIteration
        r = requests.get(_OPENAPI_RAW.format(y=hd[:4], hd=hd) + "?t=%d" % int(now_), headers=UA, timeout=15)
        if r.status_code == 200:
            data = r.json()
    except StopIteration:
        pass
    except Exception as e:
        print("[openapi-raw]", type(e).__name__, flush=True)
    _raw_cache[hd] = (now_, data)
    for _k in sorted(_raw_cache, key=lambda k: _raw_cache[k][0])[:-1]:   # v286: 日付が変わっても前の日を持ち続けない
        _raw_cache.pop(_k, None)
    return data


def _find_race_any(data, jcd, rno):
    """v157: data が [github.io, raw] のリストなら、結果(3連単)が載っている方を優先して返す。"""
    if not isinstance(data, list):
        return find_race(data, jcd, rno) if data else None
    first = None
    for d in data:
        if not d:
            continue
        try:
            rc = find_race(d, jcd, rno)
        except Exception:
            rc = None
        if rc is None:
            continue
        if first is None:
            first = rc
        try:
            if _payouts(rc)[1] is not None:
                return rc
        except Exception:
            pass
    return first


def _race_with_result(rc, hd, jcd, rno):
    """openapi に結果が無ければ公式から払戻を補った rc を返す(無理なら元の rc)。"""
    try:
        if rc is not None and _payouts(rc)[1] is not None:
            return rc
    except Exception:
        pass
    pay = fetch_result_official(hd, jcd, rno)
    if not pay:
        return rc
    rc2 = dict(rc or {})
    rc2["result"] = {"payouts": pay, "_src": "official"}
    return rc2


def _win_pay(race, boat):
    """結果の単勝払戻(100円あたり)。取れなければ None。"""
    try:
        pays = ((race.get("result") or {}).get("payouts") or {}).get("win") or []
        for x in pays:
            if str(x.get("combination")) == str(boat):
                return float(x.get("amount") or 0)
        return 0.0 if pays else None
    except Exception:
        return None


# ==== v203(2026-10-30 藤田「1番が返金だったため不的中ではない」「2連単BOX・3連単BOXが的中してるのに不的中と出る」) ====
#   ① 返還艇（欠場・F・L など）を含む買い目は返金。今まで精算が返還を見ておらず、損として数えていた。
#      openapi の result.refunds（返還艇の番号）を見て、返還艇を含む点の金額を ret に足す（hit は 0 のまま・refund に金額を残す）。
#   ② 「結果待ち」「さっき結果が出た実弾」のカードは、表示用の文字（"2連単 BOX 456" など）と3連単の着順を
#      文字で比べていたため、BOX・2連単・単勝は当たっても「不的中」になっていた。買い目そのものと払戻で判定し直す。
def _refunded_boats(race):
    try:
        return set(int(x) for x in (((race or {}).get("result") or {}).get("refunds") or []))
    except Exception:
        return set()


def _combo_boats(combo):
    return [int(x) for x in re.findall(r"[1-6]", str(combo or ""))]


_RF_PAIRS = (("picks", "ret", "refund"), ("g0_picks", "g0_ret", "g0_refund"), ("skip_picks", "skip_ret", "skip_refund"),
             ("drop", "drop_ret", "drop_refund"), ("band_out", "band_ret", "band_refund"), ("multi", "multi_ret", "multi_refund"),
             ("picks_all", "ret8", "refund8"), ("ex", "ex_ret", "ex_refund"), ("tri", "tri_ret", "tri_refund"))


def _apply_refunds(obj, rf, depth=0):
    """精算済みの dict（picks と ret を持つもの）に、返還艇を含む点の金額を足す。入れ子もたどる。"""
    if not rf or depth > 4 or not isinstance(obj, dict):
        return
    for lk, rk, fk in _RF_PAIRS:
        lst = obj.get(lk)
        if (isinstance(lst, list) and lst and rk in obj
                and all(isinstance(p, dict) and p.get("combo") for p in lst)):
            amt = sum(_fnum(p.get("stake")) for p in lst if any(b in rf for b in _combo_boats(p.get("combo"))))
            if amt > 0:
                obj[rk] = int(_fnum(obj.get(rk)) + amt)
                obj[fk] = int(amt)
    for v in list(obj.values()):
        if isinstance(v, dict):
            _apply_refunds(v, rf, depth + 1)


_RES_KEY = {"3連単": "trifecta", "2連単": "exacta", "単勝": "win"}


def _raw_result(race, raw):
    """raw=[(券種, 組, 金額)] を race の払戻と返還で精算 → (的中額, 返還額, 的中したか)。結果が無ければ None。"""
    res = (race or {}).get("result") or {}
    po = res.get("payouts") or {}
    if not po.get("trifecta"):
        return None
    rf = _refunded_boats(race)
    ret = 0.0; refund = 0.0; hit = False
    for typ, combo, stake in raw:
        stake = _fnum(stake)
        if rf and any(b in rf for b in _combo_boats(combo)):
            refund += stake
            continue
        for e in po.get(_RES_KEY.get(typ, "trifecta")) or []:
            if str(e.get("combination")) == str(combo) and e.get("amount") is not None:
                hit = True; ret += stake * float(e["amount"]) / 100.0
    return int(ret), int(refund), hit



# ==== v128(2026-09-23 藤田指示「各号艇に級・全国勝率・全国2連率を全部の案にのせて・見やすく」) ====
#   E/F/G/I案・波乱の目の「展示タイム（1〜6号艇）」セルを、1艇1行の小さな表に作り直す。
#   列: 艇(公式の艇色) / 級 / 全国勝率 / 全国2連率 / 展示タイム(順位)。最速=緑太字・最遅=赤。
#   強調する艇(E案の展示最速・I案の買う艇)は行ごと色付き。展示前でも級・勝率・2連率は出す。
_BOAT_BG = {1: ("#ffffff", "#222", "#b7bec6"), 2: ("#222222", "#fff", "#222"), 3: ("#e23b3b", "#fff", "#e23b3b"),
            4: ("#2f6fd6", "#fff", "#2f6fd6"), 5: ("#f2d21b", "#222", "#d9bb12"), 6: ("#2e9e4f", "#fff", "#2e9e4f")}
_CLS_STYLE = {"A1": "background:#b23b3b;color:#fff", "A2": "background:#e8a33d;color:#fff",
              "B1": "background:#e8ecf1;color:#2c3742", "B2": "background:#f4f6f8;color:#8a97a5"}


_SEX_CACHE = {"t": 0.0, "d": None}
_SEX_SHOW = True   # v247: 6艇の表・/power に性別を出す（False で消える）
_SEX_WOMEN_TITLE = re.compile(r"女子|レディース|ヴィーナス|ビーナス|クイーン|オールレディ|ガールズ")
_SEX_MIXED_TITLE = re.compile(r"男女|/|／|ＶＳ|VS|vs|対抗|ほぼ|ルーキー|混合")


def _sex_women_race(rc):
    """v247: 女子だけのレースか（tools/racer_sex.py と同じ決まり）。"""
    try:
        t = str(rc.get("title") or ""); s = str(rc.get("subtitle") or "")
    except Exception:
        return False
    if _SEX_MIXED_TITLE.search(t) or ("男子" in t and "女子" in t):
        return "女子" in s
    return bool(_SEX_WOMEN_TITLE.search(t)) or "女子" in s


def _racer_sex_map():
    """v247: data/racer_sex.json の {登番: 名前}（女子）。GitHub の最新→無ければデプロイ時のファイル。6時間キャッシュ。"""
    now_ = time.time()
    if _SEX_CACHE["d"] is not None and now_ - _SEX_CACHE["t"] < 6 * 3600:
        return _SEX_CACHE["d"]
    d = None
    try:
        d = _gh_json("racer_sex.json")
    except Exception:
        d = None
    if not d:
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "racer_sex.json"), encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            d = None
    w = {str(k): v for k, v in ((d or {}).get("women") or {}).items()}
    if d:
        _SEX_CACHE.update(t=now_, d=w)
    else:
        _SEX_CACHE["t"] = now_ - 6 * 3600 + 600
        _SEX_CACHE["d"] = _SEX_CACHE["d"] or {}
    return _SEX_CACHE["d"] if _SEX_CACHE["d"] is not None else w


def _racer_sex(toban, women_race=False):
    """v247: "女" / "男" / ""（名簿が取れないとき）。"""
    if women_race:
        return "女"
    m = _racer_sex_map()
    if not m:
        return ""
    return "女" if str(toban or "") in m else "男"


def _sex_badge(sx):
    """v247: 女＝ピンクの札、男＝薄い灰色の字。"""
    if sx == "女":
        return ('<span style="display:inline-block;min-width:16px;border-radius:4px;padding:0 3px;font-size:10px;'
                'font-weight:800;text-align:center;background:#e0457b;color:#fff">女</span>')
    if sx == "男":
        return '<span style="font-size:10px;color:#8a97a5">男</span>'
    return '<span style="font-size:10px;color:#8a97a5">—</span>'


def _boat_info(rc):
    """出走表から {枠: {"cls","nat","n2"}}。取れなければ {}。"""
    out = {}
    if rc is None:
        return out
    try:
        ents = []
        _collect_with_key(rc, "national_win_rate", ents)
        _wr = _sex_women_race(rc) if _SEX_SHOW else False   # v247
        for e in ents:
            n = int(e.get("entry_number") or 0)
            if 1 <= n <= 6:
                out[n] = {"cls": e.get("rank_number_source") or "", "nat": e.get("national_win_rate"),
                          "n2": e.get("national_top_2_percent"),
                          "n3": e.get("national_top_3_percent"), "loc2": e.get("local_top_2_percent"),   # v247
                          "loc3": e.get("local_top_3_percent"),
                          "sex": _racer_sex(e.get("number"), _wr) if _SEX_SHOW else "",
                          "loc": e.get("local_win_rate"), "motor": e.get("motor_top_2_percent"),   # v191: 能力指数用
                          "st": e.get("average_start_timing"), "toban": e.get("number"),   # v202: 登番
                          "avgst": e.get("average_start_timing")}   # v227: 表示用の全国平均ST（展示STで上書きしない）
        prevs = []                                       # v191: 展示STがあれば平均STの代わりに使う(predict_powerと同じ)
        _collect_with_key(rc, "exhibition_time", prevs)
        for p in prevs:
            n = int(p.get("entry_number") or 0)
            if n in out and p.get("start_timing") is not None:
                out[n]["st"] = p.get("start_timing")
            if n in out and p.get("course_number"):
                out[n]["course"] = p.get("course_number")   # v192
            if n in out and p.get("exhibition_time"):
                out[n]["ex"] = p.get("exhibition_time")   # v202
    except Exception:
        return {}
    try:   # v202: 新モデル（今節成績・コース別成績入り）の能力指数と1着確率
        if _PW2_SHOW and len(out) == 6:
            _hd2, _j2, _r2 = _rc_key(rc)
            if _hd2:
                bb = [{"frame": f, "course": int(out[f].get("course") or f), "cls": out[f].get("cls") or "B1",
                       "nat": out[f].get("nat"), "loc": out[f].get("loc"), "motor": out[f].get("motor"),
                       "st": out[f].get("st"), "ex": out[f].get("ex"), "toban": out[f].get("toban")} for f in range(1, 7)]
                m2 = predict_power2(bb, _hd2, _j2, _r2, detail=True)
                if m2:
                    for f in range(1, 7):
                        out[f].update(m2[f])
                    if _JB_SHOW:   # v240: 実践データの着順確率
                        _wd, _wv = _jb_rc(rc)
                        _jb, _jbP = _jb_probs({f: m2[f]["zl"] for f in range(1, 7)},
                                              {f: m2[f].get("c_course") or f for f in range(1, 7)}, _wd, _wv)
                        if _jb:
                            for f in range(1, 7):
                                out[f]["jb"] = _jb[f]
                            out[1]["_jbP"] = _jbP; out[1]["_key"] = (str(_hd2), int(_j2), int(_r2))   # v243
    except Exception as _e2:
        print("[v202 boat_info]", _e2, flush=True)
    return out


# ============ v227(2026-11-16 藤田「平均STの表示も入れたい」) ============
# 6艇の表に「平均ST」（出走表の全国平均ST・6艇で一番速い値を緑の太字）を展示の右に追加。
# 棒の下の注記に「今日のコースでの平均ST」も並べる（コース別成績にSTがあるときだけ）。表示だけで、計算・判定・台帳は変えない。
_BOAT6_ALL = True   # v177: 全カード・①の行・A案候補に6艇の表を出す（False で従来の展示1行に戻る）


def _boat6_table(ex, info=None, hl=None, color=None):
    """6艇の小さな表。ex={枠:展示タイム}、info=_boat_info(rc)。"""
    info = info or {}
    try:
        hl = int(hl) if hl not in (None, "") else None
    except (TypeError, ValueError):
        hl = None
    ex = {int(k): float(v) for k, v in (ex or {}).items() if v not in (None, "") and _fnum(v) > 0}
    have_ex = len(ex) >= 4
    best = min(ex.values()) if have_ex else None
    worst = max(ex.values()) if have_ex else None
    nat_best = max((_fnum(i.get("nat")) for i in info.values()), default=0)
    _sts = [_fnum(i.get("avgst")) for i in info.values() if _fnum(i.get("avgst")) > 0]   # v227: 平均ST（小さいほど速い）
    st_best = min(_sts) if _sts else None
    hc = color or "#1c7a38"
    th = 'style="padding:1px 5px;font-size:10px;color:#8a97a5;font-weight:600;text-align:%s"'
    # v247: 全国・当地の勝率／2連率／3連率（各列で一番高い値を太字）と性別。見出しは2段（全国・当地をまとめる）。
    _rk = ("nat", "n2", "n3", "loc", "loc2", "loc3")
    _rbest = {k: max((_fnum(i.get(k)) for i in info.values()), default=0) for k in _rk}
    # v248(藤田「なんかみやすくないな」): 列を横に12本並べるのをやめ、成績を1つの欄に2段（上＝全国・下＝当地）でまとめる。
    #   性別は「女」だけ艇番の右にピンクの札（男は何も出さない）。当地勝率が全国より0.5以上高い＝緑、0.5以上低い＝赤。
    _barh = ((('<th %s>％＝1着の確率（実践データ・枠込み）<span style="font-weight:400">／棒＝能力指数 (平均50・枠は見ない)</span></th>' % (th % "left"))
              if (_JB_SHOW and info and all((info.get(f) or {}).get("jb") for f in range(1, 7))) else
              ('<th %s>能力指数<span style="font-weight:400"> (平均50・枠は見ない)／1着確率(枠込み)%s</span></th>' % (th % "left", "／棒の下＝今節の平均着順（小さいほど好調）・今日のコースでの1着回数（v202）" if _PW2_SHOW else "")))
             if _ABIL_BAR else "")
    h = ('<table class="b6" style="border-collapse:collapse;margin:0;width:auto;font-size:12px;line-height:1.35">'
         '<tr><th %s>艇</th><th %s>級</th><th %s><span style="display:inline-block;width:20px"></span>'
         '<span style="display:inline-block;width:30px;text-align:right">勝率</span>'
         '<span style="display:inline-block;width:46px;text-align:right">2連率</span>'
         '<span style="display:inline-block;width:46px;text-align:right">3連率</span></th>'
         '<th %s>展示</th><th %s>平均ST</th>%s</tr>'
         % (th % "center", th % "center", th % "left", th % "right", th % "right", _barh))
    # v191: 能力指数の横棒(自モデル・コース抜き)。級・全国/当地勝率・モーター2連率・ST・展示から。
    abil = {}
    if _ABIL_BAR and info:
        for f in range(1, 7):
            it = info.get(f) or {}
            try:
                abil[f] = _ability_index({"cls": it.get("cls"), "nat": it.get("nat"), "loc": it.get("loc"),
                                          "motor": it.get("motor"), "st": it.get("st"), "ex": ex.get(f)})
            except Exception:
                pass
    if _PW2_SHOW and info and all("abil2" in (info.get(f) or {}) for f in range(1, 7)):   # v202: 新モデルの棒
        abil = {f: info[f]["abil2"] for f in range(1, 7)}
    abil_top = max(abil.values()) if abil else None
    p1s = {}   # v192: コース込みの1着確率(いつもの総合力)。棒は枠を見ないので、当たりやすさはこちらで見る
    if _ABIL_BAR and len(info) == 6:
        try:
            bb = [{"frame": f, "course": int((info.get(f) or {}).get("course") or f), "cls": (info.get(f) or {}).get("cls") or "B1",
                   "nat": (info.get(f) or {}).get("nat"), "loc": (info.get(f) or {}).get("loc"),
                   "motor": (info.get(f) or {}).get("motor"), "st": (info.get(f) or {}).get("st"), "ex": ex.get(f)}
                  for f in range(1, 7)]
            p1s = predict_power(bb)
        except Exception:
            p1s = {}
    for f in range(1, 7):
        bg, fg, bd = _BOAT_BG[f]
        it = info.get(f) or {}
        cls = str(it.get("cls") or "")
        nat = _fnum(it.get("nat")); n2 = _fnum(it.get("n2"))
        row_bg = "background:%s18;box-shadow:inset 3px 0 0 %s;" % (hc, hc) if f == hl else ""
        chip = ('<span style="display:inline-block;width:18px;height:18px;line-height:18px;border-radius:4px;'
                'text-align:center;font-weight:800;font-size:11px;background:%s;color:%s;border:1px solid %s">%d</span>'
                % (bg, fg, bd, f))
        cls_s = ('<span style="display:inline-block;min-width:22px;border-radius:4px;padding:0 3px;font-size:10px;'
                 'font-weight:700;text-align:center;%s">%s</span>' % (_CLS_STYLE.get(cls, "color:#8a97a5"), cls or "—"))
        def _rnum(k, fmt, w):   # v248: 列で一番高い値は太字・無ければ「—」。幅をそろえて縦に並ぶように
            x = _fnum(it.get(k))
            t = ('<span style="color:#8a97a5">—</span>' if not x else
                 (("<b>" + fmt + "</b>") % x if x >= _rbest[k] - 1e-9 else fmt % x))
            return '<span style="display:inline-block;width:%dpx;text-align:right">%s</span>' % (w, t)
        _gn, _gl = _fnum(it.get("nat")), _fnum(it.get("loc"))
        _lc = ("color:#1c7a38" if (_gl and _gn and _gl >= _gn + 0.5) else
               ("color:#b23b3b" if (_gl and _gn and _gl <= _gn - 0.5) else "color:#5c6b7a"))
        rates_s = ('<td style="padding:1px 5px;text-align:left;white-space:nowrap;border-top:1px solid #eef1f4;'
                   'font-variant-numeric:tabular-nums;line-height:1.25">'
                   '<div><span style="font-size:9px;color:#8a97a5;display:inline-block;width:20px">全国</span>%s%s%s</div>'
                   '<div style="font-size:11px;color:#5c6b7a"><span style="font-size:9px;color:#8a97a5;display:inline-block;width:20px">当地</span>'
                   '<span style="%s">%s</span>%s%s</div></td>'
                   % (_rnum("nat", "%.2f", 30), _rnum("n2", "%.1f%%", 46), _rnum("n3", "%.1f%%", 46),
                      _lc + (";font-weight:700" if _lc != "color:#5c6b7a" else ""), _rnum("loc", "%.2f", 30),
                      _rnum("loc2", "%.1f%%", 46), _rnum("loc3", "%.1f%%", 46)))
        if _SEX_SHOW and it.get("sex") == "女":
            chip += ' ' + _sex_badge("女")
        v = ex.get(f)
        if v is None:
            ex_s = '<span style="color:#8a97a5">%s</span>' % ("—" if have_ex else "待ち")
        else:
            rk = 1 + sum(1 for g, w in ex.items() if g != f and w < v)
            if have_ex and v <= best + 1e-9:
                st = "color:#1c7a38;font-weight:800"
            elif have_ex and v >= worst - 1e-9:
                st = "color:#b23b3b;font-weight:700"
            else:
                st = "color:#2c3742"
            ex_s = '<span style="%s">%.2f</span><span style="font-size:10px;color:#8a97a5"> %d位</span>' % (st, v, rk)
        td = 'style="padding:1px 5px;text-align:%s;white-space:nowrap;border-top:1px solid #eef1f4"'
        bar_s = ""
        _jbok = _JB_SHOW and info and all((info.get(g) or {}).get("jb") for g in range(1, 7))   # v240
        if _ABIL_BAR and info and _jbok:
            _jtop = max(range(1, 7), key=lambda g: info[g]["jb"][0])   # v242: 元の棒＋実践データの1着%
            bar_s = '<td %s>%s%s</td>' % (td % "left", _abil_bar(abil.get(f), abil_top, p1=it["jb"][0], p1_top=(f == _jtop)),
                                          _pw2_note(it) if _PW2_SHOW else "")
        elif _ABIL_BAR and info:
            _p1f = it.get("p2") if (_PW2_SHOW and it.get("p2") is not None) else p1s.get(f)   # v202
            bar_s = '<td %s>%s%s</td>' % (td % "left", _abil_bar(abil.get(f), abil_top, p1=_p1f), _pw2_note(it) if _PW2_SHOW else "")
        _ast = _fnum(it.get("avgst"))   # v227
        if _ast > 0:
            ast_s = ('<b style="color:#1c7a38">%.2f</b>' % _ast) if (st_best is not None and _ast <= st_best + 1e-9) else ("%.2f" % _ast)
        else:
            ast_s = '<span style="color:#8a97a5">—</span>'
        h += ('<tr style="%s"><td %s>%s</td><td %s>%s</td>%s<td %s>%s</td><td %s>%s</td>%s</tr>'
              % (row_bg, td % "left", chip, td % "center", cls_s, rates_s,
                 td % "right", ex_s, td % "right", ast_s, bar_s))
    return h + "</table>" + _ex1x_line(info)   # v243


_ABIL_BAR = True   # v191: 6艇の表に能力指数の横棒を出す（False で消える）


# ============ v243(2026-11-30 藤田「１−２　１−３　１−４の２連単のオッズが高い時は表記してほしい」) ============
#   6艇の表の下に、締切前の最新の2連単 1-2・1-3・1-4 のオッズを出し、「実践データの確率から見た適正オッズ」の1.2倍以上なら 🔺高め。
#   適正オッズ＝1÷(1着1号艇・2着その艇の確率)。確率は v240 の着順モデル（3連単120通りを3着で合計）。
#   検証（9/23〜11/29・5分前の2連単・公式払戻・21,485点）: 全部買うと 1-2 80.3%／1-3 79.9%／1-4 85.9%。
#     高め（確率×オッズ≥1.2）だけだと 1-2 83.1%（1,719点）／1-3 89.7%（1,490点）／1-4 93.7%（2,038点）。前半・後半とも向きは同じ。
#   ⚠ 100%には届かない＝「割高に売れている」の目印で、買えば儲かる目印ではない。表示だけ（判定・買い目・台帳は変えない）。
_EX1X_SHOW = True
_EX1X_EV = 1.2


def _ex1x_line(info):
    """v243: 2連単 1-2・1-3・1-4 の最新オッズ（締切前）と 🔺高め。オッズが無ければ空。"""
    try:
        if not (_EX1X_SHOW and info and info.get(1) and info[1].get("_key") and info[1].get("_jbP")):
            return ""
        k = info[1]["_key"]; P = info[1]["_jbP"]
        rec = _EX_LAST.get(k)
        if not rec or not rec.get("ex"):
            return ""
        parts = []
        for x in (2, 3, 4):
            o = _fnum(rec["ex"].get("1-%d" % x))
            p = sum(v for c, v in P.items() if c.startswith("1-%d-" % x))
            if not o or o <= 1 or p <= 0:
                continue
            fair = 1.0 / p; hi = (p * o >= _EX1X_EV)
            parts.append(('<span style="white-space:nowrap;%s">1-%d <b>%.1f倍</b>%s'
                          '<span style="font-size:10px;color:#8a97a5">（適正%.1f倍）</span></span>') % (
                "background:#fde8e8;border-radius:4px;padding:1px 5px;color:#b23b3b" if hi else "",
                x, o, ' <b>&#128314;高め</b>' if hi else "", fair))
        if not parts:
            return ""
        return ('<div style="font-size:12px;margin-top:4px">2連単（締切%s分前 %s）　%s'
                '<div style="font-size:10px;color:#8a97a5">&#128314;高め＝実践データの確率から見て1.2倍以上ついている。'
                '9/23〜11/29で高めだけ買うと回収83〜94%%（全部買うと80〜86%%）＝100%%未満の目安です。</div></div>') % (
            ("%.0f" % rec["mins"]) if rec.get("mins") is not None else "—", rec.get("ts") or "", "　".join(parts))
    except Exception as _e:
        print("[v243 ex1x]", _e, flush=True)
        return ""


def _abil_bar(v, top=None, w=260, p1=None, p1_top=None):
    """能力指数の横棒。v195(藤田「ぎゅっとしすぎて見にくい。もっと横に伸ばして」):
    幅120px→260px(スマホでは画面幅の48%まで)、目盛り35〜65(5刻みの薄い線)、高さ16px。
    1レース内の差(梅吉並み・平均6.5)が約55pxになり、梅吉の画面と同じくらいの見え方。茶色の線＝平均50。"""
    if v is None:
        return '<span style="color:#8a97a5">—</span>'
    lo, hi = _ABIL_LO, _ABIL_HI
    pc = lambda x: max(0.0, min(1.0, (x - lo) / (hi - lo))) * 100
    is_top = top is not None and v >= top - 1e-9
    grid = "".join('<span style="position:absolute;left:%.1f%%;top:0;bottom:0;width:1px;background:#dde2e8"></span>' % pc(g)
                   for g in range(int(lo) + 5, int(hi), 5) if g != 50)
    if p1_top is not None and p1 is not None:   # v242: スマホで切れないよう、実践データの1着%は棒の左に出す
        return ('<span class="abw" style="display:inline-flex;align-items:center;gap:6px">'
                '<span style="font-size:13px;min-width:34px;text-align:right;white-space:nowrap;%s">%.0f%%</span>'
                '<span class="abb" style="position:relative;display:inline-block;width:%dpx;max-width:48vw;height:16px;background:#f3f5f8;border-radius:3px">'
                '%s<span style="position:absolute;left:0;top:2px;height:12px;width:%.1f%%;border-radius:0 3px 3px 0;background:%s;"></span>'
                '<span style="position:absolute;left:%.1f%%;top:-2px;bottom:-2px;width:2px;margin-left:-1px;background:#9a5b2e"></span></span>'
                '<span style="font-size:12px;min-width:30px;%s">%.1f</span></span>') % (
            "font-weight:800;color:#e8820c" if p1_top else "color:#5c6b7a", p1 * 100,
            w, grid, pc(v), "#e8820c" if is_top else "#3a7bd5", pc(50),
            "font-weight:800;color:#1b1f24" if is_top else "color:#5c6b7a", v)
    return ('<span class="abw" style="display:inline-flex;align-items:center;gap:6px">'
            '<span class="abb" style="position:relative;display:inline-block;width:%dpx;max-width:48vw;height:16px;background:#f3f5f8;border-radius:3px">'
            '%s<span style="position:absolute;left:0;top:2px;height:12px;width:%.1f%%;border-radius:0 3px 3px 0;'
            'background:%s;"></span>'
            '<span style="position:absolute;left:%.1f%%;top:-2px;bottom:-2px;width:2px;margin-left:-1px;background:#9a5b2e"></span></span>'
            '<span style="font-size:12px;min-width:30px;%s">%.1f</span>%s</span>') % (
        w, grid, pc(v), "#e8820c" if is_top else "#3a7bd5", pc(50),
        "font-weight:800;color:#1b1f24" if is_top else "color:#5c6b7a", v,
        (('<span style="font-size:12px;white-space:nowrap;%s">%.0f%%</span>' % ("font-weight:800;color:#e8820c" if p1_top else "color:#5c6b7a", p1 * 100))
         if p1_top is not None else
         ('<span style="font-size:10px;color:#8a97a5">1着%.0f%%</span>' % (p1 * 100)) if p1 is not None else ""))   # v242


_ABIL_LO, _ABIL_HI = 35.0, 65.0   # v195: /final の表の棒の目盛り


# ============ v202(2026-10-29 藤田「節成績とコース別成績をモデルと棒グラフに入れる…これは進めて」) ============
#   新モデル(predict_power2): いまの材料（枠・級・全国/当地勝率・モーター2連率・ST・展示）に
#     コース別成績（そのコースの1着率・3着内率・平均ST）と今節成績（同じ場の直近6日の平均着順・平均ST）を足した条件付きロジット。
#   学習 2026/4/1〜10/28（公式 openapi 3.0万R）。検証（4/1〜9/20で学習→9/21〜10/28 5,700R）:
#     対数尤度 -1.2066 → -1.1883、上位3艇に1着 87.4% → 88.3%、1位の的中 56.5% → 56.4%（ほぼ同じ）。較正もほぼ一致。
#   使い道: 6艇の表の棒(能力指数)と「1着xx%」を新モデルにする＋台帳 uv_json に pw2 として記録（後で各案に使えるか検証する）。
#   各案の判定・買い目・精算・通知は predict_power のまま（変えない）。_PW2_SHOW=False で v201 の表示に戻る。
#   コース別成績は data/course_stats.json（tools/course_stats.py が毎晩足す）。今節は openapi の過去6日＋当日の結果から。
#   [[boat-race-v202-model2]]
_PW2_SHOW = True
_M2_MU = [0.5458, 5.24041, 4.75585, 32.02706, 0.08666, 6.81912, 0.16877, 0.50277, 0.16278, 3.49258, 0.16092]
_M2_SD = [0.3082, 1.34148, 2.06861, 12.00711, 0.10586, 0.11185, 0.19577, 0.16566, 0.02228, 0.67874, 0.02562]
_M2_BC = {2: -0.53387, 3: -0.58034, 4: -0.77192, 5: -1.19417, 6: -1.94687}   # コース（1コースが0）
_M2_B = [0.09605, 0.45821, 0.04296, 0.1127, -0.04482, -0.45195, 0.3704, -0.0335, -0.11189, -0.19369, -0.05247]
_M2_PW = {1: 0.553, 2: 0.1343, 3: 0.1295, 4: 0.103, 5: 0.0613, 6: 0.019}   # コース別1着率（コース別成績の事前値）
_M2_K, _M2_MUS = 2.6557, 0.08495   # 能力指数=50+K×(枠以外の点数−平均)。1レース内の散らばり≈2.2（v192と同じ見え方）
_CS_CACHE = {"t": 0.0, "d": None}
# ファン手帳（data/fan_course.json・Actions の course-stats を fan=fan2510 で手動実行すると作られる）を足すか。
#   取り込んだ後に、足した版で検証してから True にする（学習は openapi の集計だけで行ったため）。
_CS_USE_FAN = False
_SETSU_DAY = {}   # 過去日の {jcd: {登番: [(R, 着, ST)]}}（過去日は変わらないので取れたら保持）


def _rc_key(rc):
    """openapi のレース dict から (YYYYMMDD, jcd, rno)。取れなければ (None, None, None)。"""
    try:
        hd = str(rc.get("date") or "").replace("-", "")[:8]
        return (hd if len(hd) == 8 else None), int(rc.get("stadium_number")), int(rc.get("race_number"))
    except Exception:
        return None, None, None


def _course_stats():
    """v202: data/course_stats.json（GitHub の最新→無ければデプロイ時のファイル）。6時間キャッシュ。"""
    now_ = time.time()
    if _CS_CACHE["d"] is not None and now_ - _CS_CACHE["t"] < 6 * 3600:
        return _CS_CACHE["d"]
    d = None
    try:
        d = _gh_json("course_stats.json")
    except Exception:
        d = None
    if not d:
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "course_stats.json"), encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            d = None
    if d and _CS_USE_FAN:   # v202: ファン手帳（openapi の集計より前の期間だけ）を足す
        try:
            fan = _gh_json("fan_course.json") or {}
            if fan.get("stats") and str(fan.get("to") or "99999999") < str(d.get("start") or "0"):
                st = {k: {c: list(v) for c, v in cs.items()} for k, cs in (d.get("stats") or {}).items()}
                for tb, cs in fan["stats"].items():
                    for c, v in cs.items():
                        cur = st.setdefault(tb, {}).setdefault(c, [0, 0, 0, 0.0, 0])
                        for i in range(5):
                            cur[i] += v[i]
                d = dict(d, stats=st, fan=fan.get("file"))
        except Exception as _fe:
            print("[v202 fan]", _fe, flush=True)
    if d:
        _CS_CACHE.update(t=now_, d=d)
    else:
        _CS_CACHE["t"] = now_ - 6 * 3600 + 600   # 取れなければ10分後に取り直す
    return (d or {}) if d is not None else (_CS_CACHE["d"] or {})


def _setsu_parse(data, jcd=None, before=None):
    """openapi 1日分 → {jcd: {登番: [(R, 着, ST)]}}。jcd/before を渡すとその場の before R より前だけ。"""
    out = {}
    progs = (data or {}).get("programs", data) if isinstance(data, dict) else None
    st = (progs or {}).get("stadiums") if isinstance(progs, dict) else None
    for key, sv in (st.items() if isinstance(st, dict) else []):
        try:
            j = int(key)
        except (TypeError, ValueError):
            continue
        if jcd is not None and j != int(jcd):
            continue
        for rk, r in ((sv or {}).get("races") or {}).items():
            try:
                rn = int(rk)
            except (TypeError, ValueError):
                continue
            if before is not None and rn >= int(before):
                continue
            res = ((r or {}).get("result") or {}).get("racers") or {}
            rc = (r or {}).get("racers") or {}
            if len(res) != 6:
                continue
            for i in range(1, 7):
                x = res.get(str(i)) or {}
                tb = (rc.get(str(i)) or {}).get("number") or x.get("number")
                if not tb:
                    continue
                pl = x.get("place_number")
                t = x.get("start_timing")
                out.setdefault(j, {}).setdefault(str(tb), []).append(
                    (rn, pl if isinstance(pl, int) else None, float(t) if isinstance(t, (int, float)) else None))
    return out


def _setsu(hd, jcd, rno):
    """v202: 今節成績＝同じ場の直近6日＋当日のこのRより前の結果。{登番: [(着, ST)]}。"""
    out = {}
    try:
        d0 = dt.datetime.strptime(hd, "%Y%m%d").date()
    except Exception:
        return out
    for k in range(6, 0, -1):
        d = (d0 - dt.timedelta(days=k)).strftime("%Y%m%d")
        ent = _SETSU_DAY.get(d)
        if ent is None or (ent[0] is None and time.time() - ent[1] > 600):
            try:
                ent = (_setsu_parse(fetch_openapi(d)), time.time())
                _cache.pop(d, None)   # v286: 要る所だけ _SETSU_DAY に残し、過去日の元データ（1日10MB超）は手放す
            except Exception:
                ent = (None, time.time())
            _SETSU_DAY[d] = ent
            for old in sorted(_SETSU_DAY)[:-10]:
                _SETSU_DAY.pop(old, None)
        for tb, L in ((ent[0] or {}).get(int(jcd)) or {}).items():
            out.setdefault(tb, []).extend((pl, t) for _, pl, t in L)
    try:
        today = _setsu_parse(fetch_openapi(hd), jcd=jcd, before=rno)
    except Exception:
        today = {}
    for tb, L in (today.get(int(jcd)) or {}).items():
        out.setdefault(tb, []).extend((pl, t) for _, pl, t in sorted(L))
    return out


def predict_power2(boats, hd, jcd, rno, detail=False):
    """v202: 新モデルの P(1着)。detail=True なら {枠: {p2, abil2, k_pl, k_n, c_win, c_n}}。失敗したら None。"""
    try:
        cs = (_course_stats() or {}).get("stats") or {}
        se = _setsu(hd, jcd, rno)
    except Exception:
        cs, se = {}, {}
    rows = {}
    for b in boats:
        f = int(b["frame"]); c = int(b.get("course") or f)
        tb = str(b.get("toban") or "")
        n, w, t3, ss, sn = (cs.get(tb) or {}).get(str(c)) or [0, 0, 0, 0.0, 0]
        L = se.get(tb) or []
        pls = [x for x, _ in L if x]
        sts = [t for _, t in L if t is not None]
        raw = [_CLASS.get(b.get("cls"), 0.33), _num(b.get("nat"), np.nan), _num(b.get("loc"), np.nan),
               _num(b.get("motor"), np.nan), _num(b.get("st"), np.nan), _num(b.get("ex"), np.nan),
               (w + 10 * _M2_PW.get(c, 1 / 6.0)) / (n + 10), (t3 + 5.0) / (n + 10), (ss + 0.8) / (sn + 5),
               (sum(pls) + 7.0) / (len(pls) + 2), (sum(sts) + 0.32) / (len(sts) + 2)]
        if not tb:   # 登番が無ければコース別・今節は平均扱い
            raw[6:] = [np.nan] * 5
        z = 0.0; zl = []
        for k, v in enumerate(raw):
            zz = (v - _M2_MU[k]) / _M2_SD[k]
            if not np.isnan(zz):
                z += _M2_B[k] * zz
            zl.append(0.0 if np.isnan(zz) else float(zz))   # v240: 実践データの棒用
        rows[f] = dict(z=z, c=c, zl=zl, k_pl=(sum(pls) / len(pls)) if pls else None, k_n=len(pls),
                       c_win=(w / n) if n else None, c_n=n, c_st=(ss / sn) if sn else None)
    if len(rows) != 6:
        return None
    sc = {f: v["z"] + _M2_BC.get(v["c"], 0.0) for f, v in rows.items()}
    mx = max(sc.values()); ex_ = {f: np.exp(v - mx) for f, v in sc.items()}; tot = sum(ex_.values())
    p = {f: float(ex_[f] / tot) for f in sc}
    if not detail:
        return p
    return {f: {"p2": p[f], "abil2": 50.0 + _M2_K * (rows[f]["z"] - _M2_MUS), "k_pl": rows[f]["k_pl"], "k_n": rows[f]["k_n"],
                "c_win": rows[f]["c_win"], "c_n": rows[f]["c_n"], "c_course": rows[f]["c"],
                "c_st": rows[f]["c_st"], "zl": rows[f]["zl"]} for f in p}   # v227: そのコースでの平均ST / v240: zl


# ============ v240(2026-11-30 藤田「この棒グラフみて買うとほとんど外れるから　実践データーを元にした棒グラフにして」) ============
#   棒を「能力指数（枠を見ない）」から「実践データの着順確率（1着・2着まで・3着まで・枠込み）」に変える。
#   モデル: 実際のレース結果（openapi 4/1〜8/31 の1〜3着）で学習した着順モデル（Plackett-Luce・段ごとの温度とコース補正）。
#     材料＝pw2 と同じ11項目（級・全国/当地勝率・モーター・ST・展示・コース別1着率/3着内率/平均ST・今節の平均着順/平均ST）
#     ＋進入コース＋1コース×(勝率・モーター・ST・展示・コース1着率・今節・風・波)＋2コース×(ST・展示)。
#   検証（学習に使っていない 9/1〜11/29 の13,624R）:
#     棒1位の艇が1着  今の棒 52.5% → 新 57.2%（pw2の1着% 54.6%・5分前の単勝1番人気 53.9%）
#     棒の1位-2位の2連単 19.1% → 23.4%／2連複 27.8% → 32.5%／棒の1-2-3位の3連単 7.08% → 9.60%／3連複 22.2% → 25.1%
#     確率の当たり方: 予測55%→実際56%、予測75%→実際74%、予測85%→実際80%（1着）。2着まで・3着までも±2pt。
#   ⚠ 当たりやすさの目安で、儲かる目印ではない（一番ありそうな3連単1点を全部買うと的中10.0%・回収79.4%）。
#   表示だけ。判定・買い目・台帳・精算・通知は変えない。_JB_SHOW=False で v239 の棒に戻る。
_JB_SHOW = True
_JB_W = [0.0940, 0.5760, 0.0563, 0.1088, -0.0335, -0.3955, -0.0040, 0.0343, -0.0651, -0.2139, -0.0410, -0.8980, -0.9292, -1.1651, -1.6365, -2.4614, -0.1383, -0.0094, -0.0336, 0.0629, 0.2565, -0.0149, 0.0215, -0.1621, -0.0167, 0.0483]
_JB_A = (0.7923, 0.7177)
_JB_B2 = [0.6849, 0.5272, 0.4397, 0.5303, 0.6280]
_JB_B3 = [0.9208, 0.8947, 0.9614, 1.1165, 1.4622]


def _jb_probs(zl, crs, wind=0.0, wave=0.0):
    """v240: 実践データの着順確率。zl={枠: pw2の11項目のz}, crs={枠: 進入コース}。
    {枠: (1着, 2着まで, 3着まで)} と 3連単120通りの確率 {"a-b-c": p} を返す。失敗は (None, None)。"""
    try:
        w = np.array(_JB_W); X = []
        for f in range(1, 7):
            z = list(zl[f]); c = int(crs.get(f) or f)
            oh = [1.0 if c == k else 0.0 for k in range(2, 7)]
            c1 = 1.0 if c == 1 else 0.0; c2 = 1.0 if c == 2 else 0.0
            X.append(z + oh + [c1 * z[i] for i in (1, 3, 4, 5, 6, 9)]
                     + [c1 * _fnum(wind) / 5.0, c1 * _fnum(wave) / 5.0, c2 * z[4], c2 * z[5]])
        X = np.array(X); u = X @ w
        O = X[:, 11:16]
        us = [u, _JB_A[0] * u + O @ np.array(_JB_B2), _JB_A[1] * u + O @ np.array(_JB_B3)]
        e = [np.exp(x - x.max()) for x in us]
        m = np.zeros((3, 6)); P = {}
        for a in range(6):
            pa = e[0][a] / e[0].sum()
            for b in range(6):
                if b == a:
                    continue
                pb = e[1][b] / (e[1].sum() - e[1][a])
                for c in range(6):
                    if c in (a, b):
                        continue
                    p = pa * pb * e[2][c] / (e[2].sum() - e[2][a] - e[2][b])
                    P["%d-%d-%d" % (a + 1, b + 1, c + 1)] = float(p)
                    m[0, a] += p; m[1, b] += p; m[2, c] += p
        return {f: (float(m[0, f - 1]), float(m[0, f - 1] + m[1, f - 1]), float(m[:, f - 1].sum())) for f in range(1, 7)}, P
    except Exception as _e:
        print("[v240 jb]", _e, flush=True)
        return None, None


def _jb_bar(t, top=False, w=130, rank=None, scale=None):
    """v241(藤田「すごく棒グラフがみにくくなった」): 「① 40%」を先に大きく、その右に1着の確率だけの1本の棒（レース最大を基準）。
    2行目に小さく2着まで・3着まで。スマホで右が切れないよう棒は短め。"""
    if not t:
        return '<span style="color:#8a97a5">—</span>'
    p1, p2, p3 = [max(0.0, min(1.0, x)) * 100 for x in t]
    sc = max(1.0, (scale or 1.0) * 100)
    top3 = (rank or 9) <= 3
    col = "#e8820c" if top else ("#3a7bd5" if top3 else "#c3cfdd")
    tcol = "#e8820c" if top else ("#2f6fe0" if top3 else "#9aa8b8")
    rk = ("①②③④⑤⑥"[rank - 1] if rank and 1 <= rank <= 6 else "")
    return ('<span style="display:inline-flex;flex-direction:column;gap:1px;white-space:nowrap">'
            '<span style="display:inline-flex;align-items:center;gap:5px">'
            '<span style="font-size:14px;font-weight:800;color:%s;min-width:58px">%s %.0f%%</span>'
            '<span style="position:relative;display:inline-block;width:%dpx;max-width:28vw;height:12px;background:#eef1f5;border-radius:3px">'
            '<span style="position:absolute;left:0;top:0;bottom:0;width:%.1f%%;background:%s;border-radius:3px"></span></span></span>'
            '<span style="font-size:10px;color:#8a97a5">2着まで%.0f%%・3着まで%.0f%%</span></span>') % (
        tcol, rk, p1, w, min(100.0, p1 / sc * 100), col, p2, p3)


def _jb_rc(rc):
    """v240: openapi のレース dict から (風m, 波cm)。"""
    pv = (rc or {}).get("preview") or {}
    return _fnum(pv.get("wind_speed")), _fnum(pv.get("wave_height"))


def _pw2_rec(boats, hd, jcd, rno):
    """v202: 台帳用（判定時の新モデル1着確率）。"""
    try:
        p = predict_power2(boats, str(hd), int(jcd), int(rno))
        return {str(k): round(v, 4) for k, v in (p or {}).items()}
    except Exception as e:
        print("[pw2]", e, flush=True)
        return {}


# ============ v202: 周回展示（オリジナル展示）を記録する（まず桐生から・記録のみ） ============
#   公式の一括配信は無く、各場の公式サイトで形が違う。桐生は「選手・タイムデータ」に節間の
#   まわり足・半周ラップ・展示タイム・直線タイムを選手ごとに載せている（1日2枠×7日）。
#   精算のときに、このレースの展示タイムと同じ値の枠を探し、その枠のまわり足・半周ラップ・直線を uv_json の orig に残す。
#   判定・買い目・表示は変えない。2〜3週間ためてから効くか確かめる。場はここに足していく。
_ORIG_REC = True
_ORIG_SITES = {1: "https://www.kiryu-kyotei.com/modules/raceinfo/?page=index_timedata"}   # 桐生
_ORIG_KIND = {"まわり足": "mawari", "半周ラップ": "lap_half", "一周": "lap", "展示タイム": "tenji", "直線タイム": "choku", "直線": "choku"}
_ORIG_CACHE = {}


def _orig_norm(name):
    return "".join(str(name or "").split()).replace("\u3000", "")


def _orig_parse_kiryu(html):
    """桐生「選手・タイムデータ」→ {選手名(空白なし): {種類: [枠ごとの値(float or None)]}}。"""
    out = {}
    soup = BeautifulSoup(html, "lxml")
    for t in soup.select("table"):
        if "まわり足" not in t.get_text():
            continue
        cur = None
        for tr in t.select("tbody tr"):
            nm = tr.select_one("td.name")
            if nm is not None:
                cur = _orig_norm(nm.get_text())
                out.setdefault(cur, {})
            kd = tr.select_one("td.timeKind")
            if cur is None or kd is None:
                continue
            key = _ORIG_KIND.get(kd.get_text(strip=True))
            if not key:
                continue
            vals = []
            for c in tr.select("td.time"):
                tx = c.get_text(strip=True)
                try:
                    vals.append(float(tx))
                except ValueError:
                    vals.append(None)
            out[cur][key] = vals
    return out


def _orig_fetch(jcd):
    url = _ORIG_SITES.get(int(jcd))
    if not url:
        return {}
    ent = _ORIG_CACHE.get(int(jcd))
    if ent and time.time() - ent[0] < 180:
        return ent[1]
    d = {}
    try:
        r = requests.get(url, headers=UA, timeout=12)
        if r.status_code == 200:
            r.encoding = r.apparent_encoding or r.encoding
            d = _orig_parse_kiryu(r.text) if int(jcd) == 1 else {}
    except Exception as e:
        print("[orig]", jcd, type(e).__name__, flush=True)
    _ORIG_CACHE[int(jcd)] = (time.time(), d)
    return d


def _orig_rec(jcd, rc):
    """v202: このレースの各艇の周回展示 {枠: {mawari, lap_half, choku, tenji, slot}}（見つかった艇だけ）。"""
    try:
        d = _orig_fetch(jcd)
        if not d:
            return {}
        out = {}
        for b in extract_boats(rc):
            nm = _orig_norm(b.get("name")); ex = _fnum(b.get("ex"))
            v = d.get(nm)
            if not v or not ex:
                continue
            tj = v.get("tenji") or []
            slots = [i for i, x in enumerate(tj) if x is not None and abs(x - ex) < 0.005]
            if not slots:
                continue
            i = slots[-1]
            row = {"slot": i, "tenji": ex}
            for k in ("mawari", "lap_half", "lap", "choku"):
                vv = v.get(k) or []
                if i < len(vv) and vv[i] is not None:
                    row[k] = vv[i]
            out[str(b["frame"])] = row
        return out
    except Exception as e:
        print("[orig rec]", e, flush=True)
        return {}


def _pw2_note(it):
    """v202b(藤田「わかりやすく意味がわかりやすい表示にして」): 棒の下の注記。
    例「今節：平均5.0着（4レース）　1コース：4回中2回1着（50%）」。回数が10回未満は「少なめ」と添える。"""
    parts = []
    if it.get("k_n"):
        parts.append('今節<span class="spx">：平均</span> <b>%.1f着</b>（%d<span class="spx">レース</span>）' % (it.get("k_pl") or 0, it.get("k_n")))
    else:
        parts.append("今節：まだ走っていない")
    n = int(it.get("c_n") or 0)
    if n:
        w = int(round((it.get("c_win") or 0) * n))
        parts.append('%sコース<span class="spx">：</span> <b>%d回中%d回1着</b>（%.0f%%）%s%s' % (it.get("c_course"), n, w, 100.0 * w / n,
                                                         ('<span class="spx">・平均</span>ST <b>%.2f</b>' % it["c_st"]) if it.get("c_st") else "",   # v227
                                                         "・回数少なめ" if n < 10 else ""))
    elif it.get("c_course"):
        parts.append("%sコース：今年の記録なし" % it.get("c_course"))
    return ('<div style="font-size:10px;color:#6b7785;margin-top:-1px">%s</div>' % "　".join(parts)) if parts else ""

def _i_ex6_cell(ex, boat, margin=None, course=None, rc=None):
    """v112(2026-09-21 藤田指示「I案は展示タイムが主なので1〜6号艇の展示タイムもここに出して」):
    I案ブロックの「展示」セル。1〜6号艇の展示タイムを並べ、買う艇を I案の色で太字＋枠、最遅を赤にする。
    ex = {枠番(int): 展示タイム(float)}。4艇未満しか無ければ従来の1艇表示にフォールバック。"""
    try:
        boat = int(boat)
    except (TypeError, ValueError):
        boat = None
    ex = {int(k): float(v) for k, v in (ex or {}).items() if v not in (None, "") and _fnum(v) > 0}
    tail = ""
    if margin is not None:
        tail = '<div style="font-size:11px;color:#5c6b7a;margin-top:2px">2番手と<b>%.2f秒差</b>%s</div>' % (
            _fnum(margin), ("・%sコース" % course) if course and str(course) != str(boat) else "")
    if rc is not None:   # v128: 級・勝率・2連率つきの表
        return _boat6_table(ex, _boat_info(rc), hl=boat, color=_I_COLOR) + tail
    if len(ex) < 4:
        v = ex.get(boat) if boat else None
        return ("%.2f" % v if v else "—") + tail
    worst = max(ex.values())
    cells = []
    for f in range(1, 7):
        v = ex.get(f)
        if v is None:
            cells.append('<span style="color:#8a97a5">%d号 —</span>' % f)
            continue
        rk = 1 + sum(1 for g, w in ex.items() if g != f and w < v)
        if f == boat:
            cells.append('<span style="border:2px solid %s;border-radius:5px;padding:0 4px;color:%s;font-weight:800">'
                         '%d号 %.2f<span style="font-size:10px">(%d位)</span></span>' % (_I_COLOR, _I_COLOR, f, v, rk))
        else:
            col = "#b23b3b" if v >= worst - 1e-9 else "#2c3742"
            cells.append('<span style="color:%s">%d号 %.2f<span style="font-size:10px;color:#8a97a5">(%d位)</span></span>'
                         % (col, f, v, rk))
    return '<span style="white-space:nowrap">' + "　".join(cells) + "</span>" + tail


def _ex6_cell(ex, hl=None, color=None, rc=None):
    """v114(2026-09-22 藤田指示「E F G I案にも 展示タイム 進入 本番進入 入れてほしい」):
    E/F/G案ブロック用の「展示タイム（1〜6号艇）」セル。最速=緑太字・最遅=赤。
    hl=強調する艇（E案は展示最速＝2着の軸）を color の枠で囲む。4艇未満なら『展示待ち』。"""
    try:
        hl = int(hl) if hl not in (None, "") else None
    except (TypeError, ValueError):
        hl = None
    ex = {int(k): float(v) for k, v in (ex or {}).items() if v not in (None, "") and _fnum(v) > 0}
    if rc is not None:   # v128: 級・勝率・2連率つきの表
        _inf = _boat_info(rc)
        if _inf:
            return _boat6_table(ex, _inf, hl=hl, color=color)
    if len(ex) < 4:
        return '<span style="color:#8a6d1f;font-weight:700">&#9203; 展示待ち</span>'
    best = min(ex.values()); worst = max(ex.values())
    cells = []
    for f in range(1, 7):
        v = ex.get(f)
        if v is None:
            cells.append('<span style="color:#8a97a5">%d号 —</span>' % f)
            continue
        rk = 1 + sum(1 for g, w in ex.items() if g != f and w < v)
        if v <= best + 1e-9:
            col = "color:#1c7a38;font-weight:800"
        elif v >= worst - 1e-9:
            col = "color:#b23b3b"
        else:
            col = "color:#2c3742"
        box = ("border:2px solid %s;border-radius:5px;padding:0 4px;" % (color or "#1c7a38")) if f == hl else ""
        cells.append('<span style="%s%s">%d号 %.2f<span style="font-size:10px;color:#8a97a5">(%d位)</span></span>'
                     % (box, col, f, v, rk))
    return '<span style="white-space:nowrap">' + "　".join(cells[:3]) + "</span><br>" \
           '<span style="white-space:nowrap">' + "　".join(cells[3:]) + "</span>"


def _i_lane_html(ln, lr=None, settled=False):
    """v113(2026-09-21 藤田指示「I案に 進入 1-2-3-4-5-6 枠なり／本番進入 ＝展示どおり も追加して」):
    I案ブロックの展示セルの下に出す進入2行。カードの _lane_line/_lane_real_line と同じ言い方・色。
    ln = 展示進入 {"text","wakunari"}（未公開なら None）／lr = 本番進入(uv_json の lane_real)。"""
    out = ""
    if ln and ln.get("text") and _lane_order(ln.get("text")):
        out += _lane_vis(ln["text"], "展示進入")
    elif ln and ln.get("text"):
        if ln.get("wakunari"):
            out += ('<div style="font-size:11px;margin-top:2px">進入 <b style="color:#1c7a38">%s</b> '
                    '<span style="color:#1c7a38">枠なり</span></div>') % ln["text"]
        else:
            out += ('<div style="font-size:11px;margin-top:2px">進入 <b style="color:#b8860b">%s</b> '
                    '<span style="color:#b8860b">枠なり崩れ</span></div>') % ln["text"]
    else:
        out += '<div style="font-size:12px;margin-top:3px;color:#8a6d1f;font-weight:700">進入 &#9203; 展示待ち</div>'
    if lr and lr.get("known"):
        chg = lr.get("changed")
        if chg is None and ln and ln.get("text"):
            chg = (lr.get("text") != ln.get("text"))
        if chg and _lane_order(lr.get("text")):
            out += _lane_vis(lr.get("text"), "本番進入", kind="real_changed")
        elif chg:
            out += ('<div style="font-size:11px">本番進入 <b style="color:#b23b3b">%s</b> '
                    '<span style="color:#b23b3b">＝展示から変化</span></div>') % lr.get("text")
        else:
            out += ('<div style="font-size:11px">本番進入 <b>%s</b> '
                    '<span style="color:#8a97a5">＝展示どおり</span></div>') % lr.get("text")
    elif not settled:
        out += '<div style="font-size:11px;color:#8a97a5">本番進入 レース後に表示</div>'
    return out


def _i_line(uv):
    iv = (uv or {}).get("iplan") or {}
    if not iv.get("flag"):
        return ""
    tail = ""
    if iv.get("hit") is not None and str(iv.get("hit")) != "":
        tail = ('　<span class="res-hit">的中（払戻%s円）</span>' % f"{int(_fnum(iv.get('ret'))):,}"
                if str(iv.get("hit")) == "1" else '　<span class="res-miss">不的中</span>')
    return ('<div class="tsub" style="margin-top:2px"><b style="color:%s">I案 %s</b>　単勝 <span class="combo">%s号艇</span>'
            '（展示%.2f・2番手より%.2f秒速い%s）1点×%s円%s</div>'
            % (_I_COLOR, "買い" if _I_LIVE else "（記録のみ）", iv.get("boat"), _fnum(iv.get("ex")), _fnum(iv.get("margin")),
               ("・%sコース進入" % iv.get("course")) if iv.get("course") and iv.get("course") != iv.get("boat") else "",
               f"{_I_UNIT:,}", tail))


# ============ v119(2026-09-22 藤田指示「値段の見方を直す＋モデルに場と風・波を足す。記録のみで出して」) ============
#   ① 判定時オッズを1割引いてEVを計算する（当たる目ほど締切までにオッズが縮む。9/20 判定時10〜150倍の的中82本で
#      払戻/判定時オッズ 中央値0.90・平均0.93、F/G実弾の的中3本は0.36〜0.71倍）。
#   ② 1号艇の1着確率を「場」と「風」で補正する（logit に加算）。data/hist 1〜9月・40,317R で当てはめ、
#      1〜5月で学習→6〜9月で検証して logloss 0.6291→0.6269（改善）。戸田−0.62・平和島−0.37・鳴門−0.27・江戸川−0.24・
#      桐生−0.15／大村+0.19・徳山+0.24・若松+0.28・芦屋+0.21・福岡+0.20、風5m以上−0.17・7m以上さらに−0.16。波は効かないので入れない。
#   E2/F2/D2案＝E/F/D案と同じ形で、確率と値段だけ上の2つで直したもの。**記録のみ**（実弾は今のE/F/D案のまま）。
_ODDS_SHRINK = 0.90
_P1_VENUE = {"1": -0.145, "2": -0.624, "3": -0.235, "4": -0.37, "5": 0.12, "6": -0.003, "7": -0.02, "8": 0.15, "9": 0.093, "10": -0.077, "11": -0.029, "12": 0.08, "13": 0.281, "14": -0.271, "15": -0.012, "16": -0.054, "17": 0.054, "18": 0.242, "19": 0.212, "20": 0.065, "21": 0.085, "22": 0.202, "23": 0.041, "24": 0.19}
_P1_W5, _P1_W7, _P1_C = -0.174, -0.158, -0.026


def _p1_delta(rc):
    """1号艇の1着確率の logit 補正量（場＋風）。取れなければ 0。"""
    try:
        jcd = int(rc.get("stadium_number") or rc.get("race_stadium_number") or 0)
    except (TypeError, ValueError, AttributeError):
        jcd = 0
    wind = None
    try:
        wind = float(((rc.get("preview") or {}).get("wind_speed")))
    except (TypeError, ValueError, AttributeError):
        wind = None
    d = _P1_C + float(_P1_VENUE.get(jcd, 0.0))
    if wind is not None:
        if wind >= 5:
            d += _P1_W5
        if wind >= 7:
            d += _P1_W7
    return d


def _tri_p1_adjust(tri, delta):
    """3連単確率 tri（キーは (i,j,k) または "i-j-k"）の1号艇1着の合計を logit で delta 動かし、全体を合計1のまま配り直す。"""
    if not tri or not delta:
        return dict(tri or {})
    def first(k):
        return int(k[0]) if isinstance(k, tuple) else int(str(k).split("-")[0])
    p1 = sum(v for k, v in tri.items() if first(k) == 1)
    tot = sum(tri.values())
    if tot <= 0 or p1 <= 0 or p1 >= tot:
        return dict(tri)
    q = p1 / tot
    z = float(np.log(q / (1 - q))) + delta
    q2 = 1.0 / (1.0 + float(np.exp(-z)))
    a, b = q2 / q, (1 - q2) / (1 - q)
    return {k: v * (a if first(k) == 1 else b) for k, v in tri.items()}


def formation_pick_v2(rc, boats, odds_map):
    """v119 E2案（記録のみ）: E案と同じ形・同じゲート。8点の平均EVだけ「補正確率×判定時オッズ×0.9」で測り直す。"""
    try:
        g = formation_pick(boats, odds_map, _rc_wave(rc))
    except Exception:
        return {"flag": False, "reason": "E案の計算に失敗"}
    if not g.get("picks"):
        return dict(g, flag=False)
    try:
        tri = _tri_p1_adjust(trifecta_probs_pl(predict_power(boats)), _p1_delta(rc))
    except Exception:
        return dict(g, flag=False, reason="補正確率の計算に失敗")
    picks = []; es = 0.0
    for p in (g.get("picks_all") or g["picks"]):   # v141: E2は記録のみ・従来どおり8点で測る
        i, j, k = [int(x) for x in p["combo"].split("-")]
        pc = calib_p(tri.get((i, j, k), 0.0)); o = float(p["odds"]) * _ODDS_SHRINK
        e = pc * o; es += e
        picks.append(dict(p, ev2=round(e, 2)))
    ev2 = es / len(picks)
    out = dict(g, picks=picks, ev2=round(ev2, 2), delta=round(_p1_delta(rc), 3))
    if g.get("strong_skip") or (g.get("reason") and ("明らかに強い" in str(g.get("reason")))):
        return dict(out, flag=False)
    sb = _form_strong_block(boats, g.get("second") or [])
    if sb:
        return dict(out, flag=False, reason="%d号艇が明らかに強いのに2着候補の外（E案と同じ見送り）" % sb["frame"])
    if ev2 < _FORM_EV:
        return dict(out, flag=False, reason="補正後の8点平均EV %.2f が %.1f 未満" % (ev2, _FORM_EV))
    return dict(out, flag=True, reason="補正後の8点平均EV %.2f（場・風で1号艇を補正、判定時オッズ×0.9）" % ev2)


def f_pick_v2(rc, boats, odds_map):
    """v119 F2案（記録のみ）: F案と同じ作り。改良モデルの確率に場・風の補正をかけ、EVは判定時オッズ×0.9で測る。"""
    if not odds_map:
        return {"decision": "見送り", "picks": [], "total": 0, "reason": "オッズ未取得"}
    pm = f_model_probs(rc, boats)
    if not pm:
        return {"decision": "見送り", "picks": [], "total": 0, "reason": "改良モデルの計算に必要なデータが不足"}
    pm = _tri_p1_adjust(pm, _p1_delta(rc))
    od = {}
    for k in pm:
        try:
            od[k] = float(odds_map.get(k) or 0)
        except (TypeError, ValueError):
            od[k] = 0.0
    inv = {k: (1.0 / o if o > 0 else 0.0) for k, o in od.items()}
    zq = sum(inv.values())
    if zq <= 0 or sum(1 for o in od.values() if o > 0) < 100:
        return {"decision": "見送り", "picks": [], "total": 0, "reason": "オッズ板が不完全"}
    a, b = _F_BLEND
    lp = {k: a * np.log(pm[k] + 1e-12) + b * np.log(inv[k] / zq + 1e-12) for k in pm}
    mx = max(lp.values())
    ex = {k: float(np.exp(v - mx)) for k, v in lp.items()}
    ze = sum(ex.values())
    cands = []
    for k, e in ex.items():
        o = od[k]
        if not (_F_LO <= o <= _F_HI):
            continue
        pb = e / ze
        ev = pb * o * _ODDS_SHRINK
        if ev < _F_EV:
            continue
        cands.append({"combo": k, "Pb": round(pb, 5), "odds": o, "ev": round(ev, 3), "stake": _F_UNIT})
    cands.sort(key=lambda x: x["ev"], reverse=True)
    if not cands:
        return {"decision": "見送り", "picks": [], "total": 0, "reason": "補正後に合成EV≥1.00の組が無い"}
    return {"decision": "買い", "picks": cands, "total": _F_UNIT * len(cands),
            "reason": "場・風補正＋判定時オッズ×0.9で合成EV≥1.00の%d点（記録のみ）" % len(cands)}


def bestroi_pick_v2(rc, boats, odds_map):
    """v119 D2案（記録のみ）: D案（10〜15倍×較正EV≥1.2の上位3点）を、補正確率×判定時オッズ×0.9で測り直す。"""
    if not odds_map:
        return {"decision": "見送り", "picks": [], "total": 0, "reason": "オッズ未取得"}
    try:
        tri = _tri_p1_adjust(trifecta_probs_pl(predict_power(boats)), _p1_delta(rc))
    except Exception:
        return {"decision": "見送り", "picks": [], "total": 0, "reason": "確率の計算に失敗"}
    cands = []
    for ijk, p in tri.items():
        cs = f"{ijk[0]}-{ijk[1]}-{ijk[2]}"
        try:
            o = float(odds_map.get(cs) or 0)
        except (TypeError, ValueError):
            continue
        if not (_DROI_LO <= o <= _DROI_HI):
            continue
        ev = calib_p(p) * o * _ODDS_SHRINK
        if ev < _DROI_EV:
            continue
        cands.append({"combo": cs, "odds": o, "ev": round(ev, 2), "stake": _DROI_UNIT})
    cands.sort(key=lambda x: x["ev"], reverse=True)
    picks = cands[:_DROI_N]
    if not picks:
        return {"decision": "見送り", "picks": [], "total": 0, "reason": "補正後に条件を満たす組が無い"}
    return {"decision": "買い", "picks": picks, "total": _DROI_UNIT * len(picks),
            "reason": "場・風補正＋判定時オッズ×0.9で較正EV≥1.2の上位%d点（記録のみ）" % len(picks)}


def _v2_safe(fn, *a):
    try:
        return fn(*a)
    except Exception as _e:
        print("[v119]", fn.__name__, _e, flush=True)
        return {"flag": False, "decision": "見送り", "picks": [], "reason": "計算エラー"}


# ============ v163(2026-10-03 藤田「F案 もっと精度回収率を上げたい」): F案は締切約5分前にもう一度オッズを見て決める ============
#   判定時(締切約11〜13分前)に出たF案の組を「候補」にし、締切 _G_LO〜_G_HI 分前(G・J・K案と同じ決定窓)に取り直したオッズが
#   判定時の0.9倍以上(＝10%以上下がっていない)組だけを買う。下がった組は drop に残し、精算で仮の結果を記録する。
#   根拠: 仮説H14b（2026-10-01登録）。v158適用後のF案・台帳＋oddsts(10分前→5分前)。
#     登録前 9/23〜9/30: 下がっていない 138点・9本・244.6%(大穴3本抜き91.8%)／下がった 203点・7本・102.4%(35.3%)
#     登録後 10/1〜10/2: 下がっていない 67点・2本・186.4%／下がった 74点・3本・43.8%
#   ⚠ 登録後はまだ2日・5本。週次検証で前向きに確かめる。
_F_H14B = True
_F_KEEP = 0.90
# v169(2026-10-06 藤田「溜まってる実践データを元にF案の改良何かあるかな？」): 線を 0.9 → 0.7 に下げる（3割以上下がった組だけ外す）。
#   v158適用F案 549点（9/21〜10/4・公式払戻・1点1,000円）を 締切約5分前÷判定時 で3つに分けると:
#     0.9以上   211点・的中10・回収166.8%（9/21〜27 86% / 9/28〜10/2 239% / 10/3〜 32%）
#     0.7〜0.9  206点・的中10・回収157.7%（114% / 222% / 38%）← 0.9以上と同じ成績なのに今は捨てていた
#     0.7未満   132点・的中 3・回収 34.9%（0% / 54% / 0%）← どの期間も悪い
#   5分前比の中央値は0.835＝ふつうに売れても1〜2割は下がる。0.9の線だと候補の6割を捨て、10/3〜4は30R中11Rしか買えなかった（0.7なら27R）。
#   0.7以上: 417点・的中20・回収161.9%・大穴3本抜き93%（0.9以上は的中10・抜3 67%）。[[boat-race-f-keep07-1006]]
#   ⚠ 10/3以降はどの帯も不振（F案全体で約3割）。線を変えても負けが消えるわけではない。0.90 に戻せば v163 と同じ。
_F_KEEP = 0.70
# ============ v175(2026-10-09 藤田「F案の精度は上げれる？」→「F案もそれで進めて」) ============
#   実弾は「判定時オッズ 10〜20倍 の点だけ」。締切5分前の決定(v169: 3割以上下がった組は買わない)はそのまま。
#   帯の外の点は band_out に残し、精算で「もし買っていたら」を記録する。
#   根拠: F案 9/21〜10/8 324R・849点（v158適用後 264R）。10〜20倍 35R・41点・的中7(20%)・回収157.6%・大穴3本抜き81%・
#         前半133%／後半189%（他の帯は 20〜40倍 69%、40〜80倍 100%、80〜150倍 118%だが大穴3本抜き14%）。[[boat-race-fplan-precision-1009]]
#   記録のみ: 判定時の展示1位の枠を exh1 に残し、「帯の制限なし(v169)のうち頭が展示1位の点だけ」を集計する。
#   _F_BAND=None で v174 と同じ（帯の制限なし）。
_F_BAND = (10.0, 20.0)
# v189(2026-10-22 藤田「F案も検証して」): 判定時10〜20倍の点は、締切5分前に3割以上下がっていても買う（v169の線を帯の点には使わない）。
#   F案の候補 9/21〜10/21 631R・1,722点（公式払戻・1点1,000円）。10〜20倍の点:
#     比を見ない 123点 的中R17 回収122.8%（大穴3本抜き93.7%／9/21-10/2 127%・10/3-9 170%・10/10-21 104%）
#     比≥0.7(今) 98点 的中R13 回収122.2%（10/10-21 は 51点 82%）／比<0.7 で捨てた点 14点 的中3 回収159%（10/10-21 11点で3本）
#   全レース(9/23〜・3連単37万点)でも、下がった組は的中率が上がるだけで回収は同じ(71〜75%)＝下がった組を捨てる根拠が無い。
#   帯の外(band_out)の記録・v158・判定は変えない。False で v175 と同じ。[[boat-race-fplan-review-1022]]
_F_BAND_IGNORE_RATIO = True
# v200(2026-10-29 藤田「F案の買い目を3点にしたらどうかな？さらに今までの記録でより良い回収率にする方法あるかな？」):
#   判定時10〜20倍の点が「1点だけ」のレースだけ買う。2点以上あるレースは買わない（multi に残し、精算で「もし買っていたら」を記録）。
#   根拠: F案 9/21〜10/28 800R・公式払戻・1点1,000円。判定時10〜20倍の点:
#     1点だけのレース 114点 的中16 回収132.6%（上位2本抜き110%／9/21-10/2 144%・10/3-14 150%・10/15-28 118%）
#     2点以上のレース  55点 的中4  回収 54.2%（上位2本抜き21%／84%・0%・69%）
#     10/2に事前登録した H15（2点以上のレースの方が良い）の逆が前向きで出た（10/2以降 1点 88点126% / 2点以上 44点47%）。
#   3点に広げる案（帯＋Pb上位で3点・1-2着固定3着流し・裏目など）はどれも 82〜106%・大穴抜き65〜81% で1点より悪い。
#   False で v199 と同じ。[[boat-race-fplan-3pt-1029]]
_F_ONE_ONLY = True


def _f_in_band(p):
    if not _F_BAND:
        return True
    o = _fnum(p.get("odds0") if p.get("odds0") is not None else p.get("odds"))
    return bool(o) and _F_BAND[0] <= o < _F_BAND[1]


def _f_with_exh(fv, boats):
    """v175: 判定時の展示1位の枠を記録（展示が6艇そろっていなければ None）。"""
    fv = dict(fv or {})
    t = _exh_top2(boats)
    fv["exh1"] = t[0] if t else None
    return fv


def _f_hold(fv):
    """v163: 判定時のF案の買い目を「候補」に置き換える（決定窓で _f_decide が決める）。"""
    fv = dict(fv or {})
    if not (_F_H14B and (_F_LIVE or _F_EVAL)) or not fv.get("picks"):   # v200b: 記録のみでも決定窓を回す
        return fv
    fv["cand"] = fv["picks"]
    fv.update(picks=[], status="候補", decision="候補",
              reason="F案の候補%d点。締切約%g〜%g分前にオッズを取り直し、判定時より%d%%以上下がっていない組だけ買う（v169）"
                     % (len(fv["cand"]), _G_HI, _G_LO, int(round(100 * (1 - _F_KEEP)))))
    return fv


def _f_decide(fv, odds_now, now_s):
    """v163: 決定窓。候補の組ごとに 今のオッズ ÷ 判定時オッズ ≥ _F_KEEP なら買う。"""
    fv = dict(fv or {})
    fv["t1"] = now_s
    od = {}
    for k, v in (odds_now or {}).items():
        try:
            o = float(v)
        except (TypeError, ValueError):
            continue
        if o > 0:
            od[str(k)] = o
    cand = fv.get("cand") or []
    if len(od) < 100:
        fv.update(status="見送り", decision="見送り", picks=[], drop=cand, reason="締切前のオッズが取れなかった（F案 v163）")
        return fv
    keep, drop = [], []
    for p in cand:
        o0 = _fnum(p.get("odds")); o1 = od.get(p.get("combo"))
        q = dict(p, odds0=p.get("odds"), odds=(o1 if o1 else p.get("odds")),
                 ratio=(round(o1 / o0, 3) if (o1 and o0) else None))
        _ok = (q["ratio"] is not None and q["ratio"] >= _F_KEEP)
        if not _ok and _F_BAND_IGNORE_RATIO and _F_BAND and _f_in_band(q):   # v189
            _ok = True
        (keep if _ok else drop).append(q)
    fv["drop"] = drop
    # v175: 判定時10〜20倍の点だけ買う。帯の外は band_out（記録のみ）
    band_out = [q for q in keep if not _f_in_band(q)]
    keep = [q for q in keep if _f_in_band(q)]
    fv["band_out"] = band_out
    if _F_ONE_ONLY and len(keep) >= 2:   # v200: 帯の点が2点以上のレースは買わない（記録のみ）
        fv["multi"] = keep
        fv.update(status="見送り", decision="見送り", picks=[], total=0,
                  reason="判定時%g〜%g倍の点が%d点あるレースは買わない（v200・1点だけのレースを買う）" % (tuple(_F_BAND) + (len(keep),)))
        return fv
    _bl = ("・判定時%g〜%g倍の点だけ（v175）" % _F_BAND) if _F_BAND else ""
    if keep:
        fv.update(status="買い", decision="買い", picks=keep, total=len(keep) * _F_UNIT,
                  reason=(("候補%d点のうち判定時%g〜%g倍の%d点を買う（v189: 締切前に下がっても買う）" % ((len(cand),) + tuple(_F_BAND) + (len(keep),)))
                          if (_F_BAND and _F_BAND_IGNORE_RATIO) else
                          "候補%d点のうち、締切前オッズが判定時の%d%%以上%sの%d点を買う（v169）" % (len(cand), int(100 * _F_KEEP), _bl, len(keep))))
    else:
        fv.update(status="見送り", decision="見送り", picks=[], total=0,
                  reason=("候補%d点がすべて締切前に%d%%以上下がったので見送り（v169）" % (len(cand), int(round(100 * (1 - _F_KEEP)))))
                  if not band_out else ("候補%d点のうち買える点が判定時%g〜%g倍の外だけだったので見送り（v175）" % ((len(cand),) + tuple(_F_BAND))))
    return fv


def _f_safe(rc, boats, odds_map):
    """F案で例外が出ても uv_json 全体(A〜E案の記録)を巻き込まないための包み。"""
    try:
        return f_pick(rc, boats, odds_map)
    except Exception as _e:
        print("[F案] pick error", _e, flush=True)
        return {"decision": "見送り", "picks": [], "total": 0, "reason": "F案の計算でエラー"}


_F_EX_SKIP1 = True   # v158


def f_pick(rc, boats, odds_map):
    """v100 F案(実弾): 改良モデル×市場の合成確率で、10〜150倍かつ合成EV≥1.00の組を全部。1点1,000円。"""
    if not odds_map:
        return {"decision": "見送り", "picks": [], "total": 0, "reason": "オッズ未取得"}
    pm = f_model_probs(rc, boats)
    if not pm:
        return {"decision": "見送り", "picks": [], "total": 0, "reason": "改良モデルの計算に必要なデータが不足"}
    od = {}
    for k in pm:
        try:
            o = float(odds_map.get(k) or 0)
        except (TypeError, ValueError):
            o = 0.0
        od[k] = o
    inv = {k: (1.0 / o if o > 0 else 0.0) for k, o in od.items()}
    zq = sum(inv.values())
    if zq <= 0 or sum(1 for o in od.values() if o > 0) < 100:
        return {"decision": "見送り", "picks": [], "total": 0, "reason": "オッズ板が不完全"}
    a, b = _F_BLEND
    lp = {k: a * np.log(pm[k] + 1e-12) + b * np.log(inv[k] / zq + 1e-12) for k in pm}
    mx = max(lp.values())
    ex = {k: float(np.exp(v - mx)) for k, v in lp.items()}
    ze = sum(ex.values())
    cands = []
    for k, e in ex.items():
        o = od[k]
        if not (_F_LO <= o <= _F_HI):
            continue
        pb = e / ze
        ev = pb * o
        if ev < _F_EV:
            continue
        cands.append({"combo": k, "Pb": round(pb, 5), "Pm": round(pm[k], 5), "Pq": round(inv[k] / zq, 5),
                      "odds": o, "ev": round(ev, 3), "stake": _F_UNIT})
    cands.sort(key=lambda x: x["ev"], reverse=True)
    # v158: 展示で1号艇が3位以下なら、1号艇が1着の組は外す。
    #   根拠: 作り直し(8/20〜9/30) 1号艇頭×展示3位以下 133点・的中1、実弾記録 107点・的中0（どちらの期間も同じ向き）。
    _drop1 = 0
    if _F_EX_SKIP1 and cands:
        try:
            _exs = {b["frame"]: float(b["ex"]) for b in boats if b.get("ex") not in (None, "") and float(b["ex"]) > 0}
            if 1 in _exs and len(_exs) >= 4:
                _rk1 = 1 + sum(1 for f_, v_ in _exs.items() if f_ != 1 and v_ < _exs[1])
                if _rk1 >= 3:
                    _n0 = len(cands)
                    cands = [c for c in cands if not str(c["combo"]).startswith("1-")]
                    _drop1 = _n0 - len(cands)
        except Exception:
            _drop1 = 0
    if not cands:
        return {"decision": "見送り", "picks": [], "total": 0,
                "reason": (f"展示で1号艇3位以下のため1号艇頭の{_drop1}点を外し、残りが無いため見送り。" if _drop1 else
                           f"{int(_F_LO)}〜{int(_F_HI)}倍で合成EV≥{_F_EV:.2f}の組が無いため見送り。")}
    return {"decision": "買い", "picks": cands, "total": _F_UNIT * len(cands),
            "reason": (f"改良モデル×市場の合成確率で {int(_F_LO)}〜{int(_F_HI)}倍かつ合成EV≥{_F_EV:.2f} の"
                       f"{len(cands)}点(F案・1点{_F_UNIT}円)。")}


# v92(2026-09-20 藤田指示「検証用に表示したい」): 仮説H2を記録のみバケットとして追加。
#   仮説「外枠の強いキー艇(N)が3着以内に入らないとき、その内隣(N-1)が2着に入る」
#   発端: 2026-09-20 尼崎7R(4号艇A1・最上位2連率だが着外 → 結果1-3-2)。
#   ⚠ 「飛んだか」はレース後にしか分からないので買い条件に使えない。
#     よって「キー艇が3〜6号艇のレースを全部買う」形に直して記録する。
#   買い目: 1着=1号艇 / 2着=キー艇の内隣(N-1) / 3着=全 の4点。1点100円(記録のみ・額は名目)。
#   事前検証(2026-09-20・台帳2,972R): キー艇着外率 4号64.9%/5号76.6%/6号85.0%。
#     着外時に2着=N-1 の倍率は 3号1.10/4号1.15/5号1.13/6号1.00 と5帯中4帯が同方向(p=0.058〜0.28)。
#     全部買う形での実測的中率: キー3号20.3% / 4号17.4% / 5号11.9% / 6号6.9%(通算2,390R・331的中=13.8%)。
#     当時はオッズが無く回収率を測れなかった。ここで odds を一緒に記録して測れるようにする。
#   詳細は project doc [[boat-race-hypothesis-ledger]] H2。
_H2_UNIT = 100


def h2_pick(uv, odds_map):
    """仮説H2: キー艇(3〜6号艇)のレースで 1-(キー艇-1)-全 の4点。記録のみ(実弾ではない)。"""
    k = (uv or {}).get("key") or {}
    try:
        n = int(k.get("frame"))
    except (TypeError, ValueError):
        return {"flag": False, "reason": "キー艇なし"}
    if not (3 <= n <= 6):
        return {"flag": False, "key": n, "reason": "キー艇が%d号艇(対象は3〜6号艇)" % n}
    second = n - 1
    picks = []
    for third in range(1, 7):
        if third in (1, second):
            continue
        cs = "1-%d-%d" % (second, third)
        o = (odds_map or {}).get(cs)
        try:
            o = float(o) if o is not None else None
        except (TypeError, ValueError):
            o = None
        picks.append({"combo": cs, "odds": o, "stake": _H2_UNIT})
    return {"flag": True, "key": n, "second": second, "picks": picks,
            "total": _H2_UNIT * len(picks),
            "reason": "キー%d号艇 → 1着1号艇・2着%d号艇・3着全の4点(記録のみ)。" % (n, second)}


# v93(2026-09-20 藤田仮説「1着1号艇固定・2着を2艇・3着は全。点数が増えてもオッズが上回る」):
#   過去111日(2026-06-01〜09-19・11,060レース、公式結果＋展示タイムで精算)で検証した結果:
#     1着1号艇固定の買い方は、2着の選び方を7通り×レース条件を6通り変えても **ROIは63〜82%** に収まり、
#     どれも控除後の市場平均(約75%)を超えなかった。24会場すべてで100%未満(最高 多摩川93.4%)。
#     理由: 1号艇の1着率と配当がきれいに打ち消し合う。
#       モデルP(1着1号)≥0.65 → 実際の1着1号率71.6%・1-x-yの配当中央値1,180円
#       P<0.35             → 25.8%・配当中央値2,685円  ＝市場はここを正確に値付けしている。
#     「展示最速艇のひとつ内側が2着」も検証: 1着1号のレースで24.1%(ランダム20%)。
#       展示最速が5・6号艇のときは13.3%＝ランダム以下。単に2号艇を買うほう(33.8%)が上。
#       2着の当て方は 展示より **モデルの総合力2位(37.2%)** が最も強い。
#   → 形(買い目の組み方)では勝てない。勝てるとすればオッズ側＝EVゲートだけ。
#     そこで v90 で保存し始めた3連単オッズ板を使い、「1号艇が総合力1位のレースで
#     1-(総合力2,3位)-全の8点の較正後EVが1.0以上のときだけ買う」形を**記録のみ**で並走させる。
#     原案(2着=展示最速とそのひとつ内側)も同時に記録して、同じ土俵で比較する。
_FIX1_UNIT = 200
_FIX1_EV = 1.0

# v94(2026-09-20 藤田「このオッズの歪みは最大級。色々な角度から研究して」):
#   72日・11,059レース(公式結果＋展示)で券種別に測った結果、歪みは確かに実在して、しかも大きい。
#   市場の払戻率は全券種75%なのに、1号艇を機械的に買うだけで:
#     複勝1号 93.0%(的中71.8%・月別92/92/94) / 単勝1号 89.8% / 拡連複1=総合2位 83.3%
#     2連複 80.4% / 2連単 78.5% / 3連単(1-総合2,3位-全) 75.4% / 3連単1-全-全 70%
#   ＝**券種が単純なほど歪みが大きい**(典型的な本命薄・大穴厚のバイアス)。
#   ただし複勝93%が天井で、条件で絞っても上積みは確認できなかった
#   (7-8月で99%出た条件が9月は93〜96%＝無条件94.2%と同じ)。残り7ptはレース選別では埋まらない。
#   → 埋まるとすれば「その日その レースで1号艇がいくらで売られているか」だけ。
#   v90で保存している3連単オッズ板があれば、**1号艇1着の20点の逆数和**から
#   市場が1号1着をいくらに値付けしているか(合成単勝オッズ)が毎レース分かる。新しいスクレイプは不要。
#   ここではそれを記録し、モデルのP(1着=1号)×合成単勝オッズ＝EVが1.0以上の時だけ買う形を並走記録する。
_MKT1_UNIT = 1000

# ============ v95(2026-09-20): E案＝フォーメーション（藤田の形を実弾化） ============
# 藤田「丸亀3R・桐生3Rは買いになってほしい。フォーメーションで買うモデルにして。
#       特に桐生3Rはオッズの歪みが最大級」
#
# 形(藤田の原案そのもの): 1着=1号艇固定 / 2着=展示最速艇とそのひとつ内側 / 3着=全 → 8点。
#   ※展示タイムが同率のときは**外枠を最速とみなす**(藤田の読み方)。これを入れると成績が変わる。
#
# 実測(自前データセット races3.jsonl・2026-07-12〜09-19・11,059レース・公式配当で精算):
#   無条件(全レース)                                         72.9%
#   展示最速が外枠4-6                                         73.7%
#   ＋展示差≥0.06                                           75.3% (4,491R)
#   ＋風≥3m                                                83.6% (2,304R)
#   ＋外枠にA級                                             91.0% (1,900R・的中18.2%・月別84/92/98
#                                                             ・大穴3本抜き76.4%・95%区間[73,113])
#   ＝「外枠が実際に動けるサインが揃ったときだけ買う」と67%→91%まで上がる。ただし**まだ100%未満**。
#
# だから実弾の条件は「形」ではなく**値段**にする:
#   買い目8点の較正後EVの平均が 1.0 以上のときだけ買う。控除25%の公正な板ならEVは0.75前後にしかならず、
#   1.0を超えるのは市場が外枠2着を実際に安く売っているとき＝藤田の言う「オッズの歪み」そのもの。
#
# 2026-09-20 の実測(確定オッズで検算):
#   丸亀3R  8点平均EV 0.85 → 見送り（結果1-5-4・30.3倍。的中はしたが1点あたりでは割安でなかった）
#   桐生3R  8点平均EV 1.37 → **買い**（1-6-5が1.91、1-6-3が1.68…外枠2着ブロックが総じて割安）
#            結果1-5-4・87.3倍 → 8,000円が87,300円
_FORM_UNIT = 1000
_FORM_EV = 1.0
_FORM_SPREAD = 0.06
# v97(2026-09-20 藤田指示「E案だけ色を変えて目立たせて」): E案は紫で統一する。
#   他の枠の色 — A案/B案/実弾=緑(#1c7a38)、≥40混戦=青、安定型=オレンジ、星=金、不的中=赤 — と
#   重ならない色を選んだ。ここの3つを書き換えれば E案の表示色が全部まとめて変わる。
# v98(2026-09-20 藤田指摘「大村6Rみたいに低いオッズが入ってるのは歪みじゃない」):
#   E案の狙いは「外枠2着の高配当が安く売られている」こと。ところが v95〜v97 は
#   展示最速が4号艇のとき 2着候補が {3,4} になり、**内枠3号艇＝低オッズの組**が入っていた。
#   実測(races3.jsonl・3,911レース)でも最速の枠で成績がはっきり分かれる:
#     最速=4号艇(2着候補3・4) R=1,247 的中26.5% ROI 66.5%（大穴3本抜き61.5%）← 一番悪い
#     最速=5号艇(2着候補4・5) R=1,226 的中19.9% ROI 79.3%
#     最速=6号艇(2着候補5・6) R=1,438 的中11.9% ROI 77.2%
#   → 最速が5・6号艇のときだけに限定すると 74.5% → 78.2%（2,664R・月別76/81/76）。
#   加えて「低オッズが無い」を明文化するため、**8点すべてが _FORM_MIN_ODDS 倍以上**を条件にする。
#   2026-09-20の実例(確定オッズ):
#     大村6R  最速4号艇・2着{3,4}・最低4.0倍(1-3-4) → 新条件では**対象外**
#     丸亀10R 最速6号艇・最低38.4倍 / 住之江9R 最低27.5倍 / 住之江11R 最低56.7倍 → 条件クリア
#     桐生3R  最低45.7倍・EV1.37 → 買いのまま
#   さらに藤田の定義(2026-09-20 21:44):
#     「低オッズがある」＝人気の組があるということ。みんなが迷って買いが分散しているレースは
#     **3連単120点のどこにも一桁オッズが無い**＝全体のオッズが高い＝これが歪み。
#     実際、桐生3Rは板の最低が15.9倍(1-2-4)で一桁ゼロ。対して今夜E案が買った4本は
#     大村6R 4.0倍 / 丸亀10R 6.5倍 / 住之江9R 6.1倍 / 住之江11R 4.8倍 と全部一桁が居た。
#   → 板全体の最低オッズ(＝最人気の組)が _FORM_MIN_BOARD 倍未満なら、その時点で見送る。
_FORM_MIN_FAST = 5            # 展示最速がこの枠以上のときだけ（5・6号艇）
# v141(2026-09-28 藤田指示「3着を総合力上位3艇に絞る6点買いにして」): 3着は残り4艇のうち総合力の上位3艇だけ。
#   2着ブロックごとに1点(総合力が一番低い3着)を落とす → 8点→6点。買うかどうかの判定(板・最低オッズ・平均EV)は
#   従来どおり8点で計算する(どのレースを買うかは変えない＝前と地続きで比べられる)。8点は picks_all に残す。
#   根拠(claude/boat-race-eplan-kiryu-keep-0928): 1/1〜9/27 形だけ7,374R で 8点77.6%→6点81.0%、9か月中7か月で上。
#   落とした2点は1点あたり的中0.98%・回収67.5%、残した6点は2.73%・81.0%。ランダムに2点落とすと中央値77.4%。
#   桐生3R(9/20)は 1-5-4 が残る(落ちるのは 1-5-3・1-6-5)。
_FORM_THIRD_N = 3
# v142(2026-09-28 藤田指示「案1で実際に買うでE案にして」): 今までの条件に加えて、次の3つを全部満たすときだけ買う。
#   展示差(最遅-最速) ≤ 0.15秒 ／ 1号艇の全国勝率 ≥ 4.74 ／ 波高 ≤ 3cm
#   根拠(claude/boat-race-eplan-v141-6pt-and-filters-0928): 1/1〜9/27 形だけ・6点で 7,374R 的中16.4%・回収81.0%
#   → 案1 3,331R 的中19.1%・回収92.7%（大穴3本抜き86.8%）、9か月すべてで的中率・回収率とも上。
#   1〜5月で見つけて6〜9月で確認（検証期間 的中19.4%・回収101.8%）。まだ100%未満。
#   桐生3R(9/20)は 展示差0.14・1号艇勝率5.11・波1cm で残る。条件外で見送ったレースも買い目と当否は記録する。
_FORM_A1_SPREAD_MAX = 0.15
_FORM_A1_P1NAT = 4.74
_FORM_A1_WAVE = 3
_FORM_MIN_BOARD = 10.0        # 3連単120点の最低オッズがこの倍率以上（＝一桁オッズが1つも無い）
_FORM_MIN_ODDS = 20.0         # 買い目8点すべてがこの倍率以上（保険。通常は上の条件で自動的に満たす）
# v188(2026-10-22 藤田「A案とE案の精度を上げるには？」): 実際に買う6点のうち、判定時オッズ150倍以上の点は買わない。
#   E案実弾100R(9/1〜10/21・公式払戻): 6点 716点 回収79.1% → 150倍未満だけ 584点 回収97.0%（的中15本は1本も減らない。
#   9/1-27 74→95% ／ 9/28-10/10 57→69% ／ 10/11-21 135→143% の3期間とも上）。
#   根拠は E だけでなく全レース(9/23〜・3連単37万点): 締切10分前150倍以上の組は回収57〜59%、150倍未満は71〜78%（大穴は割高）。
#   A案は v144 から150倍超を買っていない。桐生3R(1-5-4 87.3倍)は残る。判定（8点・板・平均EV）は変えない。
_FORM_PICK_ODDS_MAX = 150.0
_FORM_COLOR = "#7b1fa2"       # 濃い紫（文字・枠線）
_FORM_COLOR_D = "#4a148c"     # さらに濃い紫（見出し）
_FORM_BG = "#f8f0fc"          # 薄い紫（背景）


_FORM_STRONG_GAP = 1.0   # v118: 2〜6号艇で全国勝率1位が2番手よりこれ以上高ければ「明らかな強者」


def _form_strong_block(boats, second):
    """v118(2026-09-22 藤田指示「E案に『2〜4号艇に明らかな強者がいて、それが2着候補に入っていなければ見送り』を足して」):
    2〜6号艇で全国勝率1位の艇が 2〜4号艇 にいて、A1 または 2番手より勝率が1.0以上高く、
    その艇が2着候補(展示最速とその内隣)に入っていなければ、その艇の番号と説明を返す。該当しなければ None。
    根拠(data/hist 1/1〜9/20・E案の形 10,521R・EV条件なし): 該当3,127R 的中9.8%・回収63.9% ／
    明らかな強者なし7,394R 的中18.3%・回収77.9%。強者が2着32.7%・2着か3着53.0%。発端=9/22福岡7R(4号A1→1-4-3)。"""
    try:
        B = {int(b["frame"]): b for b in boats}
        nat = {f: float(B[f].get("nat") or 0) for f in range(2, 7)}
    except Exception:
        return None
    top = max(range(2, 7), key=lambda f: nat[f])
    if top not in (2, 3, 4) or top in (second or []):
        return None
    sec = max(nat[f] for f in range(2, 7) if f != top)
    cls = str(B[top].get("cls") or "")
    if not (cls == "A1" or nat[top] - sec >= _FORM_STRONG_GAP):
        return None
    return {"frame": top, "cls": cls, "nat": round(nat[top], 2), "gap": round(nat[top] - sec, 2)}


def _form_watch(boats, second):
    """v120(2026-09-22 藤田指示「作成して」＝若松3Rを受けた見送り候補2つを記録のみで足す):
    E案の判定は変えずに、次の2つに当たるかを記録する（後で『このルールがあったら見送り』を比べるため）。
      watch_a  : 1号艇がA級 または 2〜6号艇にA級が4人以上（8/20〜9/20 EV込み: 1号A級20R 25.2%／A級4人以上12R 的中0）
      watch_loc: 2〜6号艇で当地勝率1位の艇が2〜4号艇にいて、A1 または 当地勝率が2番手より1.0以上高いのに2着候補の外
                 （若松3R: 2号艇A1・当地7.29が1位→1-2-5。全国勝率だけ見る v118 のルールでは拾えなかった）"""
    out = {"watch_a": False, "watch_loc": None, "nA": None, "cls1": None}
    try:
        B = {int(b["frame"]): b for b in boats}
        cls1 = str(B[1].get("cls") or "")
        nA = sum(1 for f in range(2, 7) if str(B[f].get("cls") or "") in ("A1", "A2"))
        out.update(cls1=cls1, nA=nA, watch_a=bool(cls1 in ("A1", "A2") or nA >= 4))
        loc = {f: float(B[f].get("loc") or 0) for f in range(2, 7)}
        top = max(range(2, 7), key=lambda f: loc[f])
        if top in (2, 3, 4) and top not in (second or []) and loc[top] > 0:
            sec = max(loc[f] for f in range(2, 7) if f != top)
            if str(B[top].get("cls") or "") == "A1" or loc[top] - sec >= 1.0:
                out["watch_loc"] = top
    except Exception:
        pass
    return out


def _rc_wave(rc):
    """v142: 直前情報の波高(cm)。取れなければ None。"""
    try:
        v = ((rc or {}).get("preview") or {}).get("wave_height")
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _form_third(power, s):
    """v141: 2着がs号艇のときの3着 = 1号艇とs号艇を除いた4艇のうち総合力の上位 _FORM_THIRD_N 艇（枠番順で返す）。"""
    rem = [b for b in range(2, 7) if b != s]
    rem.sort(key=lambda b: -float(power.get(b, 0) or 0))
    return sorted(rem[:_FORM_THIRD_N])


# ============ v214(2026-11-12 藤田「E案 回収率を上げる方法考えて」→「期待値1.0で外すのがおすすめの理由 これで進めて」) ============
#   E案の買い目（3着＝総合力上位3艇の6点）のうち、自モデルの較正済みEV（calib_p(P)×判定時オッズ）が1.0未満の点を買わない。
#   レースの買い／見送りの判定（8点の平均EV・最低オッズ・強者チェック等）は変えない。外した点は form["ev_cut"] に残す。
#   検証（台帳9/20〜11/11・E案の実弾128R・台帳の払戻）: 今 平均6.8点 的中20R 回収85.1%（前77/後115）
#     → EV1.0未満を外す 平均5.0点 的中18R 回収99.4%（前98/後103）。外した点だけだと103R・的中2本・46.4%。
#   ⚠ 境目に敏感（0.95で95.1%・1.05で86.0%）。偶然の上振れを含む前提で前向きに確認する。
#   桐生3R（9/20・1-5-4・87.3倍）: 今のモデルで較正EV 1.03（最終オッズ基準）＝1.0以上で買いに残るが余裕は小さい。
#   全部の点が外れたら、そのレースのE案は見送り。戻すときは _FORM_EV_CUT = None。
_FORM_EV_CUT = 1.0


def _form_evcut(fm):
    try:
        if _FORM_EV_CUT is None or not fm or not fm.get("picks"):
            return fm
        keep = [p for p in fm["picks"] if _fnum(p.get("ev")) >= _FORM_EV_CUT]
        cut = [p for p in fm["picks"] if _fnum(p.get("ev")) < _FORM_EV_CUT]
        if not cut:
            return fm
        fm = dict(fm, picks=keep, ev_cut=cut, total=_FORM_UNIT * len(keep))
        if not keep and fm.get("flag"):
            fm = dict(fm, flag=False, reason="6点すべて自モデルEV%.1f未満（v214）＝割安な目が無いので見送り" % _FORM_EV_CUT)
        return fm
    except Exception as _e:
        print("[v214 E案EV]", _e, flush=True)
        return fm


def formation_pick(boats, odds_map, wave=None):
    """v95 E案: 1着=1号艇固定・2着=展示最速とその内隣・3着=全 の8点。
    ゲート: 1号艇が総合力1位 ∧ 展示最速(同率は外枠優先)が4〜6号艇 ∧ 展示差≥0.06 ∧ 8点平均EV≥1.0。"""
    ex = {}
    for b in boats:
        try:
            ex[int(b["frame"])] = float(b.get("ex"))
        except (TypeError, ValueError):
            pass
    if len(ex) < 6:
        return {"flag": False, "reason": "展示タイム未取得"}
    spread = max(ex.values()) - min(ex.values())
    best = min(ex.values())
    fast = max(f for f in range(1, 7) if ex[f] == best)     # 同率は外枠を採る
    try:
        power = predict_power(boats)
    except Exception:
        return {"flag": False, "reason": "総合力の算出に失敗"}
    top = max(power, key=power.get)
    second = sorted({x for x in (fast, fast - 1) if 2 <= x <= 6})
    base = {"fast": fast, "spread": round(spread, 3), "second": second,
            "model_p1": round(float(power.get(1, 0)) * 100, 1),
            "third": {str(s): _form_third(power, s) for s in second}}   # v141
    base.update(_form_watch(boats, second))   # v120: 記録のみの見送り候補
    if top != 1:
        return dict(base, flag=False, reason="1号艇が総合力1位ではない(%d号艇が1位)" % top)
    if fast < _FORM_MIN_FAST:
        return dict(base, flag=False,
                    reason=("展示最速が%d号艇。%d号艇以上のときだけ狙う"
                            "（4号艇が最速だと2着候補に内枠3号艇＝低オッズの組が入るため）"
                            % (fast, _FORM_MIN_FAST)))
    if spread < _FORM_SPREAD:
        return dict(base, flag=False, reason="展示が横並び(差%.2f<%.2f)＝展示に情報が無い" % (spread, _FORM_SPREAD))
    if not second:
        return dict(base, flag=False, reason="2着候補なし")
    if not odds_map:
        return dict(base, flag=False, reason="オッズ未取得")
    # v98: 板全体の最低オッズ(最人気の組)。一桁があるレース＝市場が本命を決めている＝歪みではない。
    _allo = []
    for k, v in (odds_map or {}).items():
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if fv > 0:
            _allo.append(fv)
    board_min = min(_allo) if len(_allo) >= 100 else None
    base = dict(base, board_min=(round(board_min, 1) if board_min else None), board_pts=len(_allo))
    if board_min is None:
        return dict(base, flag=False, reason="3連単の板が揃っていない(%d点)" % len(_allo))
    if board_min < _FORM_MIN_BOARD:
        return dict(base, flag=False,
                    reason=("板に一桁オッズがある（最人気%.1f倍 < %.0f倍）＝みんなが本命を決めている。"
                            "狙いは全体のオッズが高い（買いが分散した）レースなので見送り"
                            % (board_min, _FORM_MIN_BOARD)))
    tri = trifecta_probs_pl(power)
    picks = []; ev_sum = 0.0
    for s in second:
        for t in range(2, 7):
            if t == s:
                continue
            cs = "1-%d-%d" % (s, t)
            o = odds_map.get(cs)
            try:
                o = float(o) if o is not None else None
            except (TypeError, ValueError):
                o = None
            if not o:
                return dict(base, flag=False, reason="オッズ欠け(%s)" % cs)
            p = tri.get((1, s, t), 0.0)
            e = calib_p(p) * o
            ev_sum += e
            picks.append({"combo": cs, "P": round(p, 4), "odds": o, "ev": round(e, 2),
                          "stake": _FORM_UNIT})
    ev1 = ev_sum / len(picks)
    mn = min(p["odds"] for p in picks)
    # v141: 判定は8点のまま。実際に買うのは3着=総合力上位3艇の6点。
    _th = base.get("third") or {}
    picks6 = [p for p in picks if int(p["combo"].split("-")[2]) in (_th.get(p["combo"].split("-")[1]) or [])]
    if _FORM_PICK_ODDS_MAX is not None:   # v188
        picks6 = [p for p in picks6 if float(p["odds"]) < _FORM_PICK_ODDS_MAX]
    base = dict(base, ev1=round(ev1, 2), min_odds=round(mn, 1), picks=picks6, picks_all=picks,
                ev6=round(sum(p["ev"] for p in picks6) / len(picks6), 2) if picks6 else None,
                total=_FORM_UNIT * len(picks6))
    if mn < _FORM_MIN_ODDS:
        return dict(base, flag=False,
                    reason=("買い目に低オッズの組がある（最低%.1f倍 < %.0f倍）＝"
                            "市場が本命どおりに値付けしている。歪みではないので見送り" % (mn, _FORM_MIN_ODDS)))
    if ev1 < _FORM_EV:
        return dict(base, flag=False,
                    reason="8点の平均EV %.2f が %.1f 未満＝この値段では割安でない" % (ev1, _FORM_EV))
    # v118: 2〜4号艇に明らかな強者がいて2着候補に入っていなければ見送り（買い目・EVは記録に残す）
    _sb = _form_strong_block(boats, second)
    if _sb:
        return dict(base, flag=False, strong_skip=_sb["frame"],
                    reason=("%d号艇が明らかに強い（%s・勝率%.2f・2番手より+%.2f）のに2着候補(%s号艇)に入っていない＝"
                            "高オッズはその強さの裏返しなので見送り"
                            % (_sb["frame"], _sb["cls"] or "-", _sb["nat"], _sb["gap"],
                               "・".join(str(x) for x in second))))
    # v142: 案1（展示差・1号艇の全国勝率・波）
    _p1nat = None
    for _b in boats:
        if int(_b.get("frame") or 0) == 1:
            _p1nat = _b.get("nat")
    try:
        _p1nat = float(_p1nat) if _p1nat is not None else None
    except (TypeError, ValueError):
        _p1nat = None
    try:
        _wv = float(wave) if wave is not None else None
    except (TypeError, ValueError):
        _wv = None
    base = dict(base, p1nat=_p1nat, wave=_wv)
    _a1 = []
    if round(spread, 3) > _FORM_A1_SPREAD_MAX:
        _a1.append("展示差%.2f秒が%.2f超" % (spread, _FORM_A1_SPREAD_MAX))
    if _p1nat is None or _p1nat < _FORM_A1_P1NAT:
        _a1.append(("1号艇の全国勝率%.2fが%.2f未満" % (_p1nat, _FORM_A1_P1NAT)) if _p1nat is not None else "1号艇の全国勝率が取れない")
    if _wv is None or _wv > _FORM_A1_WAVE:
        _a1.append(("波%dcmが%dcm超" % (_wv, _FORM_A1_WAVE)) if _wv is not None else "波の高さが取れない")
    if _a1:
        return dict(base, flag=False, a1_skip=True,
                    reason="案1の条件外（%s）＝見送り（8点平均EV %.2f は通過）" % ("・".join(_a1), ev1))
    if not base.get("picks"):   # v188: 6点すべて150倍以上
        return dict(base, flag=False, reason="買い目6点がすべて%.0f倍以上＝大穴だけなので見送り（v188）" % _FORM_PICK_ODDS_MAX)
    return dict(base, flag=True,
                reason=("1着＝1号艇／2着＝%s号艇(展示最速%d号艇とその内隣)／3着＝総合力上位3艇 の6点（150倍以上は除く）。"
                        "板の最人気が%.1f倍＝一桁なしの割れたレースで、8点平均EV %.2f・"
                        "買い目の最低%.1f倍＝外枠2着が安く売られている。"
                        % ("/".join(str(x) for x in second), fast, board_min, ev1, mn)))


def mkt1_view(boats, odds_map):
    """v94: 3連単オッズ板から『市場が1号艇1着をいくらに見ているか』を合成する。記録のみ。
    1-x-y 20点のオッズの逆数和 q = Σ1/odds が市場の1号1着の値段(控除込み)。合成単勝オッズ = 1/q。
    モデルのP(1着=1号) × 合成単勝オッズ が、1号1着に賭けたときの期待値。"""
    if not odds_map:
        return {"flag": False, "reason": "オッズ未取得"}
    q = 0.0; got = 0
    for x in range(2, 7):
        for y in range(2, 7):
            if y == x:
                continue
            o = odds_map.get("1-%d-%d" % (x, y))
            try:
                o = float(o) if o is not None else None
            except (TypeError, ValueError):
                o = None
            if o and o > 0:
                q += 1.0 / o; got += 1
    if got < 20 or q <= 0:
        return {"flag": False, "reason": "1号艇1着の20点が揃わない(%d点)" % got}
    try:
        power = predict_power(boats)
    except Exception:
        return {"flag": False, "reason": "総合力の算出に失敗"}
    syn = 1.0 / q                      # 合成単勝オッズ(控除込み＝実際に払い戻される倍率)
    p1 = float(power.get(1, 0.0))
    ev = p1 * syn
    return {"flag": True, "syn": round(syn, 2), "mkt_p1": round(q * 100, 1),
            "model_p1": round(p1 * 100, 1), "ev": round(ev, 3), "stake": _MKT1_UNIT,
            "buy": bool(ev >= 1.0),
            "reason": "市場の1号1着 %.1f%%(合成単勝%.2f倍) vs モデル %.1f%% → EV %.2f"
                      % (q * 100, syn, p1 * 100, ev)}


def fix1_pick(boats, odds_map, mode="pw"):
    """v93: 1着=1号艇固定・2着=2艇・3着=全 の8点。記録のみ(実弾ではない)。
    mode='pw' … 2着はモデル総合力の2位・3位。mode='ex' … 2着は展示最速艇とそのひとつ内側(藤田の原案)。
    ゲート: 1号艇が総合力1位 かつ 8点の較正後EV(1点あたり)が _FIX1_EV 以上。"""
    if not odds_map:
        return {"flag": False, "mode": mode, "reason": "オッズ未取得"}
    try:
        power = predict_power(boats)
    except Exception:
        return {"flag": False, "mode": mode, "reason": "総合力の算出に失敗"}
    if max(power, key=power.get) != 1:
        return {"flag": False, "mode": mode, "reason": "1号艇が総合力1位ではない"}
    if mode == "pw":
        second = sorted([f for f in range(2, 7)], key=lambda f: -power.get(f, 0))[:2]
    else:
        ex = {}
        for b in boats:
            try:
                ex[int(b["frame"])] = float(b.get("ex"))
            except (TypeError, ValueError):
                pass
        if len(ex) < 6:
            return {"flag": False, "mode": mode, "reason": "展示タイム未取得"}
        best = min(ex[f] for f in range(2, 7))
        fast = max(f for f in range(2, 7) if ex[f] == best)   # 同率なら外枠を採る(藤田の読み方)
        second = sorted({fast, fast - 1} & set(range(2, 7)))
    if not second:
        return {"flag": False, "mode": mode, "reason": "2着候補なし"}
    tri = trifecta_probs_pl(power)
    picks = []; ev_sum = 0.0; miss = 0
    for s in second:
        for t in range(2, 7):
            if t == s:
                continue
            cs = "1-%d-%d" % (s, t)
            o = (odds_map or {}).get(cs)
            try:
                o = float(o) if o is not None else None
            except (TypeError, ValueError):
                o = None
            p = tri.get((1, s, t), 0.0)
            ev = (calib_p(p) * o) if o else None
            if ev is None:
                miss += 1
            else:
                ev_sum += ev
            picks.append({"combo": cs, "P": round(p, 4), "odds": o,
                          "ev": (round(ev, 2) if ev is not None else None), "stake": _FIX1_UNIT})
    if miss or not picks:
        return {"flag": False, "mode": mode, "reason": "オッズ欠けのため判定不能"}
    ev1 = ev_sum / len(picks)
    if ev1 < _FIX1_EV:
        return {"flag": False, "mode": mode, "ev1": round(ev1, 2), "second": second,
                "reason": "8点の較正後EV %.2f が %.1f 未満(＝1着は堅いがオッズが付いていない)" % (ev1, _FIX1_EV)}
    return {"flag": True, "mode": mode, "second": second, "picks": picks,
            "ev1": round(ev1, 2), "total": _FIX1_UNIT * len(picks),
            "reason": "1着1号艇固定・2着%s・3着全の%d点。1点あたり較正後EV %.2f。記録のみ。"
                      % ("/".join(str(x) for x in second), len(picks), ev1)}


# v69(2026-09-16 ユーザ指示): C案(中オッズEV)の「厳選」候補を影バケットとして記録する。お金は入れない。
#   ライブ9/08〜9/15(721R・1,328点)の後付け分析で良く見えた2条件。ただし8月の別5日(535R・本番ロジック再現)
#   では 「EV1位＋EV≥2.0」174.5%→81.8% / 「候補2〜3点」113.0%→104.0% と崩れる or 弱まる＝まだ偽物と区別できない。
#   よって実弾C案(早い者順10R・全点)は変更せず、同じ候補から派生させた集計だけを並走させる。
#   派生のみ＝新しい記録項目は不要で、midev が記録された 9/08 以降の全レースに遡って集計できる。
#   昇格の目安: 100レース超 かつ 大穴3本抜き90%超 かつ 過去オッズ(ポセイドン最終オッズ)の別期間でも100%超。
_MIDEV_SHADOWS = (
    ("midev_ev1ev2", "EV1位の1点だけ＋EV≥2.0"),
    ("midev_n23", "候補が2〜3点のレースだけ（全点）"),
    ("midev_sel", "EV1位＋EV≥2.0＋オッズ≥30倍＋候補2組以上"),
    # v82(2026-09-19): 現行selのゲートを1つずつ外して測り直した結果の3本。記録のみ。
    #   ライブ990R(9/08〜9/18)で「オッズ≥30」は切る側が負けておらず、外したほうが
    #   レース数279(+67)・的中率6.1%(+0.4pt)・95%下限137%(+8pt)・9/16〜18も163%(vs146%)と全項目で上。
    #   代わりに効いたのは「EV1位と2位の差」で、差<0.5を切る側は大穴3本抜き63.0%と明確に負け。
    ("midev_ev2n2", "EV1位＋EV≥2.0＋候補2組以上（オッズ条件なし）"),
    ("midev_ev2h1", "同＋頭が1号艇"),
    ("midev_ev2gap", "EV1位＋EV≥2.0＋候補2組以上＋EV1位と2位の差≥0.5"),
    # v91: 本命オッズ帯で切ったC案(全点)。買い目の作り方は変えず、レースを選ぶだけ。
    ("midev_fav825", "本命オッズ8〜25倍のレースだけ・全点(昇格候補)"),
    ("midev_fav2540", "本命オッズ25〜40倍のレースだけ・全点"),
    ("midev_favlo", "本命オッズ&lt;8倍=ガチガチ・全点(切る側)"),
    ("midev_favhi", "本命オッズ&ge;40倍=大荒れ確定・全点(切る側)"),
)
_MIDEV_FAV_BANDS = {
    "midev_fav825": (8.0, 25.0),
    "midev_fav2540": (25.0, 40.0),
    "midev_favlo": (0.0, 8.0),
    "midev_favhi": (40.0, float("inf")),
}
_MIDEV_SH_GAP = 0.5

# v84(2026-09-19 藤田指示「A案の5連敗ストップを外して」):
#   A案の「その日5連敗したらその日は終了」を無効化し、安定型フラットを実弾にする。
#   根拠(ライブ台帳 8/28〜9/18・安定型118本を4点均等1,000円で再精算):
#     各日の中で「結果の並び順だけ」をシャッフルして同じルールを当てる検定(各2,000回)で、
#     3連敗 p=0.55 / 4連敗 p=0.84 / 5連敗 p=0.64 / 6連敗 p=0.71 ＝ どれも偶然と区別できない。
#     実収支も ストップ無し +176,000円 → 5連敗ストップ +150,300円 と減っていた。
#     そもそも「1日の的中本数のばらつき」も偶然と区別できず(p=0.15)、連敗がかたまる証拠が無い。
#   過去BT(7か月)では効いて見えたルールだが、ライブでは再現しなかった。
#   None=ストップ無し。数字(5など)を入れれば元に戻る。集計側(uv_stable_stop)は記録として残す。
_A_STOP_N = None
_MIDEV_SH_EV = 2.0
# v72(2026-09-16 ユーザ指示「今日から買いで表示」): EV1位＋EV≥2.0 をさらに「レース前に分かる特徴」で絞る。
#   ライブ9/08〜15(278R)と別期間8/20〜9/05の17日(658R・ポセイドン最終オッズで本番 midev_pick 再生成)の両方で
#   切る側が一貫して負けていた2条件を採用:
#     オッズ<30倍: ライブ65.5% / 別期間68.3%   候補(EV≥1.5)が1組だけ: 108.5% / 49.2%
#   採用後: ライブ153R 238.0%(大穴3本抜き123.2%) / 別期間368R 124.8%(88.0%)・別期間1日抜き17/17日改善。
#   ただし的中は各10〜16本、別期間の大穴3本抜きは90%未満＝勝ち証明ではない。24通り試した中から選んだ点にも注意。
#   ポセイドン本命との一致は外部データ(前夜GitHub保存)に依存するので買い条件には入れず「◎印＋記録」に留める。
_MIDEV_SEL_ODDS = 30.0
# v71(2026-09-16 ユーザ指示): 画面のC案は「EV1位＋EV≥2.0」の1点だけを表示する。
#   記録(uv_json.midev の全候補・1日10R上限の live フラグ)は従来どおり全部残す＝元条件との比較検証は継続。
#   None に戻せば v70 以前の表示(全点・早い者順10R)に戻る。
# v83(2026-09-19 藤田指示「切り替えて」): "midev_sel" から「オッズ≥30倍」条件を外した
#   "midev_ev2n2" に変更。ライブ990R(9/08〜9/18)で測り直したところ、オッズ≥30で切っている側が
#   負けておらず、外すと レース数 212→279 / 的中率 5.7→6.1% / 大穴3本抜き 164.4→165.2% /
#   日単位ブートストラップ95%下限 129→137% / v72デプロイ後の9/16〜18も 145.6→163.1% と全項目で上。
#   条件を「緩める」方向＝選択バイアスの向きが逆なので、絞り込み案(ev2h1/ev2gap)より安全と判断。
#   絞り込み案2本は記録のみで並走中。戻すときは "midev_sel" に書き戻すだけ。
# v88(2026-09-20 藤田指示「今すぐ切り替えて」): "midev_ev2n2" → "midev_ev2gap"。
#   EV1位と2位の差(gap)≥0.5 を追加。ライブ midev 1,077R(9/08〜9/19)で測定:
#     買い 307R→147R / 的中率 5.5%→6.8% / 大穴3本抜き 150.2%→168.0% /
#     上位3日除外 121.5%→142.6% / 日ブロック95%下限 129%→157%
#   切られる側(gap<0.5, 160R・的中7)は 大穴3本抜き55.9%・上位3日除外59.0% と明確に負け＝
#   「良いものを選ぶ」ではなく「悪いものを捨てる」側に効果が出ている。
#   閾値を0.2〜0.6で動かしても的中率・ROI・抜3が単調に改善(0.8以上は抜3が崩れるので採らない)。
#   前半6日300% / 後半6日241% と両期間で一貫。ただし的中10本・12日のみ＝96条件試した中の1つでもある。
#   1日の買いは約26R→約12R、投資は約5,200円→約2,400円。戻すときは "midev_ev2n2" に書き戻すだけ。
_MIDEV_DISPLAY = "midev_ev2gap"


def midev_shadow_picks(mv, name, r=None):
    """中オッズEVの買い目(mv)から影バケットの買い目を派生させる。対象外なら[]。
    v91: 本命オッズ帯のバケットは台帳の行(r)が要る(picks_json を見るため)。r が無ければ対象外。"""
    pk = (mv or {}).get("picks") or []
    if not pk:
        return []
    if name in _MIDEV_FAV_BANDS:
        if r is None:
            return []
        fo = _fav_odds(r)
        if fo is None:
            return []
        lo, hi = _MIDEV_FAV_BANDS[name]
        return list(pk) if (lo <= fo < hi) else []
    if name == "midev_ev1ev2":
        top = max(pk, key=lambda p: _fnum(p.get("ev")))   # picks はEV降順だが念のためmax
        return [top] if _fnum(top.get("ev")) >= _MIDEV_SH_EV else []
    if name == "midev_n23":
        return list(pk) if len(pk) in (2, 3) else []
    if name == "midev_sel":
        top = max(pk, key=lambda p: _fnum(p.get("ev")))
        ok = (_fnum(top.get("ev")) >= _MIDEV_SH_EV and _fnum(top.get("odds")) >= _MIDEV_SEL_ODDS and len(pk) >= 2)
        return [top] if ok else []
    if name in ("midev_ev2n2", "midev_ev2h1", "midev_ev2gap"):
        if len(pk) < 2:
            return []
        ev_sorted = sorted(pk, key=lambda p: _fnum(p.get("ev")), reverse=True)
        top = ev_sorted[0]
        if _fnum(top.get("ev")) < _MIDEV_SH_EV:
            return []
        if name == "midev_ev2h1":
            head = str(top.get("combo") or "-").split("-")[0]
            if head != "1":
                return []
        if name == "midev_ev2gap":
            if _fnum(top.get("ev")) - _fnum(ev_sorted[1].get("ev")) < _MIDEV_SH_GAP:
                return []
        return [top]
    return []


_POS_HEAD_CACHE = {}


def poseidon_head(hd, jcd, rno):
    """ポセイドン(前夜取得)のAI予想で確率1位の組の1着艇。取れなければ None。
    過去日は1回取れたら保持、当日分は取れなければ10分後に再取得。"""
    hd = str(hd)
    ent = _POS_HEAD_CACHE.get(hd)
    now_t = time.time()
    if ent is None or (ent[0] is None and now_t - ent[1] > 600):
        heads = None
        js = _gh_json("poseidon/%s.json" % hd)
        if isinstance(js, dict) and js:
            heads = {}
            for k, v in js.items():
                if not isinstance(v, dict) or not v:
                    continue
                best = max(v.items(), key=lambda kv: _fnum(kv[1][0] if isinstance(kv[1], list) else kv[1]))
                heads[k] = str(best[0])[0]
        ent = (heads, now_t)
        _POS_HEAD_CACHE[hd] = ent
    heads = ent[0]
    if not heads:
        return None
    try:
        return heads.get("%d_%d" % (int(float(jcd)), int(float(rno))))
    except (TypeError, ValueError):
        return None


def midev_pos_agree(r, pick):
    """厳選の1点の1着艇が、ポセイドン本命(確率1位の組)の1着艇と同じか。True/False/None(データ無し)。"""
    h = poseidon_head(r.get("date"), r.get("jcd"), r.get("rno"))
    if h is None or not pick:
        return None
    return str(pick.get("combo", ""))[:1] == h


def midev_shadow_result(r, mv, name):
    """影バケットの (買い目, 投資, 払戻, 精算済か)。払戻は本体midevの精算結果から派生(的中は最大1点)。"""
    sub = midev_shadow_picks(mv, name, r)
    if not sub:
        return [], 0.0, 0.0, False
    stake = sum(_fnum(p.get("stake")) for p in sub)
    settled = (r.get("status") == "settled" and str(mv.get("hit", "")) != "" and bool(r.get("win_combo")))
    ret = 0.0
    if settled and str(mv.get("hit")) == "1":
        wc = str(r.get("win_combo"))
        if any(p.get("combo") == wc for p in sub):
            ret = _fnum(mv.get("ret"))
    return sub, stake, ret, settled


@app.get("/api/trifecta")
def api_trifecta(jcd: int = Query(...), rno: int = Query(...), hd: str = Query(...)):
    try:
        data = fetch_openapi(hd)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"openapi取得失敗: {e}"}, status_code=502)
    race = find_race(data, jcd, rno)
    if race is None:
        return JSONResponse({"ok": False, "error": "該当レースが見つかりません"}, status_code=404)
    boats = extract_boats(race)
    odds_map = fetch_trifecta_odds(jcd, rno, hd)
    res = trifecta_pick(boats, odds_map)
    res.update({"ok": True, "jcd": jcd, "rno": rno, "hd": hd,
                "odds_status": "ライブ（boatrace.jp）" if odds_map else "オッズ未取得（購入時に公式で最終確認）"})
    return res


_TRIFECTA_HTML = """<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>3連単 的中率重視</title>
<style>
:root{--bg:#f4f6f9;--card:#fff;--line:#dbe2ea;--buy:#1c7a38;--skip:#8a97a5;--ink:#1a2330;--sub:#5c6b7a;--accent:#b8860b}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"Hiragino Kaku Gothic ProN",sans-serif;padding:16px;max-width:820px;margin:0 auto}
h1{font-size:22px;margin:.2em 0}.sub{color:var(--sub);font-size:13px;line-height:1.6}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}.bar a,.btn{display:inline-block;padding:8px 12px;border-radius:10px;background:#eef2f7;color:#22303f;text-decoration:none;font-size:13px;border:1px solid var(--line);cursor:pointer}
.btn{background:var(--accent);color:#fff;border:none;font-weight:700}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px;margin-top:14px}
label{font-size:12px;color:var(--sub);margin-right:4px}input,select{padding:8px;border:1px solid var(--line);border-radius:8px;font-size:15px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:end}
.verdict{font-size:20px;font-weight:800;margin:2px 0}.buy{color:var(--buy)}.skip{color:var(--skip)}
.stars{color:var(--accent);font-size:18px;letter-spacing:2px}
table{width:100%;border-collapse:collapse;margin-top:8px}th,td{border-bottom:1px solid var(--line);padding:8px;font-size:14px;text-align:center}
th{color:var(--sub);font-weight:600;font-size:12px}.combo{font-weight:800;font-size:16px}
.tsub{color:var(--sub);font-size:12px}.big{font-size:17px;font-weight:800}
.note{background:#fff8e6;border:1px solid #f0e2b8;border-radius:10px;padding:10px;font-size:12.5px;color:#6b5a1f;margin-top:10px}
</style></head><body>
<h1>&#127919; 3連単 的中率重視</h1>
<div class="sub">自信度の高いレースだけを買い、それ以外は<b>見送り</b>。半年超BTの最適設定＝<b>自信度上位約5%・5点・総額1000円</b>を適用。
<br>順位付けは本サイト共通の焼き込みモデル→Plackett-Luceで120通り。BT実績は的中≒48%/回収≒83%（研究用GBDTでの数値、ライブは近似）。</div>
<div class="bar"><a href="/final">&#128337; 締切5分前 自動判定</a><a href="/undervalue">&#127775; 過小評価キー</a><a href="/today">今日の高オッズEV</a><a href="/dashboard">成績</a><a href="/highodds">2連単 手動判定</a></div>
<div class="card">
  <div class="row">
    <div><label>場</label><br><select id="jcd">
      <option value="1">桐生</option><option value="2">戸田</option><option value="3">江戸川</option><option value="4">平和島</option>
      <option value="5">多摩川</option><option value="6">浜名湖</option><option value="7">蒲郡</option><option value="8">常滑</option>
      <option value="9">津</option><option value="10">三国</option><option value="11">びわこ</option><option value="12">住之江</option>
      <option value="13">尼崎</option><option value="14">鳴門</option><option value="15">丸亀</option><option value="16">児島</option>
      <option value="17">宮島</option><option value="18">徳山</option><option value="19">下関</option><option value="20">若松</option>
      <option value="21">芦屋</option><option value="22">福岡</option><option value="23">唐津</option><option value="24">大村</option></select></div>
    <div><label>R</label><br><input id="rno" type="number" min="1" max="12" value="1" style="width:70px"></div>
    <div><label>日付</label><br><input id="hd" type="date"></div>
    <div><button class="btn" onclick="go()">判定する</button></div>
  </div>
  <div class="tsub" style="margin-top:8px">締切直前に押すほどオッズが最終値に近づきます。</div>
</div>
<div id="out"></div>
<div class="note">⚠ 控除率25%の壁は不変で、これは勝ちを保証しません（BTでも回収率は100%未満）。「当てにいく」用途で見送りを効かせ、通算成績を前向きに記録して検証する道具です。オッズは購入直前に公式で最終確認を。</div>
<script>
const $=id=>document.getElementById(id);
const jst=new Date(Date.now()+9*3600*1000);$("hd").value=jst.toISOString().slice(0,10);
function stars(n){return "★".repeat(n)+"☆".repeat(5-n);}
async function go(){
  $("out").innerHTML='<div class="card">判定中…</div>';
  const hd=$("hd").value.replaceAll("-","");
  const q=new URLSearchParams({jcd:$("jcd").value,rno:$("rno").value,hd:hd});
  try{
    const j=await (await fetch("/api/trifecta?"+q.toString())).json();
    if(!j.ok){$("out").innerHTML='<div class="card">取得できませんでした：'+(j.error||"")+'</div>';return;}
    let h='<div class="card">';
    if(j.decision==="買い"){
      h+='<div class="verdict buy">買い</div>';
    }else{
      h+='<div class="verdict skip">見送り</div>';
    }
    h+='<div class="stars">'+stars(j.stars)+' <span class="tsub">自信度'+(j.conf*100).toFixed(1)+'%</span></div>';
    h+='<div class="sub" style="margin-top:6px">本命：<b>'+j.honmei+'号艇</b>　'+j.reason+'</div>';
    if(j.decision==="買い"){
      h+='<table><tr><th>買い目</th><th>推定的中率</th><th>現在オッズ</th><th>購入金額</th><th>的中時の払戻</th></tr>';
      for(const p of j.picks){
        h+='<tr><td class="combo">'+p.combo+'</td><td>'+p.hit_pct+'%</td><td>'+(p.odds!=null?p.odds+'倍':'<span class=tsub>—</span>')+'</td><td>'+p.stake+'円</td><td>'+(p.payout!=null?p.payout.toLocaleString()+'円':'<span class=tsub>要確認</span>')+'</td></tr>';
      }
      h+='</table>';
      h+='<div class="sub" style="margin-top:8px">合計購入金額：<span class="big">'+j.total.toLocaleString()+'円</span>　'
        +'この5点で当たる推定確率：<span class="big">'+j.hit_sum_pct+'%</span>　'
        +'<span class="tsub">オッズ取得：'+j.odds_status+'</span></div>';
    }
    h+='</div>';
    $("out").innerHTML=h;
  }catch(e){$("out").innerHTML='<div class="card">エラー：'+e+'</div>';}
}
</script></body></html>"""


@app.get("/trifecta", response_class=HTMLResponse)
def trifecta_page():
    return _TRIFECTA_HTML


# ==================== 締切5分前 最終判定カード（/final）====================
# v136: 本体はキャッシュ生成用に改名（ルートは下の final_page）
_PM_ON = True   # v204
_PAIRS_MEMO = {"key": None, "d": {}}   # v204
# ============ v213(2026-11-12 藤田「アップロードしてから反映されるまで5分以上かかる」) ============
#   入れ替え直後の最初の画面作りが重い（手元で約50秒＝うち約41秒が7日より前の行の「通算」計算。Renderはさらに遅い）。
#   → v204 の「7日より前の行の (投資, 払戻) の覚え」をディスク（_TRI_DIR＝/var/data）に保存し、入れ替え後に読み直して使い回す。
#     案ごとの関数の中身（コード）が変わっていたら、その案だけ計算し直す（数字は変わらない）。台帳（過去ぶん）が変われば全部計算し直す。
#   → さらに、最後に作った画面もディスクに保存し、入れ替え直後は作り直しが終わるまでそれを出す（上に「作り直し中」と表示）。
#   _PM_DISK_ON=False で v212 と同じ動き。
_PM_DISK_ON = True
_PM_DISK_STATE = {"loaded_key": None, "disk": {}, "dirty": False, "ch": {}}


def _pm_codehash(fn):
    try:
        import hashlib as _hl
        c = fn.__code__
        parts = [c.co_code, repr(c.co_names).encode(), repr(c.co_varnames).encode(),
                 repr([x for x in c.co_consts if isinstance(x, (str, int, float, bool, type(None), tuple))]).encode()]
        for x in c.co_consts:
            if hasattr(x, "co_code"):
                parts.append(x.co_code)
        return _hl.md5(b"|".join(parts)).hexdigest()[:12]
    except Exception:
        return None


def _pm_disk_path():
    return os.path.join(_TRI_DIR, "pairs_memo_v213.pkl")


def _pm_disk_load(key):
    if not _PM_DISK_ON or _PM_DISK_STATE["loaded_key"] == key:
        return
    _PM_DISK_STATE.update(loaded_key=key, disk={})
    try:
        import pickle as _pk
        with open(_pm_disk_path(), "rb") as f:
            obj = _pk.load(f)
        if obj.get("key") == key:
            _PM_DISK_STATE["disk"] = obj.get("d") or {}
            print("[v213] 通算の覚えをディスクから読み込み %d件" % len(_PM_DISK_STATE["disk"]), flush=True)
    except Exception as _e:
        print("[v213] 通算の覚えの読み込みなし: %r" % (_e,), flush=True)


def _pm_disk_save():
    if not (_PM_DISK_ON and _PM_DISK_STATE["dirty"] and _PAIRS_MEMO.get("key") is not None):
        return
    try:
        import pickle as _pk
        d = {}
        for mk, v in _PAIRS_MEMO["d"].items():
            ch = _PM_DISK_STATE["ch"].get(mk)
            if ch:
                d[(mk, ch)] = v
        tmp = _pm_disk_path() + ".tmp"
        with open(tmp, "wb") as f:
            _pk.dump({"key": _PAIRS_MEMO["key"], "d": d}, f)
        os.replace(tmp, _pm_disk_path())
        _PM_DISK_STATE["dirty"] = False
    except Exception as _e:
        print("[v213] 通算の覚えの保存失敗: %r" % (_e,), flush=True)


# ============ v261(2026-12-08 藤田「出走表　オッズ　展開　もタブにあるでしょ　それがみやすいから　買い目は今のシステムの独自アルゴリズムで作成して　今までの案はそのまま買い目に出すよ」) ============
#   /final のレースカードを「出走表／オッズ／展開／買い目」のタブで切り替える（ポセイドンのレースページの形）。表示だけ。
#   ・出走表＝今までの6艇の表と進入（変更なし）／買い目＝今までのカードの買い目・黄色い枠・結果（変更なし）
#   ・オッズ＝締切前に記録した最新の3連単（1着の艇ごと）と2連単。今のカードで買う目に色を付ける。
#   ・展開＝1M展開（誰がどの決まり手で1着になるか）と枠別成績。1着の確率は実践データの着順確率（v240・枠込み）で、
#     それを選手のコース別の決まり手の割合（data/kimarite_stats.json・tools/kimarite_stats.py が毎晩足す）で分けたもの。
#   選んだタブは端末に覚えさせ、30秒ごとの自動更新の後も同じタブを出す。買い目・判定・台帳・通知は何も変えない。
_FT_ON = True
_KM_CACHE = {"d": None, "t": 0.0, "prior": None}
_KM_K = 10.0   # 決まり手の割合を全体の平均に寄せる強さ（1着10回ぶん）
_TRI_LAST = {}   # v261: (hd, jcd, rno) -> {"tri": {組: 倍}, "mins": 締切何分前, "ts": 時刻}
_TRI_LAST_LOADED = set()
_FT_INFO = {}   # v261: (jcd, rno) -> _boat_info の結果（その回の画面作りで出走表のタブが計算したもの）
_FT_TABS = (("hyo", "&#128203; 出走表"), ("odds", "&#165; オッズ"), ("ten", "&#128202; 展開"), ("kai", "&#127919; 参考"))
_FT_CSS = (".ft-real{width:100%;font-size:13px}.ft-real th,.ft-real td{padding:6px 4px!important;white-space:normal}.ft-real tr>:nth-child(5){display:none}"
           ".ftabs{display:flex;gap:4px;margin:8px 0 4px;background:#eef1f5;border-radius:10px;padding:3px}"
           ".ftabs a{flex:1;text-align:center;padding:6px 0;border-radius:8px;font-size:13px;color:#5c6b7a;cursor:pointer;"
           "text-decoration:none;white-space:nowrap;user-select:none}"
           "html:not([data-ft]) .ftabs a.t-hyo,html[data-ft=hyo] .ftabs a.t-hyo,html[data-ft=odds] .ftabs a.t-odds,"
           "html[data-ft=ten] .ftabs a.t-ten,html[data-ft=kai] .ftabs a.t-kai{background:#fff;color:#1f5fa8;font-weight:800;"
           "box-shadow:0 1px 2px rgba(0,0,0,.12)}"
           "html:not([data-ft]) .ft-sec:not(.ft-hyo),html[data-ft=hyo] .ft-sec:not(.ft-hyo),html[data-ft=odds] .ft-sec:not(.ft-odds),"
           "html[data-ft=ten] .ft-sec:not(.ft-ten),html[data-ft=kai] .ft-sec:not(.ft-kai){display:none}"
           ".ftod{display:flex;flex-wrap:wrap;gap:6px}.ftod .blk{border:1px solid #e3e8ee;border-radius:8px;padding:3px 6px;min-width:96px}"
           ".ftod .row{display:flex;justify-content:space-between;gap:8px;font-size:12px;font-variant-numeric:tabular-nums;line-height:1.55}"
           ".ftod .row.buy{background:#fff1b8;border-radius:4px;font-weight:800}"
           ".ftten td,.ftten th{padding:2px 6px;font-size:12px;text-align:center;border-top:1px solid #eef1f4;font-variant-numeric:tabular-nums}"
           ".ftten th{color:#8a97a5;font-weight:600}"
           ".ftai{margin-top:12px;border-top:1px dashed #d9d2c4;padding-top:10px}.ftai-h{font-weight:800;font-size:14px;margin-bottom:4px}"
           ".ftai-t{border-collapse:collapse;width:auto;margin:0}.ftai-t th,.ftai-t td{padding:3px 10px;font-size:12.5px;text-align:right;border-bottom:1px solid #f0ebe1;font-variant-numeric:tabular-nums}"
           ".ftai-t th{color:#8a97a5;font-weight:600;font-size:11px}.ftai-t td span+span{margin-left:2px}.ftai-buy td{background:#fbf1d6;font-weight:700}"
           ".ftai-tag{display:inline-block;margin-left:6px;font-size:10px;font-weight:800;color:#fff;background:#1f5c3b;border-radius:999px;padding:1px 7px;vertical-align:middle}")
_FT_HEAD_JS = ("<script>try{var _t=localStorage.getItem('ftab');if(_t)document.documentElement.setAttribute('data-ft',_t)}catch(e){}"
               "function ftab(k,el){var y=el?el.getBoundingClientRect().top:null;document.documentElement.setAttribute('data-ft',k);"
               "if(y!==null){var d=el.getBoundingClientRect().top-y;if(d)window.scrollBy(0,d);}"   # v280: 押したタブを同じ高さに保つ
               "try{localStorage.setItem('ftab',k)}catch(e){}}</script>")


# ============ v262(2026-12-08 藤田「タブがわかりにくい　このサイトをもっとオシャレで見やすい高級な感じにしたい」) ============
#   /final の見た目だけを変える（黒に近い紺×金・アイボリーの背景・見出しは明朝体・カードは白に柔らかい影・タブは選んだものが黒地に金文字）。
#   6艇の表・棒グラフ・艇番の色・数字は変えない。_LUX_ON=False で v261 と同じ見た目。
_LUX_ON = True
_LUX_CSS = """
body.hx{background:#f5f2ec;color:#1c1e25;font-family:"Hiragino Sans","Hiragino Kaku Gothic ProN","BIZ UDPGothic","Noto Sans JP",sans-serif;-webkit-font-smoothing:antialiased;letter-spacing:.01em}
body.hx .hx-head{background:linear-gradient(135deg,#121419 0%,#1f222b 60%,#2a2620 100%);color:#efe6d4;border-bottom:0;box-shadow:inset 0 -1px 0 #b8955a,0 10px 30px rgba(18,20,25,.18);padding:22px 32px 20px}
body.hx .hx-h1{font-family:"Hiragino Mincho ProN","Yu Mincho","Noto Serif JP",serif;font-size:26px;font-weight:600;letter-spacing:.08em;color:#f3ead7}
body.hx .hx-sub{color:#a99f8c;font-size:12px;letter-spacing:.04em}
body.hx .hx-kpis span{color:#a99f8c;font-size:10.5px;letter-spacing:.12em}
body.hx .hx-kpis b{color:#e8d7ae;font-family:"SF Mono",ui-monospace,Menlo,monospace;font-weight:600;font-size:24px}
body.hx .hx-kpis b.hx-minus{color:#f19a8c}
body.hx .hx-kpis b.hx-plus{color:#16181e;background:linear-gradient(135deg,#e9d6a6,#c8a463);border-radius:6px;padding:0 8px}
body.hx .hx-nav a{background:rgba(255,255,255,.04);color:#e9dcc0;border:1px solid rgba(216,193,147,.45);border-radius:999px;padding:9px 16px;font-weight:600;letter-spacing:.04em;transition:all .15s}
body.hx .hx-nav a:hover{background:rgba(216,193,147,.14)}
body.hx .hx-nav a.hx-btn{background:linear-gradient(135deg,#e2cb95,#b8955a);color:#16181e;border-color:transparent}
body.hx .hx-main{max-width:1280px;padding:24px 28px 56px}
body.hx .hx-sec{margin-top:34px}
body.hx .hx-sec h2{font-family:"Hiragino Mincho ProN","Yu Mincho","Noto Serif JP",serif;font-weight:600;font-size:22px;letter-spacing:.06em;color:#1c1e25;padding-left:14px;border-left:3px solid #b8955a;line-height:1.3}
body.hx .hx-sec h2 small{font-family:"Hiragino Sans","Hiragino Kaku Gothic ProN",sans-serif;color:#8b8476;letter-spacing:0}
body.hx .hx-list,body.hx .hx-tablewrap,body.hx .hx-wcard{background:#fff;border:1px solid #e6dfd2;border-radius:16px;box-shadow:0 1px 2px rgba(28,30,37,.04),0 10px 28px rgba(28,30,37,.05)}
body.hx .hx-row{border-top:1px solid #efe9de}
body.hx .hx-buy{background:linear-gradient(90deg,#fbf2dd,#fffaf0);box-shadow:inset 4px 0 0 #b8955a}
body.hx .hx-skiprow{background:#f6f4f0;color:#8b8476}
body.hx .hx-st-buy{color:#8a6a2c}
body.hx table.hx-table th{background:#f3eee4;color:#6b6457;letter-spacing:.06em}
body.hx table.hx-table td{border-bottom:1px solid #f0ebe1}
body.hx details.hx-fold{background:#fff;border:1px solid #e6dfd2;border-radius:16px;box-shadow:0 1px 2px rgba(28,30,37,.04),0 10px 28px rgba(28,30,37,.05)}
body.hx details.hx-fold>summary b{font-family:"Hiragino Mincho ProN","Yu Mincho",serif;font-weight:600;letter-spacing:.06em}
body.hx .fcard{background:#fff;border:1px solid #e6dfd2;border-radius:18px;padding:18px 20px 16px;margin-top:16px;box-shadow:0 1px 2px rgba(28,30,37,.04),0 12px 32px rgba(28,30,37,.06)}
body.hx .fcard .ct{font-family:"Hiragino Mincho ProN","Yu Mincho","Noto Serif JP",serif;font-size:21px;font-weight:600;letter-spacing:.06em}
body.hx .fcard .big{font-size:18px;letter-spacing:.06em}
body.hx .fcard .big.buy{color:#fff;background:linear-gradient(135deg,#2f7d52,#1f5c3b);padding:5px 14px;border-radius:999px;box-shadow:0 4px 12px rgba(31,92,59,.25)}
body.hx .fcard .big.skip{color:#9a9386;background:#f3f0ea;padding:5px 14px;border-radius:999px;font-weight:600}
body.hx .ftabs{display:flex;gap:0;margin:14px 0 10px;background:#f3efe7;border:1px solid #e6dfd2;border-radius:14px;padding:4px}
body.hx .ftabs a{flex:1;text-align:center;padding:10px 0;border-radius:10px;font-size:14px;font-weight:700;color:#6b6457;letter-spacing:.06em;transition:background .15s,color .15s}
body.hx .ftabs a:hover{background:rgba(184,149,90,.12);color:#1c1e25}
html:not([data-ft]) body.hx .ftabs a.t-hyo,html[data-ft=hyo] body.hx .ftabs a.t-hyo,html[data-ft=odds] body.hx .ftabs a.t-odds,html[data-ft=ten] body.hx .ftabs a.t-ten,html[data-ft=kai] body.hx .ftabs a.t-kai{background:linear-gradient(135deg,#1c1e25,#30333d);color:#ead9b0;box-shadow:0 4px 12px rgba(28,30,37,.25),inset 0 -2px 0 #b8955a}
body.hx .ftod .blk{border-color:#ece6db;border-radius:12px;background:#fffdf9}
body.hx .ftod .row.buy{background:linear-gradient(90deg,#f4e2b4,#fbf1d6)}
body.hx .nvbar{background:rgba(245,242,236,.92);backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);border-bottom:1px solid #e6dfd2}
body.hx .nvbar button,body.hx .nvbar select{border:1px solid #b8955a;color:#6e5426;background:#fff;border-radius:999px;font-weight:700}
body.hx .nvbar button.pri{background:linear-gradient(135deg,#1c1e25,#30333d);color:#ead9b0;border-color:#1c1e25}
body.hx .nvfab{background:linear-gradient(135deg,#1c1e25,#30333d);color:#ead9b0;box-shadow:0 8px 24px rgba(28,30,37,.35),inset 0 -2px 0 #b8955a;border-radius:999px}
body.hx .fcard.nvnext{outline:2px solid #b8955a;outline-offset:3px}
"""


def _tri_last_note(hd, jcd, rno, tri, mins):
    """v261: 締切前の最新の3連単を覚える（オッズのタブ用）。"""
    try:
        if tri and mins is not None and float(mins) >= 0:
            _TRI_LAST[(str(hd), int(jcd), int(rno))] = {"tri": dict(tri), "mins": float(mins), "ts": _tri_now().strftime("%H:%M")}
    except Exception:
        pass


def _tri_last_get(hd, jcd, rno):
    """v261: 覚えた3連単。入れ替え直後で無ければ、今日の記録ファイル（oddsts）から1回だけ読み直す。"""
    k = (str(hd), int(jcd), int(rno))
    if k in _TRI_LAST:
        return _TRI_LAST[k]
    if str(hd) not in _TRI_LAST_LOADED:
        _TRI_LAST_LOADED.add(str(hd))
        try:
            p = _SNAP_PATH.format(hd=hd)
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    for line in f:
                        if '"tri":{' not in line:
                            continue
                        try:
                            j = json.loads(line)
                        except Exception:
                            continue
                        m = j.get("mins")
                        if not j.get("tri") or m is None or float(m) < 0:
                            continue
                        kk = (str(hd), int(j["jcd"]), int(j["rno"]))
                        if kk not in _TRI_LAST or float(m) <= _TRI_LAST[kk]["mins"]:
                            _TRI_LAST[kk] = {"tri": j["tri"], "mins": float(m), "ts": str(j.get("ts", ""))[11:16]}
        except Exception as _e:
            print("[v261 tri_last]", _e, flush=True)
    return _TRI_LAST.get(k)


def _km_stats():
    """v261: data/kimarite_stats.json（GitHub の最新→無ければデプロイ時のファイル）。6時間キャッシュ。"""
    now_ = time.time()
    if _KM_CACHE["d"] is not None and now_ - _KM_CACHE["t"] < 6 * 3600:
        return _KM_CACHE["d"]
    d = None
    try:
        d = _gh_json("kimarite_stats.json")
    except Exception:
        d = None
    if not d:
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "kimarite_stats.json"), encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            d = None
    if d and d.get("stats"):
        K = d.get("keys") or []
        pri = {}
        for cs in d["stats"].values():
            for c, v in cs.items():
                t = pri.setdefault(c, [0] * len(K))
                for i, x in enumerate(v[:len(K)]):
                    t[i] += x
        _KM_CACHE["prior"] = {c: dict(zip(K, v)) for c, v in pri.items()}
        d = dict(d, _idx={k: i for i, k in enumerate(K)})
    _KM_CACHE["d"] = d or {}
    _KM_CACHE["t"] = now_
    return _KM_CACHE["d"]


def _km_row(tb, course):
    """v261: 選手のそのコースの決まり手の集計 dict（無ければ 0 の dict）。"""
    d = _km_stats() or {}
    K = d.get("keys") or []
    v = ((d.get("stats") or {}).get(str(tb)) or {}).get(str(int(course))) or []
    return {k: (v[i] if i < len(v) else 0) for i, k in enumerate(K)}


_KM_TECH = {1: (("nige", "イン逃げ"), ("other", "抜き・恵まれ")),
            2: (("sashi", "差し"), ("makuri", "まくり"), ("other", "抜き・恵まれ")),
            3: (("makuri", "まくり"), ("msashi", "まくり差し"), ("sashi", "差し"), ("other", "抜き・恵まれ"))}


def _km_techs(course):
    return _KM_TECH.get(int(course), _KM_TECH[3])


def _ft_names(rc):
    out = {}
    try:
        ents = []
        _collect_with_key(rc, "national_win_rate", ents)
        for e in ents:
            n = int(e.get("entry_number") or 0)
            if 1 <= n <= 6:
                out[n] = str(e.get("name") or "").replace("　", " ").split(" ")[0]
    except Exception:
        pass
    return out


def _ft_chip(f):
    bg, fg, bd = _BOAT_BG[int(f)]
    return ('<span style="display:inline-block;width:18px;height:18px;line-height:18px;border-radius:4px;text-align:center;'
            'font-weight:800;font-size:11px;background:%s;color:%s;border:1px solid %s">%d</span>' % (bg, fg, bd, int(f)))


def _ft_tenkai_html(rc, info=None):
    """v261: 1M展開（誰がどの決まり手で1着か）と枠別成績。表示だけ。"""
    if rc is None:
        return '<div class="tsub">出走表が取れていません</div>'
    info = info if info else _boat_info(rc)
    if len(info) != 6:
        return '<div class="tsub">出走表が取れていません</div>'
    km = _km_stats() or {}
    pri = _KM_CACHE.get("prior") or {}
    if not km.get("stats") or not pri:
        return '<div class="tsub">決まり手の集計（kimarite_stats.json）が読めませんでした</div>'
    names = _ft_names(rc)
    crs = {f: int((info.get(f) or {}).get("course") or f) for f in range(1, 7)}
    ex_known = all((info.get(f) or {}).get("course") for f in range(1, 7))
    p1 = {}
    for f in range(1, 7):
        jb = (info.get(f) or {}).get("jb")
        try:
            p1[f] = float(jb[0]) if jb else None
        except Exception:
            p1[f] = None
    if any(v is None for v in p1.values()):   # 実践データの確率が無いときは、コース全体の1着率で代わりにする
        for f in range(1, 7):
            pc = pri.get(str(crs[f])) or {}
            p1[f] = (pc.get("w", 0) / pc["n"]) if pc.get("n") else 1 / 6.0
        _src = "コース全体の1着率"
    else:
        _src = "実践データの1着確率（枠込み）"
    s = sum(p1.values()) or 1.0
    p1 = {f: v / s for f, v in p1.items()}
    scen = []
    for f in range(1, 7):
        c = crs[f]; tb = (info.get(f) or {}).get("toban")
        me = _km_row(tb, c) if tb else {}
        pc = pri.get(str(c)) or {}
        techs = _km_techs(c)
        pw = sum(pc.get(k, 0) for k, _ in techs) or 1
        mw = sum(me.get(k, 0) for k, _ in techs)
        for k, lab in techs:
            sh = (me.get(k, 0) + _KM_K * pc.get(k, 0) / pw) / (mw + _KM_K)
            scen.append((p1[f] * sh, f, lab))
    scen.sort(key=lambda x: -x[0])
    top = scen[:5]
    rest = max(0.0, 1.0 - sum(x[0] for x in top))
    t0 = top[0][0] if top else 0
    rel = ("堅い" if t0 >= 0.55 else "やや堅い" if t0 >= 0.40 else "やや混戦" if t0 >= 0.25 else "混戦")
    relc = {"堅い": "#1c7a38", "やや堅い": "#4a8f3c", "やや混戦": "#b8860b", "混戦": "#b23b3b"}[rel]
    h = ('<div style="margin-top:4px"><b>1M展開</b>　信頼度 <b style="color:%s">%s</b>'
         '<span class="tsub">　進入 %s</span></div>'
         % (relc, rel, ("%s（展示）" % "-".join(str(f) for f in sorted(range(1, 7), key=lambda g: crs[g])) if ex_known else "枠なりと仮定（展示前）")))
    h += '<div style="margin-top:4px">'
    for pr, f, lab in top:
        w = max(2, int(round(pr * 100 * 2.2)))
        h += ('<div style="display:flex;align-items:center;gap:6px;margin:2px 0;font-size:13px">%s'
              '<span style="min-width:132px">%s の%s</span>'
              '<span style="display:inline-block;height:10px;width:%dpx;background:%s;border-radius:3px"></span>'
              '<b style="font-variant-numeric:tabular-nums">%.0f%%</b></div>'
              % (_ft_chip(f), _html_mod.escape(names.get(f, "")), lab, w, _BOAT_BG[f][0] if f != 1 else "#9aa7b4", pr * 100))
    h += '<div class="tsub" style="margin:2px 0 0 24px">その他 %.0f%%</div></div>' % (rest * 100)
    # 枠別成績（そのコースでの選手の成績）
    rows = [("進入回数", None), ("1着率", "w"), ("逃げ率／逃がし率", "ng"), ("差され率", "sasare"), ("まくられ率", "makurare"),
            ("差し率", "sashi"), ("まくり率", "mk"), ("2連対率", "t2")]
    cells = {}
    for f in range(1, 7):
        c = crs[f]; tb = (info.get(f) or {}).get("toban")
        me = _km_row(tb, c) if tb else {}
        n = me.get("n", 0)
        def r_(x, _n=n):
            return ('%d%%' % round(x * 100.0 / _n)) if _n else '—'
        cells[f] = {None: ('%dコース<br><span class="tsub">%d回</span>' % (c, n)),
                    "w": r_(me.get("w", 0)),
                    "ng": (r_(me.get("nige", 0)) if c == 1 else r_(me.get("nigasi", 0))),
                    "sasare": (r_(me.get("sasare", 0)) if c == 1 else '<span class="tsub">—</span>'),
                    "makurare": (r_(me.get("makurare", 0)) if c == 1 else '<span class="tsub">—</span>'),
                    "sashi": ('<span class="tsub">—</span>' if c == 1 else r_(me.get("sashi", 0))),
                    "mk": ('<span class="tsub">—</span>' if c == 1 else r_(me.get("makuri", 0) + me.get("msashi", 0))),
                    "t2": r_(me.get("t2", 0))}
    h += ('<div style="overflow-x:auto;margin-top:8px"><table class="ftten" style="border-collapse:collapse">'
          '<tr><th style="text-align:left">枠別成績</th>%s</tr>' % "".join('<th>%s</th>' % _ft_chip(f) for f in range(1, 7)))
    for lab, k in rows:
        h += '<tr><th style="text-align:left;white-space:nowrap">%s</th>%s</tr>' % (lab, "".join('<td>%s</td>' % cells[f][k] for f in range(1, 7)))
    h += '</table></div>'
    h += ('<div class="tsub" style="margin-top:4px;font-size:11px">※1着の確率は%s。それを選手のそのコースでの決まり手の割合'
          '（集計 %s〜%s・少ない回数は全体の平均に寄せる）で分けたもの。逃げ率は1コース、逃がし率は2コース以上で1コースに逃げられた割合。'
          '表示だけで、買い目には使っていません。</div>'
          % (_src, str(km.get("start", ""))[:4] + "/" + str(km.get("start", ""))[4:6] + "/" + str(km.get("start", ""))[6:],
             str(km.get("asof", ""))[:4] + "/" + str(km.get("asof", ""))[4:6] + "/" + str(km.get("asof", ""))[6:]))
    return h


def _ft_odds_html(hd, jcd, rno, buys):
    """v261: 3連単（1着の艇ごと）と2連単の最新オッズ。buys＝このカードで買う目（色を付ける）。"""
    t = _tri_last_get(hd, jcd, rno)
    buys = set(buys or ())
    h = ""
    if t and t.get("tri"):
        tri = t["tri"]
        h += ('<div style="margin-top:4px"><b>3連単</b><span class="tsub">　締切%.0f分前（%s）時点・<span style="background:#fff1b8;padding:0 3px">黄色</span>＝このレースで買う目</span></div>'
              % (t.get("mins") or 0, t.get("ts") or ""))
        h += '<div class="ftod" style="margin-top:4px">'
        for a in range(1, 7):
            rows = []
            for b in range(1, 7):
                for c in range(1, 7):
                    if len({a, b, c}) < 3:
                        continue
                    cb = "%d-%d-%d" % (a, b, c)
                    o = _fnum(tri.get(cb))
                    col = ("color:#b23b3b;font-weight:800" if 0 < o < 10 else ("color:#8a97a5" if o >= 100 else ""))
                    rows.append('<div class="row%s"><span>%d-%d</span><span style="%s">%s</span></div>'
                                % (" buy" if cb in buys else "", b, c, col, ("%.1f" % o) if o else "—"))
            h += '<div class="blk"><div style="text-align:center;margin:2px 0">%s</div>%s</div>' % (_ft_chip(a), "".join(rows))
        h += '</div>'
    else:
        h += '<div class="tsub" style="margin-top:4px">3連単のオッズはまだ記録されていません（締切20分前ごろから記録）。</div>'
    e = _EX_LAST.get((str(hd), int(jcd), int(rno))) if isinstance(_EX_LAST, dict) else None
    if e and e.get("ex"):
        ex = e["ex"]
        h += ('<div style="margin-top:8px"><b>2連単</b><span class="tsub">　締切%.0f分前（%s）時点</span></div><div class="ftod" style="margin-top:4px">'
              % (e.get("mins") or 0, e.get("ts") or ""))
        for a in range(1, 7):
            rows = []
            for b in range(1, 7):
                if a == b:
                    continue
                cb = "%d-%d" % (a, b)
                o = _fnum(ex.get(cb))
                rows.append('<div class="row%s"><span>%d</span><span>%s</span></div>' % (" buy" if cb in buys else "", b, ("%.1f" % o) if o else "—"))
            h += '<div class="blk"><div style="text-align:center;margin:2px 0">%s</div>%s</div>' % (_ft_chip(a), "".join(rows))
        h += '</div>'
    return h


_FT_BUY_RE = re.compile(r'class="combo"[^>]*>(?:[^<]*?\s)?([1-6]-[1-6](?:-[1-6])?)\s*<')



# ============ v263(2026-12-08 藤田「タブになる買い目の中も独自の予想で２０個まで買い目と買い目のオッズを出して」) ============
#   「買い目」のタブの下に、独自予想（実践データの着順確率 v240・枠込み）で確率の高い3連単を20点まで、確率・最新オッズ・期待値つきで出す。
#   表示だけ。実際に買う案（上の表）・判定・金額・台帳は変えない。_AI20_ON=False で消える。
_AI20_ON = True
# v264(2026-12-08 藤田「買い目のタブに今まで出たのは今まで通り出走表に出して」): 今までの買い目・黄色い枠・結果を出走表のタブに戻す。
_FT_V264 = True
_AI20_N = 20


def _ft_ai20_html(hd, jcd, rno, info, buys):
    """v263: 独自予想の3連単 上位20点（確率・オッズ・期待値）。"""
    P = ((info or {}).get(1) or {}).get("_jbP") if info else None
    if not P:
        return ('<div class="ftai"><div class="ftai-h">独自予想（参考） <span class="tsub">上位%d点</span></div>'
                '<div class="tsub">展示前のため、まだ予想が出せません（展示がそろうと出ます）。</div></div>' % _AI20_N)
    t = _tri_last_get(hd, jcd, rno) or {}
    tri = t.get("tri") or {}
    top = sorted(((k, float(v)) for k, v in P.items() if v), key=lambda kv: -kv[1])[:_AI20_N]
    cum = 0.0
    rows = []
    for i, (cb, pr) in enumerate(top, 1):
        cum += pr
        o = _fnum(tri.get(cb))
        ev = (pr * o) if o else None
        evs = ("—" if ev is None else ('<b style="color:#1f5c3b">%.2f</b>' % ev if ev >= 1.0 else "%.2f" % ev))
        a, b, c = cb.split("-")
        cs = "".join(_ft_chip(int(x)) for x in (a, b, c))
        rows.append('<tr%s><td class="tsub">%d</td><td style="text-align:left;white-space:nowrap">%s%s</td><td>%.1f%%</td><td>%s</td><td>%s</td><td class="tsub">%.0f%%</td></tr>'
                    % (' class="ftai-buy"' if cb in buys else "", i, cs, ('<span class="ftai-tag">買い</span>' if cb in buys else ""),
                       pr * 100, (("%.1f倍" % o) if o else "—"), evs, cum * 100))
    od = (("締切%.0f分前（%s）のオッズ" % (t.get("mins") or 0, t.get("ts") or "")) if tri else "オッズはまだ記録されていません")
    return ('<div class="ftai"><div class="ftai-h">独自予想（参考） <span class="tsub">確率の高い3連単 上位%d点・%s</span></div>'
            '<div style="overflow-x:auto"><table class="ftai-t"><tr><th>順</th><th style="text-align:left">買い目</th><th>確率</th><th>オッズ</th><th>期待値</th><th>累計</th></tr>%s</table></div>'
            '<div class="tsub" style="font-size:11px;margin-top:4px">※確率は実践データの着順確率（枠込み・展示を反映）。期待値＝確率×オッズ（1.00以上が緑）。累計＝上から足した当たる確率。'
            '期待値は目安で、過去の検証（12/6）では期待値で選ぶ買い方は長期で回収100%%を超えていません。表示だけで、実際に買う案（上の表）とは別です。「買い」の印は今のカードで実際に買う目。</div></div>'
            % (_AI20_N, od, "".join(rows)))


def _ft_wrap(h, hd, jcd, rno, rc, settled=False):
    """v261: できあがったカード h を「出走表／オッズ／展開／買い目」のタブに組み替える。失敗したら元のまま。"""
    if not _FT_ON or "<!--FTX-->" not in h or "<!--FTB-->" not in h:
        return h.replace("<!--FTX-->", "").replace("<!--FTB-->", "")
    try:
        head, rest = h.split("<!--FTX-->", 1)
        hyo, kai = rest.split("<!--FTB-->", 1)
        if kai.endswith("</div>"):
            kai = kai[:-6]
        buys = set()
        i0 = kai.find("<table><tr><th>案</th>")
        if i0 >= 0:
            i1 = kai.find("</table>", i0)
            buys = set(_FT_BUY_RE.findall(kai[i0:(i1 if i1 > 0 else len(kai))]))
        try:   # 終わったレースは画面を軽くするためオッズを出さない
            od = (_ft_odds_html(hd, jcd, rno, buys) if not settled else
                  '<div class="tsub" style="margin-top:4px">終わったレースです。最終オッズは「出走表」の結果の行にあります。</div>')
        except Exception as _e:
            od = '<div class="tsub">オッズを出せませんでした（%s）</div>' % _html_mod.escape(repr(_e))
        try:
            tn = _ft_tenkai_html(rc, _FT_INFO.get((int(jcd), int(rno))))
        except Exception as _e:
            tn = '<div class="tsub">展開を出せませんでした（%s）</div>' % _html_mod.escape(repr(_e))
        ai = ""
        if _AI20_ON and not settled:   # v263: 独自予想 上位20点（終わったレースは画面を軽くするため出さない）
            try:
                ai = _ft_ai20_html(hd, jcd, rno, _FT_INFO.get((int(jcd), int(rno))), buys)
            except Exception as _e:
                ai = '<div class="tsub">独自予想を出せませんでした（%s）</div>' % _html_mod.escape(repr(_e))
        bar = '<div class="ftabs">%s</div>' % "".join(
            '<a class="t-%s" onclick="ftab(\'%s\',this)">%s</a>' % (k, k, lab) for k, lab in _FT_TABS)
        real = ""   # v274: 実際に買う目を参考予想のタブの一番上にも出す（出走表タブの表の写し）
        if i0 >= 0 and i1 > 0:
            real = kai[i0:i1 + len("</table>")].replace("<table>", '<table class="ft-real">', 1)
            real = re.sub(r'<span class="tsub">（(?:確率|AI)[^<]*</span>', "", real)
            _m = re.match(r'<div class="tsub"[^>]*>このレースで買う合計.*?</div>', kai[i1 + len("</table>"):], re.S)
            real = ('<div style="border:2px solid #1c7a38;border-radius:12px;padding:8px 10px;margin:8px 0;overflow-x:auto">'
                    '<div style="font-weight:800;color:#1c7a38">&#128994; 実際に買う目</div>%s%s</div>' % (real, _m.group(0) if _m else ""))
        if _FT_V264:   # v264: 今までの買い目・黄色い枠・結果は「出走表」のタブに戻す。「買い目」のタブは独自予想だけ
            return (head + bar + '<div class="ft-sec ft-hyo">' + (hyo or '<div class="tsub">出走表が取れていません</div>') + kai + '</div>'
                    + '<div class="ft-sec ft-odds">' + od + '</div>'
                    + '<div class="ft-sec ft-ten">' + tn + '</div>'
                    + '<div class="ft-sec ft-kai">' + real + (ai or '<div class="tsub" style="margin-top:4px">終わったレースは独自予想を出していません。</div>')
                    + '<div class="tsub" style="margin-top:6px;font-size:11px">※独自予想は参考です。</div></div>'
                    + '</div>')
        return (head + bar + '<div class="ft-sec ft-hyo">' + (hyo or '<div class="tsub">出走表が取れていません</div>') + '</div>'
                + '<div class="ft-sec ft-odds">' + od + '</div>'
                + '<div class="ft-sec ft-ten">' + tn + '</div>'
                + '<div class="ft-sec ft-kai">' + (kai.strip() or '<div class="tsub" style="margin-top:4px">このレースで買う案はありません。</div>') + ai + '</div>'
                + '</div>')
    except Exception as _e:
        print("[v261 ft_wrap]", _e, flush=True)
        return h.replace("<!--FTX-->", "").replace("<!--FTB-->", "")


def _final_page_build():
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=9)))
    hd = now.strftime("%Y%m%d")
    rows = tri_load_ledger()   # Render常駐スケジューラのローカル台帳のみ（過小評価キー入り）
    today = [r for r in rows if r.get("date") == hd]

    # ==== v204(2026-11-02 「今も観覧できない」＝Renderがメモリ512MB超えで10/31以降5回落ち、CPUもレース中ずっと100%) ====
    #   /final は50秒ごとに作り直し、そのたびに「通算」の表のために全台帳(約1.1万行)の uv_json を約60周、解凍＋json.loads していた(1回の作り直しの7割)。
    #   → 7日より前の行は結果が変わらないので、案ごとの (投資, 払戻) を1度だけ計算して覚え、直近7日ぶんだけ毎回計算して足す。
    #   数字・表示・買い目・精算は変えない(新旧の画面を比較して確認)。_PM_ON=False で元に戻る。
    _pm_cut = (now - dt.timedelta(days=7)).strftime("%Y%m%d")
    _pm_old = [r for r in rows if "" < str(r.get("date") or "") < _pm_cut]
    _pm_new = [r for r in rows if not ("" < str(r.get("date") or "") < _pm_cut)]
    _pm_all = rows
    _pm_key = (_TRI_ARC_CACHE["key"], _pm_cut, len(_pm_old))
    if _PAIRS_MEMO["key"] != _pm_key:
        _PAIRS_MEMO.update(key=_pm_key, d={})
        _PM_DISK_STATE["ch"] = {}
    _pm_disk_load(_pm_key)   # v213

    def _pm(fn):
        _ch = _pm_codehash(fn)   # v213
        def w(*a, **k):
            nonlocal rows
            if not _PM_ON:
                return fn(*a, **k)
            mk = (fn.__name__, a, tuple(sorted(k.items())))
            try:
                if mk not in _PAIRS_MEMO["d"]:
                    _dv = _PM_DISK_STATE["disk"].get((mk, _ch)) if _ch else None   # v213: ディスクの覚え
                    if _dv is not None:
                        _PAIRS_MEMO["d"][mk] = _dv
                    else:
                        rows = _pm_old
                        _PAIRS_MEMO["d"][mk] = fn(*a, **k)
                        _PM_DISK_STATE["dirty"] = True
                    _PM_DISK_STATE["ch"][mk] = _ch
                rows = _pm_new
                return _PAIRS_MEMO["d"][mk] + fn(*a, **k)
            finally:
                rows = _pm_all
        return w

    def ven(j):
        try:
            return _VEN.get(int(j), j)
        except Exception:
            return j

    def fnum(x, d=0.0):
        try:
            return float(x)
        except (TypeError, ValueError):
            return d

    # ---- 当日成績: 実運用(買い) と 研究(見送りを買っていたら) を分離 ----
    buys = [r for r in today if r.get("decision") == "買い"]
    skips = [r for r in today if r.get("decision") == "見送り"]
    b_settled = [r for r in buys if r.get("status") == "settled"]
    b_hits = sum(1 for r in b_settled if str(r.get("hit")) == "1")
    b_stake = sum(fnum(r.get("total")) for r in b_settled)
    b_ret = sum(fnum(r.get("ret")) for r in b_settled)
    s_settled = [r for r in skips if r.get("status") == "settled"]
    s_hits = sum(1 for r in s_settled if str(r.get("shadow_hit")) == "1")

    # ---- 過小評価キー 当日成績（的中率重視とは別集計）----
    def _uvj(r):
        try:
            return json.loads(r.get("uv_json") or "{}")
        except Exception:
            return {}
    uv_today = [(r, _uvj(r)) for r in today]

    # v204: 全台帳の uv_json を一度に開いて持つと約220MB増えていた(メモリ不足の主因)。
    #   _UvLazy＝1行ずつ開いてすぐ捨てる／_uv_slim＝必要な項目だけ残す。集計結果は同じ。
    class _UvLazy:
        def __init__(self, rs):
            self.rs = rs

        def __iter__(self):
            return ((r, _uvj(r)) for r in self.rs)

    class _UvPacked(list):   # v286: 必要な項目だけを圧縮して持ち、使うときに1行ずつ開く（開いたまま持つと約65MB増えていた）
        def __iter__(self):
            return ((r, json.loads(_zlib.decompress(z))) for r, z in list.__iter__(self))

    def _uv_slim(keys):
        out = _UvPacked()
        for r in rows:
            z = _uv_part(r, keys)
            if z:
                out.append((r, z))
        return out

    def _droi_stats():
        """v93: D案(10〜15倍×較正EV>=1.2 の上位3点)の当日集計。実弾。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            dv = (u or {}).get("droi") or {}
            if not dv:
                continue
            if not dv.get("picks"):
                skip += 1; continue
            buy += 1
            if r.get("status") == "settled":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in dv["picks"])
                hits += 1 if dv.get("hit") else 0
                ret += fnum(dv.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _iplan_stats():
        """v110: I案の当日集計。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            iv = (u or {}).get("iplan") or {}
            if not iv:
                continue
            if not iv.get("flag"):
                skip += 1; continue
            buy += 1
            if r.get("status") == "settled" and iv.get("hit") is not None and str(iv.get("hit")) != "":
                bset += 1; stake += _I_UNIT
                hits += 1 if str(iv.get("hit")) == "1" else 0
                ret += fnum(iv.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _ixplan_stats(k):
        """v123: I2/I3/I4案の当日集計。見送り＝I案が立たなかったレース。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            v = ((u or {}).get("ixplan") or {}).get(k) or {}
            if not v.get("picks"):
                if (u or {}).get("iplan") is not None:
                    skip += 1
                continue
            buy += 1
            if r.get("status") == "settled" and str(v.get("hit", "")) != "":
                bset += 1; stake += sum(fnum(p.get("stake")) for p in v["picks"])
                hits += 1 if str(v.get("hit")) == "1" else 0
                ret += fnum(v.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _gplan_stats():
        """v108: G案の当日集計。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            gv = (u or {}).get("gplan") or {}
            if not gv:
                continue
            if gv.get("status") != "買い":
                if gv.get("status") == "見送り":
                    skip += 1
                continue
            buy += 1
            if r.get("status") == "settled":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in gv.get("picks") or [])
                hits += 1 if gv.get("hit") else 0
                ret += fnum(gv.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _jplan_stats():
        """v146: J案の当日集計。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            jv = (u or {}).get("jplan") or {}
            if not jv:
                continue
            if jv.get("status") != "買い":
                if jv.get("status") == "見送り":
                    skip += 1
                continue
            buy += 1
            if r.get("status") == "settled" and str(jv.get("hit", "")) != "":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in jv.get("picks") or [])
                hits += 1 if str(jv.get("hit")) == "1" else 0
                ret += fnum(jv.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _splan_stats():
        """v256: S案の当日集計。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            sv = (u or {}).get("splan") or {}
            if not sv:
                continue
            if sv.get("status") != "買い":
                if sv.get("status") == "見送り":
                    skip += 1
                continue
            buy += 1
            if r.get("status") == "settled" and str(sv.get("hit", "")) != "":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in sv.get("picks") or [])
                hits += 1 if str(sv.get("hit")) == "1" else 0
                ret += fnum(sv.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _tplan_stats():
        """v272: T案（記録のみ）の当日集計。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            sv = (u or {}).get("tplan") or {}
            if not sv:
                continue
            if sv.get("status") != "買い":
                if sv.get("status") == "見送り":
                    skip += 1
                continue
            buy += 1
            if r.get("status") == "settled" and str(sv.get("hit", "")) != "":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in sv.get("picks") or [])
                hits += 1 if str(sv.get("hit")) == "1" else 0
                ret += fnum(sv.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _iwplan_stats():
        """v208: I案2着広げ（検証中）の当日集計。"""
        buy = hits = bset = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            v = (u or {}).get("ibwide") or {}
            if v.get("status") != "買い":
                continue
            buy += 1
            if r.get("status") == "settled" and str(v.get("hit", "")) != "":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in v.get("picks") or [])
                hits += 1 if str(v.get("hit")) == "1" else 0
                ret += fnum(v.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": 0, "roi": (ret / stake * 100) if stake else 0}

    def _pplan_stats():
        """v207: P案（検証中）の当日集計。金額は検証用で、今日の実弾合計には入れない。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            pv = _p_v218((u or {}).get("pplan") or {}, r)   # v218
            if not pv:
                continue
            if pv.get("status") != "買い":
                if pv.get("status") == "見送り":
                    skip += 1
                continue
            buy += 1
            if r.get("status") == "settled" and str(pv.get("hit", "")) != "":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in pv.get("picks") or [])
                hits += 1 if str(pv.get("hit")) == "1" else 0
                ret += fnum(pv.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _psub_stats(key):
        """v236: P案の記録だけの行（rec4／nag）の当日集計。"""
        buy = hits = bset = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            pv = (u or {}).get("pplan") or {}
            sb = pv.get(key) or {}
            if not pv.get("v236") or not sb.get("picks"):
                continue
            buy += 1
            if r.get("status") == "settled" and str(sb.get("hit", "")) != "":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in sb["picks"])
                hits += 1 if str(sb.get("hit")) == "1" else 0
                ret += fnum(sb.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": 0, "roi": (ret / stake * 100) if stake else 0}

    def _pplan3_stats():
        """v219: P案3BOX版（記録のみ）の当日集計。"""
        buy = hits = bset = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            b3 = ((u or {}).get("pplan") or {}).get("box3") or {}
            if not b3.get("picks"):
                continue
            buy += 1
            if r.get("status") == "settled" and str(b3.get("hit", "")) != "":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in b3["picks"])
                hits += 1 if str(b3.get("hit")) == "1" else 0
                ret += fnum(b3.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": 0, "roi": (ret / stake * 100) if stake else 0}

    def _oplan_stats():
        """v206: O案の当日集計（見送り＝候補から見送りに決まった数）。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            ov = (u or {}).get("oplan") or {}
            if not ov or (_O_V253 and not ov.get("v253")):   # v253: 新しいO案だけ数える
                continue
            if ov.get("status") != "買い":
                if ov.get("status") == "見送り":
                    skip += 1
                continue
            buy += 1
            if r.get("status") == "settled" and str(ov.get("hit", "")) != "":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in ov.get("picks") or [])
                hits += 1 if str(ov.get("hit")) == "1" else 0
                ret += fnum(ov.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _kplan_stats():
        """v147: K案の当日集計。見送りは混戦レースで見送りBに当たった分だけ数える。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            kv = (u or {}).get("kplan") or {}
            if kv.get("status") != "買い":
                if kv.get("status") == "見送り" and "混戦（平均" in str(kv.get("reason", "")):
                    skip += 1
                continue
            buy += 1
            if r.get("status") == "settled" and str(kv.get("hit", "")) != "":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in kv.get("picks") or [])
                hits += 1 if str(kv.get("hit")) == "1" else 0
                ret += fnum(kv.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _ibplan_stats():
        """v154: 新I案の当日集計。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            v = (u or {}).get("ibplan") or {}
            if v.get("status") != "買い":
                continue
            buy += 1
            if r.get("status") == "settled" and str(v.get("hit", "")) != "":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in v.get("picks") or [])
                hits += 1 if str(v.get("hit")) == "1" else 0
                ret += fnum(v.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _mplan_stats(sub=None):
        """v185: M案（当てやすいレース・記録のみ）の当日集計。sub="t2" なら★★だけ。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            mv = (u or {}).get("mplan") or {}
            if sub == "p3":   # v185c: 3点版（上位3点で35%以上）
                mv = dict(_m3_norm(mv.get("t3") or {}, r.get("win_combo")))   # v216
                mv["status"] = "買い" if mv.get("ok") else ("見送り" if mv else None)
            elif sub == "px":   # v239: 新M案（3点版×展示で1号艇3位以下）
                _t3x = mv.get("t3") or {}
                mv = dict(_mx_norm(_t3x, r.get("win_combo")))
                mv["status"] = "買い" if mv.get("ok") else ("見送り" if (mv and "ex1" in _t3x) else None)
            if mv.get("status") != "買い":
                if mv.get("status") == "見送り":
                    skip += 1
                continue
            if sub == "t2" and mv.get("tier") != 2:
                continue
            buy += 1
            if r.get("status") == "settled" and str(mv.get("hit", "")) != "":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in mv.get("picks") or [])
                hits += 1 if str(mv.get("hit")) == "1" else 0
                ret += fnum(mv.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _lplan_stats():
        """v150: L案の当日集計。見送りは混戦で見送った分。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            lv = (u or {}).get("lplan") or {}
            if lv.get("status") != "買い":
                if lv.get("status") == "見送り":
                    skip += 1
                continue
            buy += 1
            if r.get("status") == "settled" and str(lv.get("hit", "")) != "":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in lv.get("picks") or [])
                hits += 1 if str(lv.get("hit")) == "1" else 0
                ret += fnum(lv.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _fplan_stats():
        """v100: F案(改良モデル×市場の合成EV≥1.00・10〜150倍)の当日集計。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            fv = (u or {}).get("fplan") or {}
            if not fv or fv.get("status") == "候補":
                continue
            if not fv.get("picks"):
                skip += 1; continue
            buy += 1
            if r.get("status") == "settled":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in fv["picks"])
                hits += 1 if fv.get("hit") else 0
                ret += fnum(fv.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _fband_stats(mode, since=False):
        """v175: mode="out" 10〜20倍の外で買わなかった点（もし買っていたら）／"exh1" 帯の制限なし(v169)のうち頭が展示1位の点だけ。"""
        src = _UvLazy([r for r in rows if str(r.get("date") or "") >= "20261009"]) if since else uv_today   # v204
        buy = hits = bset = 0; stake = ret = 0.0
        for r, u in src:
            fv = (u or {}).get("fplan") or {}
            if fv.get("status") == "候補" or "band_out" not in fv:
                continue
            if mode == "out":
                pk = fv.get("band_out") or []
            else:
                e1 = fv.get("exh1")
                if not e1:
                    continue
                pk = [p for p in (fv.get("picks") or []) + (fv.get("band_out") or []) if str(p.get("combo") or "")[:1] == str(e1)]
            if not pk:
                continue
            buy += 1
            if r.get("status") != "settled":
                continue
            bset += 1
            stake += sum((p.get("stake", 0) or 0) for p in pk)
            win = r.get("win_combo")
            hp = [p for p in pk if p.get("combo") == win]
            if hp:
                hits += 1
                ret += sum((p.get("stake", 0) or 0) for p in hp) * fnum(fv.get("pay3")) / 100.0
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret, "skip": 0,
                "roi": (ret / stake * 100) if stake else 0}

    def _h2_stats():
        """v92: 仮説H2の当日集計。記録のみ。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            hv = (u or {}).get("h2") or {}
            if not hv:
                continue
            if not hv.get("flag"):
                skip += 1; continue
            buy += 1
            if r.get("status") == "settled":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in (hv.get("picks") or []))
                hits += 1 if hv.get("hit") else 0
                ret += fnum(hv.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _form_stats(gate=True):
        """v95: E案フォーメーションの当日集計。gate=True: EV通過(実弾) / False: 不通過 / None: 全件。
        v106: gate="noev" … EVの条件だけ外す(形・板に一桁なし・8点すべて20倍以上は満たす)。記録のみ。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            gv = (u or {}).get("form") or {}
            if not gv.get("picks"):
                continue
            if gate == "noev":
                if fnum(gv.get("min_odds")) < _FORM_MIN_ODDS:
                    skip += 1; continue
            elif gate is not None and bool(gv.get("flag")) != gate:
                skip += 1; continue
            buy += 1
            if r.get("status") == "settled":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in gv["picks"])
                hits += 1 if gv.get("hit") else 0
                ret += fnum(gv.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _mkt1_stats(gate=True):
        """v94: 1号艇1着(合成単勝)の当日集計。gate=True: EV≥1.0のみ / False: それ以外 / None: 全件。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            kv = (u or {}).get("mkt1") or {}
            if not kv.get("flag"):
                continue
            if gate is not None and bool(kv.get("buy")) != gate:
                skip += 1; continue
            buy += 1
            if r.get("status") == "settled":
                bset += 1; stake += _MKT1_UNIT
                hits += 1 if kv.get("hit") else 0
                ret += fnum(kv.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _fix1_stats(field="fix1", gate=True):
        """v93: 1着1号艇固定(記録のみ)の当日集計。gate=True: EVゲート通過のみ / False: 不通過のみ / None: 全件。"""
        buy = hits = bset = skip = 0; stake = 0.0; ret = 0.0
        for r, u in uv_today:
            fv = (u or {}).get(field) or {}
            if not fv or not fv.get("second"):
                continue
            if gate is not None and bool(fv.get("flag")) != gate:
                skip += 1; continue
            buy += 1
            if r.get("status") == "settled":
                bset += 1
                stake += _FIX1_UNIT * int(fv.get("n") or len(fv.get("picks") or []) or 8)
                hits += 1 if fv.get("hit") else 0
                ret += fnum(fv.get("ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret,
                "skip": skip, "roi": (ret / stake * 100) if stake else 0}

    def _uv_stats(field):
        buys = [(r, u) for r, u in uv_today
                if _uv_dec_or_decision(u, field) == "買い" and fnum(u.get("total")) > 0]
        bset = [(r, u) for r, u in buys if r.get("status") == "settled"]
        hits = sum(1 for r, u in bset if str(r.get("uv_hit")) == "1")
        stake = sum(fnum(u.get("total")) for r, u in bset)
        ret = sum(fnum(r.get("uv_ret")) for r, u in bset)
        skips = sum(1 for r, u in uv_today if _uv_dec_or_decision(u, field) == "見送り")
        roi = (ret / stake * 100) if stake else 0
        return {"buy": len(buys), "hits": hits, "bset": len(bset), "stake": stake, "ret": ret, "skip": skips, "roi": roi}
    def _av_stats(flag, since=False):
        """v173: A案（実際に買ったもの）のうち、場の1号艇1着60%以上＝見送り候補(flag=True)／それ以外(False)。
        since=True なら _AV_START からの通算。"""
        if since:
            src = _UvLazy([r for r in rows if str(r.get("date") or "") >= _AV_START])   # v204
        else:
            src = uv_today
        byday = {}
        for r, u in src:
            byday.setdefault(r.get("date"), []).append(r)
        buys = [(r, u) for r, u in src
                if u.get("dec_stable") == "買い" and fnum(u.get("total")) > 0 and u.get("picks") and not _a_gate_ng0(u)
                and bool(_a_vrate(u, byday.get(r.get("date"), []), r).get("flag")) == flag]
        bset = [(r, u) for r, u in buys if r.get("status") == "settled"]
        hits = sum(1 for r, u in bset if str(r.get("uv_hit")) == "1")
        stake = sum(fnum(u.get("total")) for r, u in bset)
        ret = sum(fnum(r.get("uv_ret")) for r, u in bset)
        return {"buy": len(buys), "hits": hits, "bset": len(bset), "stake": stake, "ret": ret, "skip": 0,
                "roi": (ret / stake * 100) if stake else 0}
    def _aexh_stats(only, since=False):
        """v174: 実際に買ったA案のうち、頭が展示1〜2位の点だけ(only=True)／それ以外の点(False)を買っていたら。"""
        src = _UvLazy([r for r in rows if str(r.get("date") or "") >= _AV_START])   # v204 if since else uv_today
        buy = hits = 0; stake = ret = 0.0; bset = 0
        for r, u in src:
            if not (u.get("dec_stable") == "買い" and fnum(u.get("total")) > 0 and u.get("picks") and not _a_gate_ng(u)):
                continue
            ex12 = u.get("a_exh12")
            if not ex12:
                continue
            pk = [p for p in u.get("picks") if (str(p.get("combo") or "")[:1].isdigit() and (int(str(p.get("combo"))[0]) in ex12) == only)]
            if not pk:
                continue
            buy += 1
            if r.get("status") != "settled":
                continue
            bset += 1
            stake += sum(fnum(p.get("stake")) or 1000.0 for p in pk)
            if str(r.get("uv_hit")) == "1" and any(p.get("combo") == r.get("win_combo") for p in pk):
                hits += 1; ret += fnum(r.get("uv_ret"))
        return {"buy": buy, "hits": hits, "bset": bset, "stake": stake, "ret": ret, "skip": 0,
                "roi": (ret / stake * 100) if stake else 0}
    def _uv_stats_stop(field="dec_stable", N=5):
        # A案: 当日の安定型を5連敗ストップ適用で集計(時刻順)
        bl = [(r, u) for r, u in uv_today if u.get(field) == "買い" and r.get("status") == "settled"]
        bl.sort(key=lambda ru: str(ru[0].get("closed_at") or ru[0].get("ts") or ""))
        buy = hits = 0; stake = 0.0; ret = 0.0; run = 0; stopped = 0
        for r, u in bl:
            if run >= N:
                stopped += 1; continue
            buy += 1; stake += fnum(u.get("total"))
            h = 1 if str(r.get("uv_hit")) == "1" else 0
            hits += h; ret += fnum(r.get("uv_ret"))
            run = 0 if h else run + 1
        return {"buy": buy, "hits": hits, "bset": buy, "stake": stake, "ret": ret,
                "skip": stopped, "roi": (ret / stake * 100) if stake else 0}
    def _a_stopped_keys(field="dec_stable", N=5):
        """v73: A案(安定型＋5連敗ストップ)で当日ストップにより買わなかったレースの (ts,jcd,rno) 集合。"""
        # v76: 未精算(判定済み・結果待ち)のレースも、その時点で5連敗していれば「ストップ」扱いにする
        #      (カードの「買い」表示を実際に買うかどうかと一致させるため)。連敗数は精算済みだけで数える。
        bl = [(r, u) for r, u in uv_today if u.get(field) == "買い"]
        bl.sort(key=lambda ru: str(ru[0].get("closed_at") or ru[0].get("ts") or ""))
        run = 0; out = set()
        for r, u in bl:
            if run >= N:
                out.add((r.get("date"), str(r.get("jcd")), str(r.get("rno")))); continue
            if r.get("status") == "settled":
                run = 0 if str(r.get("uv_hit")) == "1" else run + 1
        return out
    _A_STOPPED = _a_stopped_keys(N=_A_STOP_N) if _A_STOP_N else set()

    def _midev_stats(rs, live_only=False, shadow=None):
        """中オッズEVの集計。live_only=True なら実弾(1日上限内)だけ。
        shadow=影バケット名 なら、その条件で派生させた買い目で集計(上限に関係なく全件)。"""
        if shadow:
            buy = bset = hits = skips = 0; stake = ret = 0.0
            for r in rs:
                try:
                    z = _uv_part(r, ("midev",)); u = json.loads(_zlib.decompress(z)) if z else {}   # v286
                except Exception:
                    continue
                mv = (u or {}).get("midev") or {}
                if not mv:
                    continue
                sub, s_, r_, st_ = midev_shadow_result(r, mv, shadow)
                if not sub:
                    skips += 1; continue
                buy += 1
                if st_:
                    bset += 1; stake += s_; ret += r_
                    hits += 1 if r_ > 0 else 0
            return {"buy": buy, "hits": hits, "bset": bset, "stake": stake,
                    "ret": ret, "skip": skips, "roi": (ret / stake * 100) if stake else 0}
        n_buy = n_set = hits = skips = 0; stake = ret = 0   # v286: 1行ずつ足して捨てる（全件を持たない）。数字は同じ
        for r in rs:
            try:
                z = _uv_part(r, ("midev",)); u = json.loads(_zlib.decompress(z)) if z else {}   # v286
            except Exception:
                continue
            mv = (u or {}).get("midev") or {}
            if mv.get("picks"):
                if live_only and not mv.get("live"):
                    continue
                n_buy += 1
                if r.get("status") == "settled" and str(mv.get("hit", "")) != "":
                    n_set += 1
                    hits += 1 if str(mv.get("hit")) == "1" else 0
                    stake += fnum(mv.get("total")); ret += fnum(mv.get("ret"))
            elif mv:
                skips += 1
        return {"buy": n_buy, "hits": hits, "bset": n_set, "stake": stake,
                "ret": ret, "skip": skips, "roi": (ret / stake * 100) if stake else 0}
    uv_midev = _midev_stats(today, live_only=True)
    uv_midev_all = _midev_stats(today)
    uv_midev_cum = _midev_stats(rows, live_only=True)
    uv_midev_cum_all = _midev_stats(rows)
    uv_midev_sh = {nm: _midev_stats(today, shadow=nm) for nm, _ in _MIDEV_SHADOWS}
    uv_midev_all = _midev_stats(today)
    uv_midev_disp_cum = _midev_stats(rows, shadow=_MIDEV_DISPLAY) if _MIDEV_DISPLAY else None

    def _midev_pos_stats(rs, agree_val=True):
        """表示中の厳選のうち、ポセイドン本命と一致(agree_val=True)した分だけの集計(記録のみ)。"""
        buy = bset = hits = 0; stake = ret = 0.0; nodata = 0
        for r in rs:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            mv = (u or {}).get("midev") or {}
            sub, s_, r_, st_ = midev_shadow_result(r, mv, _MIDEV_DISPLAY)
            if not sub:
                continue
            ag = midev_pos_agree(r, sub[0])
            if ag is None:
                nodata += 1; continue
            if ag != agree_val:
                continue
            buy += 1
            if st_:
                bset += 1; stake += s_; ret += r_; hits += 1 if r_ > 0 else 0
        return {"buy": buy, "bset": bset, "hits": hits, "stake": stake, "ret": ret, "nodata": nodata,
                "roi": (ret / stake * 100) if stake else 0}
    uv40 = _uv_stats("dec40")
    uv55 = _uv_stats("dec55")
    uv_stable = _uv_stats("dec_stable")
    # v174: 「実際に買う枠」のA案は、実際に買ったレース（v168ゲート・v174場の1号艇率・連敗ストップを通ったもの）だけで数える。
    #   これまでは安定型が「買い」なら全部数えていたので、ゲートで外したレースまで入っていた。見送りの数はそのまま。
    def _a_live_stats(rec=False):
        # v222: rec=True＝記録のみの行だけを、もし買っていたら（ゲート・場の1号艇率は今までどおり効かせる）で数える
        buys = [(r, u) for r, u in uv_today
                if u.get("dec_stable") == "買い" and fnum(u.get("total")) > 0 and u.get("picks")
                and ((not _a_rule_ng(u) and _a_rec_only(u)) if rec else not _a_gate_ng(u))
                and (r.get("date"), str(r.get("jcd")), str(r.get("rno"))) not in _A_STOPPED]
        bset = [(r, u) for r, u in buys if r.get("status") == "settled"]
        hits = sum(1 for r, u in bset if str(r.get("uv_hit")) == "1")
        stake = sum(fnum(u.get("total")) for r, u in bset)
        ret = sum(fnum(r.get("uv_ret")) for r, u in bset)
        return {"buy": len(buys), "hits": hits, "bset": len(bset), "stake": stake, "ret": ret,
                "skip": len(uv_today) - len(buys), "roi": (ret / stake * 100) if stake else 0}
    uv_stable_live = _a_live_stats()
    uv_stable_rec = _a_live_stats(rec=True)   # v222
    uv_stable_stop = _uv_stats_stop(N=(_A_STOP_N or 5))   # v84: 実弾から外した後も比較用に集計は続ける
    uv40_ex = _uv_stats("dec40_ex")
    uv40_calm = _uv_stats("dec40_calm")
    uv40_ev12 = _uv_stats("dec40_ev12")
    uv40_ev13 = _uv_stats("dec40_ev13")
    uv40_lane = _uv_stats("dec40_lane")
    uv40_stable = _uv_stats("dec40_stable")
    uv40_in = _uv_stats("dec40_in")
    uv40_in_ev = _uv_stats("dec40_in_ev")
    uv_in_ev12 = _uv_stats("dec_in_ev12")

    def _uvp_stats(name):
        buy = hits = 0; stake = ret = 0.0
        for r, u in uv_today:
            if r.get("status") != "settled":
                continue
            k, s_, r_ = uvp_result(r, u, name)
            if not k:
                continue
            buy += 1; stake += s_; ret += r_
            hits += 1 if r_ > 0 else 0
        return {"buy": buy, "hits": hits, "bset": buy, "stake": stake, "ret": ret,
                "skip": 0, "roi": (ret / stake * 100) if stake else 0}
    uvp = {nm: _uvp_stats(nm) for nm, _, _ in _UVP_FILTERS}

    def _uvfav_stats(field, lo, hi):
        """v91: A案/B案を本命オッズ帯で切った当日成績(記録のみ)。"""
        buy = hits = 0; stake = ret = 0.0
        for r, u in uv_today:
            ok, s_, r_ = uvfav_result(r, u, field, lo, hi)
            if not ok:
                continue
            buy += 1; stake += s_; ret += r_
            hits += 1 if r_ > 0 else 0
        return {"buy": buy, "hits": hits, "bset": buy, "stake": stake, "ret": ret,
                "skip": 0, "roi": (ret / stake * 100) if stake else 0}
    uvfav = {nm: _uvfav_stats(fl, lo, hi) for nm, _, fl, lo, hi in _UVFAV_FILTERS}

    css = _DASH_CSS + (
        ".fcard{background:#fff;border:1px solid #dbe2ea;border-radius:14px;padding:12px 14px;margin-top:12px}"
        ".fhead{display:flex;justify-content:space-between;align-items:baseline;gap:8px;flex-wrap:wrap}"
        ".big{font-size:20px;font-weight:800}.buy{color:#1c7a38}.skip{color:#8a97a5}"
        ".stars{color:#b8860b;font-size:16px}.tsub{color:#5c6b7a;font-size:12px}"
        ".ct{font-weight:700}.combo{font-weight:700}"
        ".kpi{display:flex;gap:14px;flex-wrap:wrap}.kpi div{background:#fff;border:1px solid #dbe2ea;border-radius:12px;padding:10px 14px;min-width:120px}"
        ".kpi b{font-size:19px}.res-hit{color:#1c7a38;font-weight:800}.res-miss{color:#b23b3b}") + _HX_CSS + (_FT_CSS if _FT_ON else "") + (_LUX_CSS if _LUX_ON else "") + _SP_CSS
    head = ('<!doctype html><html lang="ja"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta http-equiv="refresh" content="30">'   # v211: 60→30秒（決定を早く見せる）
            '<title>締切5分前 最終判定</title><style>%s</style>%s</head><body>'
            '<h1>&#128337; 締切5分前 自動判定（A案・B案・C案）</h1>' % (css, _FT_HEAD_JS if _FT_ON else ""))
    bar = ('<div class="bar"><a href="/final">&#8635; 最新に更新</a>'
           '<a class="g" href="/trifecta">手動で1レース判定</a>'
           '<a class="g" href="/today">今日の高オッズEV</a>'
           '<a class="g" href="/dashboard">成績</a></div>')

    b_roi = (b_ret / b_stake * 100) if b_stake else 0
    kpi = ('<div class="kpi" style="margin-top:12px">'
           '<div class="tsub">別モデル：的中率重視（本命型・5点）<br><b>%d</b> レース購入</div>'
           '<div class="tsub">的中<br><b>%d</b> 本（的中率 %.0f%%）</div>'
           '<div class="tsub">投資 / 払戻<br><b>%s</b> / %s 円</div>'
           '<div class="tsub">回収率<br><b>%.1f%%</b></div>'
           '<div class="tsub">見送り<br><b>%d</b> レース</div>'
           '<div class="tsub">研究: 見送りを買っていたら<br><b>%d</b> 本的中</div>'
           '</div>') % (len(buys), b_hits, (b_hits/len(b_settled)*100 if b_settled else 0),
                        f"{int(b_stake):,}", f"{int(b_ret):,}", b_roi, len(skips), s_hits)

    # v116(2026-09-22 藤田指示「実際に買いになってレースが終わるまではここの右側とかその案の下に出して。
    #   終わったらいつも通りに戻して」): 実弾枠の当日成績の右に、その案で買った未精算レースを出す。精算されたら消える。
    _lp_raw = {}   # v203: (jcd, rno, plan) -> [(券種, 組, 金額)]  カードの的中判定用（表示の文字では判定しない）

    def _lp_raw_picks(plan, u):
        def _l(ps, typ="3連単"):
            return [(p.get("type") or typ, p.get("combo"), fnum(p.get("stake"))) for p in (ps or []) if p.get("combo")]
        if plan in ("A", "B"):
            return _l(u.get("picks"))
        if plan == "I":
            v = u.get("iplan") or {}
            return [("単勝", str(v.get("boat")), float(_I_UNIT))]
        if plan in ("I2", "I4"):
            return _l(((u.get("ixplan") or {}).get(plan) or {}).get("picks"))
        if plan in ("R10", "R20"):
            return _l((u.get("rare" if plan == "R10" else "rare20") or {}).get("picks"))
        if plan in ("RB2", "RB4"):
            bx = (u.get("rare20") or {}).get("box2" if plan == "RB2" else "box4") or {}
            return _l(bx.get("picks"), bx.get("type") or ("2連単" if plan == "RB2" else "3連単"))
        if plan == "M3":
            return _l(_m3_norm((u.get("mplan") or {}).get("t3") or {}).get("picks"))   # v216
        if plan == "MX":   # v239
            return _l(_mx_norm((u.get("mplan") or {}).get("t3") or {}).get("picks"))
        key = {"E": "form", "D": "droi", "F": "fplan", "G": "gplan", "IB": "ibplan",
               "L": "lplan", "K": "kplan", "J": "jplan", "S": "splan", "T": "tplan", "O": "oplan", "P": "pplan", "IW": "ibwide"}.get(plan)
        return _l((u.get(key) or {}).get("picks")) if key else []

    def _live_pending(plan, recent=None):
        # v167: recent=分 を渡すと、逆に「精算済みで締切から recent 分以内」のレースを返す（②の「さっき結果が出た」用）
        out = []
        for r, u in uv_today:
            if not u:
                continue
            if recent is None:
                if r.get("status") == "settled":
                    continue
            else:
                if r.get("status") != "settled":
                    continue
                try:
                    _hh7, _mm7 = [int(x) for x in str(r.get("closed_at") or "").split(":")[:2]]
                    _ml7 = (now.replace(hour=_hh7, minute=_mm7, second=0, microsecond=0) - now).total_seconds() / 60.0
                except Exception:
                    continue
                if not (-recent <= _ml7 <= 0):
                    continue
            items = []   # (買い目の文字, 金額)
            try:
                if plan == "A":
                    if u.get("dec_stable") == "買い" and fnum(u.get("total")) > 0 and not _a_gate_ng(u) \
                            and (r.get("date"), str(r.get("jcd")), str(r.get("rno"))) not in _A_STOPPED:
                        items = [(p.get("combo"), p.get("odds"), fnum(p.get("stake"))) for p in (u.get("picks") or [])]
                elif plan == "B":   # v124: B案(≥40混戦)。買い目はA案と共通(足フィルタ後)
                    if u.get("dec40") == "買い" and fnum(u.get("total")) > 0:
                        items = [(p.get("combo"), p.get("odds"), fnum(p.get("stake"))) for p in (u.get("picks") or [])]
                elif plan == "E":
                    v = u.get("form") or {}
                    if v.get("flag"):
                        items = [(p.get("combo"), p.get("odds"), fnum(p.get("stake"))) for p in (v.get("picks") or [])]
                elif plan == "D":
                    items = [(p.get("combo"), p.get("odds"), fnum(p.get("stake"))) for p in ((u.get("droi") or {}).get("picks") or [])]
                elif plan == "F":
                    items = [(p.get("combo"), p.get("odds"), fnum(p.get("stake"))) for p in ((u.get("fplan") or {}).get("picks") or [])]
                elif plan == "G":
                    v = u.get("gplan") or {}
                    if v.get("status") == "買い":
                        items = [(p.get("combo"), p.get("odds"), fnum(p.get("stake"))) for p in (v.get("picks") or [])]
                elif plan == "IB":   # v154
                    v = u.get("ibplan") or {}
                    if v.get("status") == "買い":
                        items = [(("2連単 " if p.get("type") == "2連単" else "") + str(p.get("combo")), p.get("odds"), fnum(p.get("stake"))) for p in (v.get("picks") or [])]
                elif plan == "M3":   # v185c: M案3点版
                    v = _m3_norm((u.get("mplan") or {}).get("t3") or {}, r.get("win_combo"))   # v216
                    if v.get("ok"):
                        items = [(p.get("combo"), p.get("odds"), fnum(p.get("stake"))) for p in (v.get("picks") or [])]
                elif plan == "MX":   # v239: 新M案
                    v = _mx_norm((u.get("mplan") or {}).get("t3") or {}, r.get("win_combo"))
                    if v.get("ok"):
                        items = [(p.get("combo"), p.get("odds"), fnum(p.get("stake"))) for p in (v.get("picks") or [])]
                elif plan == "L":   # v150
                    v = u.get("lplan") or {}
                    if v.get("status") == "買い":
                        items = [(p.get("combo"), p.get("odds"), fnum(p.get("stake"))) for p in (v.get("picks") or [])]
                elif plan == "K":   # v147
                    v = u.get("kplan") or {}
                    if v.get("status") == "買い":
                        items = [(p.get("combo"), p.get("odds"), fnum(p.get("stake"))) for p in (v.get("picks") or [])]
                elif plan == "O":   # v206
                    v = u.get("oplan") or {}
                    if v.get("status") == "買い":
                        items = [(p.get("combo"), p.get("odds"), fnum(p.get("stake"))) for p in (v.get("picks") or [])]
                elif plan == "P":   # v251: P案3BOX（大荒れ狙い）
                    v = _p_v218(u.get("pplan") or {}, r)
                    if v.get("status") == "買い":
                        items = [(p.get("combo"), p.get("odds"), fnum(p.get("stake"))) for p in (v.get("picks") or [])]
                elif plan == "IW":   # v251: I案2着広げ
                    v = u.get("ibwide") or {}
                    if v.get("status") == "買い":
                        items = [(p.get("combo"), p.get("odds"), fnum(p.get("stake"))) for p in (v.get("picks") or [])]
                elif plan == "S":   # v256
                    v = u.get("splan") or {}
                    if v.get("status") == "買い":
                        items = [(p.get("combo"), p.get("odds"), fnum(p.get("stake"))) for p in (v.get("picks") or [])]
                elif plan == "T":   # v273
                    v = u.get("tplan") or {}
                    if v.get("status") == "買い":
                        items = [(p.get("combo"), p.get("odds"), fnum(p.get("stake"))) for p in (v.get("picks") or [])]
                elif plan == "J":   # v146
                    v = u.get("jplan") or {}
                    if v.get("status") == "買い":
                        items = [(p.get("combo"), p.get("odds"), fnum(p.get("stake"))) for p in (v.get("picks") or [])]
                elif plan == "I":
                    v = u.get("iplan") or {}
                    if v.get("flag"):
                        items = [("単勝%s号艇" % v.get("boat"), None, float(_I_UNIT))]
                elif plan in ("I2", "I4"):   # v123 / v131: まとめて1行
                    v = (u.get("ixplan") or {}).get(plan) or {}
                    if v.get("picks"):
                        items = [("%s %s<span class=\"tsub\">(%d点)</span>" % (v["picks"][0].get("type"), _ix_fmt(plan, v), len(v["picks"])),
                                  None, float(sum(fnum(p.get("stake")) for p in v["picks"])))]
                elif plan in ("R10", "R20"):   # v117: 波乱の目(≤10%/≤20%)。展示で1号艇3位以下(ex_skip False)の時だけ買い
                    v = u.get("rare" if plan == "R10" else "rare20") or {}
                    if v.get("flag") and v.get("picks") and v.get("ex_skip") is False:
                        items = [("%s-[%s]-[全]" % (v.get("head"), "".join(str(x) for x in (v.get("second") or []))),
                                  None, float(sum(fnum(p.get("stake")) for p in v["picks"])))]
                        items[0] = (items[0][0] + '<span class="tsub">(%d点)</span>' % len(v["picks"]), None, items[0][2])
                elif plan in ("RB2", "RB4"):   # v126b: 波乱BOX
                    v0 = u.get("rare20") or {}
                    if v0.get("flag") and v0.get("ex_skip") is False and _box_ok(v0, r.get("date"), r.get("rno")):   # v132 / v145
                        bx = v0.get("box2" if plan == "RB2" else "box4") or {}
                        if bx.get("picks"):
                            items = [("%s BOX %s<span class=\"tsub\">(%d点)</span>%s" % (bx.get("type"), "".join(str(x) for x in bx.get("boats", [])), len(bx["picks"]),
                                                                                      (' <b style="color:#8a6400">&#128081;A級</b>' if _box_zone(v0) == "A" else "")),
                                      None, float(sum(fnum(p.get("stake")) for p in bx["picks"])))]
            except Exception:
                items = []
            items = [it for it in items if it[0]]
            if items:
                try:
                    _lp_raw[(str(r.get("jcd")), str(r.get("rno")), plan)] = _lp_raw_picks(plan, u)
                except Exception:
                    pass
                out.append((str(r.get("closed_at") or ""), r, items))
        out.sort(key=lambda x: x[0])
        return out

    def _live_pending_html(plan, color):
        pl = _live_pending(plan)
        if not pl:
            return ""
        col = color or "#1c7a38"
        tot = sum(it[2] for _, _, its in pl for it in its)
        h = ('<div style="flex:1 1 380px;min-width:300px;background:#fff;border:2px solid %s;border-radius:12px;padding:8px 12px">'
             '<div style="font-weight:800;color:%s;font-size:13px">&#128994; 買ったレース（結果待ち） %d件・%s円</div>'
             '<table style="margin-top:4px;font-size:13px;width:100%%;table-layout:auto"><tr><th>締切</th><th>場R</th>'
             '<th style="text-align:left">買い目</th><th>金額</th><th>締切まで</th></tr>'
             % (col, col, len(pl), f"{int(tot):,}"))
        for ca, r, its in pl:
            body = " ".join('<span style="white-space:nowrap"><span class="combo" style="color:%s">%s</span>%s</span>'
                            % (col, c, ('<span class="tsub">(%s倍)</span>' % o) if o not in (None, "") else "")
                            for c, o, _ in its)
            try:
                _hh, _mm = [int(x) for x in ca.split(":")[:2]]
                _t = now.replace(hour=_hh, minute=_mm, second=0, microsecond=0)
                cd = '<span class="cd" data-t="%d" data-done="締切済・結果待ち" style="font-weight:700">—</span>' % int(_t.timestamp() * 1000)
            except Exception:
                cd = "—"
            h += ('<tr><td>%s</td><td style="white-space:nowrap"><b>%s%sR</b></td><td style="text-align:left;white-space:normal;line-height:1.6">%s</td><td>%s円</td><td>%s</td></tr>'
                  % (ca, ven(r.get("jcd")), r.get("rno"), body, f"{int(sum(it[2] for it in its)):,}", cd))
        return h + '</table></div>'

    def _rare_today_stats(field):
        """v117: 波乱の目の当日集計。買い＝展示で1号艇3位以下(ex_skip False)、見送り＝展示2位以内(ex_skip True)。"""
        buy = bset = hits = skip = 0; stake = ret = 0.0
        for r, u in uv_today:
            v = (u or {}).get(field) or {}
            if not (v.get("flag") and v.get("picks")):
                continue
            if v.get("ex_skip") is True:
                skip += 1; continue
            if v.get("ex_skip") is not False:
                continue
            buy += 1
            if r.get("status") == "settled":
                bset += 1
                stake += sum(fnum(p.get("stake")) for p in v["picks"])
                ret += fnum(v.get("ret"))
                hits += 1 if v.get("hit") else 0
        return {"buy": buy, "bset": bset, "hits": hits, "stake": stake, "ret": ret, "skip": skip,
                "roi": (ret / stake * 100) if stake else 0}

    def _rare_box_today_stats(box):
        """v126b: 波乱BOXの当日集計(≤20%＝≤10%を含む・展示3位以下が買い)。"""
        buy = bset = hits = skip = 0; stake = ret = 0.0
        for r, u in uv_today:
            v = (u or {}).get("rare20") or {}
            bx = v.get(box) or {}
            if not (v.get("flag") and bx.get("picks")):
                continue
            if v.get("ex_skip") is True or (v.get("ex_skip") is False and not _box_ok(v, r.get("date"), r.get("rno"))):   # v132 / v145: A級勝負以外は見送り
                skip += 1; continue
            if v.get("ex_skip") is not False:
                continue
            buy += 1
            if r.get("status") == "settled" and str(bx.get("hit", "")) != "":
                bset += 1
                stake += sum(fnum(p.get("stake")) for p in bx["picks"])
                ret += fnum(bx.get("ret")); hits += 1 if str(bx.get("hit")) == "1" else 0
        return {"buy": buy, "bset": bset, "hits": hits, "stake": stake, "ret": ret, "skip": skip,
                "roi": (ret / stake * 100) if stake else 0}

    # ============ v199b(2026-10-28 藤田「希少・波乱の目 波乱の目・拡張版 も実弾の案 成績表の通算 回収率も表記して」) ============
    #   今の実弾は波乱BOX(2連単6点＋3連単24点)。成績表では RB2/RB4 の2行の代わりに
    #   「希少・波乱の目(1号艇モーター≤10%)」「波乱の目・拡張版(≤20%のうち10%超)」の2行で出し、通算の回収率も付ける。
    #   1レースのBOXは1回だけ買う(≤10%は≤20%にも入るが二重に数えない)。2行の合計＝今までのRB2＋RB4。
    #   数えるのは実際に買った分だけ(展示で1号艇3位以下 かつ _box_ok)。表示だけ。買い目・判定・台帳・精算は変えない。
    def _rbx_tier(v):
        try:
            return "R10B" if fnum(v.get("mot1")) <= 10.0 else "R20B"
        except Exception:
            return "R20B"

    def _rbx_race(r, u):
        """このレースで実際に買った波乱BOX → (tier, 投資, 払戻, 的中, 精算済み)。買っていなければ None。"""
        v = (u or {}).get("rare20") or {}
        if not (v.get("flag") and v.get("ex_skip") is False and _box_ok(v, r.get("date"), r.get("rno"))):
            return None
        bxs = [b for b in ((v.get("box2") or {}), (v.get("box4") or {})) if b.get("picks")]
        if not bxs:
            return None
        st = sum(fnum(p.get("stake")) for b in bxs for p in b["picks"])
        done = r.get("status") == "settled" and all(str(b.get("hit", "")) != "" for b in bxs)
        rt = sum(fnum(b.get("ret")) for b in bxs) if done else 0.0
        hit = done and any(str(b.get("hit")) == "1" for b in bxs)
        return (_rbx_tier(v), st, rt, hit, done)

    def _rbx_tier_today_stats(tier):
        buy = bset = hits = 0; stake = ret = 0.0
        for r, u in uv_today:
            x = _rbx_race(r, u)
            if not x or x[0] != tier:
                continue
            buy += 1
            if x[4]:
                bset += 1; stake += x[1]; ret += x[2]; hits += 1 if x[3] else 0
        return {"buy": buy, "bset": bset, "hits": hits, "stake": stake, "ret": ret, "skip": 0,
                "roi": (ret / stake * 100) if stake else 0}

    @_pm
    def _rbx_tier_pairs_all(tier):
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            x = _rbx_race(r, u)
            if x and x[0] == tier and x[4] and x[1] > 0:
                out.append((x[1], x[2]))
        return out

    def _rare_box_ab_stats(mode):
        """v132: 波乱BOX(2連単＋3連単の合計)を A・B の目印で分けた当日集計。mode='or'|'and'。
        目印が無い記録(v132より前)は数えない。見送り＝展示で見送り or 目印に当てはまらない。"""
        buy = bset = hits = skip = 0; stake = ret = 0.0
        for r, u in uv_today:
            v = (u or {}).get("rare20") or {}
            ab = v.get("ab")
            if not (v.get("flag") and ab):
                continue
            if mode in ("orA", "orB", "orA4"):   # v135: AかB × 1号艇A級/B級(級が記録されたv135以降だけ) / v145: orA4=案2
                if not ab.get("c1"):
                    continue
                ok = bool(ab.get("A") or ab.get("B")) and ((ab.get("c1") in ("A1", "A2")) == (mode != "orB"))
                if mode == "orA4":
                    ok = ok and _box_plan2(v)
            else:
                ok = (ab.get("A") or ab.get("B")) if mode == "or" else (ab.get("A") and ab.get("B"))
            if v.get("ex_skip") is not False or not ok:
                if v.get("ex_skip") is not None:
                    skip += 1
                continue
            bxs = [v.get("box2") or {}, v.get("box4") or {}]
            if not any(b.get("picks") for b in bxs):
                continue
            buy += 1
            if r.get("status") == "settled" and all(str(b.get("hit", "")) != "" for b in bxs if b.get("picks")):
                bset += 1
                stake += sum(fnum(p.get("stake")) for b in bxs for p in (b.get("picks") or []))
                ret += sum(fnum(b.get("ret")) for b in bxs)
                hits += 1 if any(str(b.get("hit")) == "1" for b in bxs) else 0
        return {"buy": buy, "bset": bset, "hits": hits, "stake": stake, "ret": ret, "skip": skip,
                "roi": (ret / stake * 100) if stake else 0}

    def _v2_stats(key, rs):
        """v119: E2/F2/D2案(記録のみ)の集計。rs=[(row, uv)]。買い＝E2はflag、F2/D2は買い目あり。"""
        buy = bset = hits = skip = 0; stake = ret = 0.0
        for r, u in rs:
            v = (u or {}).get(key)
            if not isinstance(v, dict) or not v:
                continue
            ok = bool(v.get("flag")) if key == "form2" else bool(v.get("picks"))
            if not ok:
                skip += 1; continue
            buy += 1
            if r.get("status") == "settled" and str(v.get("hit", "")) != "":
                bset += 1
                stake += sum(fnum(p.get("stake")) for p in v.get("picks") or [])
                ret += fnum(v.get("ret")); hits += 1 if str(v.get("hit")) == "1" else 0
        return {"buy": buy, "bset": bset, "hits": hits, "stake": stake, "ret": ret, "skip": skip,
                "roi": (ret / stake * 100) if stake else 0}

    def _form_watch_rows():
        """v120: E案の買いを『見送り候補に当たる／当たらない』で分けた当日＋通算（記録のみ・判定は不変）。"""
        try:
            def st(rs, pred):
                buy = bset = hits = 0; stake = ret = 0.0
                for r, u in rs:
                    v = (u or {}).get("form") or {}
                    if not v.get("flag") or "watch_a" not in v or not pred(v):
                        continue
                    buy += 1
                    if r.get("status") == "settled" and str(v.get("hit", "")) != "":
                        bset += 1; stake += sum(fnum(p.get("stake")) for p in v.get("picks") or [])
                        ret += fnum(v.get("ret")); hits += 1 if str(v.get("hit")) == "1" else 0
                return {"buy": buy, "bset": bset, "hits": hits, "stake": stake, "ret": ret, "skip": 0,
                        "roi": (ret / stake * 100) if stake else 0}
            uv_all = _uv_slim(("form",))   # v204
            def cum(pred):
                s_ = st(uv_all, pred)
                return "通算 %d件・的中%d・回収率%.1f%%" % (s_["bset"], s_["hits"], s_["roi"])
            items = (
                ("E案の買いのうち「1号艇A級 または 2〜6号艇にA級4人以上」＝見送り候補A（もし見送っていたら浮いた分）",
                 lambda v: bool(v.get("watch_a"))),
                ("E案の買いのうち「当地勝率1位の強い2〜4号艇が2着候補の外」＝見送り候補B",
                 lambda v: bool(v.get("watch_loc"))),
                ("E案の買いのうち見送り候補A・Bのどちらにも当たらない＝残る買い",
                 lambda v: not v.get("watch_a") and not v.get("watch_loc")),
            )
            h = ('<div class="tsub" style="margin-top:12px;font-weight:800;color:%s">'
                 '&#128270; E案の見送り候補（v120・記録のみ／E案の買い判定は変えていない）</div>'
                 '<div class="tsub" style="font-size:11px">若松3R（9/22・1号艇A1・2〜6号艇にA級5人・2号艇が当地勝率1位→1-2-5で外れ）を受けて追加。'
                 '8/20〜9/20の最終オッズでは、E案の買いのうち1号艇A級は20R・回収25.2%%、2〜6号艇にA級4人以上は12R・的中0。'
                 '2週間ほど並べて、見送り候補の方が明らかに負けていれば実際の判定に入れる。</div>') % _FORM_COLOR
            for lab, pred in items:
                h += _uv_row(lab + '<span style="font-weight:400">　（%s）</span>' % cum(pred),
                             st(uv_today, pred), color=_FORM_COLOR)
            return h
        except Exception as _e:
            print("[v120 rows]", _e, flush=True)
            return ""

    def _g_filter_rows():
        """v121: G案の買いを ③お金の集中 と ②1号艇以外の頭 で分けた当日＋通算（記録のみ・G案の買い判定は不変）。"""
        try:
            def orig(v):
                """v122: 元のG案(絞り込み前)の買い目・当否。v122以前は実際の買いがそのまま元のG案。"""
                if v.get("g0_picks"):
                    return v["g0_picks"], v.get("g0_hit", ""), v.get("g0_ret")
                if v.get("status") == "買い" and v.get("picks"):
                    return v["picks"], v.get("hit", ""), v.get("ret")
                return None, "", 0
            def head_of(v):
                if "head" in v:
                    return int(v.get("head") or 0)
                pk0 = orig(v)[0] or [{}]
                try:
                    return int(str(pk0[0].get("combo", "0")).split("-")[0])
                except Exception:
                    return 0
            def st(rs, pred):
                buy = bset = hits = 0; stake = ret = 0.0
                for r, u in rs:
                    v = (u or {}).get("gplan") or {}
                    pk0, h0, r0 = orig(v)
                    if not pk0 or not pred(v):
                        continue
                    buy += 1
                    if r.get("status") == "settled" and str(h0) != "":
                        bset += 1; stake += sum(fnum(p.get("stake")) for p in pk0)
                        ret += fnum(r0); hits += 1 if str(h0) == "1" else 0
                return {"buy": buy, "bset": bset, "hits": hits, "stake": stake, "ret": ret, "skip": 0,
                        "roi": (ret / stake * 100) if stake else 0}
            uv_all = _uv_slim(("gplan",))   # v204
            def cum(pred):
                s_ = st(uv_all, pred)
                return ("通算 %d件・的中%d・投資%s円・払戻%s円・回収率%.1f%%"
                        % (s_["bset"], s_["hits"], f"{int(s_['stake']):,}", f"{int(s_['ret']):,}", s_["roi"]))
            has = lambda v: "g_conc" in v
            items = (
                ("元のG案（絞り込み前・3割以上下落の最大1点すべて）", lambda v: True),
                ("③ お金の集中：1番下がった組と2番目の差が%dpt以上（v121から記録）" % int(100 * _G_CONC_GAP),
                 lambda v: has(v) and bool(v.get("g_conc"))),
                ("③の外れ：差が%dpt未満（もし見送っていたら浮いた分）" % int(100 * _G_CONC_GAP),
                 lambda v: has(v) and not v.get("g_conc")),
                ("② 1号艇以外が頭（9/21の実弾開始から通算）", lambda v: head_of(v) not in (0, 1)),
                ("②の外れ：1号艇が頭", lambda v: head_of(v) == 1),
                ("③かつ②（＝v122からの実際の買い）", lambda v: has(v) and bool(v.get("g_conc")) and head_of(v) not in (0, 1)),
            )
            h = ('<div class="tsub" style="margin-top:12px;font-weight:800;color:%s">'
                 '&#128270; G案の絞り込み ③・②（元のG案の買いを分けたもの・記録のみ／v122から実際に買うのは③かつ②）</div>'
                 '<div class="tsub" style="font-size:11px">事前登録した2条件。後知恵版G 1,898R（判定時→最終オッズ）では、'
                 'G全体111.8%%に対し ③集中 117.1%%（1,024R・的中84）、②1号艇以外の頭 160.8%%（224R・的中20）。'
                 '本番と同じ「判定時→締切約5分前」で測り直し、的中30本以上たまってから実際の判定に入れるか決める。</div>') % _G_COLOR
            for lab, pred in items:
                h += _uv_row(lab + '<span style="font-weight:400">　（%s）</span>' % cum(pred),
                             st(uv_today, pred), color=_G_COLOR)
            return h
        except Exception as _e:
            print("[v121 rows]", _e, flush=True)
            return ""

    def _v2_block():
        """v119: 補正版(E2/F2/D2)を当日と通算で並べる。元の案(E/F/D)の同じ期間と比べられるようにする。"""
        try:
            uv_all = _uv_slim(("form", "form2", "fplan", "fplan2", "droi", "droi2"))   # v204
            since = min((r.get("date") for r, u in uv_all if (u or {}).get("form2") is not None), default=None)
            uv_since = _UvPacked((r, z) for r, z in list.__iter__(uv_all) if since and r.get("date") >= since)   # v286: 圧縮のまま絞る
            def cum(key):
                s_ = _v2_stats(key, uv_since)
                return ("通算 %d件・的中%d・投資%s円・払戻%s円・回収率%.1f%%"
                        % (s_["bset"], s_["hits"], f"{int(s_['stake']):,}", f"{int(s_['ret']):,}", s_["roi"]))
            def cum_old(key):
                buy = hits = 0; st = rt = 0.0
                for r, u in uv_since:
                    v = (u or {}).get(key) or {}
                    ok = bool(v.get("flag")) if key == "form" else bool(v.get("picks"))
                    if ok and r.get("status") == "settled" and str(v.get("hit", "")) != "":
                        buy += 1; st += sum(fnum(p.get("stake")) for p in v.get("picks") or [])
                        rt += fnum(v.get("ret")); hits += 1 if str(v.get("hit")) == "1" else 0
                return "元の案の同じ期間 %d件・的中%d・回収率%.1f%%" % (buy, hits, (rt / st * 100) if st else 0)
            h = ('<div class="tsub" style="margin-top:12px;font-weight:800;color:#2c3742">'
                 '&#128295; 補正版（v119・記録のみ）：1号艇の1着確率を「場」と「風」で補正し、判定時オッズを1割引いてEVを測り直した版</div>'
                 '<div class="tsub" style="font-size:11px">判定時オッズは当たる目ほど締切までに縮む（9/20の的中82本で平均0.93倍）。'
                 '戸田・平和島・鳴門・江戸川・桐生と風5m以上では1号艇を下げ、大村・徳山・若松・芦屋・福岡では上げる。'
                 '形・点数・金額は元の案と同じ。元の案と並べて、補正で成績が良くなるかを確かめる。</div>')
            for key, okey, lab, col in (("form2", "form", "E2案：E案の補正版", _FORM_COLOR),
                                        ("fplan2", "fplan", "F2案：F案の補正版", _F_COLOR),
                                        ("droi2", "droi", "D2案：D案の補正版", None)):
                h += _uv_row(lab + '<span style="font-weight:400">　（%s／%s）</span>' % (cum(key), cum_old(okey)),
                             _v2_stats(key, uv_today), color=col)
            return h
        except Exception as _e:
            print("[v119 block]", _e, flush=True)
            return ""

    # v63: 「どれを実際に買うのか」が一目で分かるように、実弾2つと記録専用を分離表示する。
    _dash_rows = []   # v152: 新しい上部ダッシュボード用に実弾の行を控える

    def _uv_row(label, s, live=False, color=None, plan=None, tag=None):
        if live and plan:
            _dash_rows.append({"label": label, "s": s, "color": color or "#1c7a38", "plan": plan})
        hr = (s["hits"] / s["bset"] * 100) if s["bset"] else 0
        badge = ('<span style="background:%s;color:#fff;border-radius:6px;padding:1px 7px;'
                 'font-size:11px;font-weight:800;margin-right:6px">%s</span>' % (color or "#1c7a38", tag)) if tag else ('<span style="background:%s;color:#fff;border-radius:6px;padding:1px 7px;'
                 'font-size:11px;font-weight:800;margin-right:6px">実際に買う</span>'
                 % (color or "#1c7a38") if live else
                 '<span style="background:%s;color:#fff;border-radius:6px;padding:1px 7px;'
                 'font-size:11px;font-weight:700;margin-right:6px">記録のみ</span>' % color if color else
                 '<span style="background:#e8ecf1;color:#5c6b7a;border-radius:6px;padding:1px 7px;'
                 'font-size:11px;font-weight:700;margin-right:6px">記録のみ</span>')
        col = color or ("#1c7a38" if live else "#8a97a5")
        pend = _live_pending_html(plan, color) if (live and plan) else ""
        return ('<div class="tsub" style="margin-top:10px;font-weight:700;color:%s">%s%s 当日成績</div>'
                '<div style="display:flex;gap:12px;flex-wrap:wrap;align-items:flex-start;margin-top:6px">'
                '<div class="kpi">'
                '<div class="tsub">買い<br><b>%d</b> レース</div>'
                '<div class="tsub">的中<br><b>%d</b> 本（%.0f%%）</div>'
                '<div class="tsub">投資 / 払戻<br><b>%s</b> / %s 円</div>'
                '<div class="tsub">回収率<br><b>%.1f%%</b></div>'
                '<div class="tsub">見送り<br><b>%d</b> レース</div>'
                '</div>%s</div>') % (col, badge, label, s["buy"], s["hits"], hr,
                             f"{int(s['stake']):,}", f"{int(s['ret']):,}", s["roi"], s["skip"], pend)
    uv_live = ('<div class="fcard" style="border-color:#1c7a38;background:#f4fbf6">'
               '<div style="font-weight:800;color:#1c7a38;font-size:15px">'
               '&#9989; 実際に買う枠（下の各レースのカードで「&#128994; 買い」になるもの）</div>'
               # v127(2026-09-23 藤田指示): 並び＝I案 → 希少・波乱の目 → 波乱の目・拡張版(＋波乱BOX) → E案 → 残り
               + (_uv_row("I案：展示で2番手より%.2f秒以上速い艇の単勝（1点×%d円）%s" % (_I_MARGIN, _I_UNIT, "" if _I_LIVE else "・記録のみ"), _iplan_stats(), live=_I_LIVE, color=_I_COLOR, plan="I") if _I_LIVE else "")
               # v154: 新I案
               + (_uv_row(("I案：1号艇B2級 × A1級なし のレースで、自モデルの2連単1位を軸に3着上位2艇の3連単2点＋軸の2連単1点（3点×%s円・v201〜）" if _IB_EX1 else
                           "I案：1号艇B2級 × A1級なし のレースで、自モデルの2連単1位を軸に3着上位2艇の3連単（2点×%s円・v154〜／2026/1〜9月 486R 140.3%%・的中13.4%%）")
                          % f"{_IB_UNIT:,}", _ibplan_stats(), live=True, color=_IB_COLOR, plan="IB") if (_IB_LIVE and _IB_BUY) else
                  (_uv_row("I案（記録のみ・v228〜）：1号艇B2級 × A1級なし のレースで、自モデルの2連単1位を軸にした買い目＝もし買っていたら（お金には数えない）",
                           _ibplan_stats(), live=False, color=_IB_COLOR, tag="記録のみ") if _IB_LIVE else ""))
               # v123: I案の艇を1着にした2連単・3連単
               + "".join(_uv_row("%s：I案の艇（H）を1着にした %s（%s×%d円）" % (lab, desc, n_, _IX_UNIT),
                                 _ixplan_stats(k), live=True, color=_I_COLOR, plan=k)
                         for (k, lab, desc), n_ in zip(_IX_PLANS, ("2〜3点", "8点〈横並びは12点〉")) if _IX_LIVE)
               # v117(2026-09-22 藤田指示「実際に買う枠に 希少・波乱の目(≤10%) と 拡張版(≤20%) を両方出して」)
               + ((_uv_row("希少・波乱の目（1号艇モーター激弱 &le;10%＝約1/180の希少・16点フォメで買い／展示で1号艇3位以下のときだけ）",
                         _rare_today_stats("rare"), live=True, color="#b8860b", plan="R10")
               + _uv_row("波乱の目・拡張版（1号艇モーター &le;20%＝1日約8件・16点フォメで買い／展示で1号艇3位以下のときだけ）",
                         _rare_today_stats("rare20"), live=True, color="#8a6d1f", plan="R20")) if _RARE16_LIVE else "")
               # v126b: 波乱BOX(≤20%・展示3位以下)。2連単BOX 1以外上位3艇(6点)／3連単BOX 1を含む上位4艇(24点)
               + ((_uv_row("波乱BOX①：2連単BOX（1号艇以外の総合力上位3艇・6点×1,000円／波乱の目≤20%かつ展示で1号艇3位以下・v145から&#128081;A級勝負のときだけ）",
                           _rare_box_today_stats("box2"), live=True, color="#8a6d1f", plan="RB2")
                   + _uv_row("波乱BOX②：3連単BOX（1号艇を含む総合力上位4艇・24点×1,000円／波乱の目≤20%かつ展示で1号艇3位以下・v145から&#128081;A級勝負のときだけ）",
                             _rare_box_today_stats("box4"), live=True, color="#8a6d1f", plan="RB4")
                   # v132: 目印A(風4m以上)・B(全国勝率のばらつき1.3以上)で分けたBOX 2種の合計成績(参考・買い判定は変えない)
                   + _uv_row("波乱BOX（2連単＋3連単）のうち「AかB」に当てはまるレース（A=風4m以上／B=6艇の全国勝率のばらつき1.3以上）",
                             _rare_box_ab_stats("or"), live=False, color="#1c7a38", tag="内訳")
                   + _uv_row("波乱BOX（2連単＋3連単）のうち「AとB両方」に当てはまるレース",
                             _rare_box_ab_stats("and"), live=False, color="#b23b3b", tag="内訳")
                   # v135: AかBを1号艇の級で分けた成績(v135以降の記録から)
                   # v145: 9/30から実弾は 👑A級勝負だけ。案1=A級勝負全部／案2=そのうち展示で1号艇4位以下(案1の一部・二重買いなし)
                   + _uv_row("&#128081; 案1：A級勝負レース（AかB × 1号艇A1・A2級）＝9/30から実際に買うのはこれだけ（" + _ZONE_A_NOTE + "）",
                             _rare_box_ab_stats("orA"), live=True, color="#b8860b", tag="実際に買う・案1")
                   + _uv_row("&#128081; 案2：A級勝負のうち展示で1号艇4位以下（案1の一部＝同じ買い目・二重には買わない／過去183R 143.7%）",
                             _rare_box_ab_stats("orA4"), live=True, color="#8a6400", tag="案2（案1の内訳）")
                   + _uv_row("波乱BOXのうち「AかB × 1号艇B1・B2級」（B級勝負・9/30から記録のみ／過去301R 80.5%）",
                             _rare_box_ab_stats("orB"), live=False, color="#5c6b7a", tag="内訳")) if _RARE_BOX_LIVE else "")
               # v146: J案＝拡張版のA・Bなし(展示1号艇3位以下)で、締切約5分前に1号艇頭の3連単15倍未満を全部
               + (_uv_row("&#128311; J案：波乱の目・拡張版の「A・Bなし」（展示で1号艇3位以下・風4m未満・勝率のばらつき1.3未満）で、"
                          "締切%g〜%g分前のオッズが%g倍未満の<b>1号艇頭の3連単を全部</b>（1点×%s円・v146〜／8/20〜9/30の最終オッズで73R 134.8%%・的中42.5%%）"
                          % (_G_HI, _G_LO, _J_ODDS_MAX, f"{_J_UNIT:,}"),
                          _jplan_stats(), live=True, color=_J_COLOR, plan="J") if _J_LIVE else "")
               # v256: S案（AIモデル）
               + (_uv_row("&#129001; S案（AI）：モデルの1号艇1着確率≤30%%・A級が6人中1人・モデル1位の1着確率≤40%%のレースで、<b>モデル上位3点の3連単</b>"
                          "%s（1点×%s円・v256〜／%s）" % ((("を<b>1〜%dRだけ</b>買う。直前情報がそろわないときは見送り" % _S_R_MAX), f"{_S_UNIT:,}", "v283〜の形の過去成績 7/1〜12/19 203R 139%・2025年2月〜 834R 113.5%（上位3本除く103%）") if _S_V283 else
                                                                    ("", f"{_S_UNIT:,}", "学習に使っていない期間 7〜9月123%・9〜12月123%・3〜6月130%、上位3本除く92〜108%")),
                          _splan_stats(), live=True, color=_S_COLOR, plan="S") if _S_LIVE else "")
               # v206: O案＝進入崩れ×1号艇1コース×市場の1号艇1着率35〜45%で、1号艇頭9点
               + (_uv_row("&#129001; O案（検証中・v253〜）：展示進入が<b>枠なり崩れ</b>で1号艇は1コースのレースのうち、<b>荒れやすい</b>（①1号艇の全国勝率3位以下 ②締切約5分前の市場の1号艇1着40%%未満 ③A級3人以上 のうち2つ以上）なら、"
                          "<b>3連単BOX上位%d個の締切約5分前%g〜%g倍の目を全部</b>（1点×%s円・金額には数えない／11/12〜12/04の崩れレース202Rで回収158.0%%・大穴3本抜き93.5%%・後半113.9%%。同じデータで選んだので実力は低めと見る）"
                          % (_O_AR_NBOX, _O_AR_LO, _O_AR_HI, f"{_O_UNIT:,}"),
                          _oplan_stats(), live=False, color=_O_COLOR, plan="O") if (_O_LIVE and _O_V253) else "")
               + (_uv_row("&#129001; O案：展示進入が<b>枠なり崩れ</b>で1号艇は1コースに残ったレースで、締切%g〜%g分前のオッズから出した市場の1号艇1着率が%d〜%d%%なら"
                          "<b>1号艇頭 → 2着 市場上位3艇・3着 市場上位4艇</b>の3連単9点%s（1点×%s円・v206〜／実践9/23〜11/11の5分前オッズで182R・的中46.7%%・回収122.6%%・大穴3本抜き109.0%%。実力は100〜110%%程度と見る）"
                          % (_G_HI, _G_LO, int(_O_P1_LO * 100), int(_O_P1_HI * 100), (("のうち<b>%g倍以上</b>だけ（v252〜）。<b>目印（展示で1号艇1位か、判定時→決定時に1号艇が+1pt超買われた）があるレースだけ</b>買う" if _O_V252 else "のうち<b>%g倍以上</b>だけ（v238〜）") % _O_ODDS_MIN if _O_ODDS_MIN > 0 else ""), f"{_O_UNIT:,}"),
                          _oplan_stats(), live=(not _O_KENSHO), color=_O_COLOR, plan="O") if (_O_LIVE and not _O_V253) else "")
               # v251: P案3BOX（大荒れ狙い）・I案2着広げを実弾に
               + (_uv_row("&#129002; %s：%s（1点×%s円・v251から実弾）" % (_P_FULL, _P_RULE, f"{_P_UNIT:,}"),
                          _pplan_stats(), live=True, color=_P_COLOR, plan="P") if (_P_EVAL and _P_LIVE) else "")
               + (_uv_row("&#128311; I案2着広げ：I案の軸の頭を1着に固定し、2・3着を軸の2着とI案の3着候補2艇のBOXにした3連単6点（1点×%s円・v251から実弾）" % f"{_IW_UNIT:,}",
                          _iwplan_stats(), live=True, color=_IW_COLOR, plan="IW") if (_IW_EVAL and _IW_LIVE) else "")
               # v147: K案＝混戦(人気上位5組の平均15.7倍以上)で見送りBに当たらなければ、ポセイドン上位5組
               + (_uv_row("&#128995; K案：混戦（判定時＝締切約10〜13分前の3連単 人気上位5組の平均%g倍以上）で、見送りB（市場がポセイドン上位5に%d%%以上・風%gm以上か波%gcm以上・展示タイムの幅%.2f秒以上）に当たらなければ"
                          "<b>ポセイドンのAI確率上位%d組の3連単</b>（1点×%s円＝1レース%s円・v147〜／8/20〜9/30の最終オッズで419R 133.7%%・的中12.6%%）。"
                          "v148から、市場がポセイドン上位5に%d%%以上（R1だけ）で見送るレースは、代わりに<b>H2（1着1号艇・2着キー艇の内隣・3着全の4点）</b>を買う"
                          % (_K_AVG5_MIN, int(100 * _K_MKT5_MAX), _K_WIND, _K_WAVE, _K_EXW, _K_N, f"{_K_UNIT:,}", f"{_K_N * _K_UNIT:,}", int(100 * _K_MKT5_MAX)),
                          _kplan_stats(), live=True, color=_K_COLOR, plan="K") if _K_LIVE else "")
               # v150: L案＝C案の目×過小評価キー買い×混戦でない
               + (_uv_row("&#128996; L案：C案（中オッズEV）の買い目が出て、過小評価キーのどれかが「買い」のレースで、"
                          "締切%g〜%g分前に混戦でない（人気上位5組の平均%g倍未満）なら<b>C案の目</b>（1点×%s円・v150〜／"
                          "8/20〜9/30の最終オッズで243R 143.0%%・C案×過小評価キー全体では313R 125.3%%・的中9.6%%）"
                          % (_G_HI, _G_LO, _L_AVG5_MAX, f"{_L_UNIT:,}"),
                          _lplan_stats(), live=True, color=_L_COLOR, plan="L") if _L_LIVE else "")
               # v185: M案＝当てやすいレース（少ない点数で当たる確率40%に届くレースだけ）記録のみ
               + (_uv_row("M案（当てやすいレース）：自モデルの3連単を確率の高い順に足して、<b>%d点以内で当たる確率%d%%に届くレース</b>だけ、"
                          "その点を確率に比例した金額（合計%s円）で買う。★★＝%d点以内・★＝%d点以内。v185〜／9/1〜10/17の検証 ★★227R 的中50.2%%・回収87.4%%、★含む1,679R 的中46.8%%・回収79.3%%"
                          % (_M_KMAX, int(_M_TARGET * 100), f"{_M_TOTAL:,}", _M_K2, _M_KMAX), _mplan_stats(), live=False, color=_M_COLOR)
                  + _uv_row("M案のうち★★（%d点以内で%d%%に届く・1日約5R）" % (_M_K2, int(_M_TARGET * 100)),
                            _mplan_stats("t2"), live=False, color=_M_COLOR, tag="内訳")
                  if _M_EVAL else "")
               # v272: T案＝当てやすい×オッズがつく（記録のみ）
               + (_uv_row("T案（検証中）：M案モデルで<b>8〜50倍かつ期待値1.3以上の目を最大6点・合計確率25%以上・全部1号艇が頭</b>かつ<b>A 展示で2〜4艇が動いた</b>＋<b>B 1号艇の市場1着率50%以上で展示1〜2位</b>の両方がそろったレースだけ（1点1,000円・v279〜）／9/23〜12/16の検証 13R 的中9本・回収403%（件数が少なく、この数字は続かない前提）",
                          _tplan_stats(), live=_T_LIVE, color=_T_COLOR, plan="T") if _T_EVAL else "")
               # v185c: M案3点版＝実弾
               + (_uv_row("&#128156; M案3点版：自モデルの確率の高い上位3点で<b>当たる確率%d%%以上</b>のレースだけ（展示がそろったとき・%s・1日約2〜3R・v185c〜／v221〜 3点とも1号艇が頭のときだけ／過去の分も1点%s円で計算し直して表示）"
                          % (int(_M3_TARGET * 100), (("1点%s円×期待値1.0以上の点（上位3点のうち・v267〜）" % f"{_M3_UNIT:,}") if _M3_EVSEL else ("1点%s円×3点＝%s円（v216）" % (f"{_M3_UNIT:,}", f"{_M3_UNIT * 3:,}"))) if _M3_UNIT else ("金額は確率に比例・合計%s円" % f"{_M_TOTAL:,}"), f"{(_M3_UNIT or 0):,}"), _mplan_stats("p3"), live=_M3_LIVE, color=_M_COLOR, plan="M3") if _M_EVAL else "")
               # v239: 新M案＝3点版のうち展示で1号艇3位以下のレースだけ（3点版とは別に買う）
               + (_uv_row("&#127800; 新M案：M案3点版の買いのうち<b>展示タイムで1号艇が%d位以下</b>のレースだけ、同じ上位3点を<b>1点%s円</b>（1レース%s円・v239〜／M案3点版とは別に買う・"
                          "1/1〜11/29の作り直しで154R 的中51.3%%・回収100.5%%、直近3か月48R 的中60.4%%・回収120.6%%）"
                          % (_MX_EXRANK, f"{_MX_UNIT:,}", f"{_MX_UNIT * 3:,}"), _mplan_stats("px"), live=True, color=_MX_COLOR, plan="MX") if (_M_EVAL and _MX_LIVE) else "")
               + _uv_row("E案：フォーメーション 1着1号艇・2着=展示最速(%d号艇以上)とその内隣・3着=総合力上位3艇"
                         "（6点×%d円〈9/28まで8点〉・v142から案1＝展示差0.15秒以下・1号艇の全国勝率4.74以上・波3cm以下のときだけ・判定は8点の板に一桁オッズ無し(最人気%.0f倍以上)かつ平均EV&ge;%.1f・2〜4号艇の明らかな強者が2着候補の外なら見送り）"
                         % (_FORM_MIN_FAST, _FORM_UNIT, _FORM_MIN_BOARD, _FORM_EV),
                         _form_stats(True), live=True, color=_FORM_COLOR, plan="E")
               + (_uv_row("B案：≥40混戦（過小評価キー・買い目はA案と共通＝4点のうち150倍以下の点だけ〈v144〉）", uv40, live=True, plan="B") if _B_LIVE else "")
               + (_uv_row("A案：安定型 keyp&ge;10%（v156から候補8点のうち「1着(裏)」「2着(逆)」を除く15〜150倍の点・v179からさらにEV1.0〜2.5の点だけ・1点1,000円・v168ゲート／v174場の1号艇率60%%以上は買わない）".replace("%%","%"), uv_stable_live, live=True, plan="A")
                  if (_A_LIVE or uv_stable_live["buy"]) else "")   # v222: 記録のみ後は、v222より前に判定した実弾が今日あるときだけ出す
               # v222: A案（記録のみ）＝もし買っていたら（お金には数えない）
               + (_uv_row("A案（記録のみ・v222〜）：もし今までの決まりで買っていたら（お金には数えない）", uv_stable_rec, live=False,
                          color="#5c6b7a", tag="記録のみ") if not _A_LIVE else "")
               # v173: 場の1号艇1着60%以上＝見送り候補（記録のみ・買い方は変えない）
               + (lambda _s1, _s0: _uv_row("A案の<b>見送り</b>（同じ場の今日それまでの1号艇1着が60%%以上・2R以上＝v174から実際に買わない）"
                          "＝もし買っていたら（v173〜の通算 %dR・的中%d・投資%s円・払戻%s円・回収率%.1f%%）"
                          % (_s1["bset"], _s1["hits"], f"{int(_s1['stake']):,}", f"{int(_s1['ret']):,}", _s1["roi"]),
                          _av_stats(True), live=False, color="#b23b3b", tag="内訳")
                  + _uv_row("A案のうち実際に買う（場の1号艇1着60%%未満）（v173〜の通算 %dR・的中%d・投資%s円・払戻%s円・回収率%.1f%%）"
                          % (_s0["bset"], _s0["hits"], f"{int(_s0['stake']):,}", f"{int(_s0['ret']):,}", _s0["roi"]),
                          _av_stats(False), live=False, color="#1c7a38", tag="内訳"))(_av_stats(True, since=True), _av_stats(False, since=True))
               # v174: 頭が展示1〜2位の点だけ買っていたら（記録のみ・買い方は変えない）
               + (lambda _e1, _e0: _uv_row("A案（実際に買ったもの）のうち<b>頭が展示1〜2位の点だけ</b>買っていたら（記録のみ・v174〜の通算 %dR・的中%d・投資%s円・払戻%s円・回収率%.1f%%／"
                          "9/6〜10/8の検証 115R・的中17・回収251%%）"
                          % (_e1["bset"], _e1["hits"], f"{int(_e1['stake']):,}", f"{int(_e1['ret']):,}", _e1["roi"]),
                          _aexh_stats(True), live=False, color="#1f5fa8", tag="内訳")
                  + _uv_row("A案（実際に買ったもの）のうち頭が展示3位以下の点（記録のみ・v174〜の通算 %dR・的中%d・投資%s円・払戻%s円・回収率%.1f%%）"
                          % (_e0["bset"], _e0["hits"], f"{int(_e0['stake']):,}", f"{int(_e0['ret']):,}", _e0["roi"]),
                          _aexh_stats(False), live=False, color="#5c6b7a", tag="内訳"))(_aexh_stats(True, since=True), _aexh_stats(False, since=True))
               + ((_uv_row("C案：中オッズEV 厳選（%s の1点×%d円・検証中）"
                          % (dict(_MIDEV_SHADOWS)[_MIDEV_DISPLAY], _MIDEV_UNIT), uv_midev_sh[_MIDEV_DISPLAY], live=True)
                  if _MIDEV_DISPLAY else
                  _uv_row("C案：中オッズEV（少額・検証中／5点×%d円・1日%dレースまで）"
                          % (_MIDEV_UNIT, _MIDEV_DAILY_MAX), uv_midev, live=True)) if _C_LIVE else "")
               + (_uv_row("D案：%g〜%g倍×較正EV&ge;1.2 の較正EV上位3点（1点%d円＝最大%d円・v158から12〜13.9倍に絞った）"
                         % (_DROI_LO, _DROI_HI, _DROI_UNIT, _DROI_UNIT * _DROI_N), _droi_stats(), live=True, plan="D") if _D_LIVE else "")
               + (_uv_row("G案（②③版）：締切前に売れた中オッズの1点（判定時10〜50倍→締切%g〜%g分前に%d%%以上下落した組のうち最大の1点×%d円・③2番目との差%dpt以上かつ②1号艇以外が頭のときだけ）%s" % (_G_HI, _G_LO, int(100 * _G_DROP), _G_UNIT, int(100 * _G_CONC_GAP), "" if _G_LIVE else "・記録のみ"), _gplan_stats(), live=_G_LIVE, color=_G_COLOR, plan="G") if _G_LIVE else "")
               + (_uv_row("F案：改良モデル×市場の合成EV&ge;%.2f%s（1点%d円）%s" % (_F_EV, ("・<b>判定時%g〜%g倍の点だけ</b>（v175）" % _F_BAND) + ("・<b>その点が1点だけのレース</b>（v200）" if _F_ONE_ONLY else "") if _F_BAND else "・%d〜%d倍の組を全部" % (int(_F_LO), int(_F_HI)), _F_UNIT, "" if _F_LIVE else "・記録のみ"), _fplan_stats(), live=_F_LIVE, color=_F_COLOR, plan="F") if _F_LIVE else "")
               # v175: 帯の外で買わなかった点・頭が展示1位の点（記録のみ）
               + ((lambda _o, _x: _uv_row("F案の<b>10〜20倍の外</b>で買わなかった点＝もし買っていたら（記録のみ・v175〜の通算 %dR・的中%d・投資%s円・払戻%s円・回収率%.1f%%）"
                          % (_o["bset"], _o["hits"], f"{int(_o['stake']):,}", f"{int(_o['ret']):,}", _o["roi"]), _fband_stats("out"), live=False, color="#b23b3b", tag="内訳")
                  + _uv_row("F案（帯の制限なし＝v169の買い方）のうち<b>頭が展示1位の点だけ</b>（記録のみ・v175〜の通算 %dR・的中%d・投資%s円・払戻%s円・回収率%.1f%%／9/21〜10/8の検証 155R・回収145%%）"
                          % (_x["bset"], _x["hits"], f"{int(_x['stake']):,}", f"{int(_x['ret']):,}", _x["roi"]), _fband_stats("exh1"), live=False, color="#1f5fa8", tag="内訳"))
                  (_fband_stats("out", since=True), _fband_stats("exh1", since=True)) if (_F_LIVE and _F_BAND) else "")
               + '<div class="tsub" style="margin-top:8px">'
                 + ('<b>2026-09-23からB案を実弾に戻し、F案は記録のみ</b>にしました。'
                    'A案とB案は<b>同じ買い目</b>（4点のうちオッズ150倍以下の点だけ〈v144からEV条件なし〉）なので、両方に「買い」が出ても買うのは1回分。'
                    'この買い目の条件は8/28〜9/22の266Rで実払戻253.2%ですが、条件を決めた後(9/19〜)はまだ26R・的中1です。'
                    'F案は実弾34Rで54.2%、買い目のほぼ全部がモデルの過大評価に乗っていたため外しました。'
                    + ('C案・D案・E案も並行してライブ検証中。' if _C_LIVE else
                       '<b>C案は2026-09-21から記録のみ</b>。D案・E案も並行してライブ検証中。')
                    if (_B_LIVE and not _F_LIVE) else
                    ('A案・B案（過小評価キー）・D案（低中オッズ較正EV）を並行してライブ検証中。'
                     'A案とB案は<b>同じ買い目</b>なので、両方に「買い」が出ても買うのは1回分。'
                     if _B_LIVE else
                     ('<b>v151（10/1〜）からB案は記録のみ</b>。A案（安定型）は実弾のまま（v156から候補8点のうち「1着(裏)」「2着(逆)」を除く15〜150倍の点）。' if not _F_LIVE else '<b>B案は記録のみ</b>。A案（安定型）は実弾のまま（v156から候補8点のうち「1着(裏)」「2着(逆)」を除く15〜150倍の点）。<b>F案（改良モデル×市場の合成EV）は v159（10/2〜）から実弾に戻しました</b>（v158の絞り込み＝展示で1号艇3位以下なら1号艇頭の組を外す、を含む）。<b>K案・L案は v160（10/3〜）から記録のみ</b>（判定と精算は続けて前向きに測る）。<b>I案は v161（10/3〜）から軸に1号艇がいないレースを見送り</b>、v162（10/3〜）からA2級がいないレースも見送り（見送った目は記録に残す）。<b>F案は v163（10/3〜）から締切約5分前に決定</b>（判定時より10%以上下がった組は買わない。v169（10/7〜）から3割以上下がった組だけ買わない）。I案の2連単・3連単フォーメーション（頭＝I案＋全国2連率1位）は v164 から記録のみで表示。')))
                 + 
                 ('<br><b>C案とD案は検証中の枠です。</b>'
                  'C案は的中30本・D案は的中30本を貯めてから採否を決めます'
                  '（2026-09-20時点でC案10本・D案2本＝<b>まだ判定できる段階ではありません</b>）。'
                  if _C_LIVE else
                  ('<br><b>D案は検証中の枠です</b>（的中30本を貯めてから採否を決めます）。' if _D_LIVE else '<br><b>D案・G案は v170（10/7〜）から記録のみ</b>（買い目には出しません。判定と精算は続けて下の「記録のみ」に残します）。'))
                 + ('<br>&#9888;&#65039; <b>波乱≤10%／≤20%</b>は1回16,000円（16点×1,000円）で、'
                 '≤20%は1日10件以上出ることがあり<b>金額ではここが最大</b>になります（実測 9/18は17件・179,600円）。' if _RARE16_LIVE else
                 '<br>&#9888;&#65039; <b>波乱の目（≤10%／≤20%）はv139からBOX2種だけ実弾</b>（1回30,000円＝2連単BOX6点＋3連単BOX24点）。'
                 '<b>v145（9/30〜）は &#128081;A級勝負（AかB×1号艇A級）のときだけ買う</b>。案2＝そのうち展示で1号艇4位以下（同じ買い目・二重買いなし）。'
                 '16点フォメは回収率が低く（1〜9月 67.6%）記録のみにしました。')
                 + ('<br>&#128311; <b>J案（v146・10/1〜）</b>：波乱の目・拡張版の「A・Bなし」（BOXを買わない側）で、'
                    '<b>判定時（締切約10〜13分前）</b>のオッズが%g倍未満の<b>1号艇頭の3連単を全部</b>買う（1点%s円・平均3〜4点）。'
                    '買いは締切4〜6分前に決まるので、スマホ通知とカードで確認してください。'
                    '根拠は8/20〜9/30の最終オッズで73R・134.8%%（9月144.8%%・8月89.1%%）。オッズの無い1〜8月の推定は約87%%で、まだ未実証です。'
                    % (_J_ODDS_MAX, f"{_J_UNIT:,}") if _J_LIVE else '')
                 + ('<br>&#128995; <b>K案（v147・10/1〜）</b>：全レースが対象。判定時（締切約10〜13分前）に、人気上位5組の平均が%g倍以上の<b>混戦</b>で、'
                    '<b>見送りB</b>（市場がポセイドン上位5に%d%%以上／風%gm以上か波%gcm以上／展示タイムの幅%.2f秒以上）に当たらなければ、'
                    '<b>ポセイドンのAI確率上位%d組</b>を1点%s円で買う（1日約10R・1レース%s円）。'
                    '根拠は8/20〜9/30の最終オッズで419R・133.7%%（的中12.6%%）。締切前のオッズでの成績はまだ無く、未実証です。'
                    '<b>v148</b>：AIと市場が同じ見方（R1だけ）で見送る混戦は、代わりに<b>H2（1-キー艇の内隣-全の4点）</b>を買う（9/20〜9/29で58R 233.6%%・10日分の後知恵）。'
                    % (_K_AVG5_MIN, int(100 * _K_MKT5_MAX), _K_WIND, _K_WAVE, _K_EXW, _K_N, f"{_K_UNIT:,}", f"{_K_N * _K_UNIT:,}") if _K_LIVE else '')
                 + ('<br>&#128996; <b>L案（v150・10/1〜）</b>：記録のみのC案の目のうち、同じレースで過小評価キーも「買い」と言っているものだけを、'
                    '<b>判定時（締切約10〜13分前）に混戦でなければ</b>1点%s円で買う。C案だけだと84%%・過小評価キーが見送りの側は76%%で、利益はこの重なりに集中していた。'
                    '根拠は8/20〜9/30の最終オッズ（後知恵・的中30本程度）で、週次検証H13で前向きに確かめます。'
                    % f"{_L_UNIT:,}" if _L_LIVE else '')
                 + '該当レースと展示の判定は下の「波乱の目」ブロックを見てください。'
                 '<br>下の「記録のみ」は<b>買いません</b>。</div></div>')
    uv_shadow = ('<div class="fcard" style="border-color:#dbe2ea">'
                 '<div style="font-weight:700;color:#5c6b7a;font-size:15px">'
                 '&#128203; 記録のみのバケット（買わない・検証用）　%d件</div>' % ((35 if _MIDEV_DISPLAY else 31 + len(_MIDEV_SHADOWS)) + (0 if _F_LIVE else 1) + (0 if _B_LIVE else 1) + 1 + (0 if _C_LIVE else 1) + (0 if _G_LIVE else 1) + (0 if _D_LIVE else 1) + (0 if _I_LIVE else 1) + (0 if _RARE16_LIVE else 2))
                 + ("" if _I_LIVE else _uv_row("旧I案：展示で2番手より%.2f秒以上速い艇の単勝（1点×%d円）・記録のみ" % (_I_MARGIN, _I_UNIT), _iplan_stats(), live=False, color=_I_COLOR))
                 + ("" if _IX_LIVE else "".join(_uv_row("旧%s：旧I案の艇（H）を1着にした %s・記録のみ（v154〜）" % (lab, desc), _ixplan_stats(k), live=False, color=_I_COLOR)
                                               for (k, lab, desc) in _IX_PLANS))
                 # v139: 波乱の目の16点フォメは記録のみ(実弾はBOX2種だけ)
                 + ("" if _RARE16_LIVE else (_uv_row("希少・波乱の目 16点フォメ（頭-2着4艇-3着全・&le;10%・展示で1号艇3位以下）・記録のみ", _rare_today_stats("rare"), live=False, color="#b8860b")
                                            + _uv_row("波乱の目・拡張版 16点フォメ（頭-2着4艇-3着全・&le;20%・展示で1号艇3位以下）・記録のみ", _rare_today_stats("rare20"), live=False, color="#8a6d1f")))
                 + ("" if _G_LIVE else _uv_row("G案（②③版）：締切前に売れた中オッズの1点（判定時10〜50倍→締切%g〜%g分前に%d%%以上下落した組のうち最大の1点×%d円・③2番目との差%dpt以上かつ②1号艇以外が頭のときだけ）%s" % (_G_HI, _G_LO, int(100 * _G_DROP), _G_UNIT, int(100 * _G_CONC_GAP), "" if _G_LIVE else "・2026-10-07(v170)から記録のみ"), _gplan_stats(), live=_G_LIVE, color=_G_COLOR))
                 + ("" if _D_LIVE else _uv_row("D案：%g〜%g倍×較正EV&ge;1.2 の較正EV上位3点（1点%d円）・2026-10-07(v170)から記録のみ"
                                              % (_DROI_LO, _DROI_HI, _DROI_UNIT), _droi_stats()))
                 + ("" if _B_LIVE else _uv_row("B案：≥40混戦（過小評価キー）・2026-10-01(v151)から記録のみ（実弾466R 86.3%・9/21以降53R的中0）", uv40))
                 + ("" if (_C_LIVE or not _MIDEV_DISPLAY) else
                    _uv_row("C案：中オッズEV 厳選（%s の1点×%d円）・2026-09-21から記録のみ"
                            % (dict(_MIDEV_SHADOWS)[_MIDEV_DISPLAY], _MIDEV_UNIT), uv_midev_sh[_MIDEV_DISPLAY]))
                 + ("" if _F_LIVE else _uv_row(("F案：改良モデル×市場の合成EV&ge;%.2f・判定時%g〜%g倍の点が1点だけのレース（1点%d円）・記録のみ（v200b）" % ((_F_EV,) + tuple(_F_BAND) + (_F_UNIT,)))
                                         if (_F_EVAL and _F_BAND and _F_ONE_ONLY) else
                                         ("F案：改良モデル×市場の合成EV&ge;%.2f・%d〜%d倍の組を全部（1点%d円）%s" % (_F_EV, int(_F_LO), int(_F_HI), _F_UNIT, "" if _F_LIVE else "・記録のみ")),
                                         _fplan_stats(), live=_F_LIVE, color=_F_COLOR))
                 + _uv_row("≥40混戦＋1号艇展示良好（B案改良案）", uv40_ex)
                 + _uv_row("≥40混戦＋穏やか水面 波&lt;4cm（B案改良案2）", uv40_calm)
                 + _uv_row("≥40混戦＋期待値ev&ge;1.2", uv40_ev12)
                 + _uv_row("≥40混戦＋期待値ev&ge;1.3", uv40_ev13)
                 + _uv_row("≥40混戦＋進入クリーン（キーが外に回されず本命も動かない）", uv40_lane)
                 + _uv_row("A案・B案が重なったレースだけ（≥40混戦＋keyp&ge;10%・買い目はA/Bと同一）", uv40_stable)
                 + _uv_row("B案＋キーが内枠2・3（外枠4-6のキーは的中率が半分）", uv40_in)
                 + _uv_row("B案＋キー内枠＋実弾4点のEV&ge;1.0", uv40_in_ev)
                 + _uv_row("別系統：キー内枠＋実弾4点のEV&ge;1.2（混戦ゲートを使わない）", uv_in_ev12)
                 + "".join(_uv_row("買い目の組み方：%s（A案・B案の買いレースが対象）" % lab, uvp[nm])
                           for nm, lab, _ in _UVP_FILTERS)
                 + "".join(_uv_row("本命オッズ帯：%s" % lab, uvfav[nm])
                           for nm, lab, _, _, _ in _UVFAV_FILTERS)
                 + "".join(_uv_row("C案×本命オッズ帯：%s" % lab, uv_midev_sh[nm])
                           for nm, lab in _MIDEV_SHADOWS if nm in _MIDEV_FAV_BANDS)
                 + _uv_row("≥55（厳選）", uv55)
                 + _uv_row("旧A案：安定型＋5連敗ストップ（v84で外した・比較用）", uv_stable_stop)
                 + _uv_row("仮説H2：キー艇3〜6号艇 → 1着1号艇・2着キーの内隣・3着全（4点×%d円）" % _H2_UNIT,
                           _h2_stats())
                 + _v2_block()
                 + _form_watch_rows()
                 + _g_filter_rows()
                 + _uv_row("E案：EVが1.0未満で見送ったレース（もし買っていたら・比較用）",
                           _form_stats(False), color=_FORM_COLOR)
                 + _uv_row("E案：EVを見ずに形だけで全部買った場合（実測91%が上限の形）",
                           _form_stats(None), color=_FORM_COLOR)
                 + _uv_row("E案：EVの条件だけ外す（形・板に一桁なし・8点すべて%d倍以上）"
                           "＝9/21検証 30日202R・的中24・102.8%%（EV≥1.0の現行は78.5%%）" % int(_FORM_MIN_ODDS),
                           _form_stats("noev"), color=_FORM_COLOR)
                 + _uv_row("1号艇1着に賭ける（合成単勝・EV&ge;1.0のときだけ・1本%d円）" % _MKT1_UNIT,
                           _mkt1_stats(True))
                 + _uv_row("同上：EVが1.0未満だったレース（比較用）", _mkt1_stats(False))
                 + _uv_row("同上：全件（＝市場の歪みそのもの。基準は75%）", _mkt1_stats(None))
                 + _uv_row("1着1号艇固定：2着=総合力2・3位／3着=全（8点×%d円・EV&ge;%.1f通過のみ）"
                           % (_FIX1_UNIT, _FIX1_EV), _fix1_stats("fix1", True))
                 + _uv_row("同上：EVゲートを通らなかったレース（比較用）", _fix1_stats("fix1", False))
                 + _uv_row("1着1号艇固定：2着=展示最速＋その内隣／3着=全（原案・全件）",
                           _fix1_stats("fix1ex", None))
                 + ("".join(_uv_row("C案の比較案：%s（1点%d円）" % (lab, _MIDEV_UNIT), uv_midev_sh[nm])
                             for nm, lab in _MIDEV_SHADOWS
                             if nm in ("midev_sel", "midev_ev2n2", "midev_ev2h1", "midev_ev2gap")
                             and nm != _MIDEV_DISPLAY)
                    if _MIDEV_DISPLAY else "")
                 + (_uv_row("C案の元の条件（10〜50倍×EV&ge;1.5・最大5点×%d円・上限なし全件）" % _MIDEV_UNIT,
                            uv_midev_all) if _MIDEV_DISPLAY else
                    _uv_row("中オッズEV（10〜50倍×EV&ge;1.5・最大5点×100円）", uv_midev)
                    + "".join(_uv_row("C案の厳選候補：%s（1点%d円）" % (lab, _MIDEV_UNIT), uv_midev_sh[nm])
                              for nm, lab in _MIDEV_SHADOWS))
                 + '<div class="tsub" style="margin-top:8px">'
                   'これらは「もしこの条件で買っていたら」を記録しているだけで、'
                   '<b>実際にはお金を入れていません</b>。実弾に昇格させるのは、'
                   '上の「通算と95%信頼区間」で下限が100%を超えてからです。</div></div>')
    uv_kpi = uv_live + uv_shadow

    # v79 (2026-09-18 藤田指示「展示タイムも全レース表示するようにして」):
    #   これまで展示タイムは波乱の目(≤10%/≤20%)の表で「1号艇の順位」だけ出していた。
    #   /final の全レースカードに 6艇ぶんの展示タイム(順位つき)＋展示進入 を表示する。
    #   取得元は当日 openapi の直前情報(1回だけ取得してカードと波乱ブロックで共用)。
    #   openapi に未反映で締切25分前〜2分後のレースは公式 beforeinfo を直読み(60秒キャッシュ)＝v75と同じ経路。
    try:
        _rare_data = fetch_openapi(hd)
    except Exception:
        _rare_data = None

    _ex_cache = {}

    def _ex_line(r):
        """カード1枚ぶんの「展示タイム(6艇・順位つき)＋展示進入」の行。未公開なら『展示待ち』。"""
        try:
            jcd = int(r.get("jcd")); rno = int(r.get("rno"))
        except (TypeError, ValueError):
            return ''
        ck = (jcd, rno)
        if ck in _ex_cache:
            return _ex_cache[ck]
        rc = find_race(_rare_data, jcd, rno) if _rare_data is not None else None
        bi = None
        if rc is not None and r.get("status") != "settled":
            closed = _tri_parse_closed(r.get("closed_at"), now.date())
            ml = ((closed - now).total_seconds() / 60.0) if closed else None
            if ml is not None and -2 <= ml <= _BI_WINDOW and (_ex_rank1(rc) is None or _lane_desc(rc) is None):
                bi = fetch_beforeinfo(hd, jcd, rno)
        ex = {}
        if bi and len(bi.get("ex") or {}) >= 4:
            for f, v in (bi.get("ex") or {}).items():
                try:
                    ex[int(f)] = float(v)
                except (TypeError, ValueError):
                    pass
        elif rc is not None:
            try:
                for b in extract_boats(rc):
                    v = fnum(b.get("ex"))
                    if v > 0:
                        ex[int(b["frame"])] = v
            except Exception:
                ex = {}
        # v177(2026-10-10 藤田「希少・波乱の目のように他の案も 艇・級・勝率・2連率・展示 を出してほしい」):
        #   出走表が取れるレースは、全カード・①の行とも 6艇の表（_boat6_table）＋展示進入で出す。
        _inf = _boat_info(rc) if (rc is not None and _BOAT6_ALL) else {}
        if _inf:
            _FT_INFO[(int(jcd), int(rno))] = _inf   # v261: 展開のタブで使い回す（_boat_info をもう一度計算しない）
        if _inf:
            ld0 = None
            try:
                ld0 = _lane_desc(rc, bi) if len(ex) >= 4 else None
            except Exception:
                ld0 = None
            out = ('<div style="margin-top:4px;text-align:left"><div class="b6w" style="display:inline-block;vertical-align:top">%s</div>%s</div>'
                   % (_boat6_table(ex, _inf), ('<div style="display:inline-block;vertical-align:top;margin-left:8px">%s</div>'
                                               % _i_lane_html(ld0)) if ld0 else ""))
            _ex_cache[ck] = out
            return out
        if len(ex) < 4:
            out = ('<div style="margin-top:4px;font-size:13px"><span class="tsub">展示タイム</span>　'
                   '<b style="color:#8a6d1f">&#9203; 展示待ち</b>'
                   '<span class="tsub" style="font-size:11px">　締切30〜40分前ごろ判明（この画面は1分ごとに自動更新）</span></div>')
            _ex_cache[ck] = out
            return out
        best = min(ex.values()); worst = max(ex.values())
        cells = []
        for f in range(1, 7):
            v = ex.get(f)
            if v is None:
                cells.append('<span class="tsub">%d号 —</span>' % f)
                continue
            rk = 1 + sum(1 for g, w in ex.items() if g != f and w < v)
            if v <= best + 1e-9:
                col = 'color:#1c7a38;font-weight:800'
            elif v >= worst - 1e-9:
                col = 'color:#b23b3b'
            else:
                col = 'color:#2c3742'
            box = 'background:#fff3c4;border-radius:4px;padding:0 4px;' if f == 1 else ''
            cells.append('<span style="%s%s">%d号 <b>%.2f</b><span style="font-size:11px">(%d位)</span></span>'
                         % (box, col, f, v, rk))
        ld = _lane_desc(rc, bi) if rc is not None else None
        lane_s = ''
        if ld:
            if ld["wakunari"]:
                lane_s = '　<span style="font-size:12px">進入 <b style="color:#1c7a38">%s</b> <span style="color:#1c7a38">枠なり</span></span>' % ld["text"]
            else:
                lane_s = ('　<span style="font-size:12px">進入 <b style="color:#b8860b">%s</b> '
                          '<span style="color:#b8860b">枠なり崩れ</span>%s</span>'
                          % (ld["text"], ('（1号艇は1コース）' if ld["c1"] == 1
                                          else '<b style="color:#b23b3b">（1号艇が%dコース）</b>' % ld["c1"])))
        out = ('<div style="margin-top:4px;font-size:13px"><span class="tsub">展示タイム</span>　%s%s</div>'
               % ("　".join(cells), lane_s))
        _ex_cache[ck] = out
        return out

    def card(r):
        try:
            picks = json.loads(r.get("picks_json") or "[]")
        except Exception:
            picks = []
        # v76(2026-09-16 藤田指示「ややこしいから、実際に買うものだけ『買い』にして」):
        #   カード右上の大きい「買い/見送り」は、実際にお金を入れる A案・B案・C案 だけで決める。
        #   的中率重視モデル(本命型)の判定・星・5点の表はカードに出さない（台帳への記録は従来どおり継続）。
        try:
            uv = json.loads(r.get("uv_json") or "{}")
        except Exception:
            uv = {}
        _rk = (r.get("date"), str(r.get("jcd")), str(r.get("rno")))
        # v85: 4点のうちオッズ上限/EVフロアを通る点が無いレースは、判定は「買い」でも実際には買わない
        _legs_ok = bool(uv.get("picks"))
        _planB = (uv.get("dec40") == "買い" and _legs_ok and _B_LIVE)
        _planA = (uv.get("dec_stable") == "買い" and _legs_ok and _rk not in _A_STOPPED and not _a_gate_ng(uv))
        _planA_stopped = (uv.get("dec_stable") == "買い" and _rk in _A_STOPPED)
        _planA_gated = (uv.get("dec_stable") == "買い" and _legs_ok and _a_gate_ng(uv))   # v168
        _cpk = midev_shadow_picks(uv.get("midev") or {}, _MIDEV_DISPLAY) if (uv and _MIDEV_DISPLAY and _C_LIVE) else []
        # v77: 波乱の目(≤10%/≤20%)フォーメーション。展示で1号艇が3位以下(ex_skip False)と確認できた時だけ買い。
        #   ≤10%該当は≤20%にも該当し買い目は同一なので、二重買いにせず ≤10%(より希少)を優先ラベルにする。
        def _rare_buy(field):
            rr = uv.get(field) or {}
            return rr if (rr.get("flag") and rr.get("picks") and rr.get("ex_skip") is False) else None
        _rare10 = _rare_buy("rare"); _rare20 = _rare_buy("rare20")
        _rarebuy = (_rare10 or _rare20) if _RARE16_LIVE else None   # v139: 16点は記録のみ
        _rarelab = "波乱≤10%" if _rare10 else ("波乱≤20%" if _rare20 else None)
        # v126b(2026-09-23 藤田指示「記録じゃなくて実践に出して」): BOX 2種は ≤20% かつ 展示3位以下で買い。
        _rbsrc = _rare20 or _rare10     # v126b: ≤20%(≤10%を含む)で展示3位以下なら買い
        _rbox = [(k, (_rbsrc.get(k) or {})) for k in ("box2", "box4")] if (_rbsrc and _RARE_BOX_LIVE and _box_ok(_rbsrc, r.get("date"), r.get("rno"))) else []   # v132 / v145: 9/30〜はA級勝負だけ
        _rbox = [(k, v) for k, v in _rbox if v.get("picks")]
        _dpk = ((uv.get("droi") or {}).get("picks") or []) if _D_LIVE else []   # v78: D案(並行検証) / v170: 実弾のときだけ
        # v111(2026-09-21 藤田指示「E案も買いの時は赤い見送りを買いにして」):
        #   E案(フォーメーション・実弾)が右上の買い/見送り判定に入っておらず、E案 買いのレースでも
        #   「見送り」「どれも条件に当てはまらない」と出ていた。_form_line と同じ条件(flag かつ picks)で合流させる。
        _ev_c = (uv.get("form") or {}) if uv else {}
        _epk = (_ev_c.get("picks") or []) if _ev_c.get("flag") else []
        _fpk = ((uv.get("fplan") or {}).get("picks") or []) if _F_LIVE else []   # v100: F案(実弾のときだけ)
        _gv_c = (uv.get("gplan") or {}) if uv else {}
        _gpk = (_gv_c.get("picks") or []) if (_G_LIVE and _gv_c.get("status") == "買い") else []   # v108: G案
        _iv_c = (uv.get("iplan") or {}) if uv else {}
        _ipk = (_iv_c.get("picks") or []) if (_I_LIVE and _iv_c.get("flag")) else []   # v110: I案
        _jv_c = (uv.get("jplan") or {}) if uv else {}
        _jpk = (_jv_c.get("picks") or []) if (_J_LIVE and _jv_c.get("status") == "買い") else []   # v146: J案
        _sv_c = (uv.get("splan") or {}) if uv else {}
        _spk = (_sv_c.get("picks") or []) if (_S_LIVE and _sv_c.get("status") == "買い") else []   # v256: S案
        _tv_c = (uv.get("tplan") or {}) if uv else {}
        _tpk = (_tv_c.get("picks") or []) if (_T_LIVE and _tv_c.get("status") == "買い") else []   # v273: T案
        _ov_c = (uv.get("oplan") or {}) if uv else {}
        _opk = (_ov_c.get("picks") or []) if (_O_LIVE and not _V258_REC and _ov_c.get("status") == "買い") else []   # v206: O案（v258: 記録のみ）
        _pv_c = (uv.get("pplan") or {}) if uv else {}
        _ppk = (_pv_c.get("picks") or []) if (_P_EVAL and _pv_c.get("status") == "買い") else []   # v207: P案（検証中）
        _iw_c = (uv.get("ibwide") or {}) if uv else {}
        _iwpk = (_iw_c.get("picks") or []) if (_IW_EVAL and _iw_c.get("status") == "買い" and (_IW_LIVE or not _IW_HIDE_BUY)) else []   # v208: I案2着広げ（v254: 検証中は買い目に出さない）
        _kv_c = (uv.get("kplan") or {}) if uv else {}
        _kpk = (_kv_c.get("picks") or []) if (_K_LIVE and _kv_c.get("status") == "買い") else []   # v147: K案
        _ib_c = (uv.get("ibplan") or {}) if uv else {}
        _ibpk = (_ib_c.get("picks") or []) if (_IB_LIVE and _IB_BUY and _ib_c.get("status") == "買い") else []   # v154: 新I案（v228: 記録のみ）
        _lv_c = (uv.get("lplan") or {}) if uv else {}
        _lpk = (_lv_c.get("picks") or []) if (_L_LIVE and _lv_c.get("status") == "買い") else []   # v150: L案
        _ix_c = (uv.get("ixplan") or {}) if (uv and _IX_LIVE) else {}   # v123: I2/I3/I4案
        _ixpk = [(lab, k, _ix_c.get(k)) for k, lab, _ in _IX_PLANS if (_ix_c.get(k) or {}).get("picks")]   # v131: 案ごとに1行
        _plans = [lab for ok, lab in ((_planA, "A案"), (_planB, "B案"), (bool(_cpk), "C案"), (bool(_dpk), "D案"),
                                      (bool(_epk), "E案"), (bool(_fpk), "F案"), (bool(_gpk), "G案"), (bool(_ipk), "I案"), (bool(_jpk), "J案"), (bool(_spk), "S案"), (bool(_tpk), "T案（検証中）"), (bool(_opk), "O案（検証中）" if _O_KENSHO else "O案"), (bool(_ppk), _P_FULL), (bool(_iwpk), "I案2着広げ" if _IW_LIVE else "I案2着広げ（検証中）"),
                                      (bool(_kpk), "K案（H2）" if _kv_c.get("mode") == "H2" else "K案"), (bool(_lpk), "L案"), (bool(_ibpk), "I案")) if ok]
        _plans += [lab for k, lab, _ in _IX_PLANS if (_ix_c.get(k) or {}).get("picks")]
        if _rarebuy:
            _plans.append(_rarelab)
        _rzone = _box_zone(_rbsrc) if _rbsrc else None   # v135
        if _rbox:
            _plans.append(("波乱BOX&#128081;A級勝負" + ("・案2" if _box_plan2(_rbsrc) else "・案1") if _rzone == "A" else "波乱BOX") + ("" if _RARE16_LIVE else ("（≤10%）" if _rare10 else "（≤20%）")))
        isbuy = bool(_plans)
        badge = (('<span class="big buy">&#128994; 買い</span> <span class="tsub" style="font-weight:700;color:#1c7a38">%s</span>'
                  % "・".join(_plans)) if isbuy
                 else '<span class="big skip">&#128308; 見送り</span>')
        h = '<div class="fcard"><div class="fhead">'
        h += '<div><span class="ct">%s %sR</span> <span class="tsub">締切%s・判定%s</span></div>' % (
            ven(r.get("jcd")), r.get("rno"), r.get("closed_at", ""), str(r.get("ts", ""))[11:16])
        h += '<div>%s</div></div>' % badge
        h += '<!--FTX-->' + _ex_line(r) + '<!--FTB-->'   # v79: 展示タイム(6艇)＋展示進入を全レースのカードに表示 / v261: タブの区切り
        if isbuy:
            _tot = 0.0
            h += '<table><tr><th>案</th><th>買い目</th><th>オッズ</th><th>金額</th><th>的中時払戻（判定時オッズ）</th></tr>'
            if _planA or _planB:
                _lab = "・".join(x for x, ok in (("A案", _planA), ("B案", _planB)) if ok)
                for p in (uv.get("picks") or []):
                    o = p.get("odds"); stk = fnum(p.get("stake")); _tot += stk
                    pay = (o * stk) if (o is not None and stk) else None
                    h += '<tr><td>%s</td><td class="combo">%s</td><td>%s</td><td>%s円</td><td>%s</td></tr>' % (
                        _lab, p.get("combo"), (str(o) + "倍" if o is not None else "—"),
                        f"{int(stk):,}", (f"{int(pay):,}円" if pay else "—"))
                if _planA:   # v173: 同じ場の今日それまでの1号艇1着（見送り候補の目印・記録のみ）
                    _av = _a_vrate(uv, today, r)
                    if _av.get("n"):
                        h += ('<tr><td colspan="5" style="font-size:12px;color:%s">&#127754; この場の今日の1号艇1着 <b>%d/%d</b>%s</td></tr>'
                              % ("#b23b3b" if _av.get("flag") else "#5c6b7a", _av.get("w", 0), _av.get("n", 0),
                                 "　<b>⚠ 見送り候補</b>（1号艇がよく逃げている場＝A案が当たりにくい・記録のみで買いは変えない）" if _av.get("flag") else ""))
            for p in _cpk:
                o = p.get("odds"); stk = fnum(p.get("stake")); _tot += stk
                pay = (fnum(o) * stk) if (o is not None and stk) else None
                h += '<tr><td>C案</td><td class="combo">%s</td><td>%s</td><td>%s円</td><td>%s</td></tr>' % (
                    p.get("combo"), (str(o) + "倍" if o is not None else "—"),
                    f"{int(stk):,}", (f"{int(pay):,}円" if pay else "—"))
            for p in _dpk:
                o = p.get("odds"); stk = fnum(p.get("stake")); _tot += stk
                pay = (fnum(o) * stk) if (o is not None and stk) else None
                h += '<tr><td>D案</td><td class="combo">%s</td><td>%s</td><td>%s円</td><td>%s</td></tr>' % (
                    p.get("combo"), (str(o) + "倍" if o is not None else "—"),
                    f"{int(stk):,}", (f"{int(pay):,}円" if pay else "—"))
            for p in _epk:
                o = p.get("odds"); stk = fnum(p.get("stake")) or float(_FORM_UNIT); _tot += stk
                pay = (fnum(o) * stk) if (o is not None and stk) else None
                h += '<tr><td style="color:%s;font-weight:700">E案</td><td class="combo">%s</td><td>%s</td><td>%s円</td><td>%s</td></tr>' % (
                    _FORM_COLOR, p.get("combo"), (str(o) + "倍" if o is not None else "—"),
                    f"{int(stk):,}", (f"{int(pay):,}円" if pay else "—"))
            for p in _ipk:
                stk = fnum(p.get("stake")); _tot += stk
                h += '<tr><td style="color:%s;font-weight:700">I案</td><td class="combo">単勝 %s号艇</td><td>—</td><td>%s円</td><td>%s</td></tr>' % (
                    _I_COLOR, p.get("combo"), f"{int(stk):,}", "単勝オッズ次第")
            for _xl, _xk, _xv in _ixpk:
                stk = sum(fnum(p.get("stake")) for p in _xv["picks"]); _tot += stk
                h += '<tr><td style="color:%s;font-weight:700">%s</td><td class="combo">%s %s <span class="tsub">(%d点)</span></td><td>—</td><td>%s円</td><td>%s</td></tr>' % (
                    _I_COLOR, _xl, _xv["picks"][0].get("type"), _ix_fmt(_xk, _xv), len(_xv["picks"]), f"{int(stk):,}", "オッズ次第")
            for p in _gpk:
                o = p.get("odds"); stk = fnum(p.get("stake")); _tot += stk
                pay = (fnum(o) * stk) if (o is not None and stk) else None
                h += '<tr><td style="color:%s;font-weight:700">G案</td><td class="combo">%s</td><td>%s倍<span class="tsub">（判定時%s倍）</span></td><td>%s円</td><td>%s</td></tr>' % (
                    _G_COLOR, p.get("combo"), o, p.get("odds0"), f"{int(stk):,}", (f"{int(pay):,}円" if pay else "—"))
            for p in _kpk:   # v147: K案
                o = p.get("odds"); stk = fnum(p.get("stake")); _tot += stk
                pay = (fnum(o) * stk) if (o is not None and stk) else None
                _kw = r.get("win_combo") if r.get("status") == "settled" else None
                h += '<tr style="background:%s"><td style="color:%s;font-weight:700">K案%s</td><td class="combo">%s</td><td>%s<span class="tsub">（AI %s%%）</span></td><td>%s円</td><td>%s</td></tr>' % (
                    _K_BG, _K_COLOR, ("<br><span style=\"font-size:11px\">H2</span>" if _kv_c.get("mode") == "H2" else ""), p.get("combo"), ("%g倍" % fnum(o)) if o else "—", p.get("pos"),
                    f"{int(stk):,}", (('<span class="res-hit">的中 払戻%s円</span>' % f"{int(fnum(_kv_c.get('ret'))):,}") if (_kw and p.get("combo") == _kw)
                                      else (f"{int(pay):,}円" if pay else "—")))
            for p in _ibpk:   # v154: 新I案
                o = p.get("odds"); stk = fnum(p.get("stake")); _tot += stk
                pay = (fnum(o) * stk) if (o is not None and stk) else None
                _iw = r.get("win_combo") if r.get("status") == "settled" else None
                h += '<tr style="background:%s"><td style="color:%s;font-weight:700">I案</td><td class="combo">%s</td><td>%s</td><td>%s円</td><td>%s</td></tr>' % (
                    _IB_BG, _IB_COLOR, ("2連単 " if p.get("type") == "2連単" else "") + str(p.get("combo")), ("%g倍" % fnum(o)) if o else "—",
                    f"{int(stk):,}", (('<span class="res-hit">的中 払戻%s円</span>' % f"{int(fnum(_ib_c.get('ret'))):,}") if (_iw and _ib_is_hit(p, _iw))
                                      else (f"{int(pay):,}円" if pay else "—")))
            for p in _iwpk:   # v208: I案2着広げ（v251: 実弾なら _tot に足す）
                o = p.get("odds"); stk = fnum(p.get("stake"))
                if _IW_LIVE:
                    _tot += stk
                pay = (fnum(o) * stk) if (o is not None and stk) else None
                _iww = r.get("win_combo") if r.get("status") == "settled" else None
                h += ('<tr style="background:%s"><td style="color:%s;font-weight:700">I案2着広げ%s</td><td class="combo">%s</td><td>%s</td><td>' + ("%s円" if _IW_LIVE else "(%s円)") + '</td><td>%s</td></tr>') % (
                    _IW_BG, _IW_COLOR, ("" if _IW_LIVE else '<br><span style="font-size:10px">（検証中）</span>'), p.get("combo"), ("%g倍" % fnum(o)) if o else "—",
                    f"{int(stk):,}", (('<span class="res-hit">的中 払戻%s円%s</span>' % (f"{int(fnum(_iw_c.get('ret'))):,}", "" if _IW_LIVE else "（検証のみ）")) if (_iww and p.get("combo") == _iww)
                                      else (f"{int(pay):,}円" if pay else "—")))
            for p in _lpk:   # v150: L案
                o = p.get("odds"); stk = fnum(p.get("stake")); _tot += stk
                pay = (fnum(o) * stk) if (o is not None and stk) else None
                _lw = r.get("win_combo") if r.get("status") == "settled" else None
                h += '<tr style="background:%s"><td style="color:%s;font-weight:700">L案</td><td class="combo">%s</td><td>%s%s</td><td>%s円</td><td>%s</td></tr>' % (
                    _L_BG, _L_COLOR, p.get("combo"), ("%g倍" % fnum(o)) if o else "—",
                    ('<span class="tsub">（判定時%s倍）</span>' % ("%g" % fnum(p.get("odds0")))) if p.get("odds0") else "",
                    f"{int(stk):,}", (('<span class="res-hit">的中 払戻%s円</span>' % f"{int(fnum(_lv_c.get('ret'))):,}") if (_lw and p.get("combo") == _lw)
                                      else (f"{int(pay):,}円" if pay else "—")))
            for p in _ppk:   # v207: P案（v251: 実弾なら _tot に足す）
                o = p.get("odds"); stk = fnum(p.get("stake"))
                if _P_LIVE:
                    _tot += stk
                pay = (fnum(o) * stk) if (o is not None and stk) else None
                _pw_ = r.get("win_combo") if r.get("status") == "settled" else None
                h += ('<tr style="background:%s"><td style="color:%s;font-weight:700">%s%s</td><td class="combo">%s</td><td>%s</td><td>' + ("%s円" if _P_LIVE else "(%s円)") + '</td><td>%s</td></tr>') % (
                    _P_BG, _P_COLOR, _P_NAME, ("" if _P_LIVE else '<br><span style="font-size:10px">（検証中）</span>'), p.get("combo"), ("%g倍" % fnum(o)) if o else "—",
                    f"{int(stk):,}", (('<span class="res-hit">的中 払戻%s円%s</span>' % (f"{int(fnum(_pv_c.get('ret'))):,}", "" if _P_LIVE else "（検証のみ）")) if (_pw_ and p.get("combo") == _pw_)
                                      else (f"{int(pay):,}円" if pay else "—")))
            for p in _opk:   # v206: O案（v215: 検証中なら合計に足さない）
                o = p.get("odds"); stk = fnum(p.get("stake"))
                if not _O_KENSHO:
                    _tot += stk
                pay = (fnum(o) * stk) if (o is not None and stk) else None
                _ow = r.get("win_combo") if r.get("status") == "settled" else None
                h += '<tr style="background:%s"><td style="color:%s;font-weight:700">O案%s</td><td class="combo">%s</td><td>%s</td><td>%s</td><td>%s</td></tr>' % (
                    _O_BG, _O_COLOR, ('<br><span style="font-size:10px">（検証中）</span>' if _O_KENSHO else ""), p.get("combo"), ("%g倍" % fnum(o)) if o else "—",
                    ("(%s円)" if _O_KENSHO else "%s円") % f"{int(stk):,}", (('<span class="res-hit">的中 払戻%s円</span>' % f"{int(fnum(_ov_c.get('ret'))):,}") if (_ow and p.get("combo") == _ow)
                                      else (f"{int(pay):,}円" if pay else "—")))
            for p in _spk:   # v256: S案
                o = p.get("odds"); stk = fnum(p.get("stake")); _tot += stk
                pay = (fnum(o) * stk) if (o is not None and stk) else None
                _sw = r.get("win_combo") if r.get("status") == "settled" else None
                h += '<tr style="background:%s"><td style="color:%s;font-weight:700">S案</td><td class="combo">%s</td><td>%s<span class="tsub">（AI %.1f%%）</span></td><td>%s円</td><td>%s</td></tr>' % (
                    _S_BG, _S_COLOR, p.get("combo"), ("%g倍" % fnum(o)) if o else "—", fnum(p.get("p")) * 100,
                    f"{int(stk):,}", (('<span class="res-hit">的中 払戻%s円</span>' % f"{int(fnum(_sv_c.get('ret'))):,}") if (_sw and p.get("combo") == _sw)
                                      else (f"{int(pay):,}円" if pay else "—")))
            for p in _tpk:   # v273: T案
                o = p.get("odds"); stk = fnum(p.get("stake")); _tot += stk
                pay = (fnum(o) * stk) if (o is not None and stk) else None
                _sw = r.get("win_combo") if r.get("status") == "settled" else None
                h += '<tr style="background:%s"><td style="color:%s;font-weight:700">T案<br><span style="font-size:10px">（検証中）</span></td><td class="combo">%s</td><td>%s<span class="tsub">（確率%.1f%%）</span></td><td>%s円</td><td>%s</td></tr>' % (
                    _T_BG, _T_COLOR, p.get("combo"), ("%g倍" % fnum(o)) if o else "—", fnum(p.get("p")) * 100,
                    f"{int(stk):,}", (('<span class="res-hit">的中 払戻%s円</span>' % f"{int(fnum(_tv_c.get('ret'))):,}") if (_sw and p.get("combo") == _sw)
                                      else (f"{int(pay):,}円" if pay else "—")))
            for p in _jpk:   # v146: J案
                o = p.get("odds"); stk = fnum(p.get("stake")); _tot += stk
                pay = (fnum(o) * stk) if (o is not None and stk) else None
                _jw = r.get("win_combo") if r.get("status") == "settled" else None
                h += '<tr style="background:%s"><td style="color:%s;font-weight:700">J案</td><td class="combo">%s</td><td>%s倍%s</td><td>%s円</td><td>%s</td></tr>' % (
                    _J_BG, _J_COLOR, p.get("combo"), "%g" % fnum(o),
                    ('<span class="tsub">（判定時%s倍）</span>' % ("%g" % fnum(p.get("odds0")))) if p.get("odds0") else "",
                    f"{int(stk):,}", (('<span class="res-hit">的中 払戻%s円</span>' % f"{int(fnum(_jv_c.get('ret'))):,}") if (_jw and p.get("combo") == _jw)
                                      else (f"{int(pay):,}円" if pay else "—")))
            for p in _fpk:
                o = p.get("odds"); stk = fnum(p.get("stake")); _tot += stk
                pay = (fnum(o) * stk) if (o is not None and stk) else None
                h += '<tr><td style="color:%s;font-weight:700">F案</td><td class="combo">%s</td><td>%s</td><td>%s円</td><td>%s</td></tr>' % (
                    _F_COLOR, p.get("combo"), (str(o) + "倍" if o is not None else "—"),
                    f"{int(stk):,}", (f"{int(pay):,}円" if pay else "—"))
            if _rarebuy:
                _rpk = _rarebuy.get("picks", [])
                _rt = sum(fnum(p.get("stake")) for p in _rpk); _tot += _rt
                _fmt = "%s-[%s]-[全]" % (_rarebuy.get("head"),
                                        "".join(str(x) for x in _rarebuy.get("second", [])))
                _win = r.get("win_combo")
                _rsettled = (r.get("status") == "settled" and _win)
                _paycell = "結果で確定"
                if _rsettled:
                    _paycell = (('<span class="res-hit">%s 的中 払戻%s円</span>'
                                 % (_win, f"{int(fnum(_rarebuy.get('ret'))):,}"))
                                if str(_rarebuy.get("hit")) == "1" else "不的中")
                h += ('<tr><td>%s</td><td class="combo">%s (%d点)</td><td>—</td><td>%s円</td><td>%s</td></tr>'
                      % (_rarelab, _fmt, len(_rpk), f"{int(_rt):,}", _paycell))
            for _bk, _bx in _rbox:
                _bp = _bx.get("picks", [])
                _bt = sum(fnum(p.get("stake")) for p in _bp); _tot += _bt
                _bfmt = "%s BOX %s" % (_bx.get("type"), "".join(str(x) for x in _bx.get("boats", [])))
                if _bx.get("cut_picks") and "v225" in str(_bx.get("cut_rule") or ""):   # v225: 50倍以上の点だけ（どの点を買うか見せる）
                    _bfmt += ('のうち%g倍以上<br><span style="font-size:11px;font-weight:400">%s</span>'
                              % (_RBOX_CUT_TRI, " / ".join(p.get("combo") for p in sorted(_bp, key=lambda p: fnum(p.get("odds0"))))))
                _bcell = "結果で確定"
                if r.get("status") == "settled" and r.get("win_combo") and str(_bx.get("hit", "")) != "":
                    _bcell = (('<span class="res-hit">的中 払戻%s円</span>' % f"{int(fnum(_bx.get('ret'))):,}")
                              if str(_bx.get("hit")) == "1" else "不的中")
                h += ('<tr%s><td>%s</td><td class="combo">%s (%d点)</td><td>—</td><td>%s円</td><td>%s</td></tr>'
                      % ((' style="background:#fff4cc"' if _rzone == "A" else ""),
                         ('波乱BOX<br><b style="color:#8a6400;font-size:11px">&#128081;A級勝負</b>' if _rzone == "A" else "波乱BOX"),
                         _bfmt, len(_bp), f"{int(_bt):,}", _bcell))
            h += '</table><div class="tsub" style="margin:2px 0 4px">このレースで買う合計 <b>%s円</b></div>' % f"{int(_tot):,}"
        else:
            h += '<div class="tsub" style="margin:4px 0">実弾の枠（%sE案・F案・%s波乱）はどれも条件に当てはまらないため買いません。%s</div>' % ("A案・" if _A_LIVE else "", ("I案・" if _IB_BUY else ""), 
                ('（過小評価キーは立っているが、4点とも150倍超のため買わない）'
                 if (uv and (uv.get("dec40") == "買い" or uv.get("dec_stable") == "買い") and not uv.get("picks"))
                 else ('（安定型は該当したが、当日連敗ストップ中のため買わない）' if _planA_stopped
                       else (('（安定型は該当したが、%sのためA案は買わない）' % (
                              "A案はv222から記録のみ" if (_a_rec_only(uv) and not _a_rule_ng(uv)) else
                              ("この場の今日の1号艇1着が%s/%s（60%%以上）" % ((uv.get("a_vrate") or {}).get("w"), (uv.get("a_vrate") or {}).get("n")))
                              if (_a_venue_ng(uv) and not _a_gate_ng0(uv)) else
                              "キーが1号艇（v201）" if (uv.get("a_gate") or {}).get("key1") else
                              "G戦" if not (uv.get("a_gate") or {}).get("ippan", True)
                              else "キーの全国2連率%s%%≥40" % (uv.get("a_gate") or {}).get("nat2"))) if _planA_gated else ''))))
        # 過小評価キー（毎レース 買い/見送り を表示）
        if uv:
            d40 = uv.get("dec40", uv.get("decision", "見送り"))
            d55 = uv.get("dec55", uv.get("decision", "見送り"))
            dst = uv.get("dec_stable", "見送り")

            def _bdg(lbl, dec):
                col = "#1c7a38" if dec == "買い" else "#8a97a5"
                ic = "🟢" if dec == "買い" else "🔴"
                return '<b style="color:%s">%s%s%s</b>' % (col, ic, lbl, dec)
            def _leg_line(uvx, only_dropped):
                """v88: 実弾4点を オッズ・EV 付きで並べる。only_dropped=True なら落とした点だけ。"""
                cand = _uv_live4(uvx)
                if not cand:
                    return ""
                keep = {q.get("combo") for q in (uvx.get("picks") or [])}
                seg = []
                for q in cand:
                    o = fnum(q.get("odds")); e = fnum(q.get("P")) * o
                    ng = []
                    if _UV_LEG_ODDS_CAP is not None and o > _UV_LEG_ODDS_CAP:
                        ng.append("150倍超")
                    if _UV_LEG_EV_FLOOR is not None and e < _UV_LEG_EV_FLOOR:
                        ng.append("EV不足")
                    ok = q.get("combo") in keep
                    if only_dropped and ok:
                        continue
                    seg.append('<span class="combo" style="color:%s">%s</span>'
                               '<span class="tsub">(%s倍・EV%.2f%s)</span>' % (
                                   "#1c7a38" if ok else "#8a97a5", q.get("combo"),
                                   ("%g" % o) if o else "—", e,
                                   ("・" + "/".join(ng)) if ng else ("・買う" if ok else "")))
                if not seg:
                    return ""
                lab = "見送った点" if only_dropped else "買い目候補4点（条件を満たす点なし＝買わない）"
                return ('<div class="tsub" style="margin-top:4px">%s　%s</div>' % (lab, " / ".join(seg)))
            _nolegs = not uv.get("picks")
            _sfx = "(買い目なし)" if _nolegs else ""
            badge = ('過小評価キー　' + _bdg("B案(≥40)%s:" % ("" if _B_LIVE else "・記録のみ"), d40 if not (_nolegs and d40 == "買い") else "買い" + _sfx)
                     + ' ／ ' + _bdg("A案(安定型):", dst if not (_nolegs and dst == "買い") else "買い" + _sfx)
                     + ' ／ ' + _bdg("≥55(記録のみ):", d55))
            inner = ""
            k = uv.get("key")
            if k:
                kp = k.get("keyp")
                kps = ('・キー1着%s%%' % round(fnum(kp) * 100)) if kp is not None else ''
                inner += '　<span class="tsub">キー<b>%s号艇</b>(モ%s%%/全国2連率%s%%%s)</span>' % (
                    k.get("frame"), round(fnum(k.get("motor2"))), round(fnum(k.get("nat2"))), kps)
            upicks = uv.get("picks", [])
            win = r.get("win_combo")
            settled = (r.get("status") == "settled" and win)
            if upicks:
                inner += '　' + " / ".join(
                    (('<span class="combo res-hit" style="background:#e3f5e8;border-radius:4px;padding:0 3px">%s</span>(%s倍)'
                      if (settled and p.get("combo") == win) else '<span class="combo">%s</span>(%s倍)') % (
                        p.get("combo"), p.get("odds") if p.get("odds") is not None else "—")) for p in upicks)
                _bought = (d40 == "買い" or (dst == "買い" and not _a_gate_ng(uv) and (r.get("date"), str(r.get("jcd")), str(r.get("rno"))) not in _A_STOPPED))
                if settled and _bought:
                    hp = next((p for p in upicks if p.get("combo") == win), None)
                    if hp:
                        # v73: どの組が当たったか分かるように「1-2-3 的中(45.5倍) 払戻34,000円」
                        ur = int(fnum(r.get("uv_ret")))
                        inner += '　<span class="res-hit">%s 的中(%s倍)%s</span>' % (
                            hp.get("combo"), hp.get("odds") if hp.get("odds") is not None else "—",
                            (f" 払戻{ur:,}円" if ur else ""))
                    else:
                        inner += '　<span class="res-miss">不的中</span>'
                inner += _leg_line(uv, True)
            elif (d40 == "買い" or dst == "買い") and uv.get("picks_all"):
                # v88: ゲートは通ったが4点とも オッズ≤150 / 1点EV≥1.5 を満たさなかったレース。
                #      「なぜ買わないのか」を、候補4点のオッズとEVを出して見せる。
                inner += _leg_line(uv, False)
            elif d40 == "見送り" and d55 == "見送り":
                inner += '　<span class="tsub">%s</span>' % (uv.get("reason", "")[:60])
            if d40 == "買い" and uv.get("dec40_lane") in ("買い", "見送り"):
                badge += ' ／ ' + _bdg("進入クリーン:", uv["dec40_lane"])
            if _UVBOX_LIVE_ONLY:   # v249: 黄色い枠は実弾の案とM案（当てやすい）だけ
                _bx = ((badge + inner) if (_A_LIVE or _B_LIVE) else "")
                _bx += _lane_line(uv) + _lane_real_line(uv) + _fav_line(r, plain=True)   # 藤田「進入は必要・オッズが荒れてるかどうかも」
                # v250(藤田): 並び＝希少・波乱の目BOX／波乱の目・拡張版／O案／M案3点版／E案／P案3BOX／I案2着広げ
                _bx += (_rarebox_line(uv, r) + (_o_line(uv, r) if (_O_LIVE and not _V258_REC) else "") + _m_line(uv) + _t_line(uv) + _form_line(uv)
                        + (_p_line(uv) if _P_EVAL else "") + (_iw_line(uv) if (_IW_EVAL and (_IW_LIVE or not _IW_HIDE_BUY)) else "")
                        + (_midev_line(uv) if _C_LIVE else "") + (_fplan_line(uv) if _F_LIVE else "")
                        + (_g_line(uv) if _G_LIVE else "") + (_j_line(uv) if _J_LIVE else "") + (_s_line(uv) if _S_LIVE else "")
                        + (_k_line(uv) if _K_LIVE else "") + (_l_line(uv) if _L_LIVE else "")
                        + (_ib_line(uv) + _i_line(uv) if (_IB_LIVE and _IB_BUY) else ""))
                if _bx.strip():
                    h += ('<div style="background:#fff8e6;border:1px solid #f0e2b8;border-radius:10px;padding:8px 10px;margin-top:8px;font-size:13px">'
                          '%s</div>') % _bx
            else:
              h += ('<div style="background:#fff8e6;border:1px solid #f0e2b8;border-radius:10px;padding:8px 10px;margin-top:8px;font-size:13px">'
                  '%s%s%s%s%s%s%s%s</div>') % (badge, inner, _lane_line(uv), _lane_real_line(uv),
                                          _fav_line(r), _form_line(uv), _mkt1_line(uv),
                                          _midev_line(uv) + _fplan_line(uv) + _g_line(uv) + _j_line(uv) + _s_line(uv) + _o_line(uv, r) + _p_line(uv) + _k_line(uv) + _l_line(uv) + _m_line(uv) + _t_line(uv) + _ib_line(uv) + _iw_line(uv) + _i_line(uv) + _ix_line(uv))
        # 結果（v73: 別モデル(的中率重視)の的中/研究は出さず、実際に買いになった案だけ）
        if r.get("status") == "settled" and r.get("win_combo"):
            win = r.get("win_combo")
            parts = []
            if uv:
                plans = []
                if uv.get("picks"):   # v88: 買い目0点(条件外)のレースは買っていないので精算しない
                    if uv.get("dec40") == "買い" and _B_LIVE:
                        plans.append("B案")
                    if (uv.get("dec_stable") == "買い" and not _a_gate_ng(uv)
                            and (r.get("date"), str(r.get("jcd")), str(r.get("rno"))) not in _A_STOPPED):
                        plans.append("A案")
                if plans:
                    hp = next((p for p in (uv.get("picks") or []) if p.get("combo") == win), None)
                    lab = "・".join(plans)
                    if hp:
                        ur = int(fnum(r.get("uv_ret")))
                        parts.append('<span class="res-hit">%s %s 的中(%s倍) 払戻%s円</span>' % (
                            lab, win, hp.get("odds") if hp.get("odds") is not None else "—", f"{ur:,}"))
                    else:
                        parts.append('<span class="res-miss">%s 不的中</span>' % lab)
                mvd = uv.get("midev") or {}
                if _MIDEV_DISPLAY and _C_LIVE:
                    sub, s_, r_, st_ = midev_shadow_result(r, mvd, _MIDEV_DISPLAY)
                    if sub and st_:
                        p0 = sub[0]
                        parts.append(('<span class="res-hit">C案 %s 的中(%s倍) 払戻%s円</span>' % (
                            win, p0.get("odds"), f"{int(r_):,}")) if r_ > 0 else
                            '<span class="res-miss">C案 不的中</span>')
                # v78: D案(並行検証)
                dvd = uv.get("droi") or {}
                if _D_LIVE and dvd.get("picks"):   # v170
                    hpd = next((p for p in dvd["picks"] if p.get("combo") == win), None)
                    if str(dvd.get("hit")) == "1" and hpd:
                        parts.append('<span class="res-hit">D案 %s 的中(%s倍) 払戻%s円</span>' % (
                            win, hpd.get("odds"), f"{int(fnum(dvd.get('ret'))):,}"))
                    else:
                        parts.append('<span class="res-miss">D案 不的中</span>')
                # v110: I案
                ivd = uv.get("iplan") or {}
                if _I_LIVE and ivd.get("flag") and str(ivd.get("hit", "")) != "":
                    parts.append(('<span class="res-hit">I案 単勝%s号艇 的中 払戻%s円</span>' % (ivd.get("boat"), f"{int(fnum(ivd.get('ret'))):,}"))
                                 if str(ivd.get("hit")) == "1" else '<span class="res-miss">I案 不的中</span>')
                # v123: I2/I3/I4案
                ixd = uv.get("ixplan") or {}
                for _k, _xl, _ in _IX_PLANS:
                    _v = ixd.get(_k) or {}
                    if _IX_LIVE and _v.get("picks") and str(_v.get("hit", "")) != "":
                        parts.append(('<span class="res-hit">%s 的中 払戻%s円</span>' % (_xl, f"{int(fnum(_v.get('ret'))):,}"))
                                     if str(_v.get("hit")) == "1" else '<span class="res-miss">%s 不的中</span>' % _xl)
                # v108: G案
                gvd = uv.get("gplan") or {}
                if _G_LIVE and gvd.get("status") == "買い" and gvd.get("picks"):
                    if str(gvd.get("hit")) == "1":
                        parts.append('<span class="res-hit">G案 %s 的中 払戻%s円</span>' % (win, f"{int(fnum(gvd.get('ret'))):,}"))
                    else:
                        parts.append('<span class="res-miss">G案 不的中</span>')
                # v147: K案
                kvd = uv.get("kplan") or {}
                if _K_LIVE and kvd.get("status") == "買い" and kvd.get("picks") and str(kvd.get("hit", "")) != "":
                    if str(kvd.get("hit")) == "1":
                        parts.append('<span class="res-hit">K案%s %s 的中 払戻%s円</span>' % ("（H2）" if kvd.get("mode") == "H2" else "", win, f"{int(fnum(kvd.get('ret'))):,}"))
                    else:
                        parts.append('<span class="res-miss">K案%s 不的中（%d点）</span>' % ("（H2）" if kvd.get("mode") == "H2" else "", len(kvd["picks"])))
                # v208: I案2着広げ（検証中）
                iwd = uv.get("ibwide") or {}
                if _IW_EVAL and iwd.get("status") == "買い" and iwd.get("picks") and str(iwd.get("hit", "")) != "":
                    if str(iwd.get("hit")) == "1":
                        parts.append('<span class="res-hit">I案2着広げ%s %s 的中 払戻%s円</span>' % ("" if _IW_LIVE else "（検証中）", win, f"{int(fnum(iwd.get('ret'))):,}"))
                    else:
                        parts.append('<span class="res-miss">I案2着広げ%s 不的中（%d点）</span>' % ("" if _IW_LIVE else "（検証中）", len(iwd["picks"])))
                # v154: 新I案
                ibd = uv.get("ibplan") or {}
                if _IB_LIVE and _IB_BUY and ibd.get("status") == "買い" and ibd.get("picks") and str(ibd.get("hit", "")) != "":
                    if str(ibd.get("hit")) == "1":
                        parts.append('<span class="res-hit">I案 %s 的中 払戻%s円</span>' % (win, f"{int(fnum(ibd.get('ret'))):,}"))
                    else:
                        parts.append('<span class="res-miss">I案 不的中（%d点）</span>' % len(ibd["picks"]))
                # v150: L案
                lvd = uv.get("lplan") or {}
                if _L_LIVE and lvd.get("status") == "買い" and lvd.get("picks") and str(lvd.get("hit", "")) != "":
                    if str(lvd.get("hit")) == "1":
                        parts.append('<span class="res-hit">L案 %s 的中 払戻%s円</span>' % (win, f"{int(fnum(lvd.get('ret'))):,}"))
                    else:
                        parts.append('<span class="res-miss">L案 不的中（%d点）</span>' % len(lvd["picks"]))
                # v207: P案（検証中）
                pvd = _p_v218(uv.get("pplan") or {}, r)   # v218
                if _P_EVAL and pvd.get("status") == "買い" and pvd.get("picks") and str(pvd.get("hit", "")) != "":
                    if str(pvd.get("hit")) == "1":
                        parts.append('<span class="res-hit">%s %s 的中 払戻%s円</span>' % (_P_FULL, win, f"{int(fnum(pvd.get('ret'))):,}"))
                    else:
                        parts.append('<span class="res-miss">%s 不的中（%d点）</span>' % (_P_FULL, len(pvd["picks"])))
                # v206: O案
                ovd = uv.get("oplan") or {}
                if _O_LIVE and ovd.get("status") == "買い" and ovd.get("picks") and str(ovd.get("hit", "")) != "":
                    if str(ovd.get("hit")) == "1":
                        parts.append('<span class="res-hit">O案%s %s 的中 払戻%s円</span>' % ("（検証中）" if _O_KENSHO else "", win, f"{int(fnum(ovd.get('ret'))):,}"))
                    else:
                        parts.append('<span class="res-miss">O案%s 不的中（%d点）</span>' % ("（検証中）" if _O_KENSHO else "", len(ovd["picks"])))
                # v235b: O案の買い見込み（見込み→見送り／9点入れ替わり のとき・実弾外）
                if _O_LIVE and _O_PRE_SHOW and r.get("status") == "settled" and _o_pre_html(ovd, win, r.get("payout")):
                    _orr = _o_pre_res(ovd, win, r.get("payout"))
                    if _orr:
                        if _orr[1] == 1:
                            parts.append('<span class="res-pre" style="color:#1c7a38;font-weight:700">O案の買い見込み %s 的中 払戻%s円（実弾外）</span>' % (win, f"{int(_orr[2]):,}"))
                        else:
                            parts.append('<span class="res-miss">O案の買い見込み 不的中（実弾外）</span>')
                # v256: S案
                svd = uv.get("splan") or {}
                if _S_LIVE and svd.get("status") == "買い" and svd.get("picks") and str(svd.get("hit", "")) != "":
                    if str(svd.get("hit")) == "1":
                        parts.append('<span class="res-hit">S案 %s 的中 払戻%s円</span>' % (win, f"{int(fnum(svd.get('ret'))):,}"))
                    else:
                        parts.append('<span class="res-miss">S案 不的中（%d点）</span>' % len(svd["picks"]))
                # v273: T案
                tvd = uv.get("tplan") or {}
                if _T_LIVE and tvd.get("status") == "買い" and tvd.get("picks") and str(tvd.get("hit", "")) != "":
                    if str(tvd.get("hit")) == "1":
                        parts.append('<span class="res-hit">T案（検証中） %s 的中 払戻%s円</span>' % (win, f"{int(fnum(tvd.get('ret'))):,}"))
                    else:
                        parts.append('<span class="res-miss">T案（検証中） 不的中（%d点）</span>' % len(tvd["picks"]))
                # v146: J案
                jvd = uv.get("jplan") or {}
                if _J_LIVE and jvd.get("status") == "買い" and jvd.get("picks") and str(jvd.get("hit", "")) != "":
                    if str(jvd.get("hit")) == "1":
                        parts.append('<span class="res-hit">J案 %s 的中 払戻%s円</span>' % (win, f"{int(fnum(jvd.get('ret'))):,}"))
                    else:
                        parts.append('<span class="res-miss">J案 不的中（%d点）</span>' % len(jvd["picks"]))
                # v100: F案(実弾のときだけ結果行に出す。記録のみのときはカード内の行に出る)
                fvd = uv.get("fplan") or {}
                if _F_LIVE and fvd.get("picks"):
                    hpf = next((p for p in fvd["picks"] if p.get("combo") == win), None)
                    if str(fvd.get("hit")) == "1" and hpf:
                        parts.append('<span class="res-hit">F案 %s 的中(%s倍) 払戻%s円</span>' % (
                            win, hpf.get("odds"), f"{int(fnum(fvd.get('ret'))):,}"))
                    else:
                        parts.append('<span class="res-miss">F案 不的中</span>')
                # v77: 波乱の目フォメ(展示3位以下で買った分)。≤10%と≤20%は同一買いなので1回だけ表示。
                for _f, _lab in (("rare", "波乱≤10%"), ("rare20", "波乱≤20%")):
                    _rr = uv.get(_f) or {}
                    if _rr.get("flag") and _rr.get("picks") and _rr.get("ex_skip") is False and not _RARE16_LIVE:
                        # v139: 16点は記録のみ。当たっても緑カードにしない
                        parts.append('<span class="tsub">%s 16点（記録のみ）%s</span>' % (_lab, ("的中 %s円" % f"{int(fnum(_rr.get('ret'))):,}") if str(_rr.get("hit")) == "1" else "不的中"))
                        break
                    if _rr.get("flag") and _rr.get("picks") and _rr.get("ex_skip") is False:
                        parts.append(('<span class="res-hit">%s %s 的中 払戻%s円</span>'
                                      % (_lab, win, f"{int(fnum(_rr.get('ret'))):,}"))
                                     if str(_rr.get("hit")) == "1"
                                     else '<span class="res-miss">%s 不的中</span>' % _lab)
                        break
                # v139: 波乱BOX(実弾)の当否も結果行に出す(当たれば緑カード)
                _rb0 = uv.get("rare20") or {}
                if _RARE_BOX_LIVE and _rb0.get("flag") and _rb0.get("ex_skip") is False and _box_ok(_rb0, r.get("date"), r.get("rno")):
                    for _bk0, _bn0 in (("box2", "波乱2連単BOX"), ("box4", "波乱3連単BOX")):
                        _bx0 = _rb0.get(_bk0) or {}
                        if _bx0.get("picks") and str(_bx0.get("hit", "")) != "":
                            parts.append(('<span class="res-hit">%s 的中 払戻%s円</span>' % (_bn0, f"{int(fnum(_bx0.get('ret'))):,}"))
                                         if str(_bx0.get("hit")) == "1" else '<span class="res-miss">%s 不的中</span>' % _bn0)
            res = '<span class="tsub">結果 %s</span>' % win
            if parts:
                res += '　' + ' ／ '.join(parts)
            h += '<div style="margin-top:6px">%s</div>' % res
            try:   # v183: 最終オッズ（表の各行＋結果の下に1行）
                _fo = _final_odds(r.get("date") or hd, r.get("jcd"), r.get("rno"))
                h = _fo_annotate(h, _fo) + _fo_line(_fo, win)
            except Exception as _e:
                print("[final-odds]", _e, flush=True)
            if any("res-hit" in x for x in parts):
                # v73: 実際に買った案が当たったレースは、カードの背景と枠を緑にして見出しに印を付ける
                h = h.replace('<div class="fcard">',
                              '<div class="fcard" style="background:#e6f6ea;border:2px solid #1c7a38;'
                              'box-shadow:0 0 0 3px #bfe6c9">', 1)
                h = h.replace('<div class="fhead"><div>',
                              '<div class="fhead"><div><span style="background:#1c7a38;color:#fff;border-radius:6px;'
                              'padding:2px 8px;font-weight:800;margin-right:6px">&#127919; 的中</span>', 1)
        h += '</div>'
        if _FT_ON:   # v261: タブに組み替え
            try:
                _rc_ft = find_race(_rare_data, int(r.get("jcd")), int(r.get("rno"))) if _rare_data is not None else None
            except Exception:
                _rc_ft = None
            h = _ft_wrap(h, r.get("date") or hd, r.get("jcd"), r.get("rno"), _rc_ft, settled=(r.get("status") == "settled"))
        else:
            h = h.replace("<!--FTX-->", "").replace("<!--FTB-->", "")
        return h

    if not today:
        body = ('<div class="fcard tsub">本日の最終判定はまだありません。'
                '開催時間帯に、各レースの締切約5〜10分前へ来ると自動で判定が追加されます'
                '（Render常駐スケジューラが数分おきに自動実行。ボタン操作は不要）。</div>')
    else:
        order = sorted(today, key=lambda r: str(r.get("closed_at") or "z"))
        body = "".join(card(r) for r in order)
    # ---- データ未取得時のプレースホルダ（「該当なし」と区別する）----
    def _pending_block(color, title):
        return ('<div class="fcard" style="border-color:%s">'
                '<div class="tsub" style="font-weight:700;color:%s">%s</div>'
                '<div class="tsub" style="margin-top:6px">'
                '本日の番組表データをまだ取得できていません（公開前、または一時的な取得失敗）。'
                'しばらくしてから再読み込みしてください。'
                '<b>「該当なし」ではありません</b>。</div></div>') % (color, color, title)

    # ---- 本日の≥４０買い候補（混戦 pgap≤0.50・未締切のみ）----
    def _uv_candidates():
        try:
            data = fetch_openapi(hd)
        except Exception:
            data = None
        if not data:
            return {"A": _pending_block("#1c7a38",
                                  "&#128994; 本日の A案 候補（安定型 keyp&ge;10%・未締切）"),
                    "E": "", "F": "", "G": "", "I": ""}
        judged = {(str(r.get("jcd")), str(r.get("rno"))) for r in today}
        cands = []
        fcands = []      # v96: E案(フォーメーション)の候補。展示が出たレースだけ買い目が確定する。
        fwait = 0        # v96: 展示タイム待ちで、まだ買い目が出せないレース数
        fupcoming = []   # v103: F案の判定がこれから来る未締切レース
        icands = []      # v110: I案の買い予定(展示で0.1秒以上速い艇がいる未判定レース)
        mcands = []      # v205: M案3点版の候補
        pcands = []      # v282: P案の朝の候補
        _pcd = {}; _pct = {}
        if _P_MORNING:
            try:
                _pcd = _pc_day(data, now.strftime("%Y%m%d"))
                _pct = {(str(r.get("jcd")), str(r.get("rno"))): r for r in today}
            except Exception as _e:
                print("[P案候補]", _e, flush=True)
        for jcd in range(1, 25):
            for rno in range(1, 13):
                rc = find_race(data, jcd, rno)
                if rc is None:
                    continue
                ex, tri = _payouts(rc)
                if ex is not None or tri is not None:
                    continue
                closed = _tri_parse_closed(_tri_closed_at(rc), now.date())
                if closed is None or (closed - now).total_seconds() <= 0:
                    continue
                if _P_MORNING:   # v282: 朝の候補＋朝は予想外でも展示後に条件がそろったレース
                    try:
                        _pr = _pct.get((str(jcd), str(rno)))
                        _c = _pcd.get((jcd, rno))
                        _pna = _c[2] if _c else _pc_prob(rc, jcd, rno, _pc_stats())[1]
                        _ps, _pl, _pok = _pc_state(rc, (_uvj_of(_pr).get("pplan") or {}) if _pr is not None else None, _pna)
                        if _c or _pok:
                            pcands.append({"closed": closed, "jcd": jcd, "rno": rno, "p": _c[0] if _c else None,
                                           "mk": _c[1] if _c else "", "na": _pna, "st": _ps, "live": _pl})
                    except Exception as _e:
                        print("[P案候補]", _e, flush=True)
                if _M_EVAL:   # v205: M案3点版の候補（買い目はこの時点のもの）
                    try:
                        _mc = _m_cand(rc)
                        if _mc:
                            mcands.append(dict(_mc, closed=closed, jcd=jcd, rno=rno))
                    except Exception as _e:
                        print("[M案候補]", _e, flush=True)
                if (str(jcd), str(rno)) not in judged:
                    fupcoming.append((closed, jcd, rno))
                    try:
                        _ipb = extract_boats(rc)
                        _ip = i_pick(_ipb)
                        if _ip.get("flag"):
                            _ip = dict(_ip, ex6={int(b["frame"]): fnum(b.get("ex")) for b in _ipb})
                            try:
                                _ip["lane6"] = _lane_desc(rc)   # v113: 展示進入
                            except Exception:
                                _ip["lane6"] = None
                            icands.append((closed, jcd, rno, _ip))
                    except Exception:
                        pass
                try:
                    _boats = extract_boats(rc)
                    power = predict_power(_boats)
                    pgap = _conf_gap(power)[1]
                    uv = undervalue_pick(rc, None)
                except Exception:
                    continue
                # v96: E案の朝〜直前の予告。オッズ無しで呼ぶのでEV判定はせず、形と買い目だけ確定させる。
                #   展示タイムが出るのは締切の30〜40分前なので、それ以前は「展示待ち」として数だけ出す。
                try:
                    _gv = formation_pick(_boats, None)
                except Exception:
                    _gv = None
                if _gv:
                    if _gv.get("second") and _gv.get("fast") and _gv.get("spread") is not None \
                            and _gv["fast"] >= _FORM_MIN_FAST and _gv["spread"] >= _FORM_SPREAD \
                            and max(power, key=power.get) == 1 \
                            and not _form_strong_block(_boats, _gv["second"]) \
                            and _gv["spread"] <= _FORM_A1_SPREAD_MAX \
                            and float((_boats[0] if int(_boats[0].get("frame") or 0) == 1 else {}).get("nat") or 0) >= _FORM_A1_P1NAT \
                            and (_rc_wave(rc) is not None and _rc_wave(rc) <= _FORM_A1_WAVE):   # v118 / v142 案1
                        fcands.append({"closed": closed, "jcd": jcd, "rno": rno,
                                       "fast": _gv["fast"], "spread": _gv["spread"],
                                       "second": _gv["second"], "model_p1": _gv.get("model_p1"),
                                       "third": _gv.get("third") or {},
                                       "judged": (str(jcd), str(rno)) in judged})
                    elif "展示タイム未取得" in str(_gv.get("reason") or ""):
                        fwait += 1
                k = uv.get("key") if uv else None
                if not k:
                    continue
                if not (fnum(k.get("gap")) >= 3 and fnum(k.get("motor2")) >= 40
                        and fnum(k.get("nat2")) >= 5):
                    continue
                # 3タイプの朝候補: ≥40(混戦pgap≤0.50) / ≥55(モーター≥55) / 安定型(keyp≥10%)
                is40 = (pgap <= 0.50)
                is55 = (fnum(k.get("motor2")) >= 55)
                isst = (fnum(k.get("keyp")) >= 0.10)
                if not (is40 or is55 or isst):
                    continue
                tiers = []
                if is40: tiers.append("≥40")
                if is55: tiers.append("≥55")
                if isst: tiers.append("安定型")
                try:
                    sr = _shinnyu_risk(rc, k.get("frame"), uv.get("honmei"))
                except Exception:
                    sr = None
                cands.append({"shinnyu": sr, "lane": _lane_text(rc),
                              "closed": closed, "jcd": jcd, "rno": rno,
                              "frame": k.get("frame"), "motor2": k.get("motor2"),
                              "nat2": k.get("nat2"), "keyp": k.get("keyp"), "pgap": pgap,
                              "is40": is40, "tiers": tiers,
                              # v60: 朝の時点の買い目(組番・金額)を候補行に持たせる。
                              # odds_map=None で呼んでいるためオッズ/EVはNoneだが、組番と配分は確定している。
                              "picks": uv.get("picks", []), "total": uv.get("total", 0),
                              "honmei": uv.get("honmei"),
                              "judged": (str(jcd), str(rno)) in judged})
        cands.sort(key=lambda c: c["closed"])
        # v105(2026-09-21 藤田「もうB案ないよ」): B案(≥40)と≥55は記録のみなので、候補はA案(安定型)だけにする。
        if not _B_LIVE:
            cands = [c for c in cands if "安定型" in c["tiers"]]
        n = len(cands)
        # v86: 「いつ画面を見ればいいか」が一目で分かるように、次の締切までの分数と
        #      残り候補の時間帯分布を先頭に出す。
        _nxt = ""
        try:
          if cands:
              _c0 = min(cands, key=lambda c: c["closed"])
              _mins = int((_c0["closed"] - now).total_seconds() // 60)
              _byh = {}
              for c in cands:
                  _byh[c["closed"].hour] = _byh.get(c["closed"].hour, 0) + 1
              _spread = " ".join("%d時<b>%d</b>" % (k, v) for k, v in sorted(_byh.items()))
              _nxt = ('<div style="margin-top:8px;padding:10px 12px;background:#f4fbf6;'
                      'border:1px solid #cfe8d8;border-radius:8px">'
                      '<span style="font-size:13px;color:#5c6b7a">次のA案候補は</span>　'
                      '<b style="font-size:22px;color:#1c7a38">%s</b>'
                      '<span style="font-size:15px;color:#1c7a38;font-weight:700">　あと%d分</span>'
                      '<span class="tsub" style="font-size:12px">　（%s の %dR）</span>'
                      '<div class="tsub" style="margin-top:6px;font-size:12px">残り候補の時間帯　%s</div>'
                      '<div class="tsub" style="margin-top:4px;font-size:12px">'
                      + ('&#9888;&#65039; C案はオッズ次第なので朝には分かりません。実績では'
                         '<b>1日20〜30件・次の買いまで中央値13分</b>（30分以内が80%%）。'
                         '11〜16時に画面を見ていれば全体の約75%%を拾えます。' if _C_LIVE else
                         'F案はオッズ次第なので朝には分かりません（上のF案ブロックを参照）。') +
                      '</div></div>'
                      ) % (_c0["closed"].strftime("%H:%M"), max(_mins, 0),
                           _VEN.get(int(_c0["jcd"]), _c0["jcd"]), _c0["rno"], _spread)
        except Exception:
            _nxt = ""
        # v96: E案の候補テーブル（展示が出たレースだけ買い目まで出す）
        # v104(2026-09-21 藤田「判定済と出ても下まで見に行かないといけない。買うやつはそこに残して」):
        #   判定済のレースは「🟢 買い(買い目・オッズ・結果)」をこのブロックに残し、見送りは理由を出す。
        _today_by = {(str(r.get("jcd")), str(r.get("rno"))): r for r in today}

        def _uvj_of(r):
            try:
                return json.loads(r.get("uv_json") or "{}")
            except Exception:
                return {}

        def _res_cell(r, v):
            if r.get("status") == "settled" and r.get("win_combo"):
                return (('<span class="res-hit">&#127919; 的中 %s 払戻%s円</span>' % (r.get("win_combo"), f"{int(fnum(v.get('ret'))):,}"))
                        if str(v.get("hit")) == "1" else '<span class="res-miss">不的中（%s）</span>' % r.get("win_combo"))
            return '<span class="tsub">レース待ち</span>'
        # v114: E/F/G案ブロック共通の「展示タイム（1〜6号艇）＋展示進入＋本番進入」セル。
        #   展示が openapi に未反映で締切25分前〜2分後なら公式直前情報を直読み（カードの _ex_line と同じ経路）。
        def _exlane(jcd, rno, r=None, hl=None, color=None, closed=None):
            try:
                jcd = int(jcd); rno = int(rno)
                rc = find_race(data, jcd, rno)
            except Exception:
                rc = None
            settled = bool(r is not None and r.get("status") == "settled")
            ex = {}
            try:
                for b in (extract_boats(rc) if rc is not None else []):
                    v = fnum(b.get("ex"))
                    if v > 0:
                        ex[int(b["frame"])] = v
            except Exception:
                ex = {}
            bi = None
            try:
                ld = _lane_desc(rc) if rc is not None else None
            except Exception:
                ld = None
            if not settled and (len(ex) < 4 or ld is None):
                try:
                    cl = closed
                    if cl is None and r is not None:
                        cl = _tri_parse_closed(r.get("closed_at"), now.date())
                    ml = ((cl - now).total_seconds() / 60.0) if cl else None
                    if ml is not None and -2 <= ml <= _BI_WINDOW:
                        bi = fetch_beforeinfo(hd, jcd, rno)
                except Exception:
                    bi = None
                if bi:
                    if len(ex) < 4 and len(bi.get("ex") or {}) >= 4:
                        ex = {}
                        for f, v in (bi.get("ex") or {}).items():
                            try:
                                ex[int(f)] = float(v)
                            except (TypeError, ValueError):
                                pass
                    if ld is None:
                        try:
                            ld = _lane_desc(rc, bi)
                        except Exception:
                            ld = None
            u = _uvj_of(r) if r is not None else {}
            ln = u.get("lane") or {}
            ln = ln if (ln.get("known") and ln.get("text")) else ld
            lr = u.get("lane_real")
            if not lr and settled and rc is not None:
                try:
                    lr = _lane_real(rc, None, None)
                    if lr and ln and ln.get("text"):
                        lr["changed"] = (lr.get("text") != ln.get("text"))
                except Exception:
                    lr = None
            return ('<div style="text-align:left;white-space:nowrap"><div style="font-size:12px">%s</div>%s</div>'
                    % (_ex6_cell(ex, hl, color, rc=rc), _i_lane_html(ln, lr, settled=settled)))

        ebuys = []
        for r in today:
            gv = _uvj_of(r).get("form") or {}
            if gv.get("flag") and gv.get("picks"):
                ebuys.append((str(r.get("closed_at") or ""), r, gv))
        ebuys.sort(key=lambda x: x[0])
        _est = sum(fnum(p.get("stake")) for _, _, gv in ebuys for p in gv["picks"])
        _ebought = {(str(r.get("jcd")), str(r.get("rno"))) for _, r, _ in ebuys}
        fcands = [c for c in fcands if (str(c["jcd"]), str(c["rno"])) not in _ebought]
        fcands.sort(key=lambda c: c["closed"])
        fh = ('<div class="fcard" style="border-color:%s;border-width:2px;background:%s">'
              '<div class="tsub" style="font-weight:800;color:%s">'
              '&#128995; 本日の E案（1着1号艇・2着=展示最速とその内隣・3着全）　'
              '<span style="background:#1c7a38;color:#fff;border-radius:6px;padding:1px 8px">&#128994; 買い %d件（%s円）</span>'
              '　未締切の候補 %d件'
              '<span style="font-weight:400;color:#5c6b7a">　＋展示タイム待ち %d件</span></div>'
              % (_FORM_COLOR, _FORM_BG, _FORM_COLOR_D, len(ebuys), f"{int(_est):,}", len(fcands), fwait))
        if ebuys:
            fh += ('<table style="margin-top:8px"><tr><th></th><th>締切</th><th>場R</th>'
                   '<th style="text-align:left">買い目（判定時オッズ）</th><th>各艇（級・全国勝率・全国2連率・展示）・進入</th><th>平均EV(8点)</th><th>金額</th><th>結果</th></tr>')
            for ca, r, gv in ebuys:
                body = " ".join('<span class="combo" style="color:%s">%s</span><span class="tsub">(%s倍)</span>'
                                % (_FORM_COLOR, p.get("combo"), p.get("odds")) for p in gv["picks"])
                fh += ('<tr class="buyrow" data-k="%s"><td><b style="color:#1c7a38">&#128994; 買い</b></td><td>%s</td><td><b>%s%sR</b></td>'
                       '<td style="text-align:left">%s</td><td>%s</td><td>%.2f</td><td>%s円</td><td>%s</td></tr>'
                       % ("E案|%s%sR|%d点|締切%s" % (ven(r.get("jcd")), r.get("rno"), len(gv["picks"]), ca),
                          ca, ven(r.get("jcd")), r.get("rno"), body,
                          _exlane(r.get("jcd"), r.get("rno"), r, gv.get("fast"), _FORM_COLOR),
                          fnum(gv.get("ev1")),
                          f"{int(sum(fnum(p.get('stake')) for p in gv['picks'])):,}", _res_cell(r, gv)))
            fh += '</table>'
        fh += ('<div class="tsub" style="margin-top:6px;font-size:12px">'
               'E案は<b>展示タイムが出てから</b>でないと買い目が決まりません（展示は締切の30〜40分前）。'
               'ここに出るのは形の条件（1号艇が総合力1位・展示最速が%d号艇以上・展示差&ge;%.2f・'
               '2〜4号艇に明らかな強者（A1または勝率が2番手より1.0以上高い）がいて2着候補に入っていない場合は除く）と'
               '<b>案1（展示差0.15秒以下・1号艇の全国勝率4.74以上・波3cm以下）</b>を満たしたレースで、'
               '<b>最終的に買うかどうかは締切5分前のオッズで決まります</b>'
               '（板に一桁オッズが無い＝最人気%.0f倍以上 かつ 8点の平均EVが%.1f以上なら買い）。'
               '朝の時点では展示が無いので候補は出ません。</div>'
               % (_FORM_MIN_FAST, _FORM_SPREAD, _FORM_MIN_BOARD, _FORM_EV))
        def _e_status(c):
            if not c["judged"]:
                try:
                    _t = int((c["closed"] - dt.timedelta(minutes=_TRI_WIN_HI)).timestamp() * 1000)
                    return ('EV判定待ち<br><span class="tsub" style="font-size:11px">判定まで </span>'
                            '<span class="cd" data-t="%d" style="font-weight:700">—</span>' % _t)
                except Exception:
                    return "EV判定待ち"
            rr = _today_by.get((str(c["jcd"]), str(c["rno"])))
            gv = (_uvj_of(rr).get("form") or {}) if rr else {}
            return '<span class="res-miss">見送り</span><br><span class="tsub" style="font-size:11px">%s</span>' % (
                str(gv.get("reason") or "")[:40])
        if fcands:
            fh += ('<div class="tsub" style="margin-top:8px;font-weight:700">未締切の候補（形の条件は満たした・締切5分前のオッズで買いか決まる）</div>'
                   '<table style="margin-top:4px"><tr><th>締切</th><th>場R</th><th>展示最速</th>'
                   '<th>展示差</th><th>1号の総合力</th><th>各艇（級・全国勝率・全国2連率・展示）・進入</th>'
                   '<th style="text-align:left">買い目（6点×%s円・EV判定待ち）</th><th>状態</th></tr>'
                   % f"{_FORM_UNIT:,}")
            for c in fcands:
                _thc = c.get("third") or {}
                cb = ["1-%d-%d" % (s, t) for s in c["second"] for t in range(2, 7)
                      if t != s and (not _thc or t in (_thc.get(str(s)) or []))]   # v141: 6点
                fh += ('<tr><td>%s</td><td><b>%s%dR</b></td><td>%d号艇</td><td>%.2f</td><td>%s%%</td><td>%s</td>'
                       '<td style="text-align:left"><span class="combo" style="color:' + _FORM_COLOR +
                       '">%s</span></td><td>%s</td></tr>') % (
                    c["closed"].strftime("%H:%M"), ven(c["jcd"]), c["rno"], c["fast"], c["spread"],
                    c.get("model_p1"),
                    _exlane(c["jcd"], c["rno"], _today_by.get((str(c["jcd"]), str(c["rno"]))),
                            c["fast"], _FORM_COLOR, c["closed"]),
                    " ".join(cb), _e_status(c))
            fh += '</table>'
        else:
            fh += ('<div class="tsub" style="margin-top:6px">いまは形の条件を満たす未締切レースがありません'
                   '（展示が出れば自動で出ます）。</div>')
        fh += '</div>'

        h = ('<div class="fcard" style="border-color:#1c7a38">'
             '<div class="tsub" style="font-weight:700;color:#1c7a38">'
             '&#128994; 本日の A案 候補（安定型 keyp&ge;10%%・未締切）　%d件</div>' % n + _nxt)
        if n == 0:
            h += ('<div class="tsub" style="margin-top:6px">今のところ未締切レースに買い候補はありません'
                  '（条件を満たすレースが出れば自動で表示）。</div>')
        else:
            h += ('<table style="margin-top:8px"><tr><th>締切</th><th>場R</th><th>対象</th>'
                  '<th>キー</th><th>モ/全国2連</th><th>pgap</th><th>進入</th>'
                  + ('<th style="text-align:left">出走表</th>' if _BOAT6_ALL else '') +
                  '<th style="text-align:left">買い目（朝の時点・最大4点×1,000円／締切前に絞る）</th><th>状態</th></tr>')
            for c in cands:
                bd = (c["is40"] and c["pgap"] > 0.45 and _B_LIVE)
                st = "判定済" if c["judged"] else ("直前で見送りの可能性" if bd else "候補")
                tier_s = " / ".join(c["tiers"])
                if not _B_LIVE:
                    _oth = [t for t in c["tiers"] if t != "安定型"]
                    tier_s = "A案" + (('<br><span class="tsub" style="font-weight:400">%s も該当（記録のみ）</span>'
                                       % "・".join(_oth)) if _oth else "")
                # v60: 朝の時点の買い目(組番・金額)。オッズは締切5分前に確定するためここでは出さない。
                if c.get("picks"):
                    buy_s = ('<span class="combo">'
                             + '</span> / <span class="combo">'.join(
                                 "%s<span class=\"tsub\">(%s円)</span>" % (p.get("combo"), p.get("stake"))
                                 for p in c["picks"])
                             + '</span> <span class="tsub">計%s円</span>' % f"{int(fnum(c.get('total'))):,}")
                else:
                    buy_s = '<span class="tsub">—</span>'
                sr = c.get("shinnyu")
                lb = _shinnyu_label(sr)
                lcol = {"高": "#b23b3b", "中": "#b8860b"}.get(lb, "#5c6b7a")
                if c.get("lane"):
                    sn = '<span style="color:#1c7a38;font-weight:700">%s</span>' % c["lane"]
                elif sr:
                    sn = ('<span style="color:%s;font-weight:700" title="%s">%s</span>'
                          '<br><span class="tsub">崩れ%.0f%%</span>') % (
                        lcol, " / ".join(sr.get("names") or []) or "前づけ常習者なし", lb,
                        (sr.get("race") or 0) * 100)
                else:
                    sn = '<span class="tsub">—</span>'
                _b6 = ""
                if _BOAT6_ALL:   # v177: 6艇の表（キー艇を緑で強調）
                    try:
                        _rc6 = find_race(_rare_data, int(c["jcd"]), int(c["rno"])) if _rare_data is not None else None
                        _inf6 = _boat_info(_rc6) if _rc6 is not None else {}
                        _ex6c = {}
                        if _rc6 is not None:
                            for b in extract_boats(_rc6):
                                if fnum(b.get("ex")) > 0:
                                    _ex6c[int(b["frame"])] = fnum(b.get("ex"))
                        _b6 = _boat6_table(_ex6c, _inf6, hl=c["frame"]) if _inf6 else '<span class="tsub">—</span>'
                    except Exception:
                        _b6 = '<span class="tsub">—</span>'
                    _b6 = '<td style="text-align:left">%s</td>' % _b6
                h += ('<tr><td>%s</td><td class="ct">%s%sR</td><td><b>%s</b></td>'
                      '<td>%s号(1着%s%%)</td><td>%s/%s%%</td><td>%.2f%s</td><td>%s</td>%s'
                      '<td style="text-align:left;font-size:13px">%s</td><td class="tsub">%s</td></tr>') % (
                    c["closed"].strftime("%H:%M"), ven(c["jcd"]), c["rno"], tier_s,
                    c["frame"], round(fnum(c["keyp"]) * 100), round(fnum(c["motor2"])),
                    round(fnum(c["nat2"])), c["pgap"], ("*" if bd else ""), sn, _b6, buy_s, st)
            h += '</table>'
        h += ('<div class="tsub" style="margin-top:6px">'
             + ('※「対象」=そのレースが該当する買いタイプ。'
                '≥40は混戦(pgap≤0.50)限定・≥55はモーター2連率≥55・安定型はキー1着率≥10%。複数該当ほど強い候補。'
                '最終判定は各レース締切５分前に最新オッズで確定（下の一覧に追加）。pgap0.45超(*)は≥40が直前で見送りに転ぶことあり。'
                if _B_LIVE else
                '※ここに出るのは<b>A案（安定型：キー1着率≥10%）の候補だけ</b>です。'
                'B案（≥40混戦）と≥55は記録のみ（B案はv151・10/1から）なので、候補には出しません（同じレースが該当する場合は「対象」欄に小さく表示）。'
                '最終判定は各レース締切５分前に最新オッズで確定（下の一覧に追加）。')
             +
             '<b>v144以降、実際に買うのはこの4点のうち「オッズ150倍以下」の点だけ</b>'
             'なので、締切前に1〜2点へ減るか、0点＝見送りになることがあります（過去実測で4割強のレースが見送り）。'
             '過去半年BT ≥40混戦91.9%／≥55約97%／安定型約90%＝いずれも100%未満の検証ツール。<br>'
             '<b>「買い目」は朝の時点の予定（4点×1,000円＝1レース4,000円。キーを1着に置く2点と、'
             '3着流しのうち P-Q-X / P-R-X の2点は負けが明確なため除外済み）。</b>'
             'オッズは締切5分前に確定するためここでは未表示、'
             '直前情報(展示・進入)でパワー順位が動くと組番が入れ替わることがあります。'
             '最終確定は下の各レースカードを参照。<br>'
             '<b>「進入」列</b>=展示進入が出ていればその隊形(内側コース順の枠番)を緑で表示。'
             'まだ出ていないレースは、選手ごとの前づけ率から出した事前予想（高/中/低＋隊形が崩れる確率）。'
             '前づけ常習者名はマウスオーバーで表示。過去249日の実測では枠なりにならないレースは19.3%、'
             '進入リスク「高」の帯では約69%が崩れます。<br>'
             '<b>ただし検証結果として、朝の進入リスクで買うレースを削っても回収率は上がりません</b>'
             '（94.2%→最良94.5%・月別も改善せず）。効くのは展示進入を見てからの足切り（影バケット'
             '「進入クリーン」で並走検証中）です。この列は注意喚起のための情報表示です。</div></div>')
        # v103(2026-09-21 藤田「F案もE案候補の下に出して」): F案の本日ブロック。
        #   F案は締切5〜10分前のオッズで決まる(市場の確率が合成の85%)ので、朝や展示の時点では買うレースが決まらない。
        #   よって「判定済で買いになったレース(買い目・結果)」と「これから判定されるレース」を出す。
        gh = ""
        try:
            fbuys = []
            for r in today:
                try:
                    u = json.loads(r.get("uv_json") or "{}")
                except Exception:
                    u = {}
                fv = u.get("fplan") or {}
                if fv.get("picks"):
                    fbuys.append((str(r.get("closed_at") or ""), r, fv))
            fbuys.sort(key=lambda x: x[0])
            fupcoming.sort()
            _fst = sum(fnum(p.get("stake")) for _, _, fv in fbuys for p in fv["picks"])
            gh = ('<div class="fcard" style="border-color:%s;border-width:2px;background:%s">'
                  '<div class="tsub" style="font-weight:800;color:%s">'
                  '&#128309; 本日の F案（改良モデル×市場の合成EV&ge;%.2f・%d〜%d倍の組を全部・1点%s円%s）'
                  '　<span style="background:#1c7a38;color:#fff;border-radius:6px;padding:1px 8px">&#128994; 買い %d件（%s円）</span>'
                  '<span style="font-weight:400;color:#5c6b7a">　＋これから判定 %d件</span></div>'
                  % (_F_COLOR, _F_BG, _F_COLOR, _F_EV, int(_F_LO), int(_F_HI), f"{_F_UNIT:,}",
                     "" if _F_LIVE else "・記録のみ", len(fbuys), f"{int(_fst):,}", len(fupcoming)))
            gh += ('<div class="tsub" style="margin-top:6px;font-size:12px">'
                   'F案は<b>締切5〜10分前のオッズで決まります</b>（合成確率の8割以上が市場のオッズ）。'
                   'E案のように展示の時点で候補を絞ることができないので、<b>買うレースは判定の瞬間まで分かりません</b>。'
                   'この画面は1分ごとに更新され、判定で買いになったレースが下の表に増えていきます。</div>')
            if fbuys:
                gh += ('<table style="margin-top:8px"><tr><th></th><th>締切</th><th>場R</th>'
                       '<th style="text-align:left">買い目（判定時オッズ・合成EV）</th><th>各艇（級・全国勝率・全国2連率・展示）・進入</th><th>金額</th><th>結果</th></tr>')
                for ca, r, fv in fbuys:
                    body = " ".join('<span class="combo" style="color:%s">%s</span><span class="tsub">(%s倍・%.2f)</span>'
                                    % (_F_COLOR, p.get("combo"), p.get("odds"), fnum(p.get("ev"))) for p in fv["picks"])
                    amt = sum(fnum(p.get("stake")) for p in fv["picks"])
                    if r.get("status") == "settled" and r.get("win_combo"):
                        resf = (('<span class="res-hit">的中 %s 払戻%s円</span>' % (r.get("win_combo"), f"{int(fnum(fv.get('ret'))):,}"))
                                if str(fv.get("hit")) == "1" else '<span class="res-miss">不的中（%s）</span>' % r.get("win_combo"))
                    else:
                        resf = '<span class="tsub">レース待ち</span>'
                    gh += ('<tr class="%s" data-k="%s"><td><b style="color:%s">&#128994; %s</b></td><td>%s</td><td><b>%s%sR</b></td><td style="text-align:left">%s</td><td>%s</td><td>%s円</td><td>%s</td></tr>'
                           % ("buyrow" if _F_LIVE else "", "F案|%s%sR|%s|締切%s" % (ven(r.get("jcd")), r.get("rno"),
                              " ".join(p.get("combo") for p in fv["picks"]), ca),
                              "#1c7a38" if _F_LIVE else "#8a97a5", "買い" if _F_LIVE else "記録", ca, ven(r.get("jcd")), r.get("rno"), body,
                              _exlane(r.get("jcd"), r.get("rno"), r), f"{int(amt):,}", resf))
                gh += '</table>'
            else:
                gh += '<div class="tsub" style="margin-top:6px">本日はまだF案で買いになったレースはありません。</div>'
            if fupcoming:
                nx = fupcoming[:8]
                gh += ('<div class="tsub" style="margin-top:8px">次に判定されるレース（締切の5〜10分前に判定）　%s%s</div>'
                       % ("　".join('<b>%s</b> %s%dR（判定まで<span class="cd" data-t="%d">—</span>）'
                                    % (c.strftime("%H:%M"), ven(j), rn, int((c - dt.timedelta(minutes=_TRI_WIN_HI)).timestamp() * 1000))
                                    for c, j, rn in nx),
                          ("　ほか%d件" % (len(fupcoming) - len(nx))) if len(fupcoming) > len(nx) else ""))
            gh += '</div>'
        except Exception as _e:
            print("[F案ブロック]", _e, flush=True)
            gh = ""
        # v108: G案ブロック。候補(判定済み・決定待ち)は決定までのカウントダウン、決定＝買い、見送りは理由。
        g8 = ""
        try:
            _gb, _gc, _gs = [], [], []
            for r in today:
                try:
                    u = json.loads(r.get("uv_json") or "{}")
                except Exception:
                    u = {}
                gv = u.get("gplan") or {}
                if gv.get("status") == "買い":
                    _gb.append((str(r.get("closed_at") or ""), r, gv))
                elif gv.get("status") == "候補":
                    _gc.append((str(r.get("closed_at") or ""), r, gv))
                elif gv.get("status") == "見送り" and gv.get("t1"):
                    _gs.append((str(r.get("closed_at") or ""), r, gv))
            for x in (_gb, _gc, _gs):
                x.sort(key=lambda t: t[0])
            _gst = sum(fnum(p.get("stake")) for _, _, gv in _gb for p in gv.get("picks") or [])
            g8 = ('<div class="fcard" style="border-color:%s;border-width:2px;background:%s">'
                  '<div class="tsub" style="font-weight:800;color:%s">'
                  '&#128992; 本日の G案（締切前に売れた中オッズの1点）%s　'
                  '<span style="background:%s;color:#fff;border-radius:6px;padding:1px 8px">%s 決定：買い %d件（%s円）</span>'
                  '　候補 %d件　見送り %d件</div>'
                  % (_G_COLOR, _G_BG, _G_COLOR, ("" if _G_LIVE else "・v170から記録のみ（買わない）"), ("#1c7a38" if _G_LIVE else "#8a97a5"),
                     ("&#128994;" if _G_LIVE else "&#128203;"), len(_gb), f"{int(_gst):,}", len(_gc), len(_gs)))
            g8 += ('<div class="tsub" style="margin-top:6px;font-size:12px">'
                   '判定時（締切約12分前）に<b>10〜50倍の組のオッズを覚えておき</b>、<b>締切%g〜%g分前</b>にもう一度取って比べます。'
                   'そこまでに<b>%d%%以上下がった組</b>（＝締切前に売れた組）があれば、一番下がった1点を%s円で買います。'
                   '無ければ見送り。<b>v122から</b>、さらに<b>③2番目に下がった組との差が%dpt以上</b>かつ<b>②1号艇以外が頭</b>のときだけ買います（外れたものは「元のG案なら買い」として記録のみ）。'
                   '<b>G案の買いは締切4〜6分前に決まる</b>ので、この表とカードで確認してください。</div>'
                   % (_G_HI, _G_LO, int(100 * _G_DROP), f"{_G_UNIT:,}", int(100 * _G_CONC_GAP)))
            if _gb:
                g8 += ('<table style="margin-top:8px"><tr><th></th><th>締切</th><th>場R</th><th>買い目</th>'
                       '<th>判定時→決定時</th><th>③集中・②頭<br><span style="font-weight:400">(v121 記録のみ)</span></th><th>各艇（級・全国勝率・全国2連率・展示）・進入</th><th>金額</th><th>結果</th></tr>')
                for ca, r, gv in _gb:
                    pk = (gv.get("picks") or [{}])[0]
                    if r.get("status") == "settled" and r.get("win_combo"):
                        rs_ = (('<span class="res-hit">&#127919; 的中 払戻%s円</span>' % f"{int(fnum(gv.get('ret'))):,}")
                               if str(gv.get("hit")) == "1" else '<span class="res-miss">不的中（%s）</span>' % r.get("win_combo"))
                    else:
                        rs_ = '<span class="tsub">レース待ち</span>'
                    g8 += ('<tr class="%s" data-k="%s"><td><b style="color:#1c7a38">&#128994; 買い</b></td><td>%s</td><td><b>%s%sR</b></td>'
                           '<td><span class="combo" style="color:%s">%s</span></td><td>%s倍→%s倍（%d%%下落）</td><td style="font-size:11px">%s</td><td>%s</td><td>%s円</td><td>%s</td></tr>'
                           % ("buyrow" if _G_LIVE else "", "G案|%s%sR|%s|締切%s" % (ven(r.get("jcd")), r.get("rno"), pk.get("combo"), ca),
                              ca, ven(r.get("jcd")), r.get("rno"), _G_COLOR, pk.get("combo"), pk.get("odds0"), pk.get("odds"),
                              round(-100 * fnum(pk.get("drop"))), (_g_filter_tag(gv).replace("[記録のみ] ", "").replace("）・<span", "）<br><span") or "—"),
                              _exlane(r.get("jcd"), r.get("rno"), r),
                              f"{int(fnum(pk.get('stake'))):,}", rs_))
                g8 += '</table>'
            if _gc:
                g8 += ('<div class="tsub" style="margin-top:8px;font-weight:700">候補（判定済み・決定待ち）</div>'
                       '<table style="margin-top:4px"><tr><th>締切</th><th>場R</th><th>監視中の組</th><th>各艇（級・全国勝率・全国2連率・展示）・進入</th><th>決定まで</th></tr>')
                for ca, r, gv in _gc:
                    try:
                        _hh, _mm = [int(x) for x in ca.split(":")[:2]]
                        _dl = now.replace(hour=_hh, minute=_mm, second=0, microsecond=0) - dt.timedelta(minutes=_G_HI)
                        _cd = '<span class="cd" data-t="%d">—</span>' % int(_dl.timestamp() * 1000)
                    except Exception:
                        _cd = "—"
                    g8 += ('<tr><td>%s</td><td><b>%s%sR</b></td><td>10〜50倍 %d通り</td><td>%s</td><td>%s</td></tr>'
                           % (ca, ven(r.get("jcd")), r.get("rno"), len(gv.get("base") or {}),
                              _exlane(r.get("jcd"), r.get("rno"), r), _cd))
                g8 += '</table>'
            if _gs:
                g8 += ('<details style="margin-top:8px"><summary class="tsub">見送り %d件（理由）</summary>'
                       '<table style="margin-top:4px"><tr><th>締切</th><th>場R</th><th>理由</th></tr>' % len(_gs))
                for ca, r, gv in _gs[-40:]:
                    g8 += '<tr><td>%s</td><td>%s%sR</td><td class="tsub">%s</td></tr>' % (ca, ven(r.get("jcd")), r.get("rno"), gv.get("reason", ""))
                g8 += '</table></details>'
            if not (_gb or _gc or _gs):
                g8 += '<div class="tsub" style="margin-top:6px">本日はまだG案の判定がありません（判定されたレースから順に候補に入ります）。</div>'
            g8 += '</div>'
        except Exception as _e:
            print("[G案ブロック]", _e, flush=True)
            g8 = ""
        # v110: I案ブロック。展示が出た時点で「買い予定」が決まる(判定時にもう一度確認して確定)。
        i8 = ""
        try:
            _ib = []
            for r in today:
                try:
                    u = json.loads(r.get("uv_json") or "{}")
                except Exception:
                    u = {}
                iv = u.get("iplan") or {}
                if iv.get("flag"):
                    _ib.append((str(r.get("closed_at") or ""), r, iv))
            _ib.sort(key=lambda t: t[0]); icands.sort(key=lambda t: t[0])

            def _i_lane_of(r):
                try:
                    _u = json.loads(r.get("uv_json") or "{}")
                except Exception:
                    _u = {}
                ln = _u.get("lane") or {}
                ln = ln if (ln.get("known") and ln.get("text")) else None
                if ln is None:
                    try:
                        _rc = find_race(data, int(r.get("jcd")), int(r.get("rno")))
                        ln = _lane_desc(_rc) if _rc is not None else None
                    except Exception:
                        ln = None
                return _i_lane_html(ln, _u.get("lane_real"), settled=(r.get("status") == "settled"))

            def _i_rc_of(jcd, rno):   # v128
                try:
                    return find_race(data, int(jcd), int(rno))
                except Exception:
                    return None

            def _i_ex_of(jcd, rno):
                try:
                    _rc = find_race(data, int(jcd), int(rno))
                    return {int(b["frame"]): fnum(b.get("ex")) for b in extract_boats(_rc)} if _rc is not None else {}
                except Exception:
                    return {}
            i8 = ('<div class="fcard" style="border-color:%s;border-width:2px;background:%s">'
                  '<div class="tsub" style="font-weight:800;color:%s">'
                  '&#128309; 本日の I案（展示で2番手より%.2f秒以上速い艇の単勝）　'
                  '<span style="background:#1c7a38;color:#fff;border-radius:6px;padding:1px 8px">&#128994; 買い %d件（%s円）</span>'
                  '　買い予定 %d件</div>'
                  % (_I_COLOR, _I_BG, _I_COLOR, _I_MARGIN, len(_ib), f"{_I_UNIT * len(_ib):,}", len(icands)))
            i8 += ('<div class="tsub" style="margin-top:6px;font-size:12px">'
                   '展示タイム（締切30〜40分前に公開）が出た時点で<b>買い予定</b>に入り、判定時（締切約12分前）に確定します。'
                   '<b>単勝</b>なので、買うのはその艇1艇だけです。263日の実測では、この艇の1着率はふだんの同じコースの1.2〜5倍ですが、'
                   '<b>単勝の回収率は通算77.7%</b>（展示はオッズに織り込み済み）。</div>')
            if _ib:
                i8 += ('<table style="margin-top:8px"><tr><th></th><th>締切</th><th>場R</th><th>買い目</th><th>各艇（級・全国勝率・全国2連率・展示）</th><th>金額</th><th>結果</th></tr>')
                for ca, r, iv in _ib:
                    if r.get("status") == "settled" and str(iv.get("hit", "")) != "":
                        rs_ = (('<span class="res-hit">&#127919; 的中 払戻%s円</span>' % f"{int(fnum(iv.get('ret'))):,}")
                               if str(iv.get("hit")) == "1" else '<span class="res-miss">不的中（%s）</span>' % (r.get("win_combo") or ""))
                    else:
                        rs_ = '<span class="tsub">レース待ち</span>'
                    # v123: I2/I3/I4案の買い目と結果を同じ行に足す
                    try:
                        _xv = (json.loads(r.get("uv_json") or "{}").get("ixplan") or {}) if _IX_LIVE else {}
                    except Exception:
                        _xv = {}
                    _xc = ""; _xr = ""; _xamt = _I_UNIT
                    for _k, _xl, _ in _IX_PLANS:
                        _v = _xv.get(_k) or {}
                        if not _v.get("picks"):
                            continue
                        _xamt += sum(fnum(p.get("stake")) for p in _v["picks"])
                        _xc += '<div style="font-size:11px"><b>%s</b> %s %s</div>' % (_xl, _v["picks"][0].get("type"), _ix_fmt(_k, _v))
                        if str(_v.get("hit", "")) != "":
                            _xr += ('<div style="font-size:11px"><span class="res-hit">%s 的中 %s円</span></div>' % (_xl, f"{int(fnum(_v.get('ret'))):,}")
                                    if str(_v.get("hit")) == "1" else '<div style="font-size:11px"><span class="res-miss">%s 不的中</span></div>' % _xl)
                    i8 += ('<tr class="%s" data-k="%s"><td><b style="color:#1c7a38">&#128994; 買い</b></td><td>%s</td><td><b>%s%sR</b></td>'
                           '<td><span class="combo" style="color:%s">単勝 %s号艇</span>%s</td><td>%s</td><td>%s円</td><td>%s%s</td></tr>'
                           % ("buyrow" if _I_LIVE else "", "I案|%s%sR|単勝%s号艇|締切%s" % (ven(r.get("jcd")), r.get("rno"), iv.get("boat"), ca),
                              ca, ven(r.get("jcd")), r.get("rno"), _I_COLOR, iv.get("boat"), _xc,
                              _i_ex6_cell(_i_ex_of(r.get("jcd"), r.get("rno")) or {iv.get("boat"): iv.get("ex")},
                                          iv.get("boat"), iv.get("margin"), iv.get("course"),
                                          rc=_i_rc_of(r.get("jcd"), r.get("rno")))
                              + _i_lane_of(r),
                              f"{int(_xamt):,}", rs_, _xr))
                i8 += '</table>'
            if icands:
                i8 += ('<div class="tsub" style="margin-top:8px;font-weight:700">買い予定（展示で0.1秒以上速い・判定時に確定）</div>'
                       '<table style="margin-top:4px"><tr><th>締切</th><th>場R</th><th>買い目</th><th>各艇（級・全国勝率・全国2連率・展示）</th><th>確定まで</th></tr>')
                for c, j, rn, ip in icands:
                    _t = int((c - dt.timedelta(minutes=_TRI_WIN_HI)).timestamp() * 1000)
                    i8 += ('<tr><td>%s</td><td><b>%s%dR</b></td><td><span class="combo" style="color:%s">単勝 %s号艇</span></td>'
                           '<td>%s</td><td><span class="cd" data-t="%d">—</span></td></tr>'
                           % (c.strftime("%H:%M"), ven(j), rn, _I_COLOR, ip.get("boat"),
                              _i_ex6_cell(ip.get("ex6") or {ip.get("boat"): ip.get("ex")},
                                          ip.get("boat"), ip.get("margin"), ip.get("course"),
                                          rc=_i_rc_of(j, rn))
                              + _i_lane_html(ip.get("lane6")), _t))
                i8 += '</table>'
            if not (_ib or icands):
                i8 += '<div class="tsub" style="margin-top:6px">いまは対象のレースがありません（展示タイムが出れば自動で出ます）。</div>'
            i8 += '</div>'
        except Exception as _e:
            print("[I案ブロック]", _e, flush=True)
            i8 = ""
        # v180(2026-10-13 藤田「I案 1号艇B2級×A1級なし の買い目を本日の各案の一覧にも出るようにして」):
        #   実際に買っている新I案（v154・v161・v162）の当日一覧。買い／見送り（理由つき）／これから判定（朝から条件に当たるレース）。
        ib8 = ""
        try:
            _ibb = []; _ibs = []; _ibj = set()
            for r in today:
                try:
                    u = json.loads(r.get("uv_json") or "{}")
                except Exception:
                    u = {}
                v = u.get("ibplan") or {}
                if not v:
                    continue
                _ibj.add((str(r.get("jcd")), str(r.get("rno"))))
                if v.get("status") == "買い" and v.get("picks"):
                    _ibb.append((str(r.get("closed_at") or ""), r, v))
                elif v.get("status") == "見送り":
                    _ibs.append((str(r.get("closed_at") or ""), r, v))
            _ibb.sort(key=lambda t: t[0]); _ibs.sort(key=lambda t: t[0])
            _ibu = []   # これから判定（朝から 1号艇B2級×A1級なし）
            try:
                for _st in _as_items(((data or {}).get("programs") or {}).get("stadiums") or {}):
                    for _rc in _as_items((_st or {}).get("races") or {}):
                        try:
                            _j = int(_rc.get("stadium_number")); _rn = int(_rc.get("race_number"))
                        except Exception:
                            continue
                        if (str(_j), str(_rn)) in _ibj:
                            continue
                        try:
                            _cl = dt.datetime.strptime(str(_rc.get("closed_at"))[:16], "%Y-%m-%d %H:%M").replace(tzinfo=now.tzinfo)
                        except Exception:
                            continue
                        if _cl <= now:
                            continue
                        _bs = extract_boats(_rc)
                        _B = {int(b["frame"]): b for b in _bs}
                        if len(_B) != 6 or _B[1].get("cls") != "B2" or any(b.get("cls") == "A1" for b in _B.values()):
                            continue
                        _a2 = any(b.get("cls") == "A2" for b in _B.values())
                        _ibu.append((_cl.strftime("%H:%M"), _j, _rn, _a2, _rc))
            except Exception as _ue:
                print("[I案予定]", _ue, flush=True)
            _ibu.sort(key=lambda t: t[0])
            _amt = sum(fnum(p.get("stake")) for _, _, v in _ibb for p in v["picks"])
            ib8 = ('<div class="fcard" style="border-color:%s;border-width:2px;background:%s">'
                   '<div class="tsub" style="font-weight:800;color:%s">'
                   '&#128311; 本日の I案（1号艇B2級 × A1級なし・3連単2点×%s円）　'
                   '<span style="background:#1c7a38;color:#fff;border-radius:6px;padding:1px 8px">&#128994; 買い %d件（%s円）</span>'
                   '　見送り %d件　これから判定 %d件</div>'
                   % (_IB_COLOR, _IB_BG, _IB_COLOR, f"{_IB_UNIT:,}", len(_ibb), f"{int(_amt):,}", len(_ibs),
                      sum(1 for x in _ibu if x[3])))
            ib8 += ('<div class="tsub" style="margin-top:6px;font-size:12px">'
                    '買い目＝自モデルの2連単1位の組（1着-2着）に、3着の上位2艇。判定時（締切約12分前）に展示込みで決まります。'
                    '軸に1号艇がいない（v161）・A2級が1人もいない（v162）レースは見送り。</div>')
            if _ibb:
                ib8 += ('<table style="margin-top:8px"><tr><th></th><th>締切</th><th>場R</th><th>買い目（判定時オッズ）</th>'
                        '<th>各艇（級・全国勝率・全国2連率・展示）</th><th>金額</th><th>結果</th></tr>')
                for ca, r, v in _ibb:
                    if r.get("status") == "settled" and str(v.get("hit", "")) != "":
                        rs_ = (('<span class="res-hit">&#127919; 的中 払戻%s円</span>' % f"{int(fnum(v.get('ret'))):,}")
                               if str(v.get("hit")) == "1" else '<span class="res-miss">不的中（%s）</span>' % (r.get("win_combo") or ""))
                    else:
                        rs_ = '<span class="tsub">レース待ち</span>'
                    _cs = " / ".join('<span class="combo" style="color:%s">%s</span>%s' % (
                        _IB_COLOR, p.get("combo"), ('<span class="tsub">(%g倍)</span>' % fnum(p.get("odds"))) if p.get("odds") else "")
                        for p in v["picks"])
                    _rc6 = _i_rc_of(r.get("jcd"), r.get("rno"))
                    _tb = _boat6_table(_i_ex_of(r.get("jcd"), r.get("rno")), _boat_info(_rc6)) if _rc6 is not None else ""
                    ib8 += ('<tr class="%s" data-k="%s"><td><b style="color:#1c7a38">%s</b></td><td>%s</td><td><b>%s%sR</b></td>'
                            '<td>%s<div class="tsub" style="font-size:11px">軸 %s</div></td><td>%s</td><td>%s円</td><td>%s</td></tr>'
                            % (("buyrow" if _IB_BUY else ""), "I案|%s%sR|%s|締切%s" % (ven(r.get("jcd")), r.get("rno"), "・".join(p.get("combo") for p in v["picks"]), ca),
                               ("&#128994; 買い" if _IB_BUY else "&#128203; 記録のみ"),
                               ca, ven(r.get("jcd")), r.get("rno"), _cs, v.get("axis", "-"), _tb,
                               f"{int(sum(fnum(p.get('stake')) for p in v['picks'])):,}", rs_))
                ib8 += '</table>'
            if _ibu:
                ib8 += ('<div class="tsub" style="margin-top:8px;font-weight:700">これから判定（出走表で 1号艇B2級×A1級なし）</div>'
                        '<table style="margin-top:4px"><tr><th>締切</th><th>場R</th><th>見込み</th><th>各艇（級・全国勝率・全国2連率・展示）</th></tr>')
                for ca, j, rn, a2, _rc in _ibu:
                    _ex = {}
                    try:
                        _ex = {int(b["frame"]): fnum(b.get("ex")) for b in extract_boats(_rc) if fnum(b.get("ex")) > 0}
                    except Exception:
                        _ex = {}
                    ib8 += ('<tr><td>%s</td><td><b>%s%dR</b></td><td>%s</td><td>%s</td></tr>'
                            % (ca, ven(j), rn,
                               ('<span style="color:%s;font-weight:700">判定待ち</span><div class="tsub" style="font-size:11px">軸に1号艇が入れば買い</div>' % _IB_COLOR)
                               if a2 else '<span class="tsub">見送り予定（A2級なし）</span>',
                               _boat6_table(_ex, _boat_info(_rc))))
                ib8 += '</table>'
            if _ibs:
                ib8 += ('<details style="margin-top:8px"><summary class="tsub">見送り %d件（理由）</summary><table style="margin-top:4px">'
                        '<tr><th>締切</th><th>場R</th><th>理由</th><th>見送った目</th><th>結果</th></tr>' % len(_ibs))
                for ca, r, v in _ibs:
                    _sp = " / ".join(p.get("combo") for p in (v.get("skip_picks") or []))
                    ib8 += ('<tr><td>%s</td><td>%s%sR</td><td class="tsub">%s</td><td>%s</td><td class="tsub">%s</td></tr>'
                            % (ca, ven(r.get("jcd")), r.get("rno"), v.get("reason", ""), _sp or "—", r.get("win_combo") or ""))
                ib8 += '</table></details>'
            if not (_ibb or _ibs or _ibu):
                ib8 += '<div class="tsub" style="margin-top:6px">本日は 1号艇B2級×A1級なし のレースがありません。</div>'
            ib8 += '</div>'
        except Exception as _e:
            print("[新I案ブロック]", _e, flush=True)
            ib8 = ""
        if _IB_LIVE and not (_I_LIVE or _IX_LIVE):
            i8 = ib8   # 旧I案（展示0.1秒差の単勝・I2/I4）は記録のみなので一覧からは外す（全レースのカードには残る）
        else:
            i8 = ib8 + i8
        # v186(2026-10-19 藤田「本日の各案の一覧にM案も載せて」): M案3点版（実弾）と M案★★・★（記録のみ）の当日一覧
        m8 = ""
        try:
            _mb = []; _mr = []
            for r in today:
                try:
                    u = json.loads(r.get("uv_json") or "{}")
                except Exception:
                    u = {}
                mv = u.get("mplan") or {}
                if not mv:
                    continue
                t3 = _m3_norm(mv.get("t3") or {}, r.get("win_combo"))   # v216
                if t3.get("ok") and t3.get("picks"):
                    _mb.append((str(r.get("closed_at") or ""), r, t3))
                if mv.get("status") == "買い" and mv.get("picks"):
                    _mr.append((str(r.get("closed_at") or ""), r, mv))
            _mb.sort(key=lambda t: t[0]); _mr.sort(key=lambda t: t[0])

            def _m_res(r, v):
                if r.get("status") == "settled" and str(v.get("hit", "")) != "":
                    return (('<span class="res-hit">&#127919; 的中 払戻%s円</span>' % f"{int(fnum(v.get('ret'))):,}")
                            if str(v.get("hit")) == "1" else '<span class="res-miss">不的中（%s）</span>' % (r.get("win_combo") or ""))
                return '<span class="tsub">レース待ち</span>'

            def _m_cs(v):
                return " / ".join('<span class="combo" style="color:%s">%s</span><span class="tsub">(%s%s円)</span>' % (
                    _M_COLOR, p.get("combo"), ("%g倍・" % fnum(p.get("odds"))) if p.get("odds") else "",
                    f"{int(fnum(p.get('stake'))):,}") for p in (v.get("picks") or []))

            _amt = sum(fnum(p.get("stake")) for _, _, v in _mb for p in v["picks"])
            _hit = sum(1 for _, r, v in _mb if str(v.get("hit")) == "1")
            _ret = sum(fnum(v.get("ret")) for _, r, v in _mb if str(v.get("hit")) == "1")
            m8 = ('<div class="fcard" style="border-color:%s;border-width:2px;background:#f6effa">'
                  '<div class="tsub" style="font-weight:800;color:%s">'
                  '&#128156; 本日の M案3点版（上位3点で当たる確率%d%%以上・%s）　'
                  '<span style="background:#1c7a38;color:#fff;border-radius:6px;padding:1px 8px">&#128994; 買い %d件（%s円）</span>'
                  '　的中 %d件・払戻 %s円</div>'
                  % (_M_COLOR, _M_COLOR, int(_M3_TARGET * 100), (("1点%s円×%s" % (f"{_M3_UNIT:,}", "期待値1.0以上の点" if _M3_EVSEL else "3点")) if _M3_UNIT else ("金額は確率に比例・合計%s円" % f"{_M_TOTAL:,}")), len(_mb), f"{int(_amt):,}", _hit, f"{int(_ret):,}"))
            m8 += (('<div class="tsub" style="margin-top:6px;font-size:12px">'
                   '自モデル（枠・全国勝率・展示タイム・級・ST など）で3連単120通りの確率を出し、上位3点の合計が%d%%以上で展示がそろったレースだけ買います。'
                   + ('<b>v260（12/8）から、展示タイムで1号艇が2位のときだけ見送ります</b>（1位・3位以下は買う・実際の台帳10/18〜12/8で 1位＋3位以下 79R 回収123.1%%／上位3本除く100.8%%、2位 24R 57.1%%・目安未達のため実弾50Rで見直し）。' if _M3_V260 else '<b>v245から、展示タイムで1号艇が3位以下のときだけ買います</b>（1〜2位は記録のみ・9/1〜11/29で3位以下48R 回収120.6%%／1〜2位145R 約82%%）。')
                   + ('<b>v267（12/13）から、上位3点のうち「補正した確率×判定時オッズ」が1.0以上の点だけ1点5,000円で買います</b>（1点も無ければ見送り・過去9/23〜12/12で118R 回収128%%／上位3本除く103%%・実弾50Rで見直し）。' if _M3_EVSEL else '')
                   + '判定は締切約12分前。</div>') % int(_M3_TARGET * 100))
            if _M3_EVSEL:   # v269: v267の買い方と連敗の表示（表示のみ）
                try:
                    _ev_rows = []
                    for _r in rows:
                        if str(_r.get("date") or "") < "20261213" or _r.get("status") != "settled":
                            continue
                        try:
                            _u = json.loads(_r.get("uv_json") or "{}")
                        except Exception:
                            continue
                        _t = (_u.get("mplan") or {}).get("t3") or {}
                        if not _t.get("evsel") or str(_t.get("hit", "")) == "" and str(_t.get("hit_all", "")) == "":
                            continue
                        _base_ok = bool(_t.get("ok") or _t.get("evskip"))
                        if not _base_ok:
                            continue
                        _ev_rows.append((str(_r.get("date")), str(_r.get("closed_at") or ""), _t))

                    def _streak(seq):
                        cur = mx = 0
                        for h in seq:
                            cur = 0 if h else cur + 1
                            mx = max(mx, cur)
                        return cur, mx
                    _ev_rows.sort(key=lambda t: (t[0], t[1]))
                    _buy = [t for _, _, t in _ev_rows if t.get("ok") and t.get("picks")]
                    _bh = [str(t.get("hit")) == "1" for t in _buy]
                    _bi = sum(len(t.get("picks") or []) * (_M3_UNIT or 0) for t in _buy)
                    _br = sum(fnum(t.get("ret")) for t in _buy)
                    _bc, _bm = _streak(_bh)
                    _all = [t for _, _, t in _ev_rows if t.get("picks_all") and str(t.get("hit_all", "")) != ""]
                    _ah = [str(t.get("hit_all")) == "1" for t in _all]
                    _ai = sum(len(t.get("picks_all") or []) * (_M3_UNIT or 0) for t in _all)
                    _ar = sum(fnum(t.get("ret_all")) for t in _all)
                    _ac, _am = _streak(_ah)
                    _pc = lambda i, r: ("%.0f%%" % (r / i * 100)) if i else "—"
                    m8 += ('<div class="tsub" style="margin-top:8px;font-size:13px;background:#fff;border:1px solid #e6dcef;border-radius:8px;padding:8px 10px;line-height:1.8">'
                           '<b style="color:%s">今の買い方（12/13〜）</b><br>'
                           '上位3点のうち、<b>期待値1.0以上の点だけ</b>1点%s円で買う（無ければ見送り）<br>'
                           '実績：%dR 的中%d 回収%s　<b>今の連敗 %dR／最大連敗 %dR</b><br>'
                           '<span style="color:#8a97a5">（3点全部なら：%dR 的中%d 回収%s　最大連敗 %dR）</span><br>'
                           '連敗の目安：過去は最大9R。13Rくらいまではありえる</div>'
                           % (_M_COLOR, f"{(_M3_UNIT or 0):,}",
                              len(_buy), sum(_bh), _pc(_bi, _br), _bc, _bm,
                              len(_all), sum(_ah), _pc(_ai, _ar), _am))
                except Exception as _e269:
                    print("[v269 M3 連敗]", _e269, flush=True)
            if _mb:
                m8 += ('<table style="margin-top:8px"><tr><th></th><th>締切</th><th>場R</th><th>買い目（判定時オッズ・金額）</th>'
                       '<th>当たる確率</th><th>金額</th><th>結果</th></tr>')
                for ca, r, v in _mb:
                    m8 += ('<tr class="buyrow" data-k="%s"><td><b style="color:#1c7a38">&#128994; 買い</b></td><td>%s</td><td><b>%s%sR</b></td>'
                           '<td>%s</td><td>%.0f%%</td><td>%s円</td><td>%s</td></tr>'
                           % ("M案3点版|%s%sR|%s|締切%s" % (ven(r.get("jcd")), r.get("rno"), "・".join(p.get("combo") for p in v["picks"]), ca),
                              ca, ven(r.get("jcd")), r.get("rno"), _m_cs(v), fnum(v.get("cum")) * 100,
                              f"{int(sum(fnum(p.get('stake')) for p in v['picks'])):,}",
                              _m_res(r, v) + (('<br><b style="color:%s;white-space:nowrap">&#127800; 新M案も買い +%s円</b>' % (_MX_COLOR, f"{_MX_UNIT * len(v['picks']):,}"))
                                              if (_MX_LIVE and _mx_norm(v).get("ok")) else "")))   # v239
                m8 += '</table>'
            else:
                m8 += '<div class="tsub" style="margin-top:6px">いまは買いのレースがありません（判定時＝締切約12分前に決まります）。</div>'
            if _mr:
                _rh = sum(1 for _, r, v in _mr if str(v.get("hit")) == "1")
                _rs = sum(1 for _, r, v in _mr if str(v.get("hit", "")) != "")
                m8 += ('<details style="margin-top:8px"><summary class="tsub">M案★★・★（記録のみ・6点以内で当たる確率%d%%）%d件　確定%d件中 的中%d件</summary>'
                       '<table style="margin-top:4px"><tr><th>締切</th><th>場R</th><th>印</th><th>買い目</th><th>当たる確率</th><th>結果</th></tr>'
                       % (int(_M_TARGET * 100), len(_mr), _rs, _rh))
                for ca, r, v in _mr:
                    m8 += ('<tr><td>%s</td><td>%s%sR</td><td>%s</td><td>%s</td><td>%.0f%%</td><td>%s</td></tr>'
                           % (ca, ven(r.get("jcd")), r.get("rno"), "★★" if v.get("tier") == 2 else "★", _m_cs(v),
                              fnum(v.get("cum")) * 100, _m_res(r, v)))
                m8 += '</table></details>'
            m8 += '</div>'
        except Exception as _e:
            print("[M案ブロック]", _e, flush=True)
            m8 = ""
        # v205: M案3点版の候補（A案の候補と同じく、これから締切のレースを朝から買い目つきで出す）
        mc_card = ""; mc_sec = ""
        try:
            _rows = ""; _live = []
            mcands.sort(key=lambda c: c["closed"])
            for c in mcands:
                _pk = c["picks"]; _cum = c["cum"]
                _r = _today_by.get((str(c["jcd"]), str(c["rno"])))
                if _r is not None:   # 判定済み: 実際の判定を出す
                    _t3 = _m3_norm((_uvj_of(_r).get("mplan") or {}).get("t3") or {}, _r.get("win_combo"))   # v216
                    _cum = fnum(_t3.get("cum")) or _cum
                    if _t3.get("ok") and _t3.get("picks"):
                        _pk = _t3["picks"]
                        _st = '<b style="color:#1c7a38">&#128994; 買い確定</b>' + (('　<b style="color:%s">&#127800; 新M案も買い</b>' % _MX_COLOR)
                                                                                  if (_MX_LIVE and _mx_norm(_t3).get("ok")) else "")   # v239
                        _live.append(c)
                    elif _t3.get("evskip"):   # v267
                        _st = '<span class="tsub">見送り（期待値1.0以上の点なし・判定で%.0f%%）</span>' % (_cum * 100)
                    elif _t3.get("exskip"):   # v245
                        _st = '<span class="tsub">見送り（展示で1号艇%s位＝%s・判定で%.0f%%）</span>' % (_t3.get("ex1") or "?", ("2位のときは買わない" if _M3_V260 else "3位以下のときだけ買う"), _cum * 100)
                    else:
                        _st = '<span class="tsub">見送り（判定で%.0f%%）</span>' % (_cum * 100)
                elif c["ok"]:
                    _st = '<b style="color:#1c7a38">買いの見込み</b><span class="tsub" style="font-size:11px">（展示後%.0f%%）</span>' % (_cum * 100)
                    if _MX_LIVE and isinstance(c.get("ex1"), int) and c["ex1"] >= _MX_EXRANK:   # v239
                        _st += '　<b style="color:%s">&#127800; 新M案も見込み</b>' % _MX_COLOR
                    _live.append(c)
                elif c["exok"] and c.get("exskip"):   # v245
                    _st = '<span class="tsub">見送りの見込み（展示で1号艇%s位・%s）</span>' % (c.get("ex1") or "?", ("2位のときは買わない" if _M3_V260 else "3位以下のときだけ買う"))
                elif c["exok"]:
                    _st = '<span class="tsub">見送りの見込み（展示後%.0f%%）</span>' % (_cum * 100)
                else:
                    _st = '<span class="tsub">展示待ち</span>'
                    _live.append(c)
                _cs = "　".join('<span style="white-space:nowrap"><span class="combo" style="color:%s">%s</span><span class="tsub"> %s円</span></span>'
                                 % (_M_COLOR, p.get("combo"), f"{int(fnum(p.get('stake'))):,}") for p in _pk)
                _rows += ('<div style="padding:8px 0;border-top:1px solid #e6dcef"><div style="display:flex;flex-wrap:wrap;gap:2px 12px;align-items:baseline">'
                          '<b>%s</b><b>%s%sR</b><span class="tsub">朝の確率%.0f%%</span><span>%s</span></div><div style="margin-top:3px;line-height:1.7">%s</div></div>'
                          % (c["closed"].strftime("%H:%M"), ven(c["jcd"]), c["rno"], c["c0"] * 100, _st, _cs))
            _nt = ('朝の確率%d%%以上が候補です。朝は展示の分だけ確率が低く出ます。<b>買うのは展示後%d%%以上・展示で1号艇3位以下になって通知が来たレースだけ</b>で、'
                   '朝の買い目は展示で変わることがあります（上位3点が同じなのは約7割）。金額は合計10,000円の目安です。'
                   % (int(_M3_MORNING * 100), int(_M3_TARGET * 100)))
            _nx = ""
            if _live:
                _c0 = _live[0]
                _nx = ('<div style="margin-top:6px">次の候補　<b style="font-size:18px;color:%s">%s</b>　%s%dR　あと%d分</div>'
                       % (_M_COLOR, _c0["closed"].strftime("%H:%M"), ven(_c0["jcd"]), _c0["rno"], max(0, int((_c0["closed"] - now).total_seconds() // 60))))
            _tb = ('<div style="margin-top:6px">%s</div>' % _rows) if _rows else ""
            _em = "" if _rows else '<div class="tsub" style="margin-top:6px">これから締切のレースに、M案3点版の候補はありません。</div>'
            mc_card = ('<div class="fcard" style="border-color:%s"><div class="tsub" style="font-weight:800;color:%s">&#128156; 本日の M案3点版 候補（未締切）　%d件</div>'
                       '%s%s%s<div class="tsub" style="margin-top:6px;font-size:12px">%s</div></div>'
                       % (_M_COLOR, _M_COLOR, len(_live), _nx, _tb, _em, _nt))
            mc_sec = ('<h3 style="margin:14px 0 2px;color:%s;font-size:15px">&#128156; M案3点版の候補 <small style="font-weight:400">%d件</small></h3>%s%s%s'
                      '<div class="hx-note" style="margin-top:4px">%s</div>' % (_M_COLOR, len(_live), _nx, _tb, _em, _nt))
        except Exception as _e:
            print("[M案候補ブロック]", _e, flush=True)
        # v282: P案の朝の候補
        pc_sec = ""
        if _P_MORNING:
            try:
                pcands.sort(key=lambda c: c["closed"])
                _lv = [c for c in pcands if c["live"]]
                _rw = "".join('<div style="padding:8px 0;border-top:1px solid #ddd3ea;display:flex;flex-wrap:wrap;gap:2px 12px;align-items:baseline">'
                              '<b style="color:%s;font-size:16px;min-width:1.2em">%s</b><b>%s</b><b>%s%dR</b><span class="tsub">%s・A級%s人</span><span>%s</span></div>'
                              % (_P_COLOR, c["mk"] or "＋", c["closed"].strftime("%H:%M"), ven(c["jcd"]), c["rno"],
                                 ("乱れる確率%.0f%%" % (c["p"] * 100)) if c["p"] is not None else "朝は予想外", c["na"], c["st"]) for c in pcands)
                _nx2 = ""
                if _lv:
                    _nx2 = ('<div style="margin-top:6px">次の候補　<b style="font-size:18px;color:%s">%s</b>　%s%dR　あと%d分</div>'
                            % (_P_COLOR, _lv[0]["closed"].strftime("%H:%M"), ven(_lv[0]["jcd"]), _lv[0]["rno"],
                               max(0, int((_lv[0]["closed"] - now).total_seconds() // 60))))
                _pc_note = ('A級3人以上のレースから、選手の前付けのくせで「展示で5艇以上動く確率」を出しています。過去85日で実際に動いたのは <b>◎76%</b>（1日0.6件）／○18%（0.5件）／△8%（0.8件・参考）。'
                            '<b>買うのは、展示で5艇以上動き・1号艇の展示が1〜3位・一番人気8倍以上がそろって通知が来たレースだけ</b>です。'
                            '買い目は判定時のオッズで決まるため、朝は出ません。朝に予想できないP案も4割強あります（＋で後から出ます）。')
                pc_sec = ('<h3 style="margin:14px 0 2px;color:%s;font-size:15px">&#127754; P案の候補 <small style="font-weight:400">%d件</small></h3>%s%s'
                          '<div class="hx-note" style="margin-top:4px">%s</div>'
                          % (_P_COLOR, len(_lv), _nx2, ('<div style="margin-top:6px">%s</div>' % _rw) if _rw else
                             '<div class="tsub" style="margin-top:6px">これから締切のレースに、P案の候補はありません。</div>', _pc_note))
            except Exception as _e:
                print("[P案候補ブロック]", _e, flush=True)
        return {"E": fh, "F": gh, "G": g8, "I": i8, "A": h, "M": mc_card + m8, "MC": pc_sec + mc_sec}   # v127: 並び替えのため部品で返す / v186: M案 / v205: 候補
    # ---- 通算（全期間）の回収率と95%信頼区間 ----
    # v61: 「本数を絞れば回収率が上がる」は成り立たない、を毎日画面で見えるようにする枠。
    #   ランダムに減らしても期待値は変わらず、ブレ(信頼区間)が広がるだけ。小さいバケットの
    #   高い回収率は、その広いブレの上振れを見ているだけのことが多い。
    @_pm
    def _uv_pairs_all(field):
        out = []
        for r in rows:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            if not u:
                continue
            if _uv_dec_or_decision(u, field) != "買い" or fnum(u.get("total")) <= 0:
                continue   # v85: 4点とも条件外で実際には買っていないレースは集計に入れない
            if r.get("status") != "settled":
                continue
            out.append((fnum(u.get("total")), fnum(r.get("uv_ret"))))
        return out

    @_pm
    def _rare_pairs_all(field="rare", ex_ok_only=True):
        """v87: 波乱の目(≤10%/≤20%)の (投資, 払戻) ペア。通算の回収率＋95%信頼区間用。
        ex_ok_only=True で「展示3位以下＝実際に買った分」だけ。精算済みのみ。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            rr = (u or {}).get(field) or {}
            if not (rr.get("flag") and rr.get("picks")):
                continue
            if ex_ok_only and rr.get("ex_skip") is not False:
                continue
            st = sum((p.get("stake", 0) or 0) for p in rr["picks"])
            if st <= 0:
                continue
            out.append((fnum(st), fnum(rr.get("ret"))))
        return out

    @_pm
    def _kplan_pairs_all():
        """v147: K案の精算済み (投資, 払戻) をレース単位で。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            kv = u.get("kplan") or {}
            if kv.get("status") == "買い" and kv.get("picks") and str(kv.get("hit", "")) != "":
                out.append((sum(fnum(p.get("stake")) for p in kv["picks"]), fnum(kv.get("ret"))))
        return out

    @_pm
    def _ibplan_pairs_all():
        """v154: 新I案の精算済み (投資, 払戻)。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            v = u.get("ibplan") or {}
            if v.get("status") == "買い" and v.get("picks") and str(v.get("hit", "")) != "":
                out.append((sum(fnum(p.get("stake")) for p in v["picks"]), fnum(v.get("ret"))))
        return out

    @_pm
    def _m3plan_pairs_all():
        """v185c: M案3点版の精算済み (投資, 払戻) をレース単位で。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            v = _m3_norm((u.get("mplan") or {}).get("t3") or {}, r.get("win_combo"))   # v216
            if v.get("ok") and v.get("picks") and str(v.get("hit", "")) != "":
                out.append((sum(fnum(p.get("stake")) for p in v["picks"]), fnum(v.get("ret"))))
        return out

    @_pm
    def _mxplan_pairs_all():
        """v239: 新M案の精算済み (投資, 払戻) をレース単位で（v239 以降の記録だけ）。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            v = _mx_norm((u.get("mplan") or {}).get("t3") or {}, r.get("win_combo"))
            if v.get("ok") and v.get("picks") and str(v.get("hit", "")) != "":
                out.append((sum(fnum(p.get("stake")) for p in v["picks"]), fnum(v.get("ret"))))
        return out

    @_pm
    def _lplan_pairs_all():
        """v150: L案の精算済み (投資, 払戻) をレース単位で。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            lv = u.get("lplan") or {}
            if lv.get("status") == "買い" and lv.get("picks") and str(lv.get("hit", "")) != "":
                out.append((sum(fnum(p.get("stake")) for p in lv["picks"]), fnum(lv.get("ret"))))
        return out

    @_pm
    def _splan_pairs_all(only283=False, skip=None):
        """v256: S案の精算済み (投資, 払戻) をレース単位で。v283: only283=v283からの実弾だけ／skip="r7"|"inc"=見送った3点の仮の結果。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            sv = u.get("splan") or {}
            if skip:
                if sv.get(skip) and sv.get("skip_picks") and str(sv.get("skip_hit", "")) != "":
                    out.append((sum(fnum(p.get("stake")) for p in sv["skip_picks"]), fnum(sv.get("skip_ret"))))
                continue
            if only283 and not sv.get("v283"):
                continue
            if sv.get("status") == "買い" and sv.get("picks") and str(sv.get("hit", "")) != "":
                out.append((sum(fnum(p.get("stake")) for p in sv["picks"]), fnum(sv.get("ret"))))
        return out

    @_pm
    def _tplan_pairs_all(key="tplan", mv=None, skip=False, ab=None, only279=False):
        """v272: T案（記録のみ）の精算済み (投資, 払戻) をレース単位で。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            sv = u.get(key) or {}
            if mv and not (isinstance(sv.get("nmove"), int) and mv[0] <= sv["nmove"] <= mv[1]):   # v277: 動いた艇数の内訳
                continue
            if (only279 and not sv.get("v279")) or (ab and list(sv.get("ab") or []) != list(ab)):   # v279: A・Bの内訳
                continue
            if skip:   # v278: 見送った目の仮の結果
                if sv.get("status") == "見送り" and sv.get("skip_picks") and str(sv.get("skip_hit", "")) != "":
                    out.append((sum(fnum(p.get("stake")) for p in sv["skip_picks"]), fnum(sv.get("skip_ret"))))
                continue
            if sv.get("status") == "買い" and sv.get("picks") and str(sv.get("hit", "")) != "":
                out.append((sum(fnum(p.get("stake")) for p in sv["picks"]), fnum(sv.get("ret"))))
        return out

    @_pm
    def _jplan_pairs_all():
        """v146: J案の精算済み (投資, 払戻) をレース単位で。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            jv = u.get("jplan") or {}
            if jv.get("status") == "買い" and jv.get("picks") and str(jv.get("hit", "")) != "":
                out.append((sum(fnum(p.get("stake")) for p in jv["picks"]), fnum(jv.get("ret"))))
        return out

    @_pm
    def _oplan_pairs_all():
        """v206: O案の精算済み (投資, 払戻) をレース単位で。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            ov = u.get("oplan") or {}
            if _O_V253 and not ov.get("v253"):   # v253: 新しいO案だけ数える（旧O案は止めた）
                continue
            if ov.get("status") == "買い" and ov.get("picks") and str(ov.get("hit", "")) != "":
                out.append((sum(fnum(p.get("stake")) for p in ov["picks"]), fnum(ov.get("ret"))))
        return out

    @_pm
    def _iwplan_pairs_all():
        """v208: I案2着広げ（検証中）の精算済み (投資, 払戻)。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            v = u.get("ibwide") or {}
            if v.get("status") == "買い" and v.get("picks") and str(v.get("hit", "")) != "":
                out.append((sum(fnum(p.get("stake")) for p in v["picks"]), fnum(v.get("ret"))))
        return out

    @_pm
    def _pplan_pairs_all(since=None, only276=False):
        """v207: P案（検証中）の精算済み (投資, 払戻)。v265: since（YYYYMMDD）以降だけも数えられる。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            if since and str(r.get("date") or "") < since:
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            if only276 and not (u.get("pplan") or {}).get("v276"):
                continue
            pv = _p_v218(u.get("pplan") or {}, r)   # v218: 新しい決まりで数え直す
            if pv.get("status") == "買い" and pv.get("picks") and str(pv.get("hit", "")) != "":
                out.append((sum(fnum(p.get("stake")) for p in pv["picks"]), fnum(pv.get("ret"))))
        return out

    def _psub_pairs(key):
        out = []
        for r in rows:
            if r.get("status") != "settled" or '"v236"' not in (r.get("uv_json") or ""):
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            sb = (u.get("pplan") or {}).get(key) or {}
            if sb.get("picks") and str(sb.get("hit", "")) != "":
                out.append((sum(fnum(p.get("stake")) for p in sb["picks"]), fnum(sb.get("ret"))))
        return out

    @_pm
    def _pplan_rec4_pairs_all():
        """v236: 展示1号艇4位以下の3BOX（記録のみ）。"""
        return _psub_pairs("rec4")

    @_pm
    def _pplan_nag_pairs_all():
        """v236: 2頭流し×1号艇B級（記録のみ）。"""
        return _psub_pairs("nag")

    @_pm
    def _pplan3_pairs_all():
        """v219: P案3BOX版（記録のみ）の精算済み (投資, 払戻)。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            b3 = (u.get("pplan") or {}).get("box3") or {}
            if b3.get("picks") and str(b3.get("hit", "")) != "":
                out.append((sum(fnum(p.get("stake")) for p in b3["picks"]), fnum(b3.get("ret"))))
        return out

    @_pm
    def _oplan_pre_pairs_all():
        """v235b: O案を「買い見込み」の通知で買った場合（判定時の9点・参考）の (投資, 払戻)。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            _ovx = u.get("oplan") or {}
            if _O_V253 and not _ovx.get("v253"):
                continue
            rr = _o_pre_res(_ovx, r.get("win_combo"), r.get("payout"))
            if rr:
                out.append((rr[0], float(rr[2])))
        return out

    @_pm
    def _oplan_paper_pairs_all():
        """v206: O案で見送った30〜50%帯の紙の数字（前向き確認用）。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            ov = u.get("oplan") or {}
            if ov.get("status") == "見送り" and ov.get("skip_picks") and str(ov.get("skip_hit", "")) != "":
                out.append((sum(fnum(p.get("stake")) for p in ov["skip_picks"]), fnum(ov.get("skip_ret"))))
        return out

    @_pm
    def _form_pairs_all(gate=True):
        """v95: E案フォーメーションの (投資, 払戻)。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            gv = (u or {}).get("form") or {}
            if not gv.get("picks"):
                continue
            if gate is not None and bool(gv.get("flag")) != gate:
                continue
            st = sum((p.get("stake", 0) or 0) for p in gv["picks"])
            if st <= 0:
                continue
            out.append((fnum(st), fnum(gv.get("ret"))))
        return out

    @_pm
    def _mkt1_pairs_all(gate=True):
        """v94: 1号艇1着(合成単勝)の (投資, 払戻)。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            kv = (u or {}).get("mkt1") or {}
            if not kv.get("flag"):
                continue
            if gate is not None and bool(kv.get("buy")) != gate:
                continue
            out.append((float(_MKT1_UNIT), fnum(kv.get("ret"))))
        return out

    @_pm
    def _fix1_pairs_all(field="fix1", gate=True):
        """v93: 1着1号艇固定(記録のみ)の (投資, 払戻)。gate=True 通過のみ / False 不通過 / None 全件。"""
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            fv = (u or {}).get(field) or {}
            if not fv.get("second"):
                continue
            if gate is not None and bool(fv.get("flag")) != gate:
                continue
            st = _FIX1_UNIT * int(fv.get("n") or len(fv.get("picks") or []) or 8)
            out.append((fnum(st), fnum(fv.get("ret"))))
        return out

    @_pm
    def _uvp_pairs_all(name):
        out = []
        for r in rows:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            if not u:
                continue
            k, s_, r_ = uvp_result(r, u, name)
            if k:
                out.append((s_, r_))
        return out

    @_pm
    def _uvfav_pairs_all(field, lo, hi):
        """v91: 本命オッズ帯で切ったA案/B案の (投資, 払戻)。"""
        out = []
        for r in rows:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            if not u:
                continue
            ok, s_, r_ = uvfav_result(r, u, field, lo, hi)
            if ok:
                out.append((s_, r_))
        return out

    @_pm
    def _midev_pairs_all(shadow=None):
        """通算表用: 中オッズEV(shadow=None は全件)の精算済み (投資, 払戻) をレース単位で。"""
        out = []
        for r in rows:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            mv = (u or {}).get("midev") or {}
            if not mv.get("picks"):
                continue
            if shadow:
                sub, s_, r_, st_ = midev_shadow_result(r, mv, shadow)
                if sub and st_:
                    out.append((s_, r_))
            elif r.get("status") == "settled" and str(mv.get("hit", "")) != "":
                out.append((fnum(mv.get("total")), fnum(mv.get("ret"))))
        return out

    def _midev_today_block():
        """本日の中オッズEV 買い目一覧（実弾ぶんを上に、上限超えの記録のみを下に）。"""
        if _MIDEV_DISPLAY:
            return _midev_today_block_disp()
        live = []; rec = []
        for r in today:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            mv = (u or {}).get("midev") or {}
            if not mv.get("picks"):
                continue
            (live if mv.get("live") else rec).append((r, mv))
        n = len(live)
        h = ('<div class="fcard" style="border-color:#1c7a38">'
             '<div class="tsub" style="font-weight:700;color:#1c7a38">'
             '&#128994; 本日の 中オッズEV 買い目（C案・少額）　実弾 %d / %d レース'
             '<span style="font-weight:400">　※上限に達した分は記録のみ %d レース</span></div>') % (
            n, _MIDEV_DAILY_MAX, len(rec))
        if not live and not rec:
            h += '<div class="tsub" style="margin-top:6px">まだ該当レースがありません。</div></div>'
            return h
        h += ('<table style="margin-top:8px"><tr><th>締切</th><th>場R</th>'
              '<th style="text-align:left">買い目（組番・オッズ・EV）</th><th>金額</th>'
              '<th>扱い</th><th>結果</th></tr>')
        for r, mv in (live + rec):
            pk = mv.get("picks") or []
            body = " / ".join('<span class="combo">%s</span><span class="tsub">(%s倍・EV%s)</span>'
                              % (p.get("combo"), p.get("odds"), p.get("ev")) for p in pk)
            if str(mv.get("hit", "")) == "":
                res = '<span class="tsub">—</span>'
            elif str(mv.get("hit")) == "1":
                res = '<span class="res-hit">的中 %s円</span>' % f"{int(fnum(mv.get('ret'))):,}"
            else:
                res = '<span class="res-miss">不的中</span>'
            h += ('<tr><td>%s</td><td class="ct">%s%sR</td>'
                  '<td style="text-align:left;font-size:13px">%s</td><td>%s円</td>'
                  '<td class="tsub">%s</td><td>%s</td></tr>') % (
                r.get("closed_at", ""), ven(int(fnum(r.get("jcd")))), r.get("rno"), body,
                f"{int(fnum(mv.get('total'))):,}",
                ("<b style='color:#1c7a38'>実弾</b>" if mv.get("live") else "記録のみ"), res)
        h += '</table>'
        h += ('<div class="tsub" style="margin-top:6px">'
              '市場オッズ%d〜%d倍のうち、較正後の期待値(確率×オッズ)が%s以上の組を、EVの高い順に最大%d点。'
              '1点%d円＝1レース最大%s円、<b>1日%dレースまでを実弾</b>（それ以降は同じ条件で記録だけ続けます）。<br>'
              '<b style="color:#b23b3b">この枠はまだ勝ちが証明されていません。</b>'
              'ライブ10日の断片では回収率102.7%%ですが大穴3本を抜くと88.5%%・日別100%%超は4/9日で、'
              'EVフロアを上げるとむしろ悪化します(1.8→96.9%%・2.0→72.0%%)。'
              'オッズを見ずにモデルだけで中オッズを買う版は過去249日で74〜77%%＝控除率の壁どおりでした。'
              '少額に固定してあるのは、勝ちが確認できるまで損失を1日1万円以内に閉じ込めるためです。</div></div>') % (
            int(_MIDEV_LO), int(_MIDEV_HI), _MIDEV_EV, _MIDEV_N, _MIDEV_UNIT,
            f"{_MIDEV_N * _MIDEV_UNIT:,}", _MIDEV_DAILY_MAX)
        return h

    def _midev_today_block_disp():
        """v71/v72: 本日のC案 厳選(表示中の条件)の1点だけの一覧。上限なし・締切順。ポセイドン一致は◎印。"""
        items = []
        for r in today:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            mv = (u or {}).get("midev") or {}
            sub, s_, r_, st_ = midev_shadow_result(r, mv, _MIDEV_DISPLAY)
            if sub:
                items.append((r, mv, sub, s_, r_, st_))
        items.sort(key=lambda x: str(x[0].get("closed_at") or x[0].get("ts") or ""))
        stake = sum(x[3] for x in items if x[5]); ret = sum(x[4] for x in items if x[5])
        hits = sum(1 for x in items if x[5] and x[4] > 0)
        h = ('<div class="fcard" style="border-color:#1c7a38">'
             '<div class="tsub" style="font-weight:700;color:#1c7a38">'
             + ('&#128994; 本日の C案 買い' if _C_LIVE else '&#128203; 本日の C案（記録のみ・買いません）') +
             '（%s の1点×%d円）　%d レース'
             '<span style="font-weight:400">　精算済 %d／的中 %d／投資 %s円・払戻 %s円</span></div>') % (
            dict(_MIDEV_SHADOWS)[_MIDEV_DISPLAY], _MIDEV_UNIT, len(items), sum(1 for x in items if x[5]), hits,
            f"{int(stake):,}", f"{int(ret):,}")
        if not items:
            h += '<div class="tsub" style="margin-top:6px">まだ該当レースがありません。</div></div>'
            return h
        h += ('<table style="margin-top:8px"><tr><th>締切</th><th>場R</th>'
              '<th style="text-align:left">買い目（組番・オッズ・EV）</th><th>金額</th>'
              '<th>ポセイドン本命と</th><th>結果</th></tr>')
        for r, mv, sub, s_, r_, st_ in items:
            p = sub[0]
            ag = midev_pos_agree(r, p)
            agc = ('<b style="color:#1c7a38">◎一致</b>' if ag is True else
                   ('<span class="tsub">不一致</span>' if ag is False else '<span class="tsub">—</span>'))
            if not st_:
                res = '<span class="tsub">—</span>'
            elif r_ > 0:
                res = '<span class="res-hit">的中 %s円</span>' % f"{int(r_):,}"
            else:
                res = '<span class="res-miss">不的中（%s）</span>' % (r.get("win_combo") or "")
            h += ('<tr><td>%s</td><td class="ct">%s%sR</td>'
                  '<td style="text-align:left;font-size:13px"><span class="combo">%s</span>'
                  '<span class="tsub">(%s倍・EV%s)</span></td><td>%s円</td><td>%s</td><td>%s</td></tr>') % (
                r.get("closed_at", ""), ven(int(fnum(r.get("jcd")))), r.get("rno"),
                p.get("combo"), p.get("odds"), p.get("ev"), f"{int(s_):,}", agc, res)
        h += '</table>'
        sc = uv_midev_disp_cum or {"bset": 0, "hits": 0, "roi": 0}
        pa = _midev_pos_stats(rows, True); pn = _midev_pos_stats(rows, False)
        h += ('<div class="tsub" style="margin-top:6px">'
              '市場オッズ%d〜%d倍・較正後EV≥%sの候補が<b>2組以上</b>あり、<b>EVが一番高い1点が EV≥%s かつ オッズ%d倍以上</b>の時だけ、その1点を%d円。'
              '1日の上限なし（過去の該当は1日20レース前後＝約4,000円）。<br>'
              '通算（9/08〜・精算済 %d レース）：的中 %d 本・回収率 %.1f%%。'
              '　うちポセイドン本命と◎一致：%d レース・的中 %d・回収率 %.1f%%／不一致：%d レース・的中 %d・回収率 %.1f%%（記録のみ）。<br>'
              '根拠：EV1位＋EV≥2.0 のうち「オッズ30倍未満」(ライブ65.5%%・別期間68.3%%)と「候補が1組だけ」(108.5%%・49.2%%)が'
              '両期間とも負けていたので外した。絞った後はライブ153レース238.0%%（大穴3本抜き123.2%%）／別期間17日368レース124.8%%（88.0%%）。<br>'
              '<b style="color:#b23b3b">まだ勝ちは証明されていません。</b>的中は各10〜16本で、別期間の大穴3本抜きは90%%未満。'
              '24通りの特徴を試した中から選んだ条件なので、今日からの前向き成績で確かめます。'
              '元の条件（全点・早い者順10レース）の記録は裏で続けています。</div></div>') % (
            int(_MIDEV_LO), int(_MIDEV_HI), _MIDEV_EV, _MIDEV_SH_EV, int(_MIDEV_SEL_ODDS), _MIDEV_UNIT,
            sc["bset"], sc["hits"], sc["roi"],
            pa["bset"], pa["hits"], pa["roi"], pn["bset"], pn["hits"], pn["roi"])
        return h

    def _midev_cum_block():
        st = uv_midev_cum; sa = uv_midev_cum_all
        return ('<div class="fcard" style="border-color:#8a97a5">'
                '<div class="tsub" style="font-weight:700;color:#3b4652">'
                '&#128200; 中オッズEV（C案）の通算</div>'
                '<div class="tsub" style="margin-top:6px"><b>実弾ぶん</b>：買い <b>%d</b> レース（精算済 %d）／的中 <b>%d</b> 本'
                '／投資 %s 円・払戻 %s 円／<b>回収率 %.1f%%</b></div>'
                '<div class="tsub" style="margin-top:6px">'
                'あなたの着眼「20〜40倍くらいの中オッズなら結構当たるのでは」を前向きに検証する枠です。'
                '過去249日・38,512レースで測った結論は<b>「中オッズ狙いそのものには妙味なし」</b>：'
                'モデル確率帯ごとの回収率は 大穴(P&lt;0.5%%)55.6%% ／ 約40倍74.1%% ／ 約26倍77.3%% ／ '
                '約16倍76.2%% ／ 約7倍86.8%% で、<b>控除率25%%の壁(=75%%)がほぼそのまま出ます</b>。'
                '的中率が上がるぶんちょうど配当が下がるだけで、回収率は動きません。'
                'はっきりした歪みは「大穴が割高・本命が割安」だけで、向きはむしろ中オッズより本命寄りです。<br>'
                'ただしこれは全部「オッズを見ずに選ぶ」検証で、過去に3連単オッズ盤が無いため'
                '<b>「市場オッズがモデルより高い組だけ買う(EV)」は歴史的に検証不能</b>＝唯一の未検証軸です。'
                'ここはその1点だけを前向きに測る枠で、実弾には入れていません。<br>'
                '<b>ライブ10日の断片（的中率重視5点ぶんのオッズ記録のみ＝この枠の下位集合）では '
                '回収率102.7%%（814点・的中38本）ですが、大穴3本を抜くと88.5%%・日別100%%超は4/9日</b>＝'
                '鉄則でいう「数本の高配当に乗っているだけ」の典型パターンで、まだ判断材料になりません。'
                'また過去249日の実測でモデルの確率は実際より11〜18%%高く出る（過大申告）と分かったため、'
                'ここでは較正後の確率でEVを計算しています（較正しても102.7%%→104.6%%・3本抜き85.1%%で結論は変わらず）。'
                '<b>的中100本を目安に貯めてから判断します。</b><br>'
                '<b>上限超えも含めた全件（判断用の母数）</b>：買い %d レース（精算済 %d）／的中 %d 本／回収率 %.1f%%'
                '</div></div>') % (
            st["buy"], st["bset"], st["hits"], f"{int(st['stake']):,}", f"{int(st['ret']):,}", st["roi"],
            sa["buy"], sa["bset"], sa["hits"], sa["roi"])

    def _cum_block():
        specs = [("≥40混戦（B案・%s）" % ("実弾" if _B_LIVE else "記録のみ"), "dec40"),
                 ("≥55（厳選）", "dec55"),
                 (("安定型 keyp≥10%（A案・実弾）" if _A_LIVE else "安定型 keyp≥10%（A案・v222から記録のみ）"), "dec_stable"),
                 # v87: 波乱の目もこの表に載せる（すぐ上のブロックの数字を、信じてよい幅つきで確認できるように）
                 ("&#127775; 波乱の目 ≤10%（展示3位以下＝実弾）", (lambda: _rare_pairs_all("rare", True))),
                 ("&#127775; 波乱の目 ≤20%（展示3位以下＝実弾）", (lambda: _rare_pairs_all("rare20", True))),
                 ("&#127775; 波乱の目 ≤10%（全該当・参考）", (lambda: _rare_pairs_all("rare", False))),
                 ("&#127775; 波乱の目 ≤20%（全該当・参考）", (lambda: _rare_pairs_all("rare20", False))),
                 ("T案（検証中）当てやすい×オッズがつく・1号艇頭・8〜50倍・最大6点（v273〜・実弾／v279から「2〜4艇が動いた」と「1号艇の市場1着率50%以上×展示1〜2位」の両方だけ）", _tplan_pairs_all),
                 *((("└ T案 今の条件だけ（AとB両方・実弾・v279〜）", (lambda: _tplan_pairs_all("tplan", only279=True))),
                    ("└ T案 見送り：Aだけ 2〜4艇が動いた（仮の結果・お金には数えない・v279〜）", (lambda: _tplan_pairs_all("tplan", skip=True, ab=(1, 0)))),
                    ("└ T案 見送り：Bだけ 1号艇の市場1着率50%以上×展示1〜2位（仮の結果・お金には数えない・v279〜）", (lambda: _tplan_pairs_all("tplan", skip=True, ab=(0, 1)))),
                    ("└ T案 見送り：どちらでもない（仮の結果・お金には数えない・v279〜）", (lambda: _tplan_pairs_all("tplan", skip=True, ab=(0, 0)))),
                    ("└ T案 進入コース版（全進入・記録のみ・お金には数えない・v277〜）", (lambda: _tplan_pairs_all("tcplan")))) if _T_REC277 else ()),
                 ("&#129001; S案（AI）荒れ型×A級1人×モデル上位3点（v256〜・実弾）", _splan_pairs_all),
                 *((("└ S案 v283から（1〜%dRだけ・直前情報をそろえて計算・実弾）" % _S_R_MAX, (lambda: _splan_pairs_all(only283=True))),
                    ("└ S案 見送り：%d〜12R（仮の結果・お金には数えない・v283〜）" % (_S_R_MAX + 1), (lambda: _splan_pairs_all(skip="r7"))),
                    ("└ S案 見送り：直前情報がそろわない（仮の結果・お金には数えない・v283〜）", (lambda: _splan_pairs_all(skip="inc")))) if _S_V283 else ()),
                 ("&#128311; J案 A・Bなし×1号艇頭%g倍未満（v146〜11/12・v217で終了）" % _J_ODDS_MAX, _jplan_pairs_all),
                 ((("&#129001; O案（検証中）荒れやすい崩れレース×3連単BOX上位5個×200〜500倍（v253〜・お金には数えない）" if _O_V253 else "&#129001; O案（検証中）進入崩れ×1号艇本命 9点（v215〜お金には数えない）") if _O_KENSHO else "&#129001; O案（実弾）進入崩れ×1号艇本命 9点（v206〜・11/12〜11/21は検証中・v234から実弾）"), _oplan_pairs_all),
                 (("&#129001; O案を買い見込みの通知で買った場合（判定時のBOX・参考）" if _O_V253 else "&#129001; O案を買い見込みの通知で買った場合（判定時の9点・参考・v235b）"), _oplan_pre_pairs_all),
                 ("&#129001; O案の見送り側 市場1号艇1着30〜50%帯（紙の数字・参考・v252まで）", _oplan_paper_pairs_all),
                ((("&#129002; P案3BOX（大荒れ狙い・" + ("実弾" if _P_LIVE else "検証中") + "）5艇以上崩れ×展示1号艇1〜3位×" + ("A級3人以上（v276から）×" if _P_V276 else "") + "{1・2・4}{1・4・6}{3・4・5番手}" + ("{2・3・5番手}のBOX24点全部（v271から・それより前は18点）" if _P_V271 else "") + ("" if _P_V271 else "のBOX18点全部（v265から・それより前も18点で数え直し）" if _P_V265 else "・20倍未満切り（v236〜・お金には数えない）") if _P_V236
                   else "&#129002; P案3BOX版（検証中）5艇以上崩れ×{1・2・4}{1・4・6}{3・4・5番手}・20倍未満切り（v219〜・お金には数えない）") if _P_V224
                   else "&#129002; P案（検証中）5艇以上崩れ×{1・2・4番手}BOX・20倍未満切り（v218の決まりで数え直し・お金には数えない）"), _pplan_pairs_all),
                 *(((("&#129002; └ P案3BOX 展示1号艇4位以下（記録のみ・v236〜）", _pplan_rec4_pairs_all),
                     ("&#129002; └ P案 2頭流し×1号艇B級（中穴狙い・記録のみ・v236〜）", _pplan_nag_pairs_all)) if _P_V236 else ())),
                 (("&#128311; I案2着広げ（実弾）頭固定×2・3着BOX 6点（v208〜・12/2のv251から実弾）" if _IW_LIVE else "&#128311; I案2着広げ（検証中）頭固定×2・3着BOX 6点（v208〜・お金には数えない）"), _iwplan_pairs_all),
                 ("&#128995; K案 混戦×見送りB×ポセイドン上位%d（実弾・v147〜）" % _K_N, _kplan_pairs_all),
                 ("&#128996; L案 C案の目×過小評価キー買い×混戦でない（実弾・v150〜）", _lplan_pairs_all),
                 ("&#128311; I案 1号艇B2級×A1なし 3連単2点（実弾・v154〜）", _ibplan_pairs_all),
                 ("影 keyp≥6%", "dec_kp6"), ("影 keyp≥7%", "dec_kp7"), ("影 keyp≥8%", "dec_kp8"),
                 ("影 モーター≥50", "dec_m50"), ("影 モーター≥60", "dec_m60"),
                 ("影 本命自信度≥20%", "dec_conf20"),
                 ("影 1号艇展示良好", "dec40_ex"), ("影 穏やか水面", "dec40_calm"),
                 ("影 期待値≥1.2", "dec40_ev12"), ("影 期待値≥1.3", "dec40_ev13"),
                 ("影 進入クリーン", "dec40_lane"),
                 ("影 A案・B案の重なり", "dec40_stable"),
                 ("影 B案＋キー内枠", "dec40_in"),
                 ("影 B案＋キー内枠＋4点EV≥1.0", "dec40_in_ev"),
                 ("影 キー内枠＋4点EV≥1.2", "dec_in_ev12"),
                 ("C案 中オッズEV（上限超え含む全件）", lambda: _midev_pairs_all(None)),
                 ("E案 フォーメーション(EV&ge;1.0＝実弾)", (lambda: _form_pairs_all(True))),
                 ("E案 EV未満で見送った分(比較)", (lambda: _form_pairs_all(False))),
                 ("E案 形だけで全部買った場合", (lambda: _form_pairs_all(None))),
                 ("1号艇1着 合成単勝(EV&ge;1.0通過)", (lambda: _mkt1_pairs_all(True))),
                 ("1号艇1着 合成単勝(EV1.0未満・比較)", (lambda: _mkt1_pairs_all(False))),
                 ("1号艇1着 合成単勝(全件＝歪みそのもの)", (lambda: _mkt1_pairs_all(None))),
                 ("1着1号艇固定 2着=総合力2・3位(EV通過)", (lambda: _fix1_pairs_all("fix1", True))),
                 ("1着1号艇固定 2着=総合力2・3位(EV不通過・比較)", (lambda: _fix1_pairs_all("fix1", False))),
                 ("1着1号艇固定 2着=展示最速＋内隣(原案・全件)", (lambda: _fix1_pairs_all("fix1ex", None)))]
        specs += [("買い目 " + lab, (lambda nm=nm: _uvp_pairs_all(nm))) for nm, lab, _ in _UVP_FILTERS]
        specs += [("本命オッズ帯 " + lab, (lambda fl=fl, lo=lo, hi=hi: _uvfav_pairs_all(fl, lo, hi)))
                  for nm, lab, fl, lo, hi in _UVFAV_FILTERS]
        specs += [(("C案 %s " % ("買い(表示中)" if _C_LIVE else "記録のみ(旧実弾)") if nm == _MIDEV_DISPLAY else "C案 比較 ") + lab, (lambda nm=nm: _midev_pairs_all(nm)))
                  for nm, lab in _MIDEV_SHADOWS
                  if (not _MIDEV_DISPLAY or nm in (_MIDEV_DISPLAY, "midev_ev1ev2", "midev_sel",
                                                   "midev_ev2n2", "midev_ev2h1", "midev_ev2gap",
                                                   "midev_fav825", "midev_fav2540",
                                                   "midev_favlo", "midev_favhi"))]
        h = ('<div class="fcard" style="border-color:#8a97a5">'
             '<div class="tsub" style="font-weight:700;color:#3b4652">'
             '&#128202; 通算（全期間）の回収率と95%信頼区間　'
             '<span style="font-weight:400">— 数字を信じてよい幅を必ず一緒に見る</span></div>'
             '<table style="margin-top:8px"><tr><th style="text-align:left">バケット</th>'
             '<th>買い(精算済)</th><th>的中</th><th>回収率</th>'
             '<th>95%信頼区間(目安)</th><th>大穴上位3本を除くと</th></tr>')
        any_row = False
        for label, field in specs:
            pairs = field() if callable(field) else _uv_pairs_all(field)
            if not pairs:
                continue
            any_row = True
            n = len(pairs)
            S = sum(x[0] for x in pairs)
            R = sum(x[1] for x in pairs)
            hits = sum(1 for x in pairs if x[1] > 0)
            roi = (R / S * 100) if S else 0
            lo, hi, _se = _roi_ci95(pairs)
            top3 = sum(sorted((x[1] for x in pairs), reverse=True)[:3])
            roi_n3 = ((R - top3) / S * 100) if S else 0
            ci = ("%.0f〜%.0f%%" % (lo, hi)) if lo is not None else "—"
            wide = (lo is not None and (hi - lo) > 60)
            # v87: 的中0本だと払戻のばらつきが0になり「0〜0%」＝確実に0%のように見えてしまう。
            #      実際は「まだ何も分かっていない」なので区間は出さない。
            if hits == 0:
                ci = "推定不能（的中0本）"
                wide = True
            h += ('<tr><td style="text-align:left">%s</td><td class="ct">%d</td><td>%d</td>'
                  '<td><b>%.1f%%</b></td><td%s>%s</td><td class="tsub">%.1f%%</td></tr>') % (
                label, n, hits, roi,
                (' style="color:#b23b3b;font-weight:700"' if wide else ''), ci, roi_n3)
        h += '</table>'
        if not any_row:
            h += '<div class="tsub" style="margin-top:6px">まだ精算済みデータがありません。</div>'
        h += ('<div class="tsub" style="margin-top:8px">'
              '※ <b>「買うレースを減らせば回収率が上がる」は成り立ちません。</b>'
              'ランダムに減らしても期待値は元のまま変わらず、<b>ブレ(信頼区間)が広がるだけ</b>です。'
              '母数が小さいバケットほど区間が広く（赤字表示＝幅60ポイント超、または的中0本で推定不能）、'
              'たまたま上振れて100%を超えて見えることが頻繁に起きます。'
              '回収率が上がるのは「切ったレースが構造的に平均より悪い」場合だけで、'
              'それを証明するにはこの区間が100%をまたがなくなるまでサンプルが要ります。<br>'
              '※「大穴上位3本を除くと」の列が本体の回収率と大きく離れているバケットは、'
              '数字が数本の高配当に乗っているだけ＝まだ判断材料になりません。<br>'
              '※ 区間は正規近似の目安。払戻の裾が重いので<b>実際はこれよりさらに広い</b>と考えてください。'
              '絞るほど1日に貯まる件数が減るため、<b>絞れば絞るほど検証は速くなるどころか何倍も遅くなります。</b>'
              '</div></div>')
        return h
    cum_block = _cum_block()
    cand_block = _uv_candidates()
    midev_block = _midev_cum_block()
    midev_today = _midev_today_block()

    # v79: 当日データ(_rare_data)はカード表示より前で1回だけ取得済み（上の _ex_line 参照）。

    _rare_cands = {}   # v152: 朝からわかる「今日の予定」用

    def _rare_block(field="rare", thr=10.0):
        # v70: 閾値別に同じ表示を使う(≤10%=従来 / ≤20%=藤田指示の拡張版・記録のみ)。
        data = _rare_data
        title = (("&#127775; 希少・波乱の目（1号艇モーター激弱 ≤10%＝約1/180の希少・16点フォメ＋2連単BOX＋3連単BOXで買い）" if _RARE_BOX_LIVE else "&#127775; 希少・波乱の目（1号艇モーター激弱 ≤10%＝約1/180の希少・16点フォメで買い）") if field == "rare" else
                 "&#127775; 波乱の目・拡張版（1号艇モーター ≤20%＝1日約8件・16点フォメで買い）")
        if not _RARE16_LIVE:   # v139
            title = ("&#127775; 希少・波乱の目（1号艇モーター激弱 ≤10%＝約1/180の希少・2連単BOX＋3連単BOXで買い／16点は記録のみ）" if field == "rare"
                     else "&#127775; 波乱の目・拡張版（1号艇モーター ≤20%＝1日約8件・2連単BOX＋3連単BOXで買い／16点は記録のみ）")
        color = "#b8860b" if field == "rare" else "#8a6d1f"
        if not data:
            return _pending_block(color, title)
        settled = {}
        for r in today:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                u = {}
            if (u.get(field) or {}).get("flag"):
                _fv = u.get(field)
                if field == "rare" and (_RBOX_V225 or _RBOX_V237) and (u.get("rare20") or {}).get("flag"):   # v237: 実際に買ったBOX（≤20%側）で出すのは続ける
                    # v226(2026-11-16 藤田「希少の目も小さいオッズだけ当たり大きいオッズは外してる感じがする」):
                    #   BOXは≤20%側で1回だけ買う（v134）。希少（≤10%）の表も、実際に買ったBOX（≤20%側＝50倍以上だけ）で出す。
                    _fv = dict(_fv)
                    for _k in ("box2", "box4"):
                        if (u["rare20"].get(_k) or {}).get("picks") is not None:
                            _fv[_k] = u["rare20"][_k]
                settled[(str(r.get("jcd")), str(r.get("rno")))] = (r, _fv)
        cands = []
        for jcd in range(1, 25):
            for rno in range(1, 13):
                rc = find_race(data, jcd, rno)
                if rc is None:
                    continue
                ex, tri = _payouts(rc)
                done = (ex is not None or tri is not None)
                rr = _rare_upset_pick(rc, thr=thr)
                if not rr.get("flag"):
                    continue
                key = (str(jcd), str(rno))
                closed = _tri_parse_closed(_tri_closed_at(rc), now.date())
                if not done and closed is not None and (now - closed).total_seconds() >= 60:
                    # v129: openapi が遅れているときは公式の結果ページで先に当否を出す
                    _rcr = _race_with_result(rc, hd, jcd, rno)
                    if _rcr is not rc and _rcr is not None:
                        rc = _rcr
                        ex, tri = _payouts(rc)
                        done = (ex is not None or tri is not None)
                cands.append({"jcd": jcd, "rno": rno, "closed": closed, "rr": rr, "done": done,
                              "led": settled.get(key), "tri": tri, "rc": rc})
        cands.sort(key=lambda c: c["closed"] or now)
        _rare_cands[field] = cands
        n = len(cands)
        h = ('<div class="fcard" style="border-color:%s">'
             '<div class="tsub" style="font-weight:700;color:%s">%s　%d件</div>' % (color, color, title, n))
        if n == 0:
            h += ('<div class="tsub" style="margin-top:6px">本日は該当なし（1号艇の全国モーター2連率が%d%%以下のレースが出れば表示）。</div>'
                  % int(thr))
        else:
            h += ('<table style="margin-top:8px"><tr><th>締切</th><th>場R</th><th>1号艇モ</th>'
                  '<th>各艇（級・全国勝率・全国2連率・展示）・進入</th><th>判定</th>'
                  '<th>%s</th><th>結果</th></tr>' % (('買い目（16点＋2連単BOX 6点＋3連単BOX 24点＝46,000円）' if _RARE16_LIVE else
                                                      (('買い目（2連単BOX 6点＋3連単BOX 24点のうち判定時50倍以上＝平均約20,000円／16点は記録のみ・v225）' if _RBOX_V225 else '買い目（2連単BOX 6点のうち10倍以上＋3連単BOX 24点のうち30倍以上＝平均約22,000円／16点は記録のみ・v209）') if _RBOX_CUT_DROP else '買い目（2連単BOX 6点＋3連単BOX 24点＝30,000円／16点は記録のみ）'))
                                                     if (_RARE_BOX_LIVE and field in ("rare", "rare20")) else '買い目(頭-2着4艇-3着全=16点=16,000円)'))
            for c in cands:
                rr = c["rr"]
                combos = "%s-[%s]-[全] <span class=\"tsub\">(%d点=%s円)</span>" % (
                    rr.get("head"), "".join(str(x) for x in rr.get("second", [])),
                    len(rr.get("picks", [])), f"{int(rr.get('total', 0)):,}")
                if not _RARE16_LIVE:   # v139: 16点は記録のみ(灰色)
                    combos = '<span style="color:#8a97a5">16点 %s（記録のみ）</span>' % combos
                if _RARE_BOX_LIVE and field in ("rare", "rare20"):   # v126b: 波乱BOX 2種を併記 / v134: 希少(≤10%)にも表示
                    if not rr.get("ab"):
                        rr["ab"] = _box_ab(c["rc"])
                    elif "c1" not in rr["ab"]:   # v135: 前の記録には1号艇の級が無いので出走表から補う(表示のみ)
                        rr["ab"] = dict(rr["ab"], c1=_c1_cls(c["rc"]))
                    # v136: 台帳に記録があるレースは台帳のBOX(=実際に買った目)だけを出す。
                    #   台帳にBOXが無い＝BOX導入(v126・9/23 15時台)より前に判定したレース。画面で後から
                    #   組み直したBOXの的中を出すと「買っていない当たり」が成績に見えてしまうため出さない。
                    _ledu = (c["led"][1] if c["led"] else None)
                    _pre_box = bool(_ledu) and not any(((_ledu.get(k) or {}).get("picks")) for k in ("box2", "box4"))
                    c["pre_box"] = _pre_box
                    if _pre_box:
                        combos += ('<br><span class="tsub" style="color:#8a8a8a">＋BOX：このレースの判定時はBOX導入前'
                                   '（買っていない・成績に含めない）</span>')
                    for _bk in ("box2", "box4"):
                        if _pre_box:
                            break
                        _bx = ((_ledu or {}).get(_bk) if _ledu else None) or rr.get(_bk) or {}
                        if _bx.get("picks"):
                            _v225c = bool(_bx.get("cut_picks")) and "v225" in str(_bx.get("cut_rule") or "")
                            combos += ('<br>＋%s BOX <b>%s</b>%s <span class="tsub">(%d点=%s円)</span>%s'
                                       % (_bx.get("type"), "".join(str(x) for x in _bx.get("boats", [])),
                                          ("のうち%g倍以上" % _RBOX_CUT_TRI) if _v225c else "",
                                          len(_bx["picks"]), f"{len(_bx['picks']) * _RARE_UNIT:,}",
                                          ('<br><span class="tsub" style="font-size:11px">%s</span>' % " / ".join(p.get("combo") for p in _bx["picks"])) if _v225c else ""))
                # v74: 展示タイムで見送り判定(公開前は「展示待ち」)
                bi = None
                mins_left = ((c["closed"] - now).total_seconds() / 60.0) if c["closed"] else None
                if (not c["done"]) and mins_left is not None and -2 <= mins_left <= _BI_WINDOW:
                    if _ex_rank1(c["rc"]) is None or _lane_desc(c["rc"]) is None:
                        bi = fetch_beforeinfo(hd, c["jcd"], c["rno"])
                exr = _ex_rank1(c["rc"], bi)
                ld = _lane_desc(c["rc"], bi)
                # v115(2026-09-22 藤田指示「波乱の目・拡張版にも 展示タイム 進入 本番進入 入れてほしい」):
                #   1号艇の順位だけでなく 1〜6号艇の展示タイム＋展示進入＋本番進入を出す（E/F/G案 v114 と同じ見た目）。
                _ex6 = {}
                if bi and len(bi.get("ex") or {}) >= 4:
                    for _f, _v in (bi.get("ex") or {}).items():
                        try:
                            _ex6[int(_f)] = float(_v)
                        except (TypeError, ValueError):
                            pass
                else:
                    try:
                        for _b in extract_boats(c["rc"]):
                            if fnum(_b.get("ex")) > 0:
                                _ex6[int(_b["frame"])] = fnum(_b.get("ex"))
                    except Exception:
                        _ex6 = {}
                _ln6 = ld
                _lr6 = None
                if c["led"]:
                    try:
                        _u6 = json.loads(c["led"][0].get("uv_json") or "{}")
                    except Exception:
                        _u6 = {}
                    _l0 = _u6.get("lane") or {}
                    if _l0.get("known") and _l0.get("text"):
                        _ln6 = _l0
                    _lr6 = _u6.get("lane_real")
                if not _lr6 and c["done"]:
                    try:
                        _lr6 = _lane_real(c["rc"], None, None)
                        if _lr6 and _ln6 and _ln6.get("text"):
                            _lr6["changed"] = (_lr6.get("text") != _ln6.get("text"))
                    except Exception:
                        _lr6 = None
                ex6_s = ('<div style="text-align:left;white-space:nowrap"><div style="font-size:12px">%s</div>%s</div>'
                         % (_ex6_cell(_ex6, 1, color, rc=c["rc"]), _i_lane_html(_ln6, _lr6, settled=c["done"])))
                if ld is None:
                    lane_s = ''
                elif ld["wakunari"]:
                    lane_s = '<br><span style="font-size:11px">進入 <b style="color:#1c7a38">%s</b> <span style="color:#1c7a38">枠なり</span></span>' % ld["text"]
                else:
                    lane_s = ('<br><span style="font-size:11px">進入 <b style="color:#b8860b">%s</b> <span style="color:#b8860b">枠なり崩れ</span>%s</span>'
                              % (ld["text"], ('（1号艇は1コース）' if ld["c1"] == 1 else
                                              '<b style="color:#b23b3b">（1号艇が%dコース）</b>' % ld["c1"])))
                if exr is None and c["led"]:
                    lrr0 = c["led"][1] or {}
                    if lrr0.get("ex_rank1"):
                        exr = {"rank": lrr0["ex_rank1"], "ex1": lrr0.get("ex1")}
                lane_s = ex6_s   # v115: 進入は6艇セルの下に出すので、1号艇の順位の後ろには付けない
                if exr is None:
                    ex_s = lane_s
                    jd = '<b style="color:#8a6d1f">&#9203; 展示待ち</b><br><span class="tsub" style="font-size:11px">締切30〜40分前ごろ判明（1分ごとに確認）</span>'
                    row_style = ''
                elif exr["rank"] <= _RARE_EX_SKIP_RANK:
                    ex_s = '<div style="text-align:left;font-size:12px">1号艇 <b>%s位</b>（%.2f）</div>' % (exr["rank"], exr["ex1"]) + lane_s
                    jd = ('<b style="color:#fff;background:#b23b3b;border-radius:6px;padding:2px 8px">&#128308; 見送り</b>'
                          '<br><span style="font-size:11px;color:#b23b3b">展示%s位＝エンジン好調</span>' % exr["rank"])
                    row_style = ' style="background:#f1f1f1;color:#8a97a5"'
                else:
                    ex_s = '<div style="text-align:left;font-size:12px">1号艇 <b>%s位</b>（%.2f）</div>' % (exr["rank"], exr["ex1"]) + lane_s
                    jd = ('<b style="color:#fff;background:#1c7a38;border-radius:6px;padding:2px 8px">&#128994; 買い候補</b>'
                          '<br><span style="font-size:11px;color:#1c7a38">展示%s位＝弱さ確認</span>' % exr["rank"])
                    row_style = ' style="background:#eef8f0"'
                res = "—"
                if c["led"]:
                    lr, lrr = c["led"]
                    if lr.get("status") == "settled":
                        res = ('<span class="res-hit">的中</span>' if lrr and lrr.get("hit")
                               else '<span class="res-miss">不的中(%s)</span>' % lr.get("win_combo", ""))
                elif c["done"] and c.get("tri"):
                    # v70: 台帳に無いレース(デプロイ前・判定窓外)も公式結果で当否だけ表示(集計には入れない)
                    wc, amt = c["tri"]
                    hit_ = any(p["combo"] == wc for p in rr["picks"])
                    res = (('<span class="res-hit">的中 %s　払戻 %s円</span>' % (wc, f"{int(amt * _RARE_UNIT / 100):,}")) if hit_
                           else '<span class="res-miss">不的中(%s)</span>' % wc)
                elif c["done"]:
                    res = "締切後"
                if _RARE_BOX_LIVE and field in ("rare", "rare20") and c["done"] and not c.get("pre_box"):   # v126b: BOXの当否 / v134: 希少にも / v136: 導入前は出さない
                    _exd, _trd = _payouts(c["rc"])
                    _lb = (c["led"][1] if c["led"] else None) or {}
                    for _bk, _nm in (("box2", "2連単BOX"), ("box4", "3連単BOX")):
                        _bx = (_lb.get(_bk) if c["led"] else rr.get(_bk)) or {}   # v136: 台帳があれば台帳(実際に買った目)だけ
                        _src = _exd if _bx.get("type") == "2連単" else _trd
                        if not _bx.get("picks") or not _src:
                            continue
                        if any(p.get("combo") == _src[0] for p in _bx["picks"]):
                            res += '<br><span class="res-hit">%s 的中 %s　払戻 %s円</span>' % (_nm, _src[0], f"{int(_src[1] * _RARE_UNIT / 100):,}")
                        else:
                            res += '<br><span class="res-miss">%s 不的中</span>' % _nm
                # v187(10/22 藤田「結果の最終オッズも出してほしい」): 確定したら当たり目の最終オッズを結果欄に出す
                if c["done"]:
                    try:
                        _win = ""
                        if c["led"] and (c["led"][0] or {}).get("status") == "settled":
                            _win = c["led"][0].get("win_combo") or ""
                        if not _win and c.get("tri"):
                            _win = c["tri"][0]
                        if not _win:
                            _win = ((_payouts(c["rc"])[1]) or ("",))[0]
                        if _win:
                            _fo7 = _final_odds(hd, c["jcd"], c["rno"])
                            if not _fo7.get("pay"):   # openapi が遅れて公式ページで確定したとき
                                _ex7, _tr7 = _payouts(c["rc"])
                                _p7 = {}
                                if _tr7:
                                    _p7["tri"] = (_tr7[0], _tr7[1] / 100.0)
                                if _ex7:
                                    _p7["ex"] = (_ex7[0], _ex7[1] / 100.0)
                                if _p7:
                                    _fo7 = dict(_fo7, pay=_p7)
                            res += _fo_short(_fo7, _win)
                    except Exception as _e:
                        print("[v187 fo]", _e, flush=True)
                both = (' <span style="color:#b8860b;font-size:11px">≤10%も該当</span>'
                        if (field != "rare" and rr["mot1"] <= 10.0) else '')
                if _RARE_BOX_LIVE and field in ("rare", "rare20"):   # v133: 判定(買い候補/見送り)の上に A・B の目印を大きく出す / v134: 希少にも
                    jd = _ab_box_html(rr) + jd
                    # v135: AかB × 1号艇A級は行ごと金色に(見送り=展示1・2位のときは変えない)
                    if _box_late(hd, c["rno"]) and _box_zone(rr) == "A" and exr and exr["rank"] > _RARE_EX_SKIP_RANK:
                        # v199: 10R以降は A級勝負でも買わない(記録のみ)
                        jd = jd.replace('&#128994; 買い候補', '&#9898; 記録のみ').replace('background:#1c7a38', 'background:#8a97a5')
                        jd += '<br><span style="font-size:11px;color:#5c6b7a">10R以降なので買わない（v199）</span>'
                        row_style = ' style="background:#f6f7f9;color:#5c6b7a"'
                    elif (_box_zone(rr) == "A" and not (exr and exr["rank"] <= _RARE_EX_SKIP_RANK)
                          and c.get("led") and _box_p4_ng((json.loads(c["led"][0].get("uv_json") or "{}").get("rare20") or {}), hd)):
                        # v210: 4艇で決まる市場の確率が50%未満なら買わない(記録のみ)
                        _p4v = (json.loads(c["led"][0].get("uv_json") or "{}").get("rare20") or {}).get("mkt_p4")
                        jd = jd.replace('&#128994; 買い候補', '&#9898; 記録のみ').replace('background:#1c7a38', 'background:#8a97a5')
                        jd += '<br><span style="font-size:11px;color:#5c6b7a">BOXの4艇で決まる確率%.0f%%（50%%未満）なので買わない（v210）</span>' % (_fnum(_p4v) * 100)
                        row_style = ' style="background:#f6f7f9;color:#5c6b7a"'
                    elif (_box_zone(rr) == "A" and exr and _box_ex3_ng({"ex_rank1": exr["rank"]}, hd)
                          and exr["rank"] > _RARE_EX_SKIP_RANK):
                        # v230: 展示で1号艇3位は買わない(記録のみで比べる)
                        jd = jd.replace('&#128994; 買い候補', '&#9898; 記録のみ').replace('background:#1c7a38', 'background:#8a97a5')
                        jd += '<br><span style="font-size:11px;color:#5c6b7a">展示で1号艇3位なので買わない（4位以下だけ買う・v230）</span>'
                        row_style = ' style="background:#f6f7f9;color:#5c6b7a"'
                    elif _box_zone(rr) == "A" and not (exr and exr["rank"] <= _RARE_EX_SKIP_RANK):
                        row_style = ' style="background:#fff4cc;box-shadow:inset 6px 0 0 #d4a017"'
                        _p2 = bool(exr and exr["rank"] >= _BOX_PLAN2_EX)   # v145: 案2(展示4位以下)も該当か
                        combos = ('<div style="color:#8a6400;font-weight:800;font-size:12px;margin-bottom:2px">&#128081; A級勝負レース：BOXを買う（%s）</div>'
                                  % ("案1＋案2" if _p2 else ("案1（展示3位＝案2は外）" if exr else "案1"))
                                  + combos)
                    elif (_BOX_ZONE_GATE and hd >= _BOX_ZONE_FROM and exr and exr["rank"] > _RARE_EX_SKIP_RANK):
                        # v145: 9/30から A級勝負でないレースは買わない(記録のみ)
                        jd = jd.replace('&#128994; 買い候補', '&#9898; 記録のみ').replace('background:#1c7a38', 'background:#8a97a5')
                        jd += '<br><span style="font-size:11px;color:#5c6b7a">A級勝負でないので買わない（v145）</span>'
                        row_style = ' style="background:#f6f7f9;color:#5c6b7a"'
                    # v146: A・Bなし(展示3位以下)は J案＝1号艇頭の3連単%g倍未満を締切約5分前に決めて買う
                    if (_J_LIVE and field == "rare20" and _box_zone(rr) == "N" and exr and exr["rank"] > _RARE_EX_SKIP_RANK):
                        _jv6 = {}
                        if c["led"]:
                            try:
                                _jv6 = (json.loads(c["led"][0].get("uv_json") or "{}").get("jplan") or {})
                            except Exception:
                                _jv6 = {}
                        _js = _jv6.get("status")
                        if _js == "買い":
                            _jl = ('<b style="color:#fff;background:%s;border-radius:6px;padding:1px 6px">&#128311; J案 買い</b> %s'
                                   '<span class="tsub">（%d点＝%s円）</span>'
                                   % (_J_COLOR, _j_fmt(_jv6.get("picks"), c["led"][0].get("win_combo") if c["led"][0].get("status") == "settled" else None),
                                      len(_jv6.get("picks") or []), f"{len(_jv6.get('picks') or []) * _J_UNIT:,}"))
                        elif _js == "見送り":
                            _jl = '<b style="color:%s">&#128311; J案 見送り</b><span class="tsub">（%s）</span>' % (_J_COLOR, _jv6.get("reason", ""))
                        elif _js == "候補":
                            _jl = ('<b style="color:%s">&#128311; J案 候補</b><span class="tsub">（締切%g〜%g分前のオッズで1号艇頭%g倍未満を全部買う）</span>'
                                   % (_J_COLOR, _G_HI, _G_LO, _J_ODDS_MAX))
                        elif c["led"]:
                            _jl = '<span class="tsub" style="color:%s">&#128311; J案：このレースの判定はJ案導入前（買っていない）</span>' % _J_COLOR
                        else:
                            _jl = ('<b style="color:%s">&#128311; J案 対象</b><span class="tsub">（判定後、締切%g〜%g分前に1号艇頭%g倍未満を決定）</span>'
                                   % (_J_COLOR, _G_HI, _G_LO, _J_ODDS_MAX))
                        combos = '<div style="background:%s;border-radius:6px;padding:3px 6px;margin-bottom:4px;font-size:12px">%s</div>' % (_J_BG, _jl) + combos
                        jd += '<br><span style="font-size:11px;color:%s;font-weight:700">&#8594; J案の対象（BOXではなく1号艇頭の安い目を買う）</span>' % _J_COLOR
                        if _js == "買い":
                            row_style = ' style="background:%s;box-shadow:inset 6px 0 0 %s"' % (_J_BG, _J_COLOR)
                        if c["done"] and _js == "買い" and str(_jv6.get("hit", "")) != "":
                            res += (('<br><span class="res-hit">J案 的中 払戻 %s円</span>' % f"{int(fnum(_jv6.get('ret'))):,}")
                                    if str(_jv6.get("hit")) == "1" else '<br><span class="res-miss">J案 不的中</span>')
                h += ('<tr%s><td>%s</td><td class="ct">%s%sR</td><td>%.1f%%%s</td><td>%s</td><td>%s</td>'
                      '<td class="combo" style="font-size:12px">%s</td><td>%s</td></tr>') % (
                    row_style, (c["closed"].strftime("%H:%M") if c["closed"] else "-"), ven(c["jcd"]), c["rno"],
                    rr["mot1"], both, ex_s, jd, combos, res)
            h += '</table>'
        if field == "rare":
            h += ('<div class="tsub" style="margin-top:6px"><b>見方：</b>朝から該当レースと買い目を出し、'
                  '<b>展示タイム（公式の直前情報を1分ごとに読み直し・この画面は1分ごとに自動更新）で1号艇が2位以内なら「🔴見送り」</b>、'
                  '3位以下なら「🟢買い（頭-2着4艇-3着全＝16点×1,000円）」に切り替わる。買い目は頭＝2-6号艇の総合力1位(v99で変更。'
                  '旧＝最強機力は1着的中16.6%だったのに対し総合力1位は28.2%・16点のROIは69.7%→107.6%)、'
                  '2着＝1号艇を除く残り4艇、3着＝全艇（1号艇可）。</div>')
            h += ('<div class="tsub" style="margin-top:6px">※v77(9/18)フォーメーションで実際に買う枠（藤田指示）。'
                  '<b>過去2026 1-9月・展示3位以下限定の検証: 回収率36.7%（大穴3本抜き18.4%）＝まだ100%未満・利益は未実証。</b>'
                  '前向きに実配当で確かめる。展示で1号艇の遅さは確認できても公開情報のため配当が縮み、頭(強機力)が1着に来るのは約15%。'
                  '通算は /api/tri/summary の rare_upset で自動集計。</div>'
                  + ('<div class="tsub" style="margin-top:6px">※v134(9/24 藤田指示): 波乱の目・拡張版と同じロジックで'
                     '＋2連単BOX（1号艇以外の総合力上位3艇・6点）＋3連単BOX（1号艇を含む上位4艇・24点）を併記。'
                     '≤10%は≤20%にも入るので<b>BOXは拡張版と同じ1回分だけ買う（二重には買わない）</b>。通算は rare_box2 / rare_box4。</div>'
                     if _RARE_BOX_LIVE else '') + '</div>')
        else:
            h += ('<div class="tsub" style="margin-top:6px"><b>見方：</b>≤10%版と同じく、'
                  '<b>展示タイムで1号艇が2位以内なら「🔴見送り」、3位以下なら「🟢買い（16点×1,000円）」</b>（公開前は「展示待ち」）。'
                  '買い目は頭＝2-6号艇の総合力1位(v99)、2着＝1号艇を除く残り4艇、3着＝全艇。</div>')
            h += ('<div class="tsub" style="margin-top:6px">※v77(9/18)フォーメーションで実際に買う枠（藤田指示）。'
                  '<b>過去2026 1-9月・展示3位以下限定の検証: 回収率65.4%（大穴3本抜き48.5%）＝まだ100%未満・利益は未実証。</b>'
                  '1日約8件×16,000円＝1日最大約12.8万円。前向きに実配当で確かめる枠。'
                  '通算は /api/tri/summary の rare_upset20 で自動集計。</div></div>')
        return h
    rare10_block = _rare_block("rare", 10.0)
    rare_block = _rare_block("rare20", 20.0)
    note = ('<div class="small" style="margin-top:14px">締切5分前(実際は約5〜10分前)に、その時点の最新データ＋3連単オッズで'
            '120通りを再計算し、買い/見送りを確定してそのまま保存します（結果を見てから予測は変えません）。'
            '「実運用」は買いと判定したレースのみ。「研究」は見送りを仮に買っていた場合で、実運用成績には含めません。'
            '控除率25%の壁は不変で、これは勝ちを保証しない検証ツールです。</div>')
    # v76: 的中率重視(本命型)は実際には買わないので、ページ上部から外して最下部に「参考・記録のみ」として置く
    kpi_ref = ('<div class="fcard" style="border-color:#dbe2ea"><div style="font-weight:700;color:#5c6b7a;font-size:14px">'
               '&#128203; 参考：的中率重視モデル（本命型・記録のみ／買いません）</div>' + kpi + '</div>')
    # v86: 「いつ買うのか」が最優先の情報なので、候補(=今日の予定)を実弾KPIの直後に置く。
    # v86: 並び順 = 実弾KPI → 今日の予定(買い候補) → 本日のC案/波乱 → 各レースのカード
    #      → 通算 → 記録のみバケット。「いつ買うのか」を最優先で上に出す。
    # v87(2026-09-20 藤田指示): 波乱の目・拡張版(≤20%)を「通算(全期間)の回収率と95%信頼区間」の真上へ。
    #   ≤20%は1日約8件×16,000円で当日の判断が要る枠なのに、通算表とC案の下に埋もれていた。
    #   すぐ下の通算表に ≤10%/≤20% の行を追加したので、当日の買い目と「信じてよい幅」が続けて読める。
    # v127(2026-09-23 藤田指示): 下の枠も I案 → 希少・波乱の目 → 波乱の目・拡張版 → E案 → 残り(F/G/A/C) → 各レース
    # ============ v152(2026-10-01 藤田指示「案1で進めたい 色をもっと変えたい エルメス」→「カラーにして」) ============
    #   画面の並びを「今やること」優先に組み替え、配色をオレンジ×ブラウン×クリームにした。
    #   上から: 今日の実弾合計(オレンジの帯) → ①次に買う・決定待ち → ②結果待ち → ③実弾の案 成績表(1案1行)
    #   → ④詳細(今までの表示を全部そのまま・折りたたみ。開いた状態は60秒ごとの自動更新でも保たれる)。
    #   買い目・判定・精算・台帳には一切触らない(表示だけ)。
    def _dash_short(label):
        t = re.sub(r"<[^>]+>", "", _html_mod.unescape(label or ""))
        t = re.sub(r"^[^A-Za-z0-9぀-ヿ一-鿿]+", "", t).strip()
        nm, _, rest = t.partition("：")
        rest = re.split(r"[（(]", rest)[0].strip()
        return nm.strip()[:14], (rest[:22] + ("…" if len(rest) > 22 else ""))

    def _dash_cum(plan):
        try:
            fn = {"A": lambda: _uv_pairs_all("dec_stable"), "B": lambda: _uv_pairs_all("dec40"),
                  "J": _jplan_pairs_all, "S": _splan_pairs_all, "T": _tplan_pairs_all, "O": _oplan_pairs_all, "P": _pplan_pairs_all, "P3": _pplan3_pairs_all, "P4": _pplan_rec4_pairs_all, "PN": _pplan_nag_pairs_all, "IW": _iwplan_pairs_all, "K": _kplan_pairs_all, "L": _lplan_pairs_all, "M3": _m3plan_pairs_all, "MX": _mxplan_pairs_all, "IB": _ibplan_pairs_all,
                  "E": (lambda: _form_pairs_all(True)),
                  "R10": (lambda: _rare_pairs_all("rare", True)), "R20": (lambda: _rare_pairs_all("rare20", True)),
                  "R10B": (lambda: _rbx_tier_pairs_all("R10B")), "R20B": (lambda: _rbx_tier_pairs_all("R20B"))}.get(plan)
            if not fn:
                return None
            pairs = fn()
            if not pairs:
                return None
            S = sum(x[0] for x in pairs); R = sum(x[1] for x in pairs)
            lo, hi, _se = _roi_ci95(pairs)
            nh = sum(1 for x in pairs if x[1] > 0)
            return {"n": len(pairs), "hits": nh, "roi": (R / S * 100) if S else 0,
                    "lo": (lo if (lo is not None and nh) else None), "hi": (hi if (hi is not None and nh) else None)}
        except Exception:
            return None

    def _dash_cd(ca, done):
        try:
            _hh, _mm = [int(x) for x in str(ca).split(":")[:2]]
            _t = now.replace(hour=_hh, minute=_mm, second=0, microsecond=0)
            return '<span class="cd" data-t="%d" data-done="%s">—</span>' % (int(_t.timestamp() * 1000), done)
        except Exception:
            return ""

    def _dash_mins(ca):
        try:
            _hh, _mm = [int(x) for x in str(ca).split(":")[:2]]
            return (now.replace(hour=_hh, minute=_mm, second=0, microsecond=0) - now).total_seconds() / 60.0
        except Exception:
            return -999.0

    def _dash_chip(nm, col):
        return '<span class="hx-chip" style="background:%s">%s</span>' % (col, nm)

    def _dash_build():
        seen_pl = set(); prow = []
        for d in _dash_rows:
            if d["plan"] in seen_pl:
                continue
            seen_pl.add(d["plan"]); prow.append(d)
        # 今日の合計（精算済みの実弾）
        t_st = sum(fnum(d["s"].get("stake")) for d in prow)
        t_rt = sum(fnum(d["s"].get("ret")) for d in prow)
        t_buy = sum(int(d["s"].get("buy") or 0) for d in prow)
        t_hit = sum(int(d["s"].get("hits") or 0) for d in prow)
        pl_ = t_rt - t_st
        head_ = ('<header class="hx-head"><div class="hx-title"><div class="hx-h1">締切5分前 最終判定</div>'
                 '<div class="hx-sub">%s 更新・30秒ごとに自動更新</div></div>'
                 '<div class="hx-kpis">'
                 '<div><span>今日の実弾 投資</span><b>%s</b></div><div><span>払戻</span><b>%s</b></div>'
                 '<div><span>収支</span><b class="%s">%s</b></div><div><span>回収率</span><b>%s</b></div>'
                 '<div><span>買い／的中</span><b>%d／%d</b></div></div>'
                 '<div class="hx-nav"><a class="hx-btn" href="/final">最新に更新</a>'
                 '<a href="/trifecta">手動で1レース判定</a><a href="/today">今日の高オッズEV</a><a href="/dashboard">成績</a>'
                 '<a href="/power">&#128202; 能力指数グラフ</a></div>'   # v190
                 '</header>') % (now.strftime("%m/%d %H:%M"), f"{int(t_st):,}", f"{int(t_rt):,}",
                                 ("hx-plus" if pl_ > 0 else ("hx-minus" if pl_ < 0 else "")), (("+" if pl_ > 0 else "−") + f"{abs(int(pl_)):,}") if pl_ else "0",
                                 ("%.1f%%" % (t_rt / t_st * 100)) if t_st else "—", t_buy, t_hit)
        # 買ったレース（未精算）をレースごとにまとめる
        races = {}
        for d in prow:
            try:
                pend = _live_pending(d["plan"])
            except Exception:
                pend = []
            nm, _sub = _dash_short(d["label"])
            for ca, r, its in pend:
                k = (str(r.get("jcd")), str(r.get("rno")))
                e = races.setdefault(k, {"ca": ca, "r": r, "lines": []})
                e["lines"].append((nm, d["color"], its))
                e["p_only"] = False   # v211
                e.setdefault("raw", []).extend(_lp_raw.get(k + (d["plan"],)) or [])   # v203
        # 候補（締切4〜6分前に決まる案）
        cands = []; skips = []
        for r, u in uv_today:
            if r.get("status") == "settled" or not u:
                continue
            for key, nm, col, ok in (("jplan", "J案", _J_COLOR, _J_LIVE), ("oplan", ("O案（検証中）" if _O_KENSHO else "O案"), _O_COLOR, _O_LIVE and not _V258_REC), ("kplan", "K案", _K_COLOR, _K_LIVE),
                                     ("lplan", "L案", _L_COLOR, _L_LIVE), ("pplan", _P_FULL, _P_COLOR, _P_EVAL)):   # G案の候補はほぼ全レースに付くので出さない(買いが決まれば①に出る)
                v = u.get(key) or {}
                if key == "pplan" and not _P_LIVE and ok and v.get("status") == "買い" and _dash_mins(r.get("closed_at")) > 0:
                    # v211: P案（検証中）の決定も①に出す（金額には数えない）
                    k_ = (str(r.get("jcd")), str(r.get("rno")))
                    e_ = races.setdefault(k_, {"ca": str(r.get("closed_at") or ""), "r": r, "lines": []})
                    e_["lines"].append((nm, col, [("%s　%d点（検証中・金額に数えない）" % (_p_bx(v.get("boxes")), len(v.get("picks") or [])), None, 0.0)]))
                    e_["p_only"] = e_.get("p_only", True)
                    continue
                if key == "oplan" and _O_KENSHO and ok and v.get("status") == "買い" and _dash_mins(r.get("closed_at")) > 0:
                    # v215: O案（検証中）の決定も①に出す（金額には数えない）
                    k_ = (str(r.get("jcd")), str(r.get("rno")))
                    e_ = races.setdefault(k_, {"ca": str(r.get("closed_at") or ""), "r": r, "lines": []})
                    e_["lines"].append((nm, col, [(p.get("combo"), p.get("odds"), 0.0) for p in (v.get("picks") or [])]))
                    continue
                if ok and v.get("status") == "候補" and _dash_mins(r.get("closed_at")) > 0:
                    src = " / ".join(v.get("src") or []) if key == "lplan" else ""
                    if key == "oplan" and v.get("pre"):   # v211: 判定時のオッズでの見込み
                        src = ("見込み：<b>%s</b>（今の1号艇1着率%.0f%%）%s" % (v.get("pre"), _fnum(v.get("p1_0")) * 100,
                               ("　" + " / ".join(p.get("combo") for p in (v.get("picks0") or []))) if v.get("pre") == "買い" else ""))
                    if key == "pplan" and v.get("boxes0"):
                        src = "見込み：<b>買い</b>　仮の買い目 %s%s" % (_p_bx(v.get("boxes0")), "" if _P_LIVE else "（検証中・金額に数えない）")
                    if key == "pplan" and _P_FAVMIN and v.get("fav0") is not None and _fnum(v.get("fav0")) < _P_FAVMIN:   # v270
                        src = "見込み：<b>見送り</b>（一番人気の3連単が%g倍＝荒れそうにない）" % _fnum(v.get("fav0"))
                    elif key == "pplan" and _p_v276_skip(v):   # v276
                        src = "見込み：<b>%s</b>（%s）" % ("保留・まだ買わない" if (v.get("ex1") is None or v.get("nA") is None) else "見送り", _p_v276_skip(v)[1])
                    cands.append((str(r.get("closed_at") or ""), r, nm, col, src))
                elif (ok and v.get("status") == "見送り" and _dash_mins(r.get("closed_at")) > 0
                      and (key != "kplan" or "混戦（平均" in str(v.get("reason", "")))):
                    # v152: 候補から見送りに決まったものも締切までは①に灰色で残す（理由つき）
                    skips.append((str(r.get("closed_at") or ""), r, nm, col, str(v.get("reason", ""))))
        upc = []; wait = []
        for k, e in races.items():
            (upc if _dash_mins(e["ca"]) > 0 else wait).append(e)
        upc.sort(key=lambda e: e["ca"]); wait.sort(key=lambda e: e["ca"], reverse=True)
        cands.sort(key=lambda x: x[0])

        def _combos(its):
            return " / ".join('<span class="hx-mono">%s</span>%s' % (c, ('<span class="hx-odds">(%s倍)</span>' % o) if o not in (None, "") else "")
                              for c, o, _ in its)
        # v152: 1レース1行（同じレースの買いと候補をまとめる）
        byr = {}
        for e in upc:
            k = (str(e["r"].get("jcd")), str(e["r"].get("rno")))
            byr.setdefault(k, {"ca": e["ca"], "r": e["r"], "buy": [], "cand": [], "skip": []})["buy"] += e["lines"]
        for ca, r, nm, col, src in cands:
            k = (str(r.get("jcd")), str(r.get("rno")))
            byr.setdefault(k, {"ca": ca, "r": r, "buy": [], "cand": [], "skip": []})["cand"].append((nm, col, src))
        for ca, r, nm, col, why in skips:
            k = (str(r.get("jcd")), str(r.get("rno")))
            byr.setdefault(k, {"ca": ca, "r": r, "buy": [], "cand": [], "skip": []}).setdefault("skip", []).append((nm, col, why))
        rows_ = []
        for k, e in byr.items():
            amt = sum(it[2] for _, _, its in e["buy"] for it in its)
            sk = e.get("skip") or []
            chips = ("".join(_dash_chip(nm, col) for nm, col, _ in e["buy"]) + "".join(_dash_chip(nm, col) for nm, col, _ in e["cand"])
                     + "".join(_dash_chip(nm, "#a99886") for nm, col, _ in sk))
            lines = "".join('<div>%s%s</div>' % (('<b class="hx-pl">%s</b> ' % nm) if len(e["buy"]) + len(e["cand"]) > 1 else "", _combos(its))
                            for nm, col, its in e["buy"])
            lines += "".join('<div class="hx-note"><b class="hx-pl">%s</b> 候補%s・締切%g〜%g分前に自動で決定</div>'
                             % (nm, ('（%s）' % src) if src else "", _G_HI, _G_LO) for nm, col, src in e["cand"])   # v211: O・P案は見込みつき
            lines += "".join('<div class="hx-note"><b class="hx-pl">%s</b> <b class="hx-skip">見送りに決定</b>（%s）</div>' % (nm, why) for nm, col, why in sk)
            _ponly = bool(e["buy"]) and all("（検証中）" in nm for nm, _, _ in e["buy"])   # v211 / v215
            st = (('<span class="hx-st-cand">検証中の買い</span>' if _ponly else ('<span class="hx-st-buy">買い</span><b>%s円</b>' % f"{int(amt):,}")) if e["buy"] else
                  ('<span class="hx-st-cand">候補</span>' if e["cand"] else '<span class="hx-skip">見送り</span>'))
            if e["buy"] and e["cand"]:
                st += '<span class="hx-st-cand">＋候補</span>'
            rows_.append((e["ca"], '<div class="hx-row%s%s"><div class="hx-time"><b>%s</b>%s</div>'
                                   '<div class="hx-race">%s %sR</div><div>%s</div><div class="hx-combos">%s</div>'
                                   '<div class="hx-amt">%s</div><div class="hx-ex">%s</div></div>'
                          % (" hx-buy" if (e["buy"] and not _ponly) else "", " hx-skiprow" if not (e["buy"] or e["cand"]) else "", e["ca"], _dash_cd(e["ca"], "締切"), ven(e["r"].get("jcd")), e["r"].get("rno"),
                             chips, lines, st, _ex_line(e["r"]))))
        rows_.sort(key=lambda x: x[0])
        sec1 = ('<section class="hx-sec"><h2>① 次に買う・決定待ち <small>締切が近い順。オレンジ＝買いに決定、白＝候補（締切約6〜2分前にオッズを取り直して自動で決定）、灰色＝見送りに決定（理由つき・締切まで表示）</small></h2>'
                '<div class="hx-list">%s</div></section>'
                % ("".join(x[1] for x in rows_) if rows_ else '<div class="hx-empty">今は次に買うレースも候補もありません。</div>'))
        def _known_tri(r_):
            """v157: 台帳の精算前でも、手元に結果があれば 3連単の着順を返す(openapi・raw版・公式ページの順)。"""
            try:
                j_, n_ = int(r_.get("jcd")), int(r_.get("rno"))
            except (TypeError, ValueError):
                return None
            for d_ in (_rare_data, (_raw_cache.get(hd) or (0, None))[1]):
                try:
                    rc_ = find_race(d_, j_, n_) if d_ else None
                    t_ = _payouts(rc_)[1] if rc_ is not None else None
                    if t_:
                        return t_[0]
                except Exception:
                    pass
            ent_ = _RES_CACHE.get((str(hd), j_, n_))
            try:
                if ent_ and ent_[1]:
                    return (ent_[1].get("trifecta") or [{}])[0].get("combination")
            except Exception:
                pass
            return None

        def _known_race(r_):
            """v203: 結果つきの race（払戻・返還艇）を返す。無ければ None。"""
            try:
                j_, n_ = int(r_.get("jcd")), int(r_.get("rno"))
            except (TypeError, ValueError):
                return None
            for d_ in (_rare_data, (_raw_cache.get(hd) or (0, None))[1]):
                try:
                    rc_ = find_race(d_, j_, n_) if d_ else None
                    if rc_ is not None and _payouts(rc_)[1]:
                        return rc_
                except Exception:
                    pass
            ent_ = _RES_CACHE.get((str(hd), j_, n_))
            try:
                if ent_ and ent_[1] and ent_[1].get("trifecta"):
                    return {"result": {"payouts": ent_[1]}}
            except Exception:
                pass
            return None

        def _verdict(e, w_):
            """v203: 買い目そのもの（券種つき）と払戻・返還で 的中／返還／不的中 を出す。"""
            rc_ = _known_race(e["r"])
            rr_ = _raw_result(rc_, e.get("raw") or []) if (rc_ is not None and e.get("raw")) else None
            if rr_ is None:
                hit_ = any(c == w_ for _, _, its in e["lines"] for c, _, _ in its)
                return '<b style="color:#1c7a38">的中</b>' if hit_ else '不的中'
            ret_, rfd_, hit_ = rr_
            out_ = []
            if hit_:
                out_.append('<b style="color:#1c7a38">的中 %s円</b>' % f"{ret_:,}")
            if rfd_:
                out_.append('<b style="color:#8a6400">返還 %s円</b>（%s号艇が返還）'
                            % (f"{rfd_:,}", "・".join(str(b) for b in sorted(_refunded_boats(rc_)))))
            return "＋".join(out_) if out_ else '不的中'

        def _wres(e):
            w_ = _known_tri(e["r"])
            if not w_:
                st_ = _RES_ERR.get((str(hd), int(e["r"].get("jcd") or 0), int(e["r"].get("rno") or 0)))
                return '<div class="hx-note">結果を確認中%s</div>' % (("（公式ページ：%s %s）" % (st_[1], st_[0])) if st_ else "")
            return ('<div class="hx-note"><b>結果 %s</b> → %s（数十秒で精算に反映）</div>'
                    % (w_, _verdict(e, w_)))

        wc = "".join('<div class="hx-wcard"><div class="hx-wtop"><b>%s %sR</b><span>締切 %s</span></div>%s<div class="hx-wsum">%s円</div>%s</div>'
                     % (ven(e["r"].get("jcd")), e["r"].get("rno"), e["ca"],
                        "".join('<div class="hx-wline">%s %s</div>' % (_dash_chip(nm, col), _combos(its)) for nm, col, its in e["lines"]),
                        f"{int(sum(it[2] for _, _, its in e['lines'] for it in its)):,}", _wres(e))
                     for e in wait)
        wtot = sum(it[2] for e in wait for _, _, its in e["lines"] for it in its)
        # ============ v167(2026-10-06 藤田「F案の通知がきて買い目を見にいったが出てない」) ============
        #   締切直前(約5分前)に決まって通知した買いは、締切→数分で精算されると①②から消え、
        #   下の成績表の数字にしか残らなかった。精算済みでも締切から60分は②の下に「さっき結果が出た実弾」として残す。
        #   表示だけ。判定・買い目・台帳・精算には触らない。
        _RECENT_MIN = 60
        done_r = {}
        for d in prow:
            try:
                pend_ = _live_pending(d["plan"], recent=_RECENT_MIN)
            except Exception:
                pend_ = []
            nm_, _sub_ = _dash_short(d["label"])
            for ca, r, its in pend_:
                k = (str(r.get("jcd")), str(r.get("rno")))
                _de = done_r.setdefault(k, {"ca": ca, "r": r, "lines": []})
                _de["lines"].append((nm_, d["color"], its))
                _de.setdefault("raw", []).extend(_lp_raw.get(k + (d["plan"],)) or [])   # v203
        done_l = sorted(done_r.values(), key=lambda e: e["ca"], reverse=True)

        def _dres(e):
            w_ = _known_tri(e["r"])
            if not w_:
                return '<div class="hx-note">精算済み</div>'
            return '<div class="hx-note"><b>結果 %s</b> → %s</div>' % (w_, _verdict(e, w_))
        dc = "".join('<div class="hx-wcard"><div class="hx-wtop"><b>%s %sR</b><span>締切 %s</span></div>%s<div class="hx-wsum">%s円</div>%s</div>'
                     % (ven(e["r"].get("jcd")), e["r"].get("rno"), e["ca"],
                        "".join('<div class="hx-wline">%s %s</div>' % (_dash_chip(nm, col), _combos(its)) for nm, col, its in e["lines"]),
                        f"{int(sum(it[2] for _, _, its in e['lines'] for it in its)):,}", _dres(e))
                     for e in done_l)
        sec2b = (('<section class="hx-sec"><h2>②\' さっき結果が出た実弾 <small>締切から%d分以内・%d件（精算済み。通知が来たのに①②に無いときはここ）</small></h2>'
                  '<div class="hx-wgrid">%s</div></section>') % (_RECENT_MIN, len(done_l), dc)) if done_l else ""
        sec2 = ('<section class="hx-sec"><h2>② 結果待ち <small>%d件・%s円（買ったが、まだ結果が出ていないレース）</small></h2>'
                '<div class="hx-wgrid">%s</div></section>'
                % (len(wait), f"{int(wtot):,}", wc or '<div class="hx-empty">結果待ちのレースはありません。</div>'))
        trs = ""
        # v199b: 成績表だけ、波乱BOX(RB2/RB4)の2行を「希少・波乱の目」「波乱の目・拡張版」の2行に置き換える(お金の合計は同じ)
        trow = []
        for d in prow:
            if d["plan"] in ("RB2", "RB4"):
                if not any(x["plan"] == "R10B" for x in trow):
                    trow.append({"label": "希少・波乱の目：BOX 2連単＋3連単（1号艇モーター≤10%）", "s": _rbx_tier_today_stats("R10B"),
                                 "color": "#b8860b", "plan": "R10B"})
                    trow.append({"label": "波乱の目・拡張版：BOX 2連単＋3連単（1号艇モーター≤20%）", "s": _rbx_tier_today_stats("R20B"),
                                 "color": "#8a6d1f", "plan": "R20B"})
                continue
            trow.append(d)
        if _P_EVAL:   # v207: P案（検証中）は④の表にだけ載せる（今日の実弾合計・①②には入れない）
            if not _P_LIVE: trow.append({"label": (("P案3BOX（大荒れ狙い・検証中）：5艇以上崩れ×展示1号艇1〜3位×{1・2・4}{1・4・6}{3・4・5番手}・20倍未満切り（金額は数えない）" if _P_V236
                                   else "P案3BOX版（検証中）：5艇以上崩れ×{1・2・4}{1・4・6}{3・4・5番手}・20倍未満切り（金額は数えない）") if _P_V224
                                   else "P案（検証中）：5艇以上崩れ×{1・2・4番手}BOX・20倍未満切り（金額は数えない）"), "s": _pplan_stats(), "color": _P_COLOR, "plan": "P"})
            if _P_BOX3_ON:   # v219
                trow.append({"label": "P案3BOX版（記録のみ）：{1・2・4}{1・4・6}{3・4・5番手}・20倍未満切り", "s": _pplan3_stats(), "color": _P_COLOR, "plan": "P3"})
            if _P_V236 and not _V258_REC:   # v236: 記録だけの2本（v258: ④から外す）
                trow.append({"label": "P案3BOX 展示1号艇4位以下（記録のみ）：同じ3BOX・20倍未満切り", "s": _psub_stats("rec4"), "color": "#8a97a5", "plan": "P4"})
                trow.append({"label": "P案2頭流し×1号艇B級（記録のみ）：3着内順1・2番手→1〜4番手→1〜4番手・20倍未満切り", "s": _psub_stats("nag"), "color": _PN_COLOR, "plan": "PN"})
        if _O_LIVE and _O_KENSHO and not _V258_REC:   # v215: O案（検証中）も④の表にだけ（v258: 外す）
            trow.append({"label": ("O案（検証中）：荒れやすい崩れレース×3連単BOX上位5個×200〜500倍（金額は数えない）" if _O_V253 else "O案（検証中）：進入崩れ×1号艇頭9点（金額は数えない）"), "s": _oplan_stats(), "color": _O_COLOR, "plan": "O"})
        if _A_IN_TABLE and not _A_LIVE and not any(x["plan"] == "A" for x in trow):   # v222（v228: ④の表から外す）: A案（記録のみ）も④の表にだけ（お金には数えない）
            trow.append({"label": "A案（記録のみ）：安定型 keyp≥10%・もし買っていたら（金額は数えない）", "s": uv_stable_rec, "color": "#5c6b7a", "plan": "A"})
        if _IW_EVAL and not _IW_LIVE and not _V258_REC:   # v208: I案2着広げ（検証中）も④の表にだけ（v251: 実弾なら実弾行から出る）
            trow.append({"label": "I案2着広げ（検証中）：頭固定×2・3着BOX 6点（金額は数えない）", "s": _iwplan_stats(), "color": _IW_COLOR, "plan": "IW"})
        for d in trow:
            s_ = d["s"]; nm, sub = _dash_short(d["label"]); cu = _dash_cum(d["plan"])
            if cu:
                pos = lambda v: max(0.0, min(100.0, v / 2.0))
                band = ""
                if cu["lo"] is not None and cu["hi"] is not None:
                    band = '<i class="hx-band" style="left:%.1f%%;width:%.1f%%"></i>' % (pos(cu["lo"]), max(0.0, pos(cu["hi"]) - pos(cu["lo"])))
                ccol = "#3f6b1f" if cu["roi"] >= 100 else "#b0321e"
                cum_html = ('<div class="hx-bar">%s<i class="hx-100"></i><i class="hx-dot" style="left:%.1f%%;background:%s"></i></div>'
                            '<b style="color:%s">%.1f%%</b><span class="hx-n">%dR・%d本</span>'
                            % (band, pos(cu["roi"]), ccol, ccol, cu["roi"], cu["n"], cu["hits"]))
            else:
                cum_html = '<span class="hx-n">通算の表に無い案</span>'
            if _P_V265 and d.get("plan") == "P":   # v265: P案は直近30日も出す
                try:
                    _s30 = (dt.datetime.now(dt.timezone(dt.timedelta(hours=9))) - dt.timedelta(days=30)).strftime("%Y%m%d")
                    _p30 = _pplan_pairs_all(_s30)
                    if _p30:
                        _S = sum(x[0] for x in _p30); _R = sum(x[1] for x in _p30)
                        cum_html += '<br><span class="hx-n">直近30日 %dR・%d本・<b>%.1f%%</b>（%s）</span>' % (
                            len(_p30), sum(1 for x in _p30 if x[1] > 0), (_R / _S * 100) if _S else 0,
                            ("BOX18点で数え直し・v271からは24点" if _P_V271 else "BOX18点で数え直し"))
                    if _P_V276:   # v276: 絞った後だけの実績（30Rで見直し）
                        _p276 = _pplan_pairs_all(only276=True)
                        _S = sum(x[0] for x in _p276); _R = sum(x[1] for x in _p276)
                        cum_html += '<br><span class="hx-n">A級%d人以上にしてから %dR・%d本・<b>%s</b>（30Rで見直し）</span>' % (
                            _P_A_MIN, len(_p276), sum(1 for x in _p276 if x[1] > 0), ("%.1f%%" % (_R / _S * 100)) if _S else "—")
                except Exception as _e:
                    print("[P案 30日]", _e, flush=True)
            if _S_V283 and d.get("plan") == "S":   # v283: 変更後だけの実績（50Rで見直し）
                try:
                    _s283 = _splan_pairs_all(only283=True)
                    _S0 = sum(x[0] for x in _s283); _R0 = sum(x[1] for x in _s283)
                    cum_html += '<br><span class="hx-n">1〜%dRだけにしてから %dR・%d本・<b>%s</b>（50Rで見直し）</span>' % (
                        _S_R_MAX, len(_s283), sum(1 for x in _s283 if x[1] > 0), ("%.1f%%" % (_R0 / _S0 * 100)) if _S0 else "—")
                except Exception as _e:
                    print("[S案 v283]", _e, flush=True)
            trs += ('<tr><td><span class="hx-sq" style="background:%s"></span><b>%s</b> <span class="hx-n">%s</span></td>'
                    '<td>%dR</td><td>%d</td><td>%s</td><td>%s</td><td><b>%s</b></td><td class="hx-cum">%s</td></tr>'
                    % (d["color"], nm, sub, int(s_.get("buy") or 0), int(s_.get("hits") or 0),
                       f"{int(fnum(s_.get('stake'))):,}", f"{int(fnum(s_.get('ret'))):,}",
                       ("%.1f%%" % s_["roi"]) if fnum(s_.get("stake")) else "—", cum_html))
        sec3 = ('<section class="hx-sec"><h2>④ 実弾の案 成績表 <small>今日の数字は精算済みの分。右端＝通算の回収率（帯＝95%%の幅、縦線＝100%%）</small></h2>'
                '<div class="hx-tablewrap"><table class="hx-table"><tr><th>案</th><th>今日 買い</th><th>的中</th><th>投資</th><th>払戻</th><th>今日 回収率</th><th>通算 回収率</th></tr>%s</table></div></section>' % trs)
        try:
            secP = _dash_plan_today()
        except Exception as _pe:
            print("[dash plan]", _pe, flush=True)
            secP = ""
        return head_, sec1 + sec2 + sec2b + secP + sec3

    def _dash_plan_today():
        """v152: 朝からわかる今日の予定（波乱の目・拡張版＝1号艇モーター≤20%）。展示で買い/見送りが決まる。"""
        cs = _rare_cands.get("rare20") or []
        r10 = {(c["jcd"], c["rno"]) for c in (_rare_cands.get("rare") or [])}
        up = [c for c in cs if not c["done"]]
        ndone = len(cs) - len(up)
        trs = ""
        for c in up:
            rr = c["rr"]
            if not rr.get("ab"):
                try:
                    rr["ab"] = _box_ab(c["rc"])
                except Exception:
                    pass
            z = _box_zone(rr)
            try:
                exr = _ex_rank1(c["rc"])
                # v157: openapi に展示がまだ無ければ公式の直前情報を読む(60秒キャッシュ)
                if exr is None and c.get("closed") is not None and (c["closed"] - now).total_seconds() / 60.0 <= _BI_WINDOW:
                    exr = _ex_rank1(c["rc"], fetch_beforeinfo(hd, c["jcd"], c["rno"]))
            except Exception:
                exr = None
            _late = _box_late(hd, c["rno"])   # v199
            if z == "A" and _late:
                what = '<span class="hx-z">&#128081; A級勝負（10R以降）</span><div class="hx-note">記録のみ（10R以降は買わない・v199）</div>'
            elif z == "A":
                what = '<span class="hx-z hx-zA">&#128081; A級勝負</span><div class="hx-note">展示で1号艇%s なら 2連単BOX＋3連単BOX（%s）</div>' % (("4位以下（3位は記録のみ・v230）" if _BOX_EX4_GATE else "3位以下"), (("3連単は50倍以上だけ・平均約20,000円・v225" if _RBOX_V225 else "安い目を外して平均約22,000円・v209") if _RBOX_CUT_DROP else "全部買う30,000円・v224") + ("／4艇で決まる確率50%未満は買わない・v210" if _RBOX_P4 else ""))
            elif z == "N":
                what = ('<span class="hx-z hx-zN">A・Bなし</span><div class="hx-note">展示で1号艇3位以下なら J案（1号艇頭の%g倍未満を締切約5分前に）</div>' % _J_ODDS_MAX) if _J_LIVE else '<span class="hx-z">A・Bなし</span><div class="hx-note">記録のみ</div>'
            elif z == "B":
                what = '<span class="hx-z">AかB（1号艇B級）</span><div class="hx-note">記録のみ（買わない）</div>'
            else:
                what = '<span class="hx-z">判定前</span>'
            if exr is None:
                exs = '<span class="hx-wait">展示待ち</span><div class="hx-note">締切30〜40分前ごろ判明</div>'
            elif exr["rank"] <= _RARE_EX_SKIP_RANK:
                exs = '<span class="hx-skip">見送り</span><div class="hx-note">展示で1号艇%d位</div>' % exr["rank"]
            else:
                ok = (z == "A" and not _late) or (z == "N" and _J_LIVE)
                exs = (('<span class="hx-go">買い</span>' if ok else '<span class="hx-skip">記録のみ</span>')
                       + '<div class="hx-note">展示で1号艇%d位</div>' % exr["rank"])
            trs += ('<tr%s><td><b>%s</b> %s</td><td><b>%s %dR</b>%s</td><td>%.1f%%</td><td>%s</td><td>%s</td></tr>'
                    % (' class="hx-trA"' if (z == "A" and not _late) else "", c["closed"].strftime("%H:%M") if c["closed"] else "-",
                       _dash_cd(c["closed"].strftime("%H:%M"), "締切") if c["closed"] else "",
                       ven(c["jcd"]), c["rno"], ' <span class="hx-r10">≤10%</span>' if (c["jcd"], c["rno"]) in r10 else "",
                       fnum(rr.get("mot1")), what, exs))
        nA = sum(1 for c in up if _box_zone(c["rr"]) == "A" and not _box_late(hd, c["rno"]))   # v199
        body_ = ('<div class="hx-tablewrap"><table class="hx-table hx-plan"><tr><th>締切</th><th>レース</th><th>1号艇モーター</th><th>買うとしたら</th><th>展示の結果</th></tr>%s</table></div>' % trs
                 if trs else '<div class="hx-empty">これから締切のレースに、波乱の目（1号艇モーター≤20%%）の該当はありません。%s</div>' % ("（今日の該当%d件は終了）" % ndone if ndone else ""))
        return ('<section class="hx-sec"><h2>③ 今日の予定（朝からわかる候補） <small>波乱の目・拡張版の該当%d件（うち&#128081;A級勝負%d件）・終了%d件。'
                '買うかどうかは展示タイム（締切30〜40分前ごろ）で決まる。I案・E案・K案・L案などは展示やオッズが出てからなので、決まると①に出る</small></h2>%s</section>'
                % (len(up), nA, ndone, body_ + cand_block.get("MC", "")))   # v205

    def _fold(key, title, sub, inner):
        return ('<details class="hx-fold" data-k="%s"><summary><b>%s</b><span>%s</span></summary><div class="hx-foldin">%s</div></details>'
                % (key, title, sub, inner))
    try:
        _dh, _dbody = _dash_build()
    except Exception as _de:
        print("[dash]", _de, flush=True)
        _dh, _dbody = "", '<div class="hx-empty">上部の一覧を作れませんでした（下の詳細は通常どおり）。</div>'
    _folds = ('<section class="hx-sec"><h2>⑤ 詳細 <small>今までの表示はすべてここに入っています。押すと開きます</small></h2>'
              + _fold("races", "全レースのカード", "判定・展示タイム・各案の理由", body)
              + _fold("rare", "波乱の目の詳しい表", "各艇の級・勝率・2連率・展示・進入、A・B の目印、買い目", rare10_block + rare_block)
              + _fold("plans", "本日の各案の一覧", "I案・E案・F案・G案・A案・C案・M案", cand_block["I"] + cand_block["E"]
                      + cand_block["F"] + cand_block["G"] + cand_block["A"] + midev_today + cand_block.get("M", ""))
              + _fold("live", "実際に買う枠の詳しい当日成績と説明", "案ごとの箱・結果待ちの一覧・注意書き", uv_live)
              + _fold("cum", "通算（全期間）と95%信頼区間", "全バケットの表・C案の通算", cum_block + midev_block)
              + _fold("shadow", "記録のみのバケット", "買わない検証用・的中率重視モデル", uv_shadow + kpi_ref)
              + '</section>')
    return HTMLResponse(head.replace('<body>', '<body class="hx">', 1).replace(
                            '<h1>&#128337; 締切5分前 自動判定（A案・B案・C案）</h1>', '', 1)
                        + _dh + '<main class="hx-main">' + _NOTIFY_BAR + _dbody + _folds + note + '</main>'
                        + _HX_FOLD_SCRIPT + _CD_SCRIPT + _NOTIFY_SCRIPT + "</body></html>")


# ================= 常時稼働スケジューラ（Render Starter=常時ON）=================
# 締切約5〜10分前に自動で3連単を最終判定→固定保存し、確定レースを自動精算する。
# GitHubの不安定な定時実行に頼らず、常時稼働のRender内で回す。台帳は永続ディスクへ保存。

# ==================== v136(2026-09-26): /final を「作り置き」で即返す ====================
# 背景: /final は台帳全体(約4,300行)の uv_json を十数回読み直すため、Render上で1回の生成に約39秒。
#   さらに60秒ごとの自動更新でそのたびに39秒待ち → iPhone(Safari)で「開くまでに止まる／開けない」。
# 対策: 生成済みHTMLを保持して即返す。古くなっていたら裏で作り直す(見ている人がいる時だけ)。
#   買い目・判定ロジックは一切変更なし。表示の作り方だけ。
import threading as _thr_final
_FINAL_CACHE = {"body": None, "ts": 0.0}


# ==== v183(2026-10-15 藤田「最終確定した時に最終オッズも表記して」) ====
#   確定したレースのカードに、買い目ごとの最終オッズを「判定時のオッズ」の下に出す。
#   最終オッズ = 締切後(1〜8分後)に記録しているオッズ板(v125 oddsts の slot "final")。取れていなければ締切直前の板。
#   当たり目は払戻金から割り戻した確定オッズ（払戻÷100）を優先する（3連単・2連単・単勝）。
_FO_STATE = {"path": None, "pos": 0, "by": {}}
_FO_LOCK = _thr_final.Lock()


def _fo_load(hd):
    """oddsts_{hd}.jsonl を前回の続きから読み、レースごとに最も締切後に近い板を残す。"""
    path = _SNAP_PATH.format(hd=hd)
    with _FO_LOCK:
        st = _FO_STATE
        if st["path"] != path:
            st.update(path=path, pos=0, by={})
        if not os.path.exists(path):
            return st["by"]
        try:
            with open(path, "rb") as f:
                f.seek(st["pos"])
                chunk = f.read()
        except Exception:
            return st["by"]
        end = chunk.rfind(b"\n")
        if end < 0:
            return st["by"]
        st["pos"] += end + 1
        # v184: 全行は解析せず、締切後・締切1〜3分前の行だけ json にする（メモリ）
        lines = [ln for ln in chunk[:end].split(b"\n")
                 if b'"slot":"final"' in ln or b'"slot":"1"' in ln or b'"slot":"2"' in ln or b'"slot":"3"' in ln]
        del chunk
        for ln in lines:
            try:
                j = json.loads(ln)
            except Exception:
                continue
            k = (int(j.get("jcd") or 0), int(j.get("rno") or 0))
            rank = 1000.0 if str(j.get("slot")) == "final" else -float(j.get("mins") or 99)
            cur = st["by"].get(k)
            if cur is None or rank >= cur[0]:
                st["by"][k] = (rank, {"slot": str(j.get("slot")), "tri": j.get("tri") or {},
                                      "ex": j.get("ex") or {}, "win": j.get("win") or {}})
        return st["by"]


def _final_odds(hd, jcd, rno):
    """{"slot", "tri": {組: 倍}, "ex": {...}, "win": {...}, "pay": {"tri": (組, 倍), "ex": ..., "win": ...}}。無ければ {}。"""
    out = {}
    try:
        ent = _fo_load(str(hd)).get((int(jcd), int(rno)))
        if ent:
            out = dict(ent[1])
    except Exception as e:
        print("[final-odds]", e, flush=True)
    pay = {}
    try:
        rc = find_race(fetch_openapi(str(hd)), int(jcd), int(rno))
        pays = ((rc or {}).get("result") or {}).get("payouts") or {}
        for nm, kk in (("trifecta", "tri"), ("exacta", "ex"), ("win", "win")):
            x = (pays.get(nm) or [None])[0]
            if x and x.get("combination") and x.get("amount"):
                pay[kk] = (str(x["combination"]), float(x["amount"]) / 100.0)
    except Exception:
        pass
    if pay:
        out["pay"] = pay
    return out


def _fo_val(fo, kind, combo):
    """最終オッズ(倍)。当たり目は払戻からの確定値。"""
    p = (fo.get("pay") or {}).get(kind)
    if p and p[0] == combo:
        return p[1], True
    v = (fo.get(kind) or {}).get(combo)
    try:
        v = float(v)
        return (v, False) if v > 0 else (None, False)
    except (TypeError, ValueError):
        return None, False


def _fo_annotate(h, fo):
    """カードの表の各買い目の「オッズ」欄に 最終オッズ を書き足す。"""
    if not fo:
        return h

    def _sub(m):
        combo = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        kind = None
        if re.fullmatch(r"[1-6]-[1-6]-[1-6]", combo):
            kind = "tri"
        elif re.fullmatch(r"[1-6]-[1-6]", combo):
            kind = "ex"
        else:
            mw = re.fullmatch(r"単勝\s*([1-6])号艇", combo)
            if mw:
                kind, combo = "win", mw.group(1)
        if not kind:
            return m.group(0)
        v, sure = _fo_val(fo, kind, combo)
        if v is None:
            return m.group(0)
        tag = ('<br><span style="font-size:11px;font-weight:700;color:%s;white-space:nowrap">最終 %s倍</span>'
               % ("#1c7a38" if sure else "#2c3742", "%g" % round(v, 1)))
        return m.group(1) + m.group(3) + tag + m.group(4)
    return re.sub(r'(<td class="combo">(.*?)</td><td>)(.*?)(</td>)', _sub, h)


def _fo_line(fo, win):
    """結果の下に出す「最終オッズ」の1行。"""
    if not fo:
        return ""
    seg = []
    for kind, lab, combo in (("tri", "3連単", win), ("ex", "2連単", "-".join(str(win).split("-")[:2])),
                             ("win", "単勝", str(win).split("-")[0])):
        v, _ = _fo_val(fo, kind, combo)
        if v is not None:
            seg.append('%s <b>%s</b> %s倍' % (lab, combo, "%g" % round(v, 1)))
    if not seg:
        return ""
    src = ("締切後の板" if fo.get("slot") == "final" else
           ("締切%s分前の板" % fo.get("slot") if fo.get("slot") else "払戻から算出"))
    return ('<div style="margin-top:3px;font-size:12px;color:#2c3742">&#128202; 最終オッズ（確定）　%s'
            '<span class="tsub">　※当たり目は払戻から算出・買い目の最終オッズは表の各行（%s）</span></div>'
            % (" ／ ".join(seg), src))

def _fo_short(fo, win):
    """v187: 表の結果欄に出す最終オッズ（3連単・2連単・単勝の当たり目）。"""
    if not fo or not win:
        return ""
    seg = []
    for kind, lab, combo in (("tri", "3連単", win), ("ex", "2連単", "-".join(str(win).split("-")[:2])),
                             ("win", "単勝", str(win).split("-")[0])):
        v, _ = _fo_val(fo, kind, combo)
        if v is not None:
            seg.append('%s %s <b>%s倍</b>' % (lab, combo, "%g" % round(v, 1)))
    if not seg:
        return ""
    return ('<br><span style="font-size:11px;color:#2c3742;white-space:nowrap">&#128202; 最終 %s</span>'
            % "<br>".join(seg))

_FINAL_LOCK = _thr_final.Lock()
_FINAL_MAX_AGE = 50   # 秒。これより古ければ裏で作り直す


_FINAL_DIRTY = {"v": False}


def _final_rebuild(wait=False, mark=False):
    if not _FINAL_LOCK.acquire(blocking=wait):
        # v157: 作り直し中に精算が入ったら(mark=True)、今の作り直しが終わった直後にもう1回作り直す(取りこぼし防止)
        if mark:
            _FINAL_DIRTY["v"] = True
        return
    again = False
    try:
        _FINAL_DIRTY["v"] = False
        resp = _final_page_build()
        body = resp.body if hasattr(resp, "body") else str(resp).encode("utf-8")
        _FINAL_CACHE["body"] = body
        _FINAL_CACHE["ts"] = time.time()
        _pm_disk_save()   # v213
        try:   # v213: 最後の画面もディスクへ（入れ替え直後にすぐ出すため）
            if _PM_DISK_ON:
                with open(os.path.join(_TRI_DIR, "final_last_v213.html") + ".tmp", "wb") as _f:
                    _f.write(body)
                os.replace(os.path.join(_TRI_DIR, "final_last_v213.html") + ".tmp", os.path.join(_TRI_DIR, "final_last_v213.html"))
        except Exception as _e:
            print("[v213] 画面の保存失敗: %r" % (_e,), flush=True)
    except Exception as e:
        print("[final-cache] 生成失敗: %r" % (e,), flush=True)
    finally:
        resp = None
        _mem_trim()   # v184
        again = _FINAL_DIRTY["v"]
        _FINAL_LOCK.release()
    if again:
        _final_rebuild_bg()


def _final_rebuild_bg(mark=False):
    _thr_final.Thread(target=_final_rebuild, kwargs={"mark": mark}, daemon=True).start()


@app.get("/final", response_class=HTMLResponse)
def final_page(fresh: int = 0):
    if _FINAL_CACHE["body"] is None and not fresh and _PM_DISK_ON:
        # v213: 入れ替え直後で作り置きが無いときは、ディスクに残した前回の画面（30分以内）をすぐ出し、裏で作り直す
        try:
            _lp = os.path.join(_TRI_DIR, "final_last_v213.html")
            if time.time() - os.path.getmtime(_lp) < 1800:
                with open(_lp, "rb") as _f:
                    _old = _f.read()
                _final_rebuild_bg()
                _n = ('<div style="font-size:13px;font-weight:700;color:#8a4b00;background:#fff4cc;padding:6px 10px">'
                      '&#9203; アプリを入れ替えた直後のため、前回の画面を表示中です（新しい版で作り直し中・30秒ごとに自動で入れ替わります）</div>').encode("utf-8")
                _old = _old.replace(b"<body>", b"<body>" + _n, 1)
                _old = _old.replace(b"</body>", _CD_JS.encode("utf-8") + b"</body>", 1)
                _old = _old.replace(b"</body>", _NAV_JS.encode("utf-8") + b"</body>", 1)
                return HTMLResponse(_old)
        except Exception:
            pass
    if _FINAL_CACHE["body"] is None or fresh:
        _final_rebuild(wait=True)          # 初回・?fresh=1 のときだけその場で作る
    elif time.time() - _FINAL_CACHE["ts"] > _FINAL_MAX_AGE:
        _final_rebuild_bg()                # 今は手元の版を即返し、次の更新で新しい版になる
    body = _FINAL_CACHE["body"]
    if body is None:
        return HTMLResponse("<p>生成中です。数十秒後に再読み込みしてください。</p>", status_code=503)
    age = int(time.time() - _FINAL_CACHE["ts"])
    gen = dt.datetime.fromtimestamp(_FINAL_CACHE["ts"], dt.timezone(dt.timedelta(hours=9))).strftime("%H:%M:%S")
    note = ('<div style="font-size:11px;color:#888;padding:2px 6px">表示データ生成 %s（%d秒前）'
            '・最新にするなら <a href="/final?fresh=1">今すぐ作り直す</a>（約40秒）</div>' % (gen, age)).encode("utf-8")
    body = body.replace(b"<body>", b"<body>" + note, 1)
    body = body.replace(b"</body>", _CD_JS.encode("utf-8") + b"</body>", 1)   # v193: 締切までの時間
    body = body.replace(b"</body>", _NAV_JS.encode("utf-8") + b"</body>", 1)   # v198: 全レースのカードの移動
    return HTMLResponse(body)


# v193(2026-10-23 藤田「全レースに締め切り時間までの時間をつけて」):
#   /final は作り置きのHTMLを返すので、サーバーで「あと何分」を書くとすぐ古くなる。
#   ブラウザ側で「締切HH:MM」の文字と、見出しが「締切」の列の HH:MM を全部探し、横に「あとN分」を付けて30秒ごとに更新する。
#   色: 10分超=緑／5〜10分=オレンジ／5分未満=赤太字／過ぎたら「締切済」(灰)。時刻は日本時間で計算(端末の時計を使用)。
#   v194(藤田「ストップウォッチの感じでタイマーとして出して」): ⏱ MM:SS(1時間以上は H:MM:SS)を1秒ごとに減らす。5分未満は赤で点滅。
#   表示だけ。判定・買い目・台帳・精算・通知は変えない。
_CD_JS = r"""<style>.cdx{display:inline-block;font:700 12px/1.5 ui-monospace,"SF Mono",Menlo,Consolas,monospace;font-variant-numeric:tabular-nums;letter-spacing:.5px;margin-left:5px;white-space:nowrap;padding:0 6px;border-radius:4px;vertical-align:middle}
.cdx.g{color:#fff;background:#1c7a38}.cdx.o{color:#fff;background:#e8820c}.cdx.r{color:#fff;background:#d9363e;animation:cdxb 1s steps(2) infinite}.cdx.x{color:#8a97a5;background:#eef1f4;font-weight:400}
@keyframes cdxb{50%{opacity:.55}}</style>
<script>(function(){
function jstNow(){var d=new Date();return new Date(d.getTime()+d.getTimezoneOffset()*60000+9*3600000);}
function mins(hm){var n=jstNow(),p=hm.split(':'),t=new Date(n.getFullYear(),n.getMonth(),n.getDate(),+p[0],+p[1],0);return (t-n)/60000;}
function p2(x){return ('0'+x).slice(-2);}
function txt(m){if(m<=0)return['締切済','x'];var t=Math.floor(m*60),h=Math.floor(t/3600),mi=Math.floor(t%3600/60),se=t%60;
 var s='\u23F1 '+(h?h+':'+p2(mi):p2(mi))+':'+p2(se);
 return [s,m>10?'g':(m>5?'o':'r')];}
function mk(hm){var e=document.createElement('span');e.className='cdx';e.dataset.t=hm;return e;}
function scan(){
 var re=/締切\s*(\d{1,2}:\d{2})/g,w=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT,null),ns=[],n;
 while(n=w.nextNode()){var p=n.parentNode;if(!p||/^(SCRIPT|STYLE|TITLE)$/.test(p.nodeName)||p.closest('.cdx'))continue;re.lastIndex=0;if(re.test(n.nodeValue))ns.push(n);}
 ns.forEach(function(n){var v=n.nodeValue,f=document.createDocumentFragment(),last=0,m;re.lastIndex=0;
  while(m=re.exec(v)){var end=m.index+m[0].length;f.appendChild(document.createTextNode(v.slice(last,end)));f.appendChild(mk(m[1]));last=end;}
  f.appendChild(document.createTextNode(v.slice(last)));n.parentNode.replaceChild(f,n);});
 document.querySelectorAll('table').forEach(function(tb){var hr=tb.rows[0];if(!hr)return;var ci=-1;
  for(var i=0;i<hr.cells.length;i++){if(hr.cells[i].tagName=='TH'&&hr.cells[i].textContent.trim()=='締切'){ci=i;break;}}
  if(ci<0)return;
  for(var r=1;r<tb.rows.length;r++){var c=tb.rows[r].cells[ci];if(!c||c.querySelector('.cdx'))continue;
   var mm=c.textContent.trim().match(/^(\d{1,2}:\d{2})/);if(mm){c.appendChild(document.createElement('br'));c.appendChild(mk(mm[1]));}}});
}
function tick(){document.querySelectorAll('.cdx').forEach(function(e){var r=txt(mins(e.dataset.t));e.textContent=r[0];e.className='cdx '+r[1];});}
scan();tick();setInterval(tick,1000);
})();</script>"""


# v198(2026-10-27 藤田「全レースのカードで今のレースを見るのに、下にずっとスクロールしないといけない」):
#   表示だけの変更(判定・買い目・台帳・精算・通知は変えない)。ブラウザ側で:
#   ・全レースのカードの先頭に操作バー: 「▶ 次のレースへ」／「終わったレースを隠す⇄表示」／場の絞り込み
#   ・終わったレース(締切から15分以上たったもの)は、最初から隠す(ボタンで表示に戻せる・この端末に記憶)
#   ・右下に「▶ 次のレース」ボタン(押すと全レースのカードを開いて、これから締切の一番近いレースへ飛ぶ)
_NAV_JS = r"""<style>
.nvbar{position:sticky;top:0;z-index:5;display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:8px 6px;margin:0 -6px 4px;background:#fffdf9;border-bottom:1px solid #e8dccb}
.nvbar button,.nvbar select{font:700 13px/1 -apple-system,"Hiragino Sans",sans-serif;padding:8px 12px;border-radius:8px;border:1px solid #c4500f;background:#fff;color:#c4500f;cursor:pointer}
.nvbar button.pri{background:#c4500f;color:#fff}.nvbar .nvn{font-size:12px;color:#7a6352}
.nvfab{position:fixed;right:14px;bottom:18px;z-index:50;font:700 14px/1 -apple-system,"Hiragino Sans",sans-serif;padding:13px 16px;border-radius:24px;border:0;background:#c4500f;color:#fff;box-shadow:0 3px 10px rgba(0,0,0,.25);cursor:pointer}
.fcard.nvhide{display:none}.fcard.nvnext{outline:3px solid #c4500f;outline-offset:2px}
</style>
<script>(function(){
var fold=document.querySelector('details.hx-fold[data-k="races"]');if(!fold)return;
var box=fold.querySelector('.hx-foldin');if(!box)return;
var K='nvhideDone',KV='nvVenue';
function get(k,d){try{var v=localStorage.getItem(k);return v===null?d:v}catch(e){return d}}
function set(k,v){try{localStorage.setItem(k,v)}catch(e){}}
function jst(){var d=new Date();return new Date(d.getTime()+d.getTimezoneOffset()*60000+9*3600000);}
function minsTo(hm){var n=jst(),p=hm.split(':');return (new Date(n.getFullYear(),n.getMonth(),n.getDate(),+p[0],+p[1],0)-n)/60000;}
var cards=[].slice.call(box.querySelectorAll('.fcard')).filter(function(c){return c.querySelector('.fhead');}).map(function(c){
 var t=c.querySelector('.fhead').textContent,m=t.match(/締切\s*(\d{1,2}:\d{2})/),v=(c.querySelector('.fhead .ct')||{}).textContent||'';
 return {el:c,hm:m?m[1]:null,venue:v.replace(/\s*\d+R\s*$/,'').trim()};});
if(!cards.length)return;
var bar=document.createElement('div');bar.className='nvbar';
var bNext=document.createElement('button');bNext.className='pri';bNext.textContent='▶ 次のレースへ';
var bDone=document.createElement('button');
var sel=document.createElement('select');
var venues=[];cards.forEach(function(c){if(c.venue&&venues.indexOf(c.venue)<0)venues.push(c.venue);});
sel.innerHTML='<option value="">全部の場</option>'+venues.map(function(v){return '<option>'+v+'</option>'}).join('');
var info=document.createElement('span');info.className='nvn';
bar.appendChild(bNext);bar.appendChild(bDone);bar.appendChild(sel);bar.appendChild(info);
box.insertBefore(bar,box.firstChild);
var fab=document.createElement('button');fab.className='nvfab';fab.textContent='▶ 次のレース';document.body.appendChild(fab);
sel.value=get(KV,'');if(sel.value!==get(KV,''))sel.value='';
function isDone(c){return c.hm&&minsTo(c.hm)<=-15;}
function apply(){
 var hide=get(K,'1')==='1',vf=sel.value,nd=0,shown=0;
 cards.forEach(function(c){var d=isDone(c);if(d)nd++;
  var h=(hide&&d)||(vf&&c.venue!==vf);c.el.classList.toggle('nvhide',!!h);if(!h)shown++;});
 bDone.textContent=hide?('終わったレース（'+nd+'件）を表示'):'終わったレースを隠す';
 info.textContent='表示 '+shown+'件';
}
function next(){
 var best=null,bm=1e9;
 cards.forEach(function(c){if(!c.hm||c.el.classList.contains('nvhide'))return;var m=minsTo(c.hm);if(m>=-1&&m<bm){bm=m;best=c;}});
 if(!best){cards.forEach(function(c){if(!c.el.classList.contains('nvhide'))best=c;});}
 return best;
}
function go(){
 if(!fold.open)fold.open=true;
 var c=next();if(!c)return;
 cards.forEach(function(x){x.el.classList.remove('nvnext');});c.el.classList.add('nvnext');
 var y=c.el.getBoundingClientRect().top+window.pageYOffset-bar.offsetHeight-8;window.scrollTo({top:y,behavior:'smooth'});
}
bNext.onclick=go;fab.onclick=go;
bDone.onclick=function(){set(K,get(K,'1')==='1'?'0':'1');apply();};
sel.onchange=function(){set(KV,sel.value);apply();};
apply();setInterval(apply,60000);
})();
/* v280: 自動更新の後も、見ていた場所に戻す（90秒以内に開き直したときだけ） */
(function(){
var K='hxpos';
function cards(){return [].slice.call(document.querySelectorAll('.fcard')).filter(function(c){return c.offsetParent!==null&&c.querySelector('.fhead .ct');});}
function nm(c){return (c.querySelector('.fhead .ct').firstChild||{}).textContent||'';}
function save(){try{
 var o={t:Date.now(),y:window.pageYOffset},cs=cards();
 for(var i=0;i<cs.length;i++){var r=cs[i].getBoundingClientRect();if(r.bottom>80&&r.top<window.innerHeight){o.n=nm(cs[i]).trim();o.d=r.top;break;}}
 sessionStorage.setItem(K,JSON.stringify(o));}catch(e){}}
function back(){try{
 var o=JSON.parse(sessionStorage.getItem(K)||'null');if(!o||Date.now()-o.t>90000||!o.y)return;
 if(o.n){var c=cards().filter(function(x){return nm(x).trim()===o.n;})[0];if(c){window.scrollTo(0,c.getBoundingClientRect().top+window.pageYOffset-o.d);return;}}
 window.scrollTo(0,o.y);}catch(e){}}
try{history.scrollRestoration='manual'}catch(e){}
back();window.addEventListener('load',back,{once:true});
window.addEventListener('pagehide',save);window.addEventListener('beforeunload',save);
})();</script>"""


@app.on_event("startup")
def _final_warm():
    _final_rebuild_bg()   # 起動直後に1回作っておく(初回アクセスの待ちをなくす)


import threading

_TRI_DIR = os.environ.get("TRI_DATA_DIR") or ("/var/data" if os.path.isdir("/var/data") else "/tmp")
_TRI_LEDGER = os.path.join(_TRI_DIR, "tri_hit_ledger.csv")

# v90(2026-09-20 藤田指示): 3連単オッズ板(120点)を毎レース保存する。
#   背景: 台帳にはモデルが選んだ4〜8点のオッズしか残っていない。残り112点が見えないため
#   「モデルが見ていない買い目に歪みがあるか」「オッズ板の形そのものに歪みがあるか」を
#   検証できなかった。fetch_trifecta_odds() は judge のたびに120点を取得済みなので、
#   それを捨てずに書き出すだけで済む(新たなスクレイプは発生しない)。
#   ⚠ boatrace.jp は締切後のオッズを保持しないので過去には遡れない。今日からの蓄積のみ。
#   量: 1レース120行 × 1日約150レース = 1日約18,000行(約1MB)。1か月で約30MB。
_ODDS_LEDGER = os.path.join(_TRI_DIR, "odds3t_{hd}.csv")
_ODDS_COLS = ["ts", "date", "jcd", "rno", "combo", "odds"]
_odds_seen = set()          # (date,jcd,rno) 当プロセスで保存済み


def _odds_sanity(od):
    """オッズ板の健全性。3連単の控除率25%なら Σ(1/odds) ≈ 1/0.75 ≈ 1.333 になるはず。
    パースがずれていれば この値が大きく外れるので、壊れたデータの蓄積を自動で防げる。"""
    if not od or len(od) < 120:
        return False, 0.0, len(od or {})
    inv = 0.0
    for v in od.values():
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        if v > 0:
            inv += 1.0 / v
    return (1.10 <= inv <= 1.70), round(inv, 4), len(od)


def _odds_save(hd, jcd, rno, od):
    """オッズ板をCSVへ追記。健全性チェックを通らなければ保存しない(ログだけ残す)。"""
    key = (str(hd), str(jcd), str(rno))
    if key in _odds_seen:
        return False
    ok, inv, n = _odds_sanity(od)
    if not ok:
        print(f"[odds3t] 異常のため保存せず date={hd} jcd={jcd} rno={rno} n={n} sum(1/odds)={inv}", flush=True)
        return False
    path = _ODDS_LEDGER.format(hd=hd)
    new = not os.path.exists(path)
    try:
        with open(path, "a", newline="", encoding="utf-8") as f:
            w = _csv.writer(f)
            if new:
                w.writerow(_ODDS_COLS)
            ts = _tri_now().strftime("%Y-%m-%d %H:%M:%S")
            for combo, v in sorted(od.items()):
                w.writerow([ts, hd, jcd, rno, combo, v])
    except Exception as e:
        print(f"[odds3t] 書き込み失敗 {e}", flush=True)
        return False
    _odds_seen.add(key)
    return True
_TRI_COLS = ["ts", "date", "jcd", "rno", "closed_at", "decision", "stars", "conf", "honmei",
             "picks_json", "total", "reason", "status",
             "win_combo", "hit", "payout", "ret", "shadow_hit", "shadow_ret",
             "uv_json", "uv_hit", "uv_ret"]
_TRI_WIN_LO, _TRI_WIN_HI = 3, 13
# v65: 展示進入(直前情報)は締切のおよそ10〜13分前に出る。判定ウィンドウの入口(13分前)は
#   それより早いことが多く、ライブ台帳の実測では判定の約28%が「進入が出る前」に行われていた。
#   進入なし＝枠なり前提でモデルを回すことになり、過去BTでは dec40混戦 94.2% → 87.9% と
#   6pt落ちる(=バックテストと同じ土俵に立てていない)。
#   そこで「進入が出るまでは判定を先送りし、_TRI_LANE_FALLBACK 分前になったら諦めて判定する」。
#   スケジューラは150秒間隔なので13分前〜6分前の間に3回チャンスがある。
_TRI_LANE_FALLBACK = 7
_tri_lock = threading.Lock()


def _tri_now():
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=9)))


def _tri_parse_closed(s, day0):
    if not s:
        return None
    s = str(s)
    try:
        if "T" in s or (":" in s and len(s) > 6):
            t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=dt.timezone(dt.timedelta(hours=9)))
            return t.astimezone(dt.timezone(dt.timedelta(hours=9)))
    except Exception:
        pass
    try:
        hh, mm = s.strip()[:5].split(":")
        return dt.datetime.combine(day0, dt.time(int(hh), int(mm)),
                                   tzinfo=dt.timezone(dt.timedelta(hours=9)))
    except Exception:
        return None


def _tri_closed_at(race):
    for k in ("race_closed_at", "closed_at", "race_close_time"):
        if isinstance(race, dict) and race.get(k):
            return str(race.get(k))
    return None


# ============ v172(2026-10-09 藤田「さっきからサイトが開けない」→「作成して」) ============
#   台帳が28MB超(約6,000行)になり、精算(20秒ごと)・判定・通知の見回りが毎回まるごと読み込み、
#   判定と精算は毎回まるごと書き直していた。これでサーバーが重くなり画面が開けなくなっていた。
#   台帳を2つに分ける:
#     tri_hit_ledger.csv          … 直近(今日を含む直近 _TRI_KEEP_DAYS 日)と未精算の行。判定・精算・通知はこれだけ読む。
#     tri_hit_ledger_archive.csv  … それより古い精算済みの行。追記のみ。読み込みはファイルが変わったときだけ(メモリに保持)。
#   tri_load_ledger() は今までどおり全部を返す(画面・集計の数字は変わらない)。
#   初回は古い行がまだ直近ファイルに入っているので、最初の保存で自動的に過去ぶんへ移る。
_TRI_ARCHIVE = os.path.join(_TRI_DIR, "tri_hit_ledger_archive.csv")
_TRI_KEEP_DAYS = 3
_TRI_ARC_CACHE = {"key": None, "rows": []}


def _tri_read_csv(path):
    try:
        if os.path.exists(path):
            with open(path, newline="", encoding="utf-8") as f:
                return list(_csv.DictReader(f))
    except Exception as e:
        print("[tri-ledger] 読み込み失敗", path, e, flush=True)
    return []


# ============ v197(2026-10-27 Renderがメモリ不足(512MB超え)で何度も落ち、自動停止された) ============
#   過去ぶん台帳(約8,500行・50MB超)をメモリに置いたままにしていた。その7割以上が uv_json(影評価の記録)。
#   日本語入りの文字列はメモリ上で2倍前後に膨らむため、これだけで常に約90MBを使っていた。
#   → 過去ぶんの uv_json だけ圧縮して持ち、読まれたときにその行だけ戻す(約90MB→約30MB)。
#     r.get("uv_json") / r["uv_json"] / "uv_json" in r は今までどおり使える。数字・画面は変わらない。
import zlib as _zlib


# ============ v286(2026-12-30 藤田「サーバーがすぐ落ちる　なんで？」→「Bで」＝プランは上げずアプリを直す) ============
#   512MBを超えて何度も落ち、12/30 16:14 に Render が自動停止した。買い目・判定・金額・精算・通知・成績の数字は変えない。
#   ① 公式ページの使い回し(_BJ_CACHE)は期限が切れたらすぐ捨てる（今までは3000件まで残していた）。
#   ② 過去ぶん台帳の uv_json(全体の95%)はメモリに置かず、作業用ファイルに圧縮して置き、読まれた行だけ戻す。
#      台帳(CSV)そのものは今までどおり。作業用ファイルは起動のたびに作り直す（消えても困らない）。
#   ③ v224 の読み替えは、画面を作るたびではなく台帳を読み込んだときに1回だけ行う（結果は同じ）。
#   ④ 集計の途中で全件を開いたまま持たない（_midev_stats・_uv_slim）。過去日の openapi の元データを持ち続けない。
class _UvBlob:
    """圧縮した uv_json を並べた作業用ファイル。開いた直後に名前を消すので、使い終われば自動で消える。"""
    __slots__ = ("f", "n", "memo", "lk", "mem")

    def __init__(self):
        import tempfile as _tf, shutil as _sh
        d = None
        try:   # 永続ディスクに余裕があればそこへ、無ければ /tmp へ
            if os.path.isdir(_TRI_DIR) and _sh.disk_usage(_TRI_DIR).free > 300 * 1024 * 1024:
                d = _TRI_DIR
        except Exception:
            d = None
        self.f = _tf.TemporaryFile(prefix="uvblob_", dir=d)
        self.n = 0
        self.lk = threading.Lock()
        self.mem = {}    # 書けなかったとき（ディスク不足）だけ、その分をメモリに持つ
        self.memo = {}   # 項目の組 -> {行の位置: 取り出した分の場所}。過去ぶんは変わらないので1回だけ取り出す

    def add(self, z):
        """圧縮済みの bytes を足し、場所（位置と長さを1つの整数にしたもの）を返す。"""
        with self.lk:
            o = self.n; self.n += len(z)
            try:
                if os.pwrite(self.f.fileno(), z, o) != len(z):
                    raise OSError("short write")
            except OSError as e:
                if not self.mem:
                    print("[v286] 作業用ファイルに書けないためメモリに持ちます: %r" % (e,), flush=True)
                self.mem[o] = z
        return (o << 24) | len(z)

    def get(self, p):
        o = p >> 24
        if o in self.mem:
            return self.mem[o]
        return os.pread(self.f.fileno(), p & 0xFFFFFF, o)

    def read(self, p):
        return _zlib.decompress(self.get(p)).decode("utf-8")


class _TriRow:
    """過去ぶん台帳の1行（dict と同じ読み方ができる）。uv_json はファイルに置き、読まれたときだけ戻す。
    列の名前は全行で共有し、値だけを持つ。書き換えた項目は _d に持つ（元の行・ファイルは変わらない）。"""
    __slots__ = ("_ix", "_v", "_b", "_p", "_pn", "_d")

    def __init__(self, ix, v, blob, p, pn=None, d=None):
        self._ix, self._v, self._b, self._p, self._pn, self._d = ix, v, blob, p, pn, d

    def __getitem__(self, k):
        d = self._d
        if d is not None and k in d:
            return d[k]
        if k == "uv_json":
            p = self._p if self._pn is None else self._pn
            if p is None:
                raise KeyError(k)
            return self._b.read(p)
        return self._v[self._ix[k]]

    def get(self, k, default=None):
        try:
            return self[k]
        except KeyError:
            return default

    def __contains__(self, k):
        return (self._d is not None and k in self._d) or (self._p is not None if k == "uv_json" else k in self._ix)

    def __setitem__(self, k, v):
        if self._d is None:
            self._d = {}
        self._d[k] = v

    def keys(self):
        ks = list(self._ix) + (["uv_json"] if self._p is not None else [])
        return ks + [k for k in (self._d or {}) if k not in ks]

    def __iter__(self):
        return iter(self.keys())

    def __len__(self):
        return len(self.keys())

    def items(self):
        return [(k, self[k]) for k in self.keys()]

    def values(self):
        return [self[k] for k in self.keys()]

    def copy(self):
        return _TriRow(self._ix, self._v, self._b, self._p, self._pn, dict(self._d) if self._d else None)

    def raw(self):
        """v224 の読み替えをする前の行（台帳の書き出し用）。"""
        return _TriRow(self._ix, self._v, self._b, self._p, None, dict(self._d) if self._d else None)


def _uv_part(r, keys):
    """uv_json から必要な項目だけを圧縮JSONで返す（どれも無ければ None）。過去ぶんの行は1回取り出したら使い回す。"""
    memo = mk = None
    if isinstance(r, _TriRow) and r._d is None and r._p is not None:
        memo = r._b.memo.setdefault(keys, {}); mk = r._p if r._pn is None else r._pn
        if mk in memo:
            return r._b.get(memo[mk]) if memo[mk] else None
    try:
        u = json.loads(r.get("uv_json") or "{}")
    except Exception:
        u = {}
    s_ = {k: u[k] for k in keys if k in u} if isinstance(u, dict) else {}
    z = _zlib.compress(json.dumps(s_, ensure_ascii=False).encode("utf-8"), 1) if s_ else None
    if memo is not None:
        memo[mk] = r._b.add(z) if z else 0
    return z


def _tri_read_archive(path):
    out = []
    try:
        if os.path.exists(path):
            blob = _UvBlob(); ix = None; same = {}
            with open(path, newline="", encoding="utf-8") as f:
                for r in _csv.DictReader(f):
                    uv = r.pop("uv_json", None)
                    if ix is None:
                        ix = {k: i for i, k in enumerate(r)}
                    v = tuple(same.setdefault(x, x) if x is None or (isinstance(x, str) and len(x) <= 12) else x
                              for x in (r.get(k) for k in ix))   # 同じ短い文字は1つを共有
                    p = blob.add(_zlib.compress(uv.encode("utf-8"), 6)) if uv is not None else None
                    pn = None
                    if uv:
                        one = {"date": r.get("date"), "uv_json": uv}
                        _v224_norm_rows([one])
                        if one["uv_json"] is not uv:
                            pn = blob.add(_zlib.compress(one["uv_json"].encode("utf-8"), 6))
                    out.append(_TriRow(ix, v, blob, p, pn))
    except Exception as e:
        print("[tri-ledger] 読み込み失敗", path, e, flush=True)
    return out


def _tri_archive_rows():
    try:
        st = os.stat(_TRI_ARCHIVE)
    except OSError:
        return []
    key = (st.st_mtime_ns, st.st_size)
    if _TRI_ARC_CACHE["key"] != key:
        _TRI_ARC_CACHE["rows"] = []   # v197: 古い一覧を先に手放してから読む(2つ同時に持たない)
        _TRI_ARC_CACHE["rows"] = _tri_read_archive(_TRI_ARCHIVE)
        _TRI_ARC_CACHE["key"] = key
    return _TRI_ARC_CACHE["rows"]


def tri_load_recent():
    """v172: 直近ファイルだけ(今日の判定・精算・通知用)。"""
    return _tri_read_csv(_TRI_LEDGER)


# ============ v224(2026-11-16 藤田「波乱BOXは24点いつも買いでいい　だから当たってる表示にして」
#              「P案（検証中）は要らなくて　P案3BOX版（検証中）で表示して」) ============
#   ① 波乱BOXは安い目を外さず、2連単BOX6点＋3連単BOX24点を全部買う（v209の「外す」をやめる・_RBOX_CUT_DROP=False）。
#      v210（4艇で決まる確率50%未満は買わない）・A級勝負・1〜9Rの決まりは変えない。
#      11/12〜のv209で外した点（cut_picks）も「買った」として数え直す（画面・集計だけ。台帳は書き換えない）。
#      例: 11/15 戸田6R 4-1-5（判定時15.0倍で外していた）→ 3連単BOX 的中 払戻15,100円。
#   ② P案は3BOX版 {1・2・4}{1・4・6}{3・4・5番手}・20倍未満切り だけを「P案3BOX版（検証中）」として出す（買い目・通知・①・④・通算）。
#      1BOX版（{1・2・4番手}だけ）は出さない。11/12〜の記録は box3 を本体として読み替える（台帳は書き換えない）。
#   戻すときは _V224_NORM = False（読み替えをやめる）、_RBOX_CUT_DROP = True、_P_BOXES を1BOXに。
_V224_NORM = True
_V224_FROM = "20261112"


def _v224_norm_uv(u):
    """v224: 1レースの uv(dict) を読み替える。変えたら True。"""
    ch = False
    for fk in ("rare", "rare20"):
        rr = u.get(fk)
        if not isinstance(rr, dict):
            continue
        for bk in ("box2", "box4"):
            bx = rr.get(bk)
            if not isinstance(bx, dict) or not bx.get("cut_picks"):
                continue
            if "v225" in str(bx.get("cut_rule") or ""):
                continue   # v225: 50倍未満を外したのは本当に買っていない（読み替えない）
            bx = dict(bx)
            cut = bx.pop("cut_picks") or []
            bx["picks"] = list(bx.get("picks") or []) + list(cut)
            if str(bx.get("hit", "")) != "" or str(bx.get("cut_hit", "")) != "":
                bx["hit"] = 1 if (str(bx.get("hit")) == "1" or str(bx.get("cut_hit")) == "1") else 0
                bx["ret"] = int(_fnum(bx.get("ret")) + _fnum(bx.get("cut_ret")))
            bx.pop("cut_hit", None); bx.pop("cut_ret", None); bx.pop("cut_rule", None)
            bx["v224_full"] = 1
            rr = dict(rr); rr[bk] = bx; u[fk] = rr; ch = True
    pv = u.get("pplan")
    if isinstance(pv, dict) and not pv.get("v224"):
        b3 = pv.get("box3") or {}
        if isinstance(b3, dict) and b3.get("picks"):
            nv = {k: v for k, v in pv.items() if k not in ("box3", "picks", "boxes", "hit", "ret", "cut_picks", "skip_picks")}
            nv.update(status="買い", picks=list(b3["picks"]), boxes=list(b3.get("boxes") or []), v224=1, v218=1,
                      reason="3着内順 %s → 3BOX %s（%d点・20倍未満は買わない）" % (
                          "-".join(pv.get("order") or []), "".join("{%s}" % b for b in (b3.get("boxes") or [])), len(b3["picks"])))
            if str(b3.get("hit", "")) != "":
                nv["hit"] = 1 if str(b3.get("hit")) == "1" else 0
                nv["ret"] = int(_fnum(b3.get("ret")))
            u["pplan"] = nv; ch = True
        elif pv.get("status") == "買い":
            # 3BOXの記録が無い買い（v219より前の1BOX・3組18点）は3BOX版としては数えない
            nv = {k: v for k, v in pv.items() if k in ("lane", "nmove", "order0", "order", "t1")}
            nv.update(status="見送り", reason="3BOX版の記録が無い（v219より前）", v224=1, v218=1)
            u["pplan"] = nv; ch = True
    return ch


def _v224_norm_rows(rows):
    if not _V224_NORM:
        return rows
    for r in rows:
        try:
            if str(r.get("date") or "") < _V224_FROM:
                continue
            s_ = r.get("uv_json") or ""
            if '"cut_picks"' not in s_ and '"box3"' not in s_ and '"pplan"' not in s_:
                continue
            u = json.loads(s_)
            if _v224_norm_uv(u):
                r["uv_json"] = json.dumps(u, ensure_ascii=False)
        except Exception as _e:
            print("[v224 norm]", _e, flush=True)
    return rows


def tri_load_ledger(norm=True):
    """全部(過去ぶん＋直近)。画面・集計用。中身を書き換えても過去ぶんのキャッシュは汚れない(行はコピー)。
    v224: norm=True なら波乱BOXの外した点・P案3BOXを読み替えて返す（書き戻し用は norm=False）。"""
    recent = tri_load_recent()
    keys = {(r.get("date"), r.get("jcd"), r.get("rno")) for r in recent}
    old = {}
    for r in _tri_archive_rows():   # 同じレースが二重に入っていたら後の行を使う
        k = (r.get("date"), r.get("jcd"), r.get("rno"))
        if k not in keys:
            old[k] = r
    if norm:
        _v224_norm_rows(recent)   # v286: 過去ぶんは読み込み時に1回だけ読み替え済み
    rows = [(r.copy() if norm else r.raw()) for r in old.values()] + recent
    rows.sort(key=lambda r: r.get("ts") or "")   # 今までどおりの時刻順(未精算の古い行も元の位置に戻る)
    return rows


def _tri_is_old(r, cutoff):
    return r.get("status") == "settled" and str(r.get("date") or "") < cutoff


def _tri_write_csv(path, rows, mode="w"):
    new = (mode == "w") or not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, mode, newline="", encoding="utf-8") as f:
        w = _csv.DictWriter(f, fieldnames=_TRI_COLS)
        if new:
            w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in _TRI_COLS})


def _tri_save_ledger(rows, full=False):
    """full=False: rows は直近ファイルの中身。古い精算済み行は過去ぶんへ追記して外す。
    full=True : rows は tri_load_ledger() の全部。過去ぶんも書き直す(手作業の補正用・まれ)。"""
    os.makedirs(_TRI_DIR, exist_ok=True)
    cutoff = (_tri_now().date() - dt.timedelta(days=_TRI_KEEP_DAYS - 1)).strftime("%Y%m%d")
    old = [r for r in rows if _tri_is_old(r, cutoff)]
    keep = [r for r in rows if not _tri_is_old(r, cutoff)]
    tmp = _TRI_LEDGER + ".tmp"
    _tri_write_csv(tmp, keep)
    if full:
        atmp = _TRI_ARCHIVE + ".tmp"
        _tri_write_csv(atmp, old)
        os.replace(atmp, _TRI_ARCHIVE)
    elif old:
        _tri_write_csv(_TRI_ARCHIVE, old, mode="a")   # 二重に入っても tri_load_ledger が直近側を優先して重複を除く
        print("[tri-ledger] 過去ぶんへ移動 %d行（直近 %d行）" % (len(old), len(keep)), flush=True)
    os.replace(tmp, _TRI_LEDGER)


def _tri_top_combos(boats, n=3, odds_map=None):
    power = predict_power(boats)
    ranked = sorted(trifecta_probs_pl(power).items(), key=lambda kv: kv[1], reverse=True)
    out = []
    for c, p in ranked[:n]:
        cs = f"{c[0]}-{c[1]}-{c[2]}"
        o = odds_map.get(cs) if odds_map else None
        out.append({"combo": cs, "P": round(p, 4), "hit_pct": round(p * 100, 1), "odds": o})
    return out


# v74(2026-09-16 藤田指示): 希少・波乱の目は「1号艇のモーターが数字上は激弱でも、展示タイムが2位以内なら見送り」。
#   過去258日の1号艇モーター≤10%(211R): 1号艇1着率 展示1〜2位 57.3%(96R・平均55%並み) / 3〜4位 42.2% / 5〜6位 37.3%。
#   ライブ(蒲郡・同一モーター7.1%): 9/05 展示2位→1号艇1着 / 9/07 3位→負け / 9/14 6位→負け / 9/15 2位→1号艇1着。
#   ※6点買いの的中は211Rで6本しかなく、展示で分けた回収率は判断不能(各2本以下)。見送り基準は1号艇1着率の差に基づく。
_RARE_EX_SKIP_RANK = 2
# v77(2026-09-18 藤田指示): 波乱の目(≤10%/≤20%)を「頭-2着4艇-3着全=16点」フォーメーションで実際に買う。1点1,000円。
_RARE_UNIT = 1000
_RARE_BOX_LIVE = True   # v126: 波乱BOX(≤10%・展示3位以下)を買いとして表示する
# v139(2026-09-27 藤田「希少・波乱の目 波乱の目・拡張版 16点が足を引っ張ってると思う」):
#   2026年1/1〜9/26・展示3位以下の1,180R: 16点 ROI67.6%(大穴3本抜き59.0%)／BOX2種 83.5%(78.6%)。
#   ≤10%(116R)も16点85.9%(53.9%)／BOX96.8%(68.0%)。→ 16点フォメは記録のみにし、実弾はBOX2種だけにする。
#   判定・台帳・精算は今までどおり(16点も記録・精算は続ける)。True に戻せば元どおり。[[boat-race-rare20-plus-cause-0927]]
_RARE16_LIVE = False


# v75(2026-09-16 藤田指示「早くして」): 波乱の目の対象レースだけ、公式サイトの直前情報ページを直接読む。
#   openapi(約3分ごとに公式を写す)＋このアプリの3分キャッシュ＋画面更新2分で、9/16住之江1Rは
#   openapi反映15:08(締切9分前)→画面は最大15:13(4分前)だった。公式ページを60秒キャッシュで読めば数分早くなる。
#   取れなければ従来どおり openapi の値を使う(best-effort)。
import threading as _thr_bi
_BI_CACHE = {}
_BI_WANT = {}                       # v183: 画面・判定が欲しがったレース {key: 時刻}
_BI_PF = {"on": False, "last": None, "jobs": 0, "ok": 0}
_BI_TLS = _thr_bi.local()


def _parse_bi_s(soup):
    """v283: 直前情報ページから S案のモデルに要る残りの項目。{"st":{枠:秒(Fはマイナス)},"tilt":{},"wadj":{},"wind":m,"wave":cm}。"""
    o = {"st": {}, "tilt": {}, "wadj": {}, "wind": None, "wave": None}
    for tb in soup.find_all("tbody"):
        trs = tb.find_all("tr")
        if len(trs) < 3:
            continue
        tds = trs[0].find_all("td", recursive=False)
        if len(tds) < 6 or "is-boatColor" not in " ".join(tds[0].get("class") or []):
            continue
        t0 = tds[0].get_text(strip=True)
        if not re.fullmatch(r"[1-6]", t0):
            continue
        t = tds[5].get_text(strip=True)
        if re.fullmatch(r"-?\d\.\d", t):
            o["tilt"][int(t0)] = float(t)
        t3 = trs[2].find(["td", "th"])
        t = t3.get_text(strip=True) if t3 else ""
        if re.fullmatch(r"\d{1,2}\.\d", t):
            o["wadj"][int(t0)] = float(t)
    for el in soup.select('[class*="table1_boatImage1"]'):
        m = re.fullmatch(r"([1-6])\s+(F?)(\.\d\d)", el.get_text(" ", strip=True))
        if m:
            o["st"][int(m.group(1))] = float("0" + m.group(3)) * (-1 if m.group(2) else 1)
    w = " ".join(el.get_text(" ", strip=True) for el in soup.select('[class*="weather1_body"]'))
    m = re.search(r"風速\s*(\d+)\s*m", w)
    if m:
        o["wind"] = int(m.group(1))
    m = re.search(r"波高\s*(\d+)\s*cm", w)
    if m:
        o["wave"] = int(m.group(1))
    return o


def _parse_beforeinfo(html):
    """boatrace.jp 直前情報ページから {"ex": {枠: 展示タイム}, "lane": [コース1〜6の艇番]}。"""
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        return None
    ex = {}
    for tb in soup.find_all("tbody"):
        tr = tb.find("tr")
        if not tr:
            continue
        tds = tr.find_all("td", recursive=False)
        if not tds:
            continue
        t0 = tds[0].get_text(strip=True)
        if not (t0.isdigit() and 1 <= int(t0) <= 6):
            continue
        if "is-boatColor" not in " ".join(tds[0].get("class") or []):
            continue
        for td in tds[1:]:
            s = td.get_text(strip=True)
            if re.fullmatch(r"\d\.\d{2}", s):
                v = float(s)
                if 6.0 <= v <= 7.6:
                    ex[int(t0)] = v
                break
    lane = None
    nums = [el.get_text(strip=True) for el in soup.select('[class*="table1_boatImage1Number"]')]
    nums = [int(n) for n in nums if n.isdigit()]
    if len(nums) >= 6 and sorted(nums[:6]) == [1, 2, 3, 4, 5, 6] and len(ex) >= 4:
        lane = nums[:6]     # 展示タイムが出ている時だけ信用する(公開前の既定並びを「枠なり」と誤表示しないため)
    if not ex and not lane:
        return None
    out = {"ex": ex, "lane": lane}
    try:   # v283: S案用に 展示ST・チルト・調整重量・風速・波高 も読む（ex と lane は今までどおり。失敗しても影響しない）
        out["s"] = _parse_bi_s(soup)
    except Exception as e:
        print("[bi-s]", e, flush=True)
    return out


# v130(2026-09-23 藤田指摘「買いか見送るか出ない」): 展示は締切の30〜40分前に出るのに、公式の直前情報を
#   読みに行くのが締切25分前からだった。45分前から読むようにして、展示が出たらすぐ買い/見送りを出す。
_BI_WINDOW = 45

def _rc_fill_preview(rc, bi):
    """v157(2026-10-01 藤田指摘「展示の結果が出てるのに展示待ちのまま・買い目との照らし合わせが遅い」):
    openapi の直前情報(展示タイム・展示進入)がまだ空のとき、公式の直前情報ページの値で埋めたコピーを返す。
    openapi に既に入っている値は書き換えない。bi が無ければ元の rc をそのまま返す。"""
    if rc is None or not bi:
        return rc
    ex = bi.get("ex") or {}
    lane = bi.get("lane") or None
    if len(ex) < 4 and not lane:
        return rc
    try:
        import copy as _copy
        rc2 = _copy.deepcopy(rc)
        pv = rc2.get("preview")
        if not isinstance(pv, dict):
            pv = {}
            rc2["preview"] = pv
        pr = pv.get("racers")
        if not isinstance(pr, dict):
            pr = {}
            pv["racers"] = pr
        cmap = {}
        if lane:
            for i, f in enumerate(lane):
                cmap[int(f)] = i + 1
        for f in range(1, 7):
            d = pr.get(str(f))
            if not isinstance(d, dict):
                d = {"entry_number": f}
                pr[str(f)] = d
            d.setdefault("entry_number", f)
            if d.get("exhibition_time") in (None, "", 0) and ex.get(f) is not None:
                d["exhibition_time"] = float(ex[f])
            if not d.get("course_number") and cmap.get(f):
                d["course_number"] = cmap[f]
        rc2["_bi_filled"] = True
        return rc2
    except Exception as e:
        print("[bi-fill]", e, flush=True)
        return rc


def _rc_live_preview(rc, hd, jcd, rno):
    """v157: 展示タイムか展示進入が openapi に無ければ、公式の直前情報(60秒キャッシュ)で補う。"""
    try:
        if rc is None:
            return rc
        if _lane_known(rc) and _ex_rank1(rc) is not None:
            return rc
        bi = fetch_beforeinfo(hd, jcd, rno)
        return _rc_fill_preview(rc, bi)
    except Exception:
        return rc


# v178(2026-10-11 藤田「展示タイム待ちで買い目が出ないけど、すでに展示タイム出てる」):
#   公式ページには展示が出ていて解析ルールも読めるのに、画面は openapi 待ちのまま（唐津2R 10/11 8:48）。
#   失敗が黙って捨てられていて原因が見えなかった。→ ブラウザと同じ User-Agent・www付きの URL で読み、
#   失敗したら www 無しで1回やり直す。結果（HTTPコード・展示の艇数・エラー）を _BI_LOG に残し /api/bi/status と
#   /api/bi/test?jcd=&rno= で見られるようにする。失敗時はキャッシュを20秒にして早めに再挑戦。
_BI_UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0 Safari/537.36",
          "Accept": "text/html,application/xhtml+xml", "Accept-Language": "ja,en;q=0.8"}
_BI_LOG = []


# v181(2026-10-13 藤田「展示タイムは出てるのに、システムに反映されてないから予測も遅くなってる」):
#   /api/bi/status で確認すると Render(海外)から boatrace.jp は全件タイムアウト（成功0/15）。公式は国外からの接続を受けない。
#   → 東京リージョンで動く中継（Vercel hnd1・relay/api/beforeinfo.js）を経由して読む。
#   Render の Environment に BI_RELAY_URL（例 https://xxxx.vercel.app/api/beforeinfo）と BI_RELAY_KEY（合言葉）を入れる。
#   未設定なら従来どおり直接読みに行く（＝失敗して openapi 待ち）。
_BI_RELAY_URL = (os.environ.get("BI_RELAY_URL") or "").strip()
_BI_RELAY_KEY = (os.environ.get("BI_RELAY_KEY") or "").strip()


def _bi_get(hd, jcd, rno):
    """公式直前情報を1回取得。(解析結果 or None, 記録用dict)。"""
    info = {"ts": time.strftime("%H:%M:%S"), "jcd": int(jcd), "rno": int(rno)}
    if _BI_RELAY_URL:   # v181: 東京の中継を先に使う
        try:
            rq = requests.get(_BI_RELAY_URL, params={"hd": hd, "jcd": int(jcd), "rno": int(rno), "key": _BI_RELAY_KEY},
                              headers=_BI_UA, timeout=12)
            info.update(host="relay", code=rq.status_code, size=len(rq.text or ""))
            if rq.status_code == 200:
                res = _parse_beforeinfo(rq.text)
                info["n_ex"] = len((res or {}).get("ex") or {})
                info["lane"] = bool((res or {}).get("lane"))
                return res, info
        except Exception as e:
            info.update(host="relay", err="%s: %s" % (type(e).__name__, str(e)[:120]))
        return None, info   # 中継があるときは直接は読まない（国外からは届かないため時間の無駄）
    # v183: 失敗はすべて ReadTimeout(8秒)。同じ公式サイトのオッズページは10〜15秒待ちで100%取れている
    #       （oddsts 10/14: 3連単 1,402/1,402件・直前情報ページも10秒待ちで約65%）。→ 読み待ちを25秒に延ばし、
    #       オッズ取得で通っている www無し を先に使う。かかった秒数も記録する。
    for host in ("https://boatrace.jp", "https://www.boatrace.jp"):
        url = "%s/owpc/pc/race/beforeinfo?rno=%d&jcd=%02d&hd=%s" % (host, int(rno), int(jcd), hd)
        _t0 = time.time()
        try:
            rq = requests.get(url, headers=UA, timeout=_OFFICIAL_TIMEOUT)
            info.update(host=host, code=rq.status_code, size=len(rq.text or ""), sec=round(time.time() - _t0, 1))
            if rq.status_code == 200:
                res = _parse_beforeinfo(rq.text)
                info["n_ex"] = len((res or {}).get("ex") or {})
                info["lane"] = bool((res or {}).get("lane"))
                return res, info
        except Exception as e:
            info.update(host=host, err="%s: %s" % (type(e).__name__, str(e)[:120]), sec=round(time.time() - _t0, 1))
    return None, info


def fetch_beforeinfo(hd, jcd, rno, ttl=60):
    """公式の直前情報(展示タイム・スタート展示の進入)を60秒キャッシュで取得。失敗は None（20秒で再挑戦）。"""
    key = (str(hd), int(jcd), int(rno))
    now_t = time.time()
    ent = _BI_CACHE.get(key)
    if ent and now_t - ent[0] < (ttl if ent[1] else min(ttl, 20)):
        return ent[1]
    if _BI_PF["on"] and not getattr(_BI_TLS, "pf", False):
        # v183: 公式は応答に最大25秒かかるので、画面作り・判定からは直接読まない（画面が止まるため）。
        #       裏の先読み(15秒ごと・6本並列)に頼み、手元にある最新を返す。
        _BI_WANT[key] = now_t
        return ent[1] if (ent and now_t - ent[0] < 300) else None
    try:
        res, info = _bi_get(hd, jcd, rno)
    except Exception as e:
        res, info = None, {"err": str(e)[:120]}
    _BI_LOG.append(info)
    del _BI_LOG[:-60]
    if res is None or len(res.get("ex") or {}) < 4:
        print("[beforeinfo]", info, flush=True)
    _BI_CACHE[key] = (now_t, res)
    return res


def _bi_prefetch_cycle():
    """v183: 展示が openapi に未反映のレース（締切45分前〜締切2分後）と、画面・判定が欲しがったレースの
    公式直前情報を並列で読んでキャッシュしておく。"""
    now = _tri_now()
    hd = now.strftime("%Y%m%d")
    now_t = time.time()
    keys = {k for k, t in list(_BI_WANT.items()) if now_t - t < 180 and k[0] == hd}
    for k in [k for k, t in list(_BI_WANT.items()) if now_t - t >= 180]:
        _BI_WANT.pop(k, None)
    try:
        data = fetch_openapi(hd)
    except Exception:
        data = None
    if data:
        for jcd in range(1, 25):
            for rno in range(1, 13):
                rc = find_race(data, jcd, rno)
                if rc is None:
                    continue
                cl = _tri_parse_closed(_tri_closed_at(rc), now.date())
                if cl is None:
                    continue
                ml = (cl - now).total_seconds() / 60.0
                if not (-2 <= ml <= _BI_WINDOW):
                    continue
                try:
                    if _lane_known(rc) and _ex_rank1(rc) is not None:
                        continue   # openapi に展示も進入も載っている
                except Exception:
                    pass
                keys.add((hd, jcd, rno))
    jobs = []
    for k in keys:
        ent = _BI_CACHE.get(k)
        if ent and now_t - ent[0] < (60 if ent[1] else 20):
            continue
        jobs.append(k)
    _BI_PF.update(last=now.strftime("%H:%M:%S"), jobs=len(jobs))
    if not jobs:
        return

    def _one(k):
        _BI_TLS.pf = True
        try:
            r_ = fetch_beforeinfo(k[0], k[1], k[2])
            return bool(r_ and len(r_.get("ex") or {}) >= 4)
        except Exception:
            return False
    with _cf.ThreadPoolExecutor(max_workers=3) as pool:   # v184: 6→3（メモリ）
        ok = sum(1 for x in pool.map(_one, jobs) if x)
    _BI_PF["ok"] = ok
    if ok:
        try:
            _final_rebuild_bg(mark=True)   # 展示が取れたら表示をすぐ作り直す
        except Exception:
            pass


def _bi_prefetch_loop():
    _BI_PF["on"] = True
    while True:
        try:
            if 8 <= _tri_now().hour <= 22:
                _bi_prefetch_cycle()
        except Exception as e:
            print("[bi-prefetch]", e, flush=True)
        time.sleep(15)


def _lane_desc(rc, bi=None):
    """展示進入の説明。{"text": "1-2-3-4-6-5", "wakunari": bool, "c1": 1号艇のコース} / 未公開 None。"""
    order = None
    if bi and bi.get("lane"):
        order = list(bi["lane"])
    else:
        try:
            lm = _lane_map(rc)
        except Exception:
            lm = {}
        if all(lm.get(f) for f in range(1, 7)):
            inv = {c: f for f, c in lm.items()}
            if len(inv) == 6:
                order = [inv[c] for c in range(1, 7)]
    if not order:
        return None
    return {"text": "-".join(str(x) for x in order), "wakunari": order == [1, 2, 3, 4, 5, 6],
            "c1": order.index(1) + 1}


def _ex_rank1(rc, bi=None):
    """直前情報の展示タイムで1号艇が何位か(1=最速・同タイムは1号艇を上位扱い)。展示未公開なら None。
    bi(公式直前情報)があればそれを優先。"""
    ex = {}
    if bi and len(bi.get("ex") or {}) >= 4 and 1 in bi["ex"]:
        ex = dict(bi["ex"])
    else:
        try:
            boats = extract_boats(rc)
        except Exception:
            return None
        for b in boats:
            try:
                v = float(b.get("ex"))
            except (TypeError, ValueError):
                continue
            if v > 0:
                ex[b["frame"]] = v
    if 1 not in ex or len(ex) < 4:
        return None
    rank = 1 + sum(1 for f, v in ex.items() if f != 1 and v < ex[1])
    return {"rank": rank, "ex1": ex[1], "n": len(ex), "best": min(ex.values())}


# v132(2026-09-23 藤田指示): 波乱BOXの目印 A・B を付け、「AかB」「AとB両方」の成績を別に表示する。
#   買い判定は絞らない(_BOX_AB_GATE=False)。Trueにすると「AかB」のときだけBOXを買いにする。
#   A: 風速4m以上（直前情報）／B: 6艇の全国勝率のばらつき(標準偏差)が1.3以上。
#   検証(2026/1/1〜9/23・波乱の目≤20%かつ展示3位以下 1,174R): A or B 588R 102.9%(大穴3本抜き92.6%・前104/後102)、
#   どちらでもない 510R 62.1%。当てはまらないレースのBOXは記録のみ。
_BOX_AB_GATE = False
_BOX_AB_WIND = 4
_BOX_AB_NATSD = 1.3


def _box_ab(rc):
    """{"wind","natsd","A","B","ok"}。風が未公開なら A=False(勝率のばらつきBだけで判定)。"""
    w = None; sd = None
    try:
        pv = (rc or {}).get("preview") or {}
        if pv.get("wind_speed") is not None:
            w = float(pv.get("wind_speed"))
    except Exception:
        w = None
    try:
        ents = []
        _collect_with_key(rc, "national_win_rate", ents)
        v = [float(e.get("national_win_rate")) for e in ents if e.get("national_win_rate") is not None]
        if len(v) >= 5:
            sd = float(np.std(v))
    except Exception:
        sd = None
    A = bool(w is not None and w >= _BOX_AB_WIND)
    B = bool(sd is not None and sd >= _BOX_AB_NATSD)
    return {"wind": w, "natsd": (round(sd, 2) if sd is not None else None), "A": A, "B": B, "ok": bool(A or B),
            "c1": _c1_cls(rc)}


def _c1_cls(rc):
    """v135: 1号艇の級(A1/A2/B1/B2)。取れなければ None。"""
    try:
        for b in extract_boats(rc):
            if int(b.get("frame") or 0) == 1:
                return b.get("cls") or None
    except Exception:
        pass
    return None


# v135(2026-09-24 藤田指示「A級の時にはもっとわかりやすく表示」):
#   検証(2026/1/1〜9/23・波乱の目≤20%かつ展示で1号艇3位以下・BOX2種30,000円/R):
#     AかB × 1号艇A級(A1/A2) 288R 回収率121.8%(大穴3本抜き100.9%・前半122/後半121)
#     AかB × 1号艇B級       300R 回収率 84.7%(74.1%)
#   1号艇がA級だとモーターが弱くても人気が1号艇に集まり、外れた時の配当が大きい。
#   買い判定は変えない(AかBで買う)。画面で目立たせ、A級/B級の成績を分けて記録する。
_ZONE_A_NOTE = "過去290R 回収率122.0%（B級は80.5%）"


def _box_zone(rr):
    """v135: 'A'=AかB×1号艇A級 / 'B'=AかB×1号艇B級 / 'N'=A・Bなし / None=目印なし・級不明。"""
    ab = (rr or {}).get("ab") or {}
    if not ab:
        return None
    if not (ab.get("A") or ab.get("B")):
        return "N"
    c1 = ab.get("c1")
    if not c1:
        return None
    return "A" if c1 in ("A1", "A2") else "B"


# v145(2026-09-30 藤田指示「今のモデルをA級勝負の案1と案2両方にして 今から実践したい」):
#   9/30以降のレースは、波乱BOX(2連単6点＋3連単24点・買い目と金額は変えない)を
#   「👑A級勝負＝AかB × 1号艇A1・A2級」のときだけ実際に買う(案1)。
#   そのうち展示で1号艇4位以下のものを「案2」として別に集計する(案2は案1の中の一部＝二重買いなし)。
#   検証(2026/1/1〜9/29・≤20%かつ展示3位以下 1,183R・BOX2種): 絞りなし 82.2%(大穴3本抜き77.1%)／
#   案1 290R 122.0%(101.2%・前半122/後半122)／案2 183R 143.7%(110.8%・155/128)／B級勝負 301R 80.5%。
#   A級勝負でないレースのBOXは記録のみ(判定・台帳・精算は続ける)。9/29以前の記録は当時どおり(書き換えない)。
#   [[boat-race-rare-box-keep-0923-0930]]
_BOX_ZONE_GATE = True
_BOX_ZONE_FROM = "20260930"
_BOX_PLAN2_EX = 4        # 案2: 展示で1号艇がこの順位以下


def _box_plan2(rr):
    """v145: 案2(A級勝負 × 展示で1号艇4位以下)か。"""
    try:
        return _box_zone(rr) == "A" and int((rr or {}).get("ex_rank1") or 0) >= _BOX_PLAN2_EX
    except Exception:
        return False


# v199(2026-10-28 藤田「波乱の目の買いになったレースで10レース以降は的中しないと思う」→「作成して」):
#   10/29以降、10R・11R・12Rの波乱BOXは買わない(記録のみ。判定・台帳・精算は続ける)。買い目・金額・1〜9Rは変えない。
#   検証(台帳9/23〜10/27・展示1号艇3位以下・BOX2種): 1〜9R 81R 118% / 10〜12R 23R 37%(最大1本抜き28%)。
#   A級勝負(実弾)は 1〜9R 13R 174% / 10〜12R 5R 7%。10/12の仮説のあとの8Rも39%で再現。
#   全レースの1号艇1着率 1〜9R 約50% / 10〜12R 67.2%(後半は1号艇に強い選手が入る)。
#   10/28以前の記録は当時どおり(書き換えない)。[[boat-race-upset-box-by-rno-1028]]
_BOX_LATE_GATE = True
_BOX_LATE_FROM = "20261029"
_BOX_LATE_RNO = 10       # このR以降は波乱BOXを買わない


def _box_late(hd=None, rno=None):
    """v199: 10R以降で波乱BOXを買わないレースか。"""
    try:
        return bool(_BOX_LATE_GATE and hd and rno and str(hd) >= _BOX_LATE_FROM and int(rno) >= _BOX_LATE_RNO)
    except Exception:
        return False


def _box_p4_ng(rr, hd=None):
    """v210: 4艇で決まる市場の確率が50%未満なら波乱BOXを買わない（記録があるレースだけ）。"""
    try:
        if not (_RBOX_P4 and hd and str(hd) >= _RBOX_P4_FROM):
            return False
        p4 = (rr or {}).get("mkt_p4")
        return p4 is not None and float(p4) < _RBOX_P4_MIN
    except Exception:
        return False


# ============ v230(2026-11-19 藤田「作ります」) ============
#   波乱BOX（希少・拡張版）は「展示で1号艇4位以下」のときだけ実弾。展示3位は記録のみ（判定・台帳・精算は続けて比べる）。
#   検証（台帳9/23〜11/18・公式払戻・BOX全部買い）: 今の実弾37R → 展示3位 10R 回収49.8%（上位3本除外9.6%）／
#   4位以下 27R 248.7%（81.2%）。波乱の目全体(1〜9R)でも 3位52R 50.4%／4位以下111R 103.7%。
#   ⚠ 27Rは少ない（目安100R未満）・大きい配当に依存。11/19以前の記録は当時どおり（書き換えない）。False で v229 と同じ。
_BOX_EX4_GATE = True
_RARE_REJUDGE = True   # v230: 展示が取れなかった波乱の目を、取れた時点で判定し直す
_BOX_EX4_FROM = "20261120"


def _box_ex3_ng(rr, hd=None):
    """v230: 展示で1号艇3位（4位以下でない）なら True＝波乱BOXを買わない（11/20〜）。"""
    try:
        if not (_BOX_EX4_GATE and hd and str(hd) >= _BOX_EX4_FROM):
            return False
        rk = (rr or {}).get("ex_rank1")
        return rk is not None and int(rk) < _BOX_PLAN2_EX
    except Exception:
        return False


def _box_ok(rr, hd=None, rno=None):
    """このレースの波乱BOXを買うか。v132より前の記録(ab無し)は当時どおり買い扱い。
    v145: hd(レース日 YYYYMMDD)が _BOX_ZONE_FROM 以降なら 👑A級勝負のときだけ買い。
    v199: 10/29以降の10R〜12Rは買わない。
    v255: v255キーがある行（12/6〜の判定）は v255.ok だけで決める（ほかの条件は使わない）。"""
    if isinstance((rr or {}).get("v255"), dict):
        if not _V255:   # v257: v255で判定した行は取り消し（買っていない扱い）
            return False
        return bool(rr["v255"].get("ok"))
    if _box_late(hd, rno):
        return False
    if _box_p4_ng(rr, hd):   # v210
        return False
    if _box_ex3_ng(rr, hd):   # v230: 展示3位は記録のみ
        return False
    if _BOX_ZONE_GATE and hd and str(hd) >= _BOX_ZONE_FROM:
        return _box_zone(rr) == "A"
    if not _BOX_AB_GATE:
        return True
    ab = (rr or {}).get("ab")
    return True if not ab else bool(ab.get("ok"))


def _rarebox_line(uv, r):
    """v250(藤田「希少・波乱の目 BOX／波乱の目・拡張版も黄色い枠に」): 波乱の目の対象レースだけ、BOXの買い／見送りを1行ずつ。
    買うのは拡張版（≤20%）側で1回だけ（≤10%も含む・二重買いなし）。"""
    try:
        out = ""
        hd = (r or {}).get("date"); rno = (r or {}).get("rno")
        r20 = (uv or {}).get("rare20") or {}
        for key, name in (("rare", "希少・波乱の目 BOX"), ("rare20", "波乱の目・拡張版")):
            rr = (uv or {}).get(key) or {}
            if not rr.get("flag"):
                continue
            rb = r20 if r20.get("flag") else rr   # 買い・BOXの中身は拡張版側
            if rb.get("ex_skip") is None:
                st, col = (("見送り（展示が取れず）" if (r or {}).get("status") == "settled" else "展示待ち"), "#8a97a5")
            elif rb.get("ex_skip"):
                st, col = "見送り（展示で1号艇%s位）" % (rb.get("ex_rank1") or "上"), "#8a97a5"
            elif isinstance(rb.get("v255"), dict) and not _V255:   # v257
                st, col = "取り消し（12/6 v255の買い目・前のルールに戻したため買っていない扱い）", "#8a97a5"
            elif isinstance(rb.get("v255"), dict) and not rb["v255"].get("ok"):   # v255
                st, col = rb["v255"].get("reason") or "見送り", "#8a97a5"
            elif not (_RARE_BOX_LIVE and _box_ok(rb, hd, rno)):
                st, col = "見送り（条件外＝記録のみ）", "#8a97a5"
            else:
                st, col = "&#128994; 買い", "#1c7a38"
            if _V255 and isinstance(rb.get("v255"), dict) and rb["v255"].get("p1") is not None:   # v255
                st += "（市場の1号艇1着%.0f%%）" % (rb["v255"]["p1"] * 100)
            bx = []
            for bk in ("box2", "box4"):
                b = rb.get(bk) or {}
                if b.get("picks"):
                    res = ""
                    if str(b.get("hit", "")) == "1":
                        res = ' <span class="res-hit">的中 %s円</span>' % f"{int(_fnum(b.get('ret'))):,}"
                    elif str(b.get("hit", "")) == "0":
                        res = ' <span class="res-miss">不的中</span>'
                    if res and "買い" not in st:
                        res = '<span style="color:#8a97a5">（買っていない）</span>' + res
                    bx.append("%s %s（%d点）%s" % (b.get("type") or "", "・".join(str(x) for x in (b.get("boats") or [])), len(b["picks"]), res))
            note = "（買いは拡張版側で1回）" if (key == "rare" and r20.get("flag")) else ""
            out += ('<div class="tsub" style="margin-top:2px"><b style="color:#b23b3b">%s</b>　<b style="color:%s">%s</b>%s%s</div>'
                    % (name, col, st, ("　" + " ／ ".join(bx)) if bx else "", note))
        return out
    except Exception as _e:
        print("[v250 rarebox]", _e, flush=True)
        return ""


def _ab_label(rr):
    ab = (rr or {}).get("ab") or {}
    if not ab:
        return ""
    parts = []
    if ab.get("A"):
        parts.append("A:風%sm" % (int(ab["wind"]) if ab.get("wind") is not None else "?"))
    if ab.get("B"):
        parts.append("B:勝率差%.2f" % ab["natsd"])
    if ab.get("A") and ab.get("B"):
        return ('<span style="background:#b23b3b;color:#fff;border-radius:5px;padding:0 5px;font-size:11px;font-weight:700">'
                '&#11088; AとB両方 %s</span>' % "・".join(parts))
    if parts:
        return '<span style="background:#1c7a38;color:#fff;border-radius:5px;padding:0 5px;font-size:11px;font-weight:700">AかB %s</span>' % "・".join(parts)
    return ('<span style="background:#e8ecf1;color:#5c6b7a;border-radius:5px;padding:0 5px;font-size:11px">'
            'A・Bなし（風%sm・勝率差%s）</span>' % (
                (int(ab["wind"]) if ab.get("wind") is not None else "?"),
                ("%.2f" % ab["natsd"]) if ab.get("natsd") is not None else "?"))

def _ab_box_html(rr):
    """v133(2026-09-23 藤田指示「買い候補の上に分かりやすく」): 判定欄の上に出す A・B の目印ボックス。"""
    ab = (rr or {}).get("ab") or {}
    if not ab:
        return ""
    w = ab.get("wind"); sd = ab.get("natsd")
    ws = ("%dm" % int(w)) if w is not None else "—"
    ss = ("%.2f" % sd) if sd is not None else "—"
    a_on, b_on = bool(ab.get("A")), bool(ab.get("B"))
    _zn = _box_zone(rr)
    _c1 = ab.get("c1")
    if _zn == "A":
        _zone_html = ('<div style="display:inline-block;text-align:center;background:#d4a017;color:#fff;border-radius:8px;'
                      'padding:4px 10px;margin-bottom:4px;min-width:150px;box-shadow:0 0 0 3px #f7e3a1">'
                      '<div style="font-weight:900;font-size:15px">&#128081; A級勝負レース</div>'
                      '<div style="font-size:11px">AかB × 1号艇%s</div>'
                      '<div style="font-size:10px;opacity:.9">%s</div></div><br>' % (_c1, _ZONE_A_NOTE))
    elif _zn == "B":
        _zone_html = ('<div style="display:inline-block;font-size:11px;color:#5c6b7a;background:#eef1f4;border-radius:6px;'
                      'padding:1px 8px;margin-bottom:4px">AかB × 1号艇%s（B級・過去80.5%%・v145から記録のみ）</div><br>' % _c1)
    else:
        _zone_html = ""
    if a_on and b_on:
        head, bg, bd, fg = "&#11088; AとB両方", "#fdecec", "#b23b3b", "#b23b3b"
    elif a_on or b_on:
        head, bg, bd, fg = "AかB（勝負）", "#eaf6ee", "#1c7a38", "#1c7a38"
    else:
        head, bg, bd, fg = "A・Bなし", "#f4f6f8", "#c9d2dc", "#8a97a5"
    def chip(on, text):
        return ('<span style="display:inline-block;margin:1px 2px;padding:0 5px;border-radius:4px;font-size:11px;%s">%s</span>'
                % ("background:%s;color:#fff;font-weight:700" % fg if on else "background:#fff;color:#8a97a5;border:1px solid #dbe2ea", text))
    return _zone_html + ('<div style="display:inline-block;text-align:center;border:2px solid %s;background:%s;border-radius:8px;'
            'padding:3px 6px;margin-bottom:6px;min-width:140px">'
            '<div style="font-weight:800;color:%s;font-size:13px">%s</div>'
            '<div>%s%s</div></div><br>'
            % (bd, bg, fg, head, chip(a_on, "A 風%s" % ws), chip(b_on, "B 勝率差%s" % ss)
               + (('<span style="display:inline-block;margin:1px 2px;padding:0 5px;border-radius:4px;font-size:11px;%s">1号艇%s</span>'
                   % ("background:#d4a017;color:#fff;font-weight:700" if _zn == "A"
                      else "background:#fff;color:#8a97a5;border:1px solid #dbe2ea", _c1)) if _c1 else "")))


def _rare_upset_pick(rc, thr=10.0):
    # v99(2026-09-20 藤田指摘「1着をほとんど外している」): 頭(1着)の選び方を
    #   「2-6号艇で最強機力(モーター2連率)」→「2-6号艇でモデル総合力1位」に変更した。
    #   実測(races3.jsonl 7/12-9/19・1号艇モーター≤20% かつ 展示3位以下＝実弾条件・277レース):
    #     1着の当たり方   モーター最強 16.6% / 展示最速 15.9% / **モデル総合力1位 28.2%**
    #                    全国勝率最大 25.3% / 2号艇固定 21.3% / 平均ST最速 13.4%
    #     16点の成績      現行(モーター最強) 的中9.7%・ROI69.7%・大穴3本抜き44.6%
    #                    → 頭=総合力1位    的中19.9%・ROI107.6%・大穴3本抜き79.4%
    #                       月別98/112/113・前半99%/後半116%・95%区間[67,154]
    #   モーター2連率は「機力の一要素」にすぎず、コース・級別・勝率・展示を総合した power のほうが
    #   1着を当てる力が倍近く高い。頭を1つ変えるだけで的中率が2倍・回収率が+38pt。
    #   ※比較のため、旧ルールの頭(モーター最強)は head_mot として記録し続ける。
    #     買い目は頭が決まれば一意なので、後から旧ルールの成績も台帳から再現できる。
    # 🌟波乱の目: 1号艇の全国モーター2連率が極端に低い(≤thr%)時、総合力1位(2-6号艇)を頭に、
    # 2着=1号艇を除く残り4艇、3着=全6艇(1号艇可)に流すフォーメーション=16点×1,000円=16,000円。
    # v77(2026-09-18 藤田指示): 展示で1号艇が3位以下(=ex_skip False)と確認できた時だけ実際に買う(cardの買い表示)。
    #   前提=「1号艇はモーター激弱＋展示も遅い時は1・2着に来ない」。検証(2026 1-9月・展示3位以下限定)は
    #   ≤10% 36.7% / ≤20% 65.4%(大穴3本抜き18〜49%)＝紙トレ検証。利益は未実証で前向きに実配当で確認する枠。
    try:
        mm = _uv_extract(rc)
    except Exception:
        return {"flag": False}
    def m(f):
        v = mm.get(f, {}).get("motor2")
        return 0.0 if (v is None or (isinstance(v, float) and v != v)) else float(v)
    mot1 = m(1)
    if mot1 <= 0 or mot1 > thr:
        return {"flag": False}
    others = sorted(range(2, 7), key=lambda f: m(f), reverse=True)
    head_mot = others[0]                      # 旧ルール: 2-6号艇で最強機力(比較用に記録)
    # v99: 頭はモデル総合力(predict_power)の2-6号艇1位。失敗したら旧ルールにフォールバック。
    head = head_mot
    _pw = None
    try:
        _pw = predict_power(extract_boats(rc))
        head = max(range(2, 7), key=lambda f: _pw.get(f, 0.0))
    except Exception:
        pass
    # v126(2026-09-23 藤田指示): BOX 2種を追加。順位はモデル総合力(predict_power)、失敗時はモーター順。
    #   検証(2026年3〜9月・1号艇モーター≤10%かつ展示3位以下・100R): 2連単BOX 1以外上位3艇(6点) 的中33%・回収率114.6%、
    #   3連単BOX 1を含む上位4艇(24点) 的中60%・回収率118.0%。ただし≤20%(965R)では 86.1%/82.7%＝100%未満。
    #   100Rで10通り試した上位なので偶然の可能性あり → 前向きの実績で確かめる枠。
    _rank = (sorted(range(1, 7), key=lambda f: -_pw.get(f, 0.0)) if _pw
             else [1] + sorted(range(2, 7), key=lambda f: -m(f)))
    _top3x1 = [f for f in _rank if f != 1][:3]
    _top4 = _rank[:4]
    box2 = {"label": "2連単BOX(1以外上位3艇)", "type": "2連単", "boats": _top3x1,
            "picks": [{"combo": f"{a}-{b}", "stake": _RARE_UNIT, "type": "2連単"}
                      for a in _top3x1 for b in _top3x1 if a != b]}
    box4 = {"label": "3連単BOX(1含む上位4艇)", "type": "3連単", "boats": _top4,
            "picks": [{"combo": f"{a}-{b}-{c}", "stake": _RARE_UNIT, "type": "3連単"}
                      for a in _top4 for b in _top4 for c in _top4 if len({a, b, c}) == 3]}
    second = [f for f in sorted(range(2, 7), key=lambda f: -m(f)) if f != head]  # 1号艇を除く残り4艇=2着
    combos = []; seen = set()
    for b in second:
        for c in range(1, 7):                  # 3着は全艇(1号艇を含む)
            if c != head and c != b:
                cs = f"{head}-{b}-{c}"
                if cs not in seen:
                    seen.add(cs); combos.append({"combo": cs, "stake": _RARE_UNIT})
    exr = _ex_rank1(rc)
    return {"flag": True, "mot1": round(mot1, 1), "head": head, "head_mot": head_mot,
            "head_rule": "power", "second": second,
            "motors": {f: round(m(f), 1) for f in range(1, 7)}, "picks": combos, "total": len(combos) * _RARE_UNIT,
            "ex_rank1": (exr["rank"] if exr else None), "ex1": (exr["ex1"] if exr else None),
            "ex_skip": (bool(exr["rank"] <= _RARE_EX_SKIP_RANK) if exr else None),
            "box2": box2, "box4": box4, "ab": _box_ab(rc)}


def _midev_today_live_count(rows, hd):
    """当日すでに実弾扱いにした中オッズEVのレース数。"""
    n = 0
    for r in rows:
        if str(r.get("date")) != str(hd):
            continue
        try:
            u = json.loads(r.get("uv_json") or "{}")
        except Exception:
            continue
        mv = (u or {}).get("midev") or {}
        if mv.get("picks") and mv.get("live"):
            n += 1
    return n


def _midev_with_cap(rows, hd, boats, odds_map):
    """中オッズEVの買い目を作り、1日の実弾上限内なら live=True を立てる。"""
    mv = midev_pick(boats, odds_map)
    if mv.get("picks"):
        mv["live"] = (_midev_today_live_count(rows, hd) < _MIDEV_DAILY_MAX)
        if not mv["live"]:
            mv["reason"] = (mv.get("reason", "") +
                            f" ※本日の実弾上限{_MIDEV_DAILY_MAX}レースに達したため、この分は記録のみ。")
    return mv


# ============ v138(2026-09-27 藤田指示「I案と 希少・波乱の目 波乱の目・拡張版 の買いが出た時は通知が来るようにしたい」) ============
#   スマホへのプッシュ通知。ntfy（無料・アカウント不要のプッシュ通知アプリ）を使う。
#   いつ: 判定(締切3〜13分前・展示進入が出てから＝ふだんは締切7〜13分前)で「買い」が決まった瞬間に1回だけ。
#         画面(/final)を開いていなくても届く。サーバー側で送るのでブラウザのタブは不要。
#   何を: ① I案（単勝＋I2案・I4案の買い目）
#         ② 希少・波乱の目(≤10%) または 波乱の目・拡張版(≤20%)（16点＋BOX。≤10%は≤20%にも入るので1通だけ・買いも1回分）
#   設定: Render の Environment に NTFY_TOPIC（スマホの ntfy アプリで購読したトピック名）を入れる。空なら何も送らない。
#   判定・買い目・台帳・精算には一切触らない（通知を足すだけ）。
_PUSH_TOPIC = (os.environ.get("NTFY_TOPIC") or "").strip()
_PUSH_SERVER = (os.environ.get("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
# v220(2026-11-13 藤田「M案3点買いの2回目以降の通知がない」): ntfy.sh の無料枠はトークンなしだと送り元IP単位
#   （RenderのIPは他の利用者と共有）。NTFY_TOKEN があればアカウント単位の枠で送る。NTFY_SERVER2 は予備。
_PUSH_TOKEN = (os.environ.get("NTFY_TOKEN") or "").strip()
_PUSH_SERVER2 = (os.environ.get("NTFY_SERVER2") or "").strip().rstrip("/")
# v261(2026-12-09 藤田「福岡4R買いなのに通知が来ない」→ ntfy.sh は無料アカウントでも1日の枠がIP単位（Renderの共有IP）で
#   枠切れ(429)が続くため、Discord の Webhook を第一の送り先にする。DISCORD_WEBHOOK_URL が空なら今までどおり ntfy だけ。
_PUSH_DISCORD = (os.environ.get("DISCORD_WEBHOOK_URL") or "").strip()
_PUSH_URL = ((os.environ.get("RENDER_EXTERNAL_URL") or "https://boat-race-ai-cxwk.onrender.com").rstrip("/") + "/final")
_push_sent = set()          # (hd, jcd, rno, 種類) 二重送信よけ
_push_log = []              # 直近の送信結果（/api/push/status で見る）
_push_ok = set()            # v166: 送信に成功した (hd, jcd, rno, 種類)
_push_fail = {}             # v166: 失敗回数（3回で諦める）


def _push_send(title, body, tags=None, priority=5, key=None):
    """ntfy へ1通送る。成功で True。
    v166: 失敗したら最大3回まで送り直す（0秒→5秒→20秒）。それでも失敗なら key を「送信済み」から外し、
          次の見回り（_push_sweep・1分ごと）でもう一度送る（1レース・1案あたり最大3回の見回りまで）。"""
    if not _PUSH_TOPIC:
        return False
    ok, err = False, ""
    _payload = json.dumps({"topic": _PUSH_TOPIC, "title": title, "message": body,
                           "priority": priority, "tags": tags or [], "click": _PUSH_URL},
                          ensure_ascii=False).encode("utf-8")
    # v220: 送り先の順＝①ntfy.sh＋トークン（アカウント単位の枠）②ntfy.sh（IP単位の枠）③予備サーバー
    _routes = []
    if _PUSH_DISCORD:   # v261: ①Discord（枠切れなし）→ ダメなら ntfy
        _routes.append(("discord", {}))
    if _PUSH_TOKEN:
        _routes.append((_PUSH_SERVER, {"Authorization": "Bearer " + _PUSH_TOKEN}))
    _routes.append((_PUSH_SERVER, {}))
    if _PUSH_SERVER2:
        _routes.append((_PUSH_SERVER2, {}))
    for _wait in (0, 5, 20):
        if _wait:
            time.sleep(_wait)
        _fatal = True
        for _srv, _h in _routes:
            try:
                if _srv == "discord":   # v261
                    _dc = ("**%s**\n%s\n%s" % (title, body, _PUSH_URL))[:1900]
                    rq = requests.post(_PUSH_DISCORD, timeout=10,
                                       json={"content": _dc, "username": "ボートレースAI",
                                             "allowed_mentions": {"parse": []}})
                    if rq.status_code == 429:   # Discord の短時間の制限は数秒待てば直る
                        try:
                            time.sleep(min(float(rq.json().get("retry_after", 2)), 10))
                        except Exception:
                            time.sleep(2)
                        rq = requests.post(_PUSH_DISCORD, timeout=10,
                                           json={"content": _dc, "username": "ボートレースAI",
                                                 "allowed_mentions": {"parse": []}})
                    ok = rq.status_code in (200, 204)
                    err = "" if ok else "HTTP %s %s (discord)" % (rq.status_code, rq.text[:100])
                    if not ok:
                        _fatal = False
                    if ok:
                        break
                    continue
                rq = requests.post(_srv, timeout=10, data=_payload,
                                   headers=dict({"Content-Type": "application/json"}, **_h))
                ok = (rq.status_code == 200)
                err = "" if ok else "HTTP %s %s (%s%s)" % (rq.status_code, rq.text[:100], _srv, "+token" if _h else "")
                if not ok and rq.status_code not in (401, 403, 429):
                    _fatal = False
            except Exception as _e:
                ok, err, _fatal = False, str(_e)[:160], False
            if ok:
                break
        if ok or _fatal:   # v220: 401/403/429 は待っても直らないので送り直さない
            break
    _push_log.append({"ts": _tri_now().strftime("%Y-%m-%d %H:%M:%S"), "title": title, "ok": ok, "err": err,
                      "key": list(key) if key else None})
    del _push_log[:-60]
    if key is not None:
        if ok:
            _push_ok.add(key)
        else:
            _push_fail[key] = _push_fail.get(key, 0) + 1
            _push_sent.discard(key)   # v166: 見回りで送り直せるようにする
    print("[push]", title, "OK" if ok else ("NG " + err), flush=True)
    return ok


def _push_async(title, body, tags=None, priority=5, key=None):
    if key is not None and _push_fail.get(key, 0) >= 3:
        return
    threading.Thread(target=_push_send, args=(title, body, tags, priority, key), daemon=True).start()


def _push_buys(hd, jcd, rno, closed_hm, uv_json):
    """v138: 判定直後に呼ぶ。I案・波乱の目(≤10%/≤20%)の買いが立っていればスマホへ通知。"""
    if not _PUSH_TOPIC or not uv_json:
        return
    u = json.loads(uv_json) if isinstance(uv_json, str) else (uv_json or {})
    place = "%s%sR" % (_VEN.get(int(jcd), str(jcd)), rno)
    # ① I案
    iv = u.get("iplan") or {}
    k = (hd, str(jcd), str(rno), "I")
    _xv0 = u.get("ixplan") or {}
    _ix_any = _IX_LIVE and any((_xv0.get(kk) or {}).get("picks") for kk, _l, _d in _IX_PLANS)
    if (_I_LIVE or _ix_any) and iv.get("flag") and iv.get("picks") and k not in _push_sent:
        _push_sent.add(k)
        lines = ["単勝 %s号艇（%d円）" % (iv.get("boat"), _I_UNIT)] if _I_LIVE else []   # v153: 単勝は記録のみ
        xv = u.get("ixplan") or {}
        n_ix = 0
        for kk, lab, _d in _IX_PLANS:
            v = xv.get(kk) or {}
            if v.get("picks"):
                n_ix += len(v["picks"])
                lines.append("%s %s %s（%d点）" % (lab, (v["picks"][0].get("type") or ""), _ix_fmt(kk, v), len(v["picks"])))
        tot = (_I_UNIT if _I_LIVE else 0) + n_ix * _IX_UNIT
        lines.append("展示 %s号艇 %.2f／2番手 %s号艇と %.2f秒差" % (iv.get("boat"), _fnum(iv.get("ex")), iv.get("second"), _fnum(iv.get("margin"))))
        lines.append("合計 %s円　締切 %s" % (f"{tot:,}", closed_hm))
        _push_async("🟢 %s 買い　%s（締切%s）" % ("I案" if _I_LIVE else "I2/I4案", place, closed_hm), "\n".join(lines), ["green_circle"], key=k)
    # v154: 新I案
    ibv = u.get("ibplan") or {}
    k = (hd, str(jcd), str(rno), "IB")
    if _IB_LIVE and _IB_BUY and ibv.get("status") == "買い" and ibv.get("picks") and k not in _push_sent:
        _push_sent.add(k)
        lines = ["1号艇B2級・A1級なし"]
        lines += ["%s %s（%s倍）" % (p.get("type") or "3連単", p.get("combo"), ("%g" % _fnum(p.get("odds"))) if p.get("odds") else "—") for p in ibv["picks"]]
        lines.append("合計 %s円　締切 %s" % (f"{len(ibv['picks']) * _IB_UNIT:,}", closed_hm))
        _push_async("🔷 I案 買い　%s（締切%s）" % (place, closed_hm), "\n".join(lines), ["large_blue_diamond"], key=k)
    # ② 希少・波乱の目(≤10%) / 波乱の目・拡張版(≤20%)
    def _buy(f):
        rr = u.get(f) or {}
        return rr if (rr.get("flag") and rr.get("picks") and rr.get("ex_skip") is False) else None
    r10, r20 = _buy("rare"), _buy("rare20")
    rr = r10 or r20
    k = (hd, str(jcd), str(rno), "R")
    if rr and k not in _push_sent:
        _push_sent.add(k)
        name = "希少・波乱の目（≤10%）" if r10 else "波乱の目・拡張版（≤20%）"
        lines = ["1号艇 モーター%.1f%%・展示%s位" % (_fnum(rr.get("mot1")), rr.get("ex_rank1") or "?")]
        tot = 0
        if _RARE16_LIVE:
            lines.append("3連単 %s-[%s]-[全]（%d点）" % (rr.get("head"), "".join(str(x) for x in rr.get("second", [])), len(rr["picks"])))
            tot = len(rr["picks"]) * _RARE_UNIT
        bsrc = r20 or r10          # 台帳・カードと同じ: BOXは≤20%側の1回分だけ
        if _RARE_BOX_LIVE and bsrc and _box_ok(bsrc, hd, rno):
            for bk in ("box2", "box4"):
                bx = bsrc.get(bk) or {}
                if bx.get("picks"):
                    tot += len(bx["picks"]) * _RARE_UNIT
                    if bx.get("cut_picks") and "v225" in str(bx.get("cut_rule") or ""):   # v225: 買う点を書く
                        lines.append("%s%s BOX %sのうち%g倍以上（%d点）：%s" % ("＋" if _RARE16_LIVE else "", bx.get("type"), "".join(str(x) for x in bx.get("boats", [])),
                                                                   _RBOX_CUT_TRI, len(bx["picks"]), " ".join(p.get("combo") for p in bx["picks"])))
                    else:
                        lines.append("%s%s BOX %s（%d点）" % ("＋" if _RARE16_LIVE else "", bx.get("type"), "".join(str(x) for x in bx.get("boats", [])), len(bx["picks"])))
        ab = bsrc.get("ab") or {}
        if ab:
            mk = "AとB両方" if (ab.get("A") and ab.get("B")) else ("AかB" if (ab.get("A") or ab.get("B")) else "A・Bなし")
            lines.append("目印: %s" % mk)
            if _box_zone(bsrc) == "A":   # v145
                lines.insert(0, "👑A級勝負（1号艇%s）・%s" % (ab.get("c1"), "案1＋案2（展示4位以下）" if _box_plan2(bsrc) else "案1のみ（展示3位）"))
        if tot <= 0:        # v139: 実弾(BOX)が無ければ通知しない
            return
        lines.append("合計 %s円　締切 %s" % (f"{tot:,}", closed_hm))
        _push_async("🌟 %s 買い　%s（締切%s）" % (name, place, closed_hm), "\n".join(lines), ["star"], key=k)


def _push_j(hd, jcd, rno, closed_hm, jv, mins_left=None):
    """v146: J案の買いが決まった瞬間(締切約4〜6分前)に1回だけ通知。"""
    if not _PUSH_TOPIC or not _J_LIVE or (jv or {}).get("status") != "買い":
        return
    k = (hd, str(jcd), str(rno), "J")
    if k in _push_sent:
        return
    _push_sent.add(k)
    pk = jv.get("picks") or []
    place = "%s%sR" % (_VEN.get(int(jcd), str(jcd)), rno)
    lines = ["A・Bなし → 1号艇頭の3連単 %g倍未満を全部（%d点）" % (_J_ODDS_MAX, len(pk))]
    lines += ["3連単 %s（%g倍）" % (p.get("combo"), _fnum(p.get("odds"))) for p in pk]
    lines.append("合計 %s円　締切 %s%s" % (f"{len(pk) * _J_UNIT:,}", closed_hm,
                                          ("（あと約%d分）" % max(1, int(mins_left))) if mins_left is not None else ""))
    _push_async("🔷 J案 買い　%s（締切%s）" % (place, closed_hm), "\n".join(lines), ["large_blue_diamond"], key=k)


# ============ v165(2026-10-04 藤田「AFJE安 波乱BOXの買いめが出た時携帯に通知で知らせてほしい」) ============
#   今まで通知が無かった A案（安定型）・E案・F案 にもスマホ通知（ntfy）を付ける。J案・波乱BOX は v138/v146 から通知済み。
#   A案・E案 … 判定時（締切約7〜13分前）に「買い」が立った瞬間に1回。
#   F案     … v163 から締切約5分前の決定窓で決まるので、決まった瞬間に1回（全部下がって見送りなら送らない）。
#   判定・買い目・台帳・精算には一切触らない（通知を足すだけ）。戻すときは _PUSH_AEF = False。
_PUSH_AEF = True


def _push_pick_lines(picks, kind="3連単"):
    out = []
    for p in picks or []:
        o = p.get("odds")
        out.append("%s %s（%s倍）" % (kind, p.get("combo"), ("%g" % _fnum(o)) if o else "—"))
    return out


def _push_ae(hd, jcd, rno, closed_hm, uv_json, mins_left=None):
    """v165: 判定直後に呼ぶ。A案（安定型）・E案の買いが立っていればスマホへ通知。"""
    if not _PUSH_TOPIC or not _PUSH_AEF or not uv_json:
        return
    u = json.loads(uv_json) if isinstance(uv_json, str) else (uv_json or {})
    place = "%s%sR" % (_VEN.get(int(jcd), str(jcd)), rno)
    left = ("（あと約%d分）" % max(1, int(mins_left))) if mins_left is not None else ""
    # A案（安定型）: カードの「実際に買う」と同じ条件（_live_pending の plan=="A"）
    k = (hd, str(jcd), str(rno), "A")
    pk = u.get("picks") or []
    if u.get("dec_stable") == "買い" and _fnum(u.get("total")) > 0 and pk and not _a_gate_ng(u) and k not in _push_sent:
        _push_sent.add(k)
        lines = ["安定型 keyp≥10%%・キー%s号艇" % (u.get("key") or "?")] + _push_pick_lines(pk)
        tot = sum(_fnum(p.get("stake")) or 0 for p in pk)
        lines.append("合計 %s円　締切 %s%s" % (f"{int(tot):,}", closed_hm, left))
        _push_async("🟩 A案（安定型）買い　%s（締切%s）" % (place, closed_hm), "\n".join(lines), ["green_square"], key=k)
    # E案: form.flag（v142 案1の条件込み）
    fv = u.get("form") or {}
    k = (hd, str(jcd), str(rno), "E")
    if fv.get("flag") and fv.get("picks") and k not in _push_sent:
        _push_sent.add(k)
        lines = ["フォーメーション 1着1号艇・2着=展示最速とその内隣"] + _push_pick_lines(fv["picks"])
        tot = sum(_fnum(p.get("stake")) or _FORM_UNIT for p in fv["picks"])
        lines.append("合計 %s円　締切 %s%s" % (f"{int(tot):,}", closed_hm, left))
        _push_async("🟪 E案 買い　%s（締切%s）" % (place, closed_hm), "\n".join(lines), ["purple_square"], key=k)


def _push_f(hd, jcd, rno, closed_hm, fv, mins_left=None):
    """v165: F案の買いが決まった瞬間（締切約5分前）に1回だけ通知。"""
    if not _PUSH_TOPIC or not _PUSH_AEF or not _F_LIVE:
        return
    pk = (fv or {}).get("picks") or []
    if (fv or {}).get("status") == "見送り" or not pk:
        return
    k = (hd, str(jcd), str(rno), "F")
    if k in _push_sent:
        return
    _push_sent.add(k)
    place = "%s%sR" % (_VEN.get(int(jcd), str(jcd)), rno)
    lines = ["合成EV≥%.2f・%d〜%d倍" % (_F_EV, int(_F_LO), int(_F_HI))] + _push_pick_lines(pk)
    tot = _fnum(fv.get("total")) or len(pk) * _F_UNIT
    lines.append("合計 %s円　締切 %s%s" % (f"{int(tot):,}", closed_hm,
                                          ("（あと約%d分）" % max(1, int(mins_left))) if mins_left is not None else ""))
    _push_async("🟦 F案 買い　%s（締切%s）" % (place, closed_hm), "\n".join(lines), ["blue_square"], key=k)


# ============ v166(2026-10-06 藤田「また通知が来ない A案買い目だったのに」) ============
#   今までは「判定の瞬間」の1回だけ通知していたので、その瞬間に送れなかったら（ntfy側の一時エラー・
#   サーバーの再起動・切り替え中など）そのレースの通知は二度と出なかった。
#   1分ごとの見回りで、今日の台帳のうち「まだ締切前で、実弾の買いが立っているのに通知が成功していない」
#   レースを探して送る。送った・成功した、は (日付, 場, R, 案) ごとに覚えるので二重には送らない。
#   判定・買い目・台帳・精算には一切触らない。
def _push_sweep():
    if not _PUSH_TOPIC:
        return 0
    now = _tri_now()
    hd = now.strftime("%Y%m%d")
    try:
        rows = tri_load_recent()   # v172
    except Exception:
        return 0
    n = 0
    for r in rows:
        if r.get("date") != hd or r.get("status") == "settled" or not r.get("uv_json"):
            continue
        try:
            _hh, _mm = [int(x) for x in str(r.get("closed_at") or "").split(":")[:2]]
            _closed = now.replace(hour=_hh, minute=_mm, second=0, microsecond=0)
        except Exception:
            continue
        _ml = (_closed - now).total_seconds() / 60.0
        if _ml < 0.5:      # 締切を過ぎたものは送らない
            continue
        hm = _closed.strftime("%H:%M")
        jcd, rno, uvj = r["jcd"], r["rno"], r["uv_json"]
        try:
            u = json.loads(uvj)
        except Exception:
            continue
        b = len(_push_sent)
        for fn in (lambda: _push_buys(hd, jcd, rno, hm, uvj),
                   lambda: _push_ae(hd, jcd, rno, hm, uvj, _ml),
                   lambda: _push_f(hd, jcd, rno, hm, u.get("fplan") or {}, _ml)
                           if (u.get("fplan") or {}).get("status") not in ("候補", None) else None,
                   lambda: _push_j(hd, jcd, rno, hm, u.get("jplan") or {}, _ml),
                   lambda: _push_s(hd, jcd, rno, hm, u.get("splan") or {}, _ml),   # v256
                   lambda: _push_t(hd, jcd, rno, hm, u.get("tplan") or {}, _ml),   # v273
                   lambda: _push_o(hd, jcd, rno, hm, u.get("oplan") or {}, _ml),
                   lambda: _push_o_pre(hd, jcd, rno, hm, u.get("oplan") or {}, _ml),   # v212
                   lambda: _push_p(hd, jcd, rno, hm, u.get("pplan") or {}, _ml),   # v212
                   lambda: _push_iw(hd, jcd, rno, hm, u.get("ibwide") or {}, _ml),   # v251
                   lambda: _push_m3(hd, jcd, rno, hm, u.get("mplan") or {}, _ml),   # v220: M案3点版も見回りで送り直す
                   lambda: _push_mx(hd, jcd, rno, hm, u.get("mplan") or {}, _ml)):   # v239: 新M案
            try:
                fn()
            except Exception as _e:
                print("[push sweep]", _e, flush=True)
        n += len(_push_sent) - b
    return n


@app.get("/api/push/test")
def api_push_test():
    """v138: スマホに届くか確認するテスト通知。"""
    if not _PUSH_TOPIC:
        return JSONResponse({"ok": False, "msg": "NTFY_TOPIC が未設定です（Render の Environment に入れてください）"})
    ok = _push_send("🔔 テスト通知（ボートレースAI）",
                    "この通知が見えれば設定完了です。A案・E案・F案・J案・I案・波乱BOXの買いが出たら届きます。", ["bell"], 3)
    return JSONResponse({"ok": ok, "last": _push_log[-1] if _push_log else None})


@app.get("/api/relay/status")
def api_relay_status():
    """v229: boatrace.jp 中継の状況（設定の有無・成功/失敗数・直近40件）。"""
    return {"relay_set": bool(_BJ_RELAY_URL), "key_set": bool(_BJ_RELAY_KEY),
            "ok": _BJ_STAT["ok"], "ng": _BJ_STAT["ng"], "cache_hit": _BJ_STAT.get("hit", 0),   # v244
            "relay_host": (re.sub(r"^https?://([^/]+).*$", r"\1", _BJ_RELAY_URL) if _BJ_RELAY_URL else ""),
            "last": _BJ_STAT["last"][::-1]}


@app.get("/api/bi/status")
def api_bi_status():
    """v178: 公式直前情報の取得ログ（直近60件）。"""
    ok = sum(1 for x in _BI_LOG if (x.get("n_ex") or 0) >= 4)
    return JSONResponse({"n": len(_BI_LOG), "ok_with_ex": ok, "prefetch": dict(_BI_PF),   # v183
                         "log": _BI_LOG[-30:]})


@app.get("/api/bi/test")
def api_bi_test(jcd: int, rno: int, hd: str = ""):
    """v178: 指定レースの公式直前情報をその場で取得して結果を返す（キャッシュ無視）。"""
    hd = hd or dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y%m%d")
    res, info = _bi_get(hd, jcd, rno)
    return JSONResponse({"info": info, "result": res})


@app.get("/api/push/status")
def api_push_status():
    return JSONResponse({"topic_set": bool(_PUSH_TOPIC), "token_set": bool(_PUSH_TOKEN), "discord_set": bool(_PUSH_DISCORD), "server2": bool(_PUSH_SERVER2), "server": _PUSH_SERVER, "click": _PUSH_URL,
                         "sent_today": len(_push_sent), "ok_today": len(_push_ok),
                         "failed": [list(k) + [v] for k, v in _push_fail.items()],   # v166
                         "log": _push_log[-30:]})


def _tri_settle_rows(rows, data, now, hd):
    """v157: 1レースずつ精算する。1レースで例外が出ても、ほかのレースの精算は止めない。
    openapi(github.io)に結果がまだ無いレースがあれば、raw版も読んで結果が載っている方を使う。"""
    datas = data
    try:
        need = False
        for r in rows:
            if r.get("date") != hd or r.get("status") == "settled":
                continue
            try:
                cl = _tri_parse_closed(r.get("closed_at"), now.date())
                if cl is None or (now - cl).total_seconds() < 60:
                    continue
                rc = find_race(data, int(r["jcd"]), int(r["rno"])) if data else None
            except Exception:
                continue
            if rc is None or _payouts(rc)[1] is None:
                need = True
                break
        if need:
            raw = fetch_openapi_raw(hd)
            if raw:
                datas = [data, raw]
    except Exception as e:
        print("[settle] raw", e, flush=True)
    n = 0
    for r in rows:
        if r.get("date") != hd:
            continue
        try:
            n += _tri_settle_rows_core([r], datas, now, hd)
        except Exception as e:
            print("[settle] 精算エラー %s %sR: %r" % (r.get("jcd"), r.get("rno"), e), flush=True)
    return n


def _tri_settle_rows_core(rows, data, now, hd):
    """v140: 精算だけを取り出した関数(判定の周と、精算専用の周の両方から呼ぶ)。data=None でも公式ページで精算できる。"""
    n_changed = 0
    # 精算（確定レース）
    for r in rows:
        if r.get("date") != hd:
            continue
        if r.get("status") == "settled":
            _uvs = r.get("uv_json") or ""
            _rc0 = None
            if '"_rf_chk"' not in _uvs and _uvs.strip() not in ("", "{}"):
                # v203: 返還のあったレースは、返還を入れて1回だけ精算し直す（公式ページ精算・v203より前の精算の両方）
                _rc0 = _find_race_any(data, int(r["jcd"]), int(r["rno"]))
                if _rc0 is not None and _refunded_boats(_rc0) and _payouts(_rc0)[1] is not None:
                    print("[settle] 返還艇ありのため返還を入れて精算し直す", r.get("jcd"), r.get("rno"),
                          sorted(_refunded_boats(_rc0)), flush=True)
                    r["status"] = "pending"
                elif (_rc0 is not None and _payouts(_rc0)[1] is not None and "refunds" in (_rc0.get("result") or {})
                      and '"_settle_src": "official"' not in _uvs):
                    try:   # 返還なしを確認できたレースは印だけ付けて、次の周から見ない
                        _u9 = json.loads(_uvs); _u9["_rf_chk"] = 1
                        r["uv_json"] = json.dumps(_u9, ensure_ascii=False); n_changed += 1
                    except Exception:
                        pass
            if r.get("status") == "settled" and '"_settle_src": "official"' not in _uvs:
                continue
        if r.get("status") == "settled":
            # v129: 公式ページで先に精算したレースは、openapi に結果が載ったら突き合わせる
            if _rc0 is None:
                _rc0 = _find_race_any(data, int(r["jcd"]), int(r["rno"]))
            _, _t0 = _payouts(_rc0) if _rc0 is not None else (None, None)
            if _t0 is None:
                continue
            if str(_t0[0]) == str(r.get("win_combo")):
                try:
                    _u0 = json.loads(r.get("uv_json") or "{}")
                    _u0["_settle_src"] = "official_ok"
                    try:
                        _lr0 = _lane_real(_rc0, (_u0.get("key") or {}).get("frame"), _u0.get("honmei"))
                        if _lr0:
                            _ln0 = _u0.get("lane") or {}
                            _lr0["changed"] = bool(_ln0.get("known") and _ln0.get("text") and _ln0["text"] != _lr0["text"])
                            _u0["lane_real"] = _lr0
                    except Exception:
                        pass
                    r["uv_json"] = json.dumps(_u0, ensure_ascii=False)
                    n_changed += 1
                except Exception:
                    pass
                continue
            print("[settle] 公式ページとopenapiの結果が違うため精算し直す", r.get("jcd"), r.get("rno"),
                  r.get("win_combo"), _t0[0], flush=True)
            r["status"] = "pending"
        rc = _find_race_any(data, int(r["jcd"]), int(r["rno"]))
        _src_official = False
        if rc is None or _payouts(rc)[1] is None:
            # v129: 締切から1分過ぎても openapi に結果が無ければ公式の結果ページを読む
            _cl = _tri_parse_closed(r.get("closed_at"), now.date())
            if _cl is not None and (now - _cl).total_seconds() >= 60:
                rc2 = _race_with_result(rc, hd, int(r["jcd"]), int(r["rno"]))
                if rc2 is not None and (rc2.get("result") or {}).get("_src") == "official":
                    rc = rc2; _src_official = True
        if rc is None:
            continue
        _, tri = _payouts(rc)
        if tri is None:
            continue
        win_combo, pay = tri[0], float(tri[1])
        try:
            picks = json.loads(r.get("picks_json") or "[]")
        except Exception:
            picks = []
        r["win_combo"] = win_combo
        _rf3 = _refunded_boats(rc)   # v203: 返還艇
        if r["decision"] == "買い":
            ret = 0.0; hit = 0
            for p in picks:
                if _rf3 and any(b in _rf3 for b in _combo_boats(p.get("combo"))):
                    ret += (p.get("stake", 0) or 0)   # v203: 返還
                    continue
                if p.get("combo") == win_combo:
                    hit = 1; ret += (p.get("stake", 0) or 0) * (pay / 100.0)
            r["hit"] = hit; r["payout"] = int(pay) if hit else 0; r["ret"] = int(ret)
        else:
            sret = 0.0; shit = 0
            for p in picks:
                if p.get("combo") == win_combo:
                    shit = 1; sret += 100 * (pay / 100.0)
            r["shadow_hit"] = shit; r["shadow_ret"] = int(sret)
        # 過小評価キーの精算: 買い目があれば常に計算(≥40/≥55 両モデルで共用。組・金額は同一)
        try:
            uv = json.loads(r.get("uv_json") or "{}")
        except Exception:
            uv = {}
        if uv.get("picks"):
            uret = 0.0; uhit = 0
            for p in uv.get("picks", []):
                if _rf3 and any(b in _rf3 for b in _combo_boats(p.get("combo"))):
                    uret += (p.get("stake", 0) or 0)   # v203: 返還
                    continue
                if p.get("combo") == win_combo:
                    uhit = 1; uret += (p.get("stake", 0) or 0) * (pay / 100.0)
            r["uv_hit"] = uhit; r["uv_ret"] = int(uret)
        # 🌟希少・波乱の目の精算(記録のみ・実運用に影響なし)
        for _rf in ("rare", "rare20"):      # v70: ≤20%拡張版も同じ方法で精算
            rr = uv.get(_rf) or {}
            if rr.get("flag") and rr.get("picks"):
                rhit = 0; rret = 0.0
                for p in rr["picks"]:
                    if p.get("combo") == win_combo:
                        rhit = 1; rret += (p.get("stake", 0) or 0) * (pay / 100.0)
                rr["hit"] = rhit; rr["ret"] = int(rret)
                # v126: BOX 2種の精算(2連単は2連単の払戻、3連単は3連単の払戻)
                _exp6, _ = _payouts(rc)
                for _bk in ("box2", "box4"):
                    bx = rr.get(_bk) or {}
                    if not bx.get("picks"):
                        continue
                    src = _exp6 if bx.get("type") == "2連単" else (win_combo, pay)
                    if src is None:
                        continue
                    bh = 0; bret = 0.0
                    for p in bx["picks"]:
                        if p.get("combo") == src[0]:
                            bh = 1; bret += (p.get("stake", 0) or 0) * (float(src[1]) / 100.0)
                    bx["hit"] = bh; bx["ret"] = int(bret)
                    if bx.get("cut_picks"):   # v209: 外した安い目の紙の数字
                        ch = 0; cret = 0.0
                        for p in bx["cut_picks"]:
                            if p.get("combo") == src[0]:
                                ch = 1; cret += (p.get("stake", 0) or 0) * (float(src[1]) / 100.0)
                        bx["cut_hit"] = ch; bx["cut_ret"] = int(cret)
                    rr[_bk] = bx
                uv[_rf] = rr
        # 中オッズEV(記録のみ)の精算
        mv = uv.get("midev") or {}
        if mv.get("picks"):
            mhit = 0; mret = 0.0
            for p in mv["picks"]:
                if p.get("combo") == win_combo:
                    mhit = 1; mret += (p.get("stake", 0) or 0) * (pay / 100.0)
            mv["hit"] = mhit; mv["ret"] = int(mret); uv["midev"] = mv
        # v119: E2/F2/D2案(記録のみ)の精算。買い目があれば当否を付ける(E2は見送りでも比較用に付ける)。
        for _k2 in ("form2", "fplan2", "droi2"):
            v2 = uv.get(_k2) or {}
            if v2.get("picks"):
                h2_ = 0; r2_ = 0.0
                for p in v2["picks"]:
                    if p.get("combo") == win_combo:
                        h2_ = 1; r2_ += (p.get("stake", 0) or 0) * (pay / 100.0)
                v2["hit"] = h2_; v2["ret"] = int(r2_); uv[_k2] = v2
        # D案(並行検証)の精算
        dv = uv.get("droi") or {}
        if dv.get("picks"):
            dhit = 0; dret = 0.0
            for p in dv["picks"]:
                if p.get("combo") == win_combo:
                    dhit = 1; dret += (p.get("stake", 0) or 0) * (pay / 100.0)
            dv["hit"] = dhit; dv["ret"] = int(dret); uv["droi"] = dv
        # v110: I案(単勝)の精算
        iv0 = uv.get("iplan") or {}
        if iv0.get("flag"):
            wp = _win_pay(rc, iv0.get("boat"))
            if wp is not None:
                iv0["hit"] = 1 if wp > 0 else 0
                iv0["ret"] = int(_I_UNIT * wp / 100.0)
                uv["iplan"] = iv0
        # v123: I2/I3/I4(I案の艇を1着にした2連単・3連単)の精算
        ix0 = uv.get("ixplan") or {}
        if ix0:
            _exp, _trp = _payouts(rc)
            uv["ixplan"] = _ix_settle(ix0, _exp, _trp)
        ib0 = uv.get("ibplan") or {}   # v164: I案フォーメーション（記録）の精算
        if ib0.get("form"):
            try:
                _exp2, _trp2 = _payouts(rc)
                ib0["form"] = _ib_form_settle(ib0["form"], _exp2, _trp2); uv["ibplan"] = ib0
            except Exception as _be:
                print("[I案 form settle]", _be, flush=True)
        # v108: G案の精算。締切後まで「候補」のままだったレースは時間切れの見送りにする。
        gv8 = uv.get("gplan") or {}
        if gv8.get("status") == "候補":
            gv8 = dict(gv8, status="見送り", reason="決定の時刻に判定が回らなかった（時間切れ）")
        if gv8.get("status") == "買い" and gv8.get("picks"):
            ghit8 = 0; gret8 = 0.0
            for p in gv8["picks"]:
                if p.get("combo") == win_combo:
                    ghit8 = 1; gret8 += (p.get("stake", 0) or 0) * (pay / 100.0)
            gv8["hit"] = ghit8; gv8["ret"] = int(gret8)
        if gv8.get("g0_picks"):   # v122: 元のG案(記録のみ)の精算
            g0h = 0; g0r = 0.0
            for p in gv8["g0_picks"]:
                if p.get("combo") == win_combo:
                    g0h = 1; g0r += (p.get("stake", 0) or 0) * (pay / 100.0)
            gv8["g0_hit"] = g0h; gv8["g0_ret"] = int(g0r)
        if gv8:
            uv["gplan"] = gv8
        # v146: J案の精算
        if uv.get("jplan"):
            uv["jplan"] = _j_settle(uv.get("jplan"), win_combo, pay)
        if uv.get("splan"):   # v256 S案
            uv["splan"] = _j_settle(uv.get("splan"), win_combo, pay)
        if uv.get("oplan"):   # v206: O案
            uv["oplan"] = _o_pre_settle(_j_settle(uv.get("oplan"), win_combo, pay), win_combo, pay)   # v235b: 見込み9点も
        if uv.get("pplan"):   # v207: P案（検証中）
            uv["pplan"] = _j_settle(uv.get("pplan"), win_combo, pay)
            if isinstance(uv["pplan"], dict) and uv["pplan"]:
                uv["pplan"]["pay3"] = pay   # v265: 3連単の払戻（100円あたり）を残す
            _b3 = (uv["pplan"] or {}).get("box3")
            if isinstance(_b3, dict) and _b3.get("picks"):   # v219: 3BOX版（記録のみ）の精算
                _h3 = [p for p in _b3["picks"] if p.get("combo") == win_combo]
                _b3["hit"] = 1 if _h3 else 0
                _b3["ret"] = int(sum((p.get("stake", 0) or 0) * (pay / 100.0) for p in _h3))
            for _sk in ("rec4", "nag", "fav8", "a2", "noex"):   # v236 / v270: fav8＝一番人気8倍未満で見送った分（記録のみ）: 展示1号艇4位以下の3BOX・2頭流し×1号艇B級（どちらも記録のみ）
                _sb = (uv["pplan"] or {}).get(_sk)
                if isinstance(_sb, dict) and _sb.get("picks"):
                    _hs = [p for p in _sb["picks"] if p.get("combo") == win_combo]
                    _sb["hit"] = 1 if _hs else 0
                    _sb["ret"] = int(sum((p.get("stake", 0) or 0) * (pay / 100.0) for p in _hs))
        if uv.get("kplan"):   # v147: K案の精算(J案と同じ形)
            uv["kplan"] = _j_settle(uv.get("kplan"), win_combo, pay)
        if uv.get("ibplan"):   # v154: 新I案の精算
            uv["ibplan"] = _ib_settle(uv.get("ibplan"), win_combo, pay, rc)
        if uv.get("ibwide"):   # v208: I案2着広げ（検証中）
            uv["ibwide"] = _j_settle(uv.get("ibwide"), win_combo, pay)
        if _ORIG_REC and rc is not None and not uv.get("orig"):   # v202: 周回展示の記録（対応する場だけ）
            try:
                if int(r.get("jcd")) in _ORIG_SITES:
                    _og = _orig_rec(int(r.get("jcd")), rc)
                    if _og:
                        uv["orig"] = _og
            except Exception as _oe:
                print("[orig settle]", _oe, flush=True)
        if uv.get("lplan"):   # v150: L案の精算(J案と同じ形)
            uv["lplan"] = _j_settle(uv.get("lplan"), win_combo, pay)
        if uv.get("tplan"):   # v272: T案（記録のみ）
            uv["tplan"] = _j_settle(uv.get("tplan"), win_combo, pay)
        if uv.get("tcplan"):   # v277: T案 進入コース版（記録のみ）
            uv["tcplan"] = _j_settle(uv.get("tcplan"), win_combo, pay)
        if uv.get("mplan"):   # v185: M案の精算(J案と同じ形・点ごとに金額が違ってもよい)
            uv["mplan"] = _j_settle(uv.get("mplan"), win_combo, pay)
            _t3 = dict((uv["mplan"] or {}).get("t3") or {})
            if _t3.get("picks"):   # v185c: 3点版の精算
                _t3["hit"] = 1 if any(p.get("combo") == win_combo for p in _t3["picks"]) else 0
                _t3["ret"] = int(sum((p.get("stake", 0) or 0) * (pay / 100.0) for p in _t3["picks"] if p.get("combo") == win_combo))
                uv["mplan"]["t3"] = _t3
            if _t3.get("picks_all"):   # v267: 3点全部（比較用・記録のみ）
                _t3["hit_all"] = 1 if any(p.get("combo") == win_combo for p in _t3["picks_all"]) else 0
                _t3["ret_all"] = int(sum((p.get("stake", 0) or 0) * (pay / 100.0) for p in _t3["picks_all"] if p.get("combo") == win_combo))
                uv["mplan"]["t3"] = _t3
        # v100: F案(改良モデル×市場の合成EV)の精算
        fv = uv.get("fplan") or {}
        if fv.get("status") == "候補":   # v163: 決定窓に回らなかった
            fv = dict(fv, status="見送り", decision="見送り", picks=[], drop=fv.get("cand") or [],
                      reason="決定の時刻に判定が回らなかった（時間切れ）")
            uv["fplan"] = fv
        if fv.get("drop"):   # v163: 締切前に下がって外した組の仮の結果（紙の数字）
            dh = 0; dr = 0.0
            for p in fv["drop"]:
                if p.get("combo") == win_combo:
                    dh = 1; dr += (p.get("stake", 0) or 0) * (pay / 100.0)
            fv["drop_hit"] = dh; fv["drop_ret"] = int(dr); uv["fplan"] = fv
        if fv and "band_out" in fv:   # v175: 3連単の払戻(100円あたり)を残す（内訳の集計用）
            fv["pay3"] = pay; uv["fplan"] = fv
        if fv.get("band_out"):   # v175: 10〜20倍の外で買わなかった点の仮の結果（紙の数字）
            bh = 0; br = 0.0
            for p in fv["band_out"]:
                if p.get("combo") == win_combo:
                    bh = 1; br += (p.get("stake", 0) or 0) * (pay / 100.0)
            fv["band_hit"] = bh; fv["band_ret"] = int(br); uv["fplan"] = fv
        if fv.get("multi"):   # v200: 帯の点が2点以上で買わなかったレースの仮の結果（紙の数字）
            mh = 0; mr = 0.0
            for p in fv["multi"]:
                if p.get("combo") == win_combo:
                    mh = 1; mr += (p.get("stake", 0) or 0) * (pay / 100.0)
            fv["multi_hit"] = mh; fv["multi_ret"] = int(mr); uv["fplan"] = fv
        if fv.get("picks"):
            fhit = 0; fret = 0.0
            for p in fv["picks"]:
                if p.get("combo") == win_combo:
                    fhit = 1; fret += (p.get("stake", 0) or 0) * (pay / 100.0)
            fv["hit"] = fhit; fv["ret"] = int(fret); uv["fplan"] = fv
        # v92: 仮説H2の精算(記録のみ)
        hv = uv.get("h2") or {}
        if hv.get("flag") and hv.get("picks"):
            hhit = 0; hret = 0.0
            for p in hv["picks"]:
                if p.get("combo") == win_combo:
                    hhit = 1; hret += (p.get("stake", 0) or 0) * (pay / 100.0)
            hv["hit"] = hhit; hv["ret"] = int(hret); uv["h2"] = hv
        # v95: E案フォーメーションの精算。ゲート不通過のレースも picks があれば精算して比較できるようにする。
        gv = uv.get("form") or {}
        if gv.get("picks"):
            ghit = 0; gret = 0.0
            for p in gv["picks"]:
                if p.get("combo") == win_combo:
                    ghit = 1; gret += (p.get("stake", 0) or 0) * (pay / 100.0)
            gv["hit"] = ghit; gv["ret"] = int(gret)
            if gv.get("picks_all"):   # v141: 8点で買っていた場合の当否(比べる用・記録のみ)
                gv["hit8"] = 1 if any(p.get("combo") == win_combo for p in gv["picks_all"]) else 0
                gv["ret8"] = int(sum((p.get("stake", 0) or 0) * (pay / 100.0)
                                     for p in gv["picks_all"] if p.get("combo") == win_combo))
            uv["form"] = gv
        # v94: 市場の1号1着プライス(記録のみ)の精算。1号艇が1着なら合成単勝オッズ倍が返る。
        kv = uv.get("mkt1") or {}
        if kv.get("flag") and kv.get("syn"):
            khit = 1 if str(win_combo).startswith("1-") else 0
            kv["hit"] = khit
            kv["ret"] = int(_MKT1_UNIT * float(kv["syn"])) if khit else 0
            uv["mkt1"] = kv
        # v93: 1着1号艇固定(記録のみ)の精算。ゲートを通らなかったレースも second から精算して、
        #      「EVゲートが効いているか」を後から同じ土俵で比べられるようにする。
        for _ff in ("fix1", "fix1ex"):
            fv = uv.get(_ff) or {}
            sec = fv.get("second") or []
            if sec:
                combos = ["1-%d-%d" % (s, t) for s in sec for t in range(2, 7) if t != s]
                fhit = 1 if win_combo in combos else 0
                fv["n"] = len(combos)
                fv["hit"] = fhit
                fv["ret"] = int(_FIX1_UNIT * (pay / 100.0)) if fhit else 0
                uv[_ff] = fv
        # v203: 返還艇を含む点の返金を、全部の案の精算に足す（hit は 0 のまま・refund に金額）。
        if uv and _rf3:
            for _k3, _v3 in list(uv.items()):
                if isinstance(_v3, dict) and _k3 not in ("iplan", "fix1", "fix1ex", "mkt1"):
                    _apply_refunds(_v3, _rf3)
            _iv3 = uv.get("iplan") or {}
            if _iv3.get("flag") and str(_iv3.get("boat")) in set(str(b) for b in _rf3):
                _iv3["hit"] = 0; _iv3["ret"] = int(_I_UNIT); _iv3["refund"] = int(_I_UNIT); uv["iplan"] = _iv3
        if uv and not _src_official:
            uv["_rf_chk"] = 1          # v203: 返還を見て精算した印（もう精算し直さない）
            if uv.get("_settle_src") == "official":
                uv["_settle_src"] = "official_ok"
        # 本番進入(スタート直前に確定)を記録。展示との食い違いが後から検証できる。
        if uv:
            try:
                lr = _lane_real(rc, (uv.get("key") or {}).get("frame"), uv.get("honmei"))
            except Exception:
                lr = None
            if lr:
                ln = uv.get("lane") or {}
                lr["changed"] = bool(ln.get("known") and ln.get("text") and ln["text"] != lr["text"])
                uv["lane_real"] = lr
            if _src_official:
                uv["_settle_src"] = "official"
            r["uv_json"] = json.dumps(uv, ensure_ascii=False)
        r["status"] = "settled"
        n_changed += 1
    return n_changed

def tri_judge_cycle():
    now = _tri_now()
    hd = now.strftime("%Y%m%d")
    day0 = now.date()
    try:
        data = fetch_openapi(hd)
    except Exception:
        return 0
    if not data:
        return 0
    with _tri_lock:
        rows = tri_load_recent()   # v172: 今日の行しか触らないので直近ファイルだけ
        seen = {(r["date"], r["jcd"], r["rno"]) for r in rows}
        made = 0
        for jcd in range(1, 25):
            for rno in range(1, 13):
                key = (hd, str(jcd), str(rno))
                if key in seen:
                    continue
                rc = find_race(data, jcd, rno)
                if rc is None:
                    continue
                _, tri = _payouts(rc)
                if tri is not None:
                    continue
                closed = _tri_parse_closed(_tri_closed_at(rc), day0)
                if closed is None:
                    continue
                mins = (closed - now).total_seconds() / 60.0
                if not (_TRI_WIN_LO <= mins <= _TRI_WIN_HI):
                    continue
                # v65: 展示進入(直前情報)がまだ出ていないうちは判定を先送りする。
                #   7分前になっても出なければ、そのとき進入なしで判定する(記録に lane_known=False)。
                # v157: openapi の直前情報が遅れていても、公式の直前情報が出ていればそれで判定する
                rc = _rc_live_preview(rc, hd, jcd, rno)
                if (not _lane_known(rc)) and mins > _TRI_LANE_FALLBACK:
                    continue
                boats = extract_boats(rc)
                if sum(1 for b in boats if b.get("nat") is not None) < 4:
                    rows.append({"ts": now.strftime("%Y-%m-%d %H:%M:%S"), "date": hd, "jcd": jcd, "rno": rno,
                                 "closed_at": closed.strftime("%H:%M"), "decision": "見送り", "stars": 1,
                                 "conf": 0, "honmei": "", "picks_json": "[]", "total": 0,
                                 "reason": "直前データ不足のため見送り。", "status": "pending",
                                 "win_combo": "", "hit": "", "payout": "", "ret": "", "shadow_hit": "", "shadow_ret": ""})
                    seen.add(key); made += 1
                    continue
                odds_map = fetch_trifecta_odds(jcd, rno, hd)
                # v90: 取得済みの120点をそのまま保存(追加のスクレイプなし)
                if odds_map:
                    try:
                        _odds_save(hd, jcd, rno, odds_map)
                    except Exception as _e:
                        print("[odds3t]", _e, flush=True)
                res = trifecta_pick(boats, odds_map)
                picks = res["picks"] if res["decision"] == "買い" else _tri_top_combos(boats, 3, odds_map)
                # 過小評価キー判定も同時に実施（同じオッズを再利用）
                try:
                    uv = undervalue_pick(rc, odds_map)
                    _r20 = _rare_upset_pick(rc, thr=20.0)
                    if _RBOX_CUT and (_r20 or {}).get("flag") and (_r20 or {}).get("ex_skip") is False:   # v209: 安い目を外す
                        try:
                            _exm20 = fetch_exacta_odds(jcd, rno, hd) or {}
                        except Exception:
                            _exm20 = {}
                        _r20 = _rbox_cut(_r20, odds_map, _exm20)
                    _pw2v = _pw2_rec(boats, hd, jcd, rno)   # v255: 1回だけ計算して記録とズレBOXに使う
                    _r20 = _rbox_zure(_r20, odds_map, _pw2v, hd)
                    _mv0 = _midev_with_cap(rows, hd, boats, odds_map)
                    # v155: J・K・L案を判定時に決める
                    _now_s0 = now.strftime("%Y-%m-%d %H:%M:%S")
                    _h2v0 = h2_pick(uv, odds_map)
                    _jv0 = _j_start(_r20, odds_map)
                    _kv0 = ({"status": "候補"} if _K_EVAL else {})
                    _lv0 = _l_start(uv, _mv0)
                    _odds_ok0 = bool(odds_map) and len(odds_map) >= 100
                    if _JKL_AT_JUDGE and _odds_ok0:
                        try:
                            if _J_LIVE and _jv0.get("status") == "候補":
                                _jv0 = _j_decide(_jv0, odds_map, _now_s0)
                            if _K_EVAL:
                                _psk0 = (_pos_probs(hd) or {}).get("%d_%d" % (int(jcd), int(rno)))
                                _kv0 = _k_decide(_kv0, rc, odds_map, _psk0, _now_s0, _h2v0)
                            if _L_EVAL and _lv0.get("status") == "候補":
                                _lv0 = _l_decide(_lv0, odds_map, _now_s0)
                        except Exception as _jke:
                            print("[JKL at judge]", _jke, flush=True)
                    uv_json = json.dumps({"decision": uv["decision"],
                                          "dec40": uv.get("dec40"), "dec55": uv.get("dec55"),
                                          "dec_stable": uv.get("dec_stable"),
                                          "a_gate": uv.get("a_gate"),   # v176: v168ゲートを判定時に保存（保存漏れでゲートが効いていなかった）
                                          "dec_kp6": uv.get("dec_kp6"), "dec_kp7": uv.get("dec_kp7"),
                                          "dec_m50": uv.get("dec_m50"), "dec_m60": uv.get("dec_m60"),
                                          "dec_kp8": uv.get("dec_kp8"), "dec_conf20": uv.get("dec_conf20"),
                                          "dec40_ex": uv.get("dec40_ex"),
                                          "dec40_calm": uv.get("dec40_calm"),
                                          "dec40_ev12": uv.get("dec40_ev12"),
                                          "dec40_ev13": uv.get("dec40_ev13"),
                                          "dec40_lane": uv.get("dec40_lane"),
                                          "lane": uv.get("lane"),
                                          "stars": uv["stars"],
                                          "honmei": uv["honmei"], "key": uv["key"], "picks": uv["picks"],
                                          "picks_all": uv.get("picks_all"),
                                          "total": uv["total"], "basket_ev": uv["basket_ev"],
                                          "basket_ev8": uv.get("basket_ev8"),
                                          "reason": uv["reason"], "rare": _rare_upset_pick(rc),
                                          "rare20": _r20,
                                          "jplan": _jv0,   # v146 J案（v155 判定時に決定）
                                          "splan": (_s_pick(rc, hd, jcd, rno, odds_map, data) if _S_LIVE else {}),   # v256 S案（AIモデル）
                                          "oplan": (_o_start(uv.get("lane"), odds_map, rc) if _O_LIVE else {}),   # v206 O案（候補→決定窓で決める）
                                          "pplan": (_p_start(uv.get("lane"), odds_map, rc) if _P_EVAL else {}),   # v207b: 仮のBOXも   # v207 P案（検証中・金額に数えない）
                                          "kplan": _kv0,   # v147 K案（v155 判定時に決定）
                                          "midev": _mv0,
                                          "lplan": _lv0,   # v150 L案（v155 判定時に決定）
                                          "tplan": (_t_gate(_t_rec277(rc, _t_pick(rc, odds_map)), rc, odds_map) if _T_EVAL else {}),   # v272 T案（記録のみ）
                                          "tcplan": (_tc_pick(rc, odds_map) if (_T_EVAL and _T_REC277) else {}),   # v277 進入コース版（記録のみ）
                                          "mplan": (_m_pick(rc, odds_map) if _M_EVAL else {}),   # v185 M案（当てやすいレース・記録のみ）
                                          "ibplan": (_ibv0 := (_ib_pick(boats, odds_map) if _IB_LIVE else {})),   # v154 新I案
                                          "ibwide": (_iw_from_ib(_ibv0, odds_map) if _IW_EVAL else {}),   # v208 I案2着広げ（検証中）
                                          "droi": bestroi_pick(boats, odds_map),
                                          "fplan": _f_hold(_f_with_exh(_f_safe(rc, boats, odds_map), boats)),   # v163: 候補にして決定窓で決める / v175: 展示1位を記録
                                          "gplan": _g_start(odds_map),
                                          "iplan": i_pick(boats),
                                          "ixplan": ix_pick(boats, i_pick(boats)),   # v123
                                          "a_exh12": _exh_top2(boats),   # v174: 展示1〜2位の枠（A案「頭が展示1〜2位の点だけ」記録用）
                                          "h2": _h2v0,
                                          "form": _form_evcut(formation_pick(boats, odds_map, _rc_wave(rc))),   # v214: EV1.0未満の点は買わない
                                          "form2": _v2_safe(formation_pick_v2, rc, boats, odds_map),   # v119 記録のみ
                                          "fplan2": _v2_safe(f_pick_v2, rc, boats, odds_map),          # v119 記録のみ
                                          "droi2": _v2_safe(bestroi_pick_v2, rc, boats, odds_map),     # v119 記録のみ
                                          "mkt1": mkt1_view(boats, odds_map),
                                          "fix1": fix1_pick(boats, odds_map, "pw"),
                                          "fix1ex": fix1_pick(boats, odds_map, "ex"),
                                          # v173: 同じ場の今日それまでの1号艇1着（A案の見送り候補・記録のみ）
                                          "a_vrate": _a_vrate({}, [x for x in rows if x.get("date") == hd], {"jcd": jcd, "closed_at": closed.strftime("%H:%M")}),
                                          "pw2": _pw2v},   # v202 / v255: 新モデルの1着確率（記録のみ）
                                         ensure_ascii=False)
                except Exception:
                    uv_json = ""
                rows.append({"ts": now.strftime("%Y-%m-%d %H:%M:%S"), "date": hd, "jcd": jcd, "rno": rno,
                             "closed_at": closed.strftime("%H:%M"), "decision": res["decision"],
                             "stars": res["stars"], "conf": res["conf"], "honmei": res["honmei"],
                             "picks_json": json.dumps(picks, ensure_ascii=False),
                             "total": res.get("total", 0), "reason": res["reason"], "status": "pending",
                             "win_combo": "", "hit": "", "payout": "", "ret": "", "shadow_hit": "", "shadow_ret": "",
                             "uv_json": uv_json, "uv_hit": "", "uv_ret": ""})
                seen.add(key); made += 1
                try:
                    _push_buys(hd, jcd, rno, closed.strftime("%H:%M"), uv_json)   # v138: スマホ通知
                except Exception as _pe:
                    print("[push]", _pe, flush=True)
                try:   # v165: A案・E案の買いも通知
                    _push_ae(hd, jcd, rno, closed.strftime("%H:%M"), uv_json, (closed - now).total_seconds() / 60.0)
                except Exception as _pe:
                    print("[push AE]", _pe, flush=True)
                # v155: 判定時に決まったJ・K・L・M3・O・P案の買いも、この時点で通知
                # v220: 1つの通知でエラーが出ても他の案（M案3点版など）の通知が止まらないよう、案ごとに分ける
                try:
                    _uvp = json.loads(uv_json) if uv_json else {}
                except Exception:
                    _uvp = {}
                _ml = (closed - now).total_seconds() / 60.0
                _hm = closed.strftime("%H:%M")
                for _cond, _fn, _nm in (
                        (lambda: (_uvp.get("jplan") or {}).get("status") == "買い", lambda: _push_j(hd, jcd, rno, _hm, _uvp["jplan"], _ml), "J"),
                        (lambda: (_uvp.get("splan") or {}).get("status") == "買い", lambda: _push_s(hd, jcd, rno, _hm, _uvp["splan"], _ml), "S"),   # v256
                        (lambda: (_uvp.get("tplan") or {}).get("status") == "買い", lambda: _push_t(hd, jcd, rno, _hm, _uvp["tplan"], _ml), "T"),   # v273
                        (lambda: (_uvp.get("kplan") or {}).get("status") == "買い", lambda: _push_k(hd, jcd, rno, _hm, _uvp["kplan"], _ml), "K"),
                        (lambda: (_uvp.get("lplan") or {}).get("status") == "買い", lambda: _push_l(hd, jcd, rno, _hm, _uvp["lplan"], _ml), "L"),
                        (lambda: ((_uvp.get("mplan") or {}).get("t3") or {}).get("ok"), lambda: _push_m3(hd, jcd, rno, _hm, _uvp["mplan"], _ml), "M3"),   # v185c
                        (lambda: _mx_norm(((_uvp.get("mplan") or {}).get("t3") or {})).get("ok"), lambda: _push_mx(hd, jcd, rno, _hm, _uvp["mplan"], _ml), "MX"),   # v239
                        (lambda: (_uvp.get("oplan") or {}).get("pre") == "買い", lambda: _push_o_pre(hd, jcd, rno, _hm, _uvp["oplan"], _ml), "O"),   # v211
                        (lambda: (_uvp.get("pplan") or {}).get("status") == "候補", lambda: _push_p(hd, jcd, rno, _hm, _uvp["pplan"], _ml), "P"),   # v212
                        (lambda: (_uvp.get("ibwide") or {}).get("status") == "買い", lambda: _push_iw(hd, jcd, rno, _hm, _uvp["ibwide"], _ml), "IW")):   # v251
                    try:
                        if _cond():
                            _fn()
                    except Exception as _pe:
                        print("[push %s]" % _nm, _pe, flush=True)
        # v108: G案の決定(判定済み・候補のレースを締切4〜6分前にもう一度オッズを取って決める)
        for r in rows:
            if r.get("status") == "settled" or r.get("date") != hd or not r.get("uv_json"):
                continue
            try:
                _uvg = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            _gv = _uvg.get("gplan") or {}
            _jv = _uvg.get("jplan") or {}   # v146: J案も同じ決定窓・同じオッズ取得で決める
            _kv = _uvg.get("kplan") or {}   # v147: K案も
            _lv = _uvg.get("lplan") or {}   # v150: L案も
            _ov = _uvg.get("oplan") or {}   # v206: O案も
            _need_o = (_O_LIVE and _ov.get("status") == "候補")
            _pv = _uvg.get("pplan") or {}   # v207: P案（検証中）も
            _need_p = (_P_EVAL and _pv.get("status") == "候補")
            _need_g = (_gv.get("status") == "候補")
            _need_j = (_J_LIVE and _jv.get("status") == "候補")
            _need_k = (_K_EVAL and _kv.get("status") == "候補")
            _need_l = (_L_EVAL and _lv.get("status") == "候補")
            _fv = _uvg.get("fplan") or {}   # v163: F案も
            _need_f = (_fv.get("status") == "候補")
            if not (_need_g or _need_j or _need_k or _need_l or _need_f or _need_o or _need_p):
                continue
            try:
                _hh, _mm = [int(x) for x in str(r.get("closed_at") or "").split(":")[:2]]
                _closed = now.replace(hour=_hh, minute=_mm, second=0, microsecond=0)
            except Exception:
                continue
            _mins = (_closed - now).total_seconds() / 60.0
            if _mins > _G_HI:
                continue
            _now_s = now.strftime("%Y-%m-%d %H:%M:%S")
            if _mins < _G_LATE:
                if _need_g:
                    _gv = dict(_gv, status="見送り", reason="決定の時刻に判定が回らなかった（時間切れ）", t1=_now_s)
                if _need_j:
                    _jv = dict(_jv, status="見送り", reason="決定の時刻に判定が回らなかった（時間切れ）", t1=_now_s)
                if _need_k:
                    _kv = dict(_kv, status="見送り", reason="決定の時刻に判定が回らなかった（時間切れ）", t1=_now_s)
                if _need_l:
                    _lv = dict(_lv, status="見送り", reason="決定の時刻に判定が回らなかった（時間切れ）", t1=_now_s)
                if _need_o:
                    _ov = dict(_ov, status="見送り", reason="決定の時刻に判定が回らなかった（時間切れ）", t1=_now_s)
                if _need_p:
                    _pv = dict(_pv, status="見送り", reason="決定の時刻に判定が回らなかった（時間切れ）", t1=_now_s)
                if _need_f:
                    _fv = dict(_fv, status="見送り", decision="見送り", picks=[], drop=_fv.get("cand") or [],
                               reason="決定の時刻に判定が回らなかった（時間切れ）", t1=_now_s)
            else:
                try:
                    _om = fetch_trifecta_odds(int(r["jcd"]), int(r["rno"]), hd)
                except Exception:
                    _om = None
                if _need_g:
                    _gv = _g_decide(_gv, _om, _now_s)
                if _need_f:
                    try:
                        _fv = _f_decide(_fv, _om, _now_s)
                    except Exception as _fe:
                        print("[F案 v163]", _fe, flush=True)
                        _fv = dict(_fv, status="見送り", decision="見送り", picks=[], drop=_fv.get("cand") or [],
                                   reason="F案の決定でエラー", t1=_now_s)
                    try:
                        _push_f(hd, r["jcd"], r["rno"], r.get("closed_at") or "", _fv, _mins)   # v165: スマホ通知
                    except Exception as _pe:
                        print("[push F]", _pe, flush=True)
                if _need_p:
                    _hold276 = bool(_P_V276 and _pv.get("v276") and (_pv.get("ex1") is None or _pv.get("nA") is None))
                    if _P_V236 and _pv.get("v236") and (_pv.get("ex1") is None or not _pv.get("cls1") or _hold276):
                        try:   # v236: 判定時に展示が無かったら、決定時に取り直す
                            _rcp = find_race(fetch_openapi(hd), int(r["jcd"]), int(r["rno"]))
                            if _rcp:
                                if _hold276:
                                    _rcp = _rc_live_preview(_rcp, hd, int(r["jcd"]), int(r["rno"]))   # v276: openapi に無ければ公式の直前情報から
                                _rk, _c1 = _p_ex1_cls1(_rcp)
                                _pv = dict(_pv)
                                if _hold276:
                                    _pv["ex_late"] = 1
                                    if _pv.get("nA") is None:
                                        _pv["nA"] = _o_ar_card(_rcp)[1]
                                if _rk is not None:
                                    _pv["ex1"] = _rk
                                if _c1:
                                    _pv["cls1"] = _c1
                        except Exception as _pe3:
                            print("[P案 ex1]", _pe3, flush=True)
                    try:
                        _pv = _p_decide(_pv, _om, _now_s)
                    except Exception as _pe2:
                        print("[P案]", _pe2, flush=True)
                        _pv = dict(_pv, status="見送り", reason="P案の計算でエラー", t1=_now_s)
                    try:
                        _push_p(hd, r["jcd"], r["rno"], r.get("closed_at") or "", _pv, _mins, final=True)   # v212
                    except Exception as _pe:
                        print("[push P]", _pe, flush=True)
                if _need_o:
                    if _O_V252 and _ov.get("ex1") is None:
                        try:   # v252: 判定時に展示が無かったら、決定時に取り直す
                            _rco = find_race(fetch_openapi(hd), int(r["jcd"]), int(r["rno"]))
                            if _rco:
                                _rko, _ = _p_ex1_cls1(_rco)
                                if _rko is not None:
                                    _ov = dict(_ov, ex1=_rko)
                        except Exception as _oe3:
                            print("[O案 ex1]", _oe3, flush=True)
                    if _O_V253 and _ov.get("v253") and (_ov.get("nat1rank") is None or _ov.get("nA") is None):
                        try:   # v253: 判定時に出走表が読めなかったら、決定時に取り直す
                            _rco = find_race(fetch_openapi(hd), int(r["jcd"]), int(r["rno"]))
                            if _rco:
                                _rk3, _na3 = _o_ar_card(_rco)
                                _ov = dict(_ov, nat1rank=_rk3, nA=_na3)
                        except Exception as _oe4:
                            print("[O案 v253 card]", _oe4, flush=True)
                    try:
                        _ov = _o_decide(_ov, _om, _now_s)
                    except Exception as _oe:
                        print("[O案]", _oe, flush=True)
                        _ov = dict(_ov, status="見送り", reason="O案の計算でエラー", t1=_now_s)
                    if _ov.get("status") == "買い":
                        try:
                            _push_o(hd, r["jcd"], r["rno"], r.get("closed_at") or "", _ov, _mins)   # v206: スマホ通知
                        except Exception as _pe:
                            print("[push O]", _pe, flush=True)
                    elif _ov.get("status") == "見送り":
                        try:
                            _push_o_cancel(hd, r["jcd"], r["rno"], r.get("closed_at") or "", _ov)   # v235b: 見込み→見送りの取り消し
                        except Exception as _pe:
                            print("[push O cancel]", _pe, flush=True)
                if _need_j:
                    _jv = _j_decide(_jv, _om, _now_s)
                    if _jv.get("status") == "買い":
                        try:
                            _push_j(hd, r["jcd"], r["rno"], r.get("closed_at") or "", _jv, _mins)   # v146: スマホ通知
                        except Exception as _pe:
                            print("[push J]", _pe, flush=True)
                if _need_k:
                    try:
                        _rck = find_race(data, int(r["jcd"]), int(r["rno"]))
                        _psk = (_pos_probs(hd) or {}).get("%d_%d" % (int(r["jcd"]), int(r["rno"])))
                        _kv = _k_decide(_kv, _rck, _om, _psk, _now_s, _uvg.get("h2"))
                    except Exception as _ke:
                        print("[K案]", _ke, flush=True)
                        _kv = dict(_kv, status="見送り", reason="K案の計算でエラー", t1=_now_s)
                    if _kv.get("status") == "買い":
                        try:
                            _push_k(hd, r["jcd"], r["rno"], r.get("closed_at") or "", _kv, _mins)   # v147: スマホ通知
                        except Exception as _pe:
                            print("[push K]", _pe, flush=True)
                if _need_l:
                    _lv = _l_decide(_lv, _om, _now_s)
                    if _lv.get("status") == "買い":
                        try:
                            _push_l(hd, r["jcd"], r["rno"], r.get("closed_at") or "", _lv, _mins)   # v150: スマホ通知
                        except Exception as _pe:
                            print("[push L]", _pe, flush=True)
            if _need_g:
                _uvg["gplan"] = _gv
            if _need_j:
                _uvg["jplan"] = _jv
            if _need_k:
                _uvg["kplan"] = _kv
            if _need_l:
                _uvg["lplan"] = _lv
            if _need_o:
                _uvg["oplan"] = _ov
            if _need_p:
                _uvg["pplan"] = _pv
            if _need_f:
                _uvg["fplan"] = _fv
            r["uv_json"] = json.dumps(_uvg, ensure_ascii=False)
            _TRI_SETTLE_STATE["need_rebuild"] = True   # v211: 決定したらすぐ画面を作り直す（精算の周＝20秒ごとに反映）
        # v131: 今日の旧形式 I2/I3 記録を「I2案」1つにまとめて表示する(買い目・当否は変えない。I4は旧4点のまま)
        for r in rows:
            if r.get("date") != hd or '"ixplan"' not in (r.get("uv_json") or ""):
                continue
            try:
                _u9 = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            _x9 = _u9.get("ixplan") or {}
            if not _x9 or _x9.get("v") == 2:
                continue
            _n9 = _ix_upgrade(_x9)
            if _n9 is _x9:
                continue
            _u9["ixplan"] = _n9   # 表示をまとめるだけ。買い目・当否・status は変えない
            r["uv_json"] = json.dumps(_u9, ensure_ascii=False)
        # v230: 判定のときに展示が取れず（ex_skip が未確定）波乱の目を決められなかったレースは、
        #   締切までのあいだ展示が取れた時点で判定し直す（11/19 鳴門3R：取得障害で展示が取れず、買いのはずが記録なしになった）。
        if _RARE_REJUDGE:
            for r in rows:
                if r.get("status") == "settled" or r.get("date") != hd or not r.get("uv_json"):
                    continue
                try:
                    _ur = json.loads(r.get("uv_json") or "{}")
                except Exception:
                    continue
                _v20 = _ur.get("rare20") or {}
                if not (_v20.get("flag") and _v20.get("ex_skip") is None):
                    continue
                try:
                    _rc9 = find_race(data, int(r["jcd"]), int(r["rno"]))
                    _cl9 = _tri_parse_closed(_tri_closed_at(_rc9), day0) if _rc9 is not None else None
                    if _rc9 is None or _cl9 is None or (_cl9 - now).total_seconds() < 30:
                        continue
                    _rc9 = _rc_live_preview(_rc9, hd, int(r["jcd"]), int(r["rno"]))
                    if _ex_rank1(_rc9) is None:
                        continue
                    _n20 = _rare_upset_pick(_rc9, thr=20.0)
                    if not _n20.get("flag") or _n20.get("ex_skip") is None:
                        continue
                    if _RBOX_CUT and _n20.get("ex_skip") is False:
                        _om9 = fetch_trifecta_odds(int(r["jcd"]), int(r["rno"]), hd) or {}
                        try:
                            _em9 = fetch_exacta_odds(int(r["jcd"]), int(r["rno"]), hd) or {}
                        except Exception:
                            _em9 = {}
                        _n20 = _rbox_cut(_n20, _om9, _em9)
                        _n20 = _rbox_zure(_n20, _om9, _ur.get("pw2"), hd)   # v255
                    _n20["rejudge"] = now.strftime("%H:%M:%S")
                    _ur["rare20"] = _n20
                    _n10 = _rare_upset_pick(_rc9)
                    if (_ur.get("rare") or {}).get("flag") and _n10.get("flag"):
                        _n10["rejudge"] = _n20["rejudge"]
                        _ur["rare"] = _n10
                    r["uv_json"] = json.dumps(_ur, ensure_ascii=False)
                    _TRI_SETTLE_STATE["need_rebuild"] = True
                    print("[v230 rejudge] %s %sR 展示1号艇%s位 box_ok=%s" % (r["jcd"], r["rno"], _n20.get("ex_rank1"),
                                                                        _box_ok(_n20, hd, r["rno"])), flush=True)
                    _push_buys(hd, r["jcd"], r["rno"], _cl9.strftime("%H:%M"), r["uv_json"])
                except Exception as _e9:
                    print("[v230 rejudge]", _e9, flush=True)
        # 精算（確定レース） v140: 中身は _tri_settle_rows に移した(処理は同じ)
        if _tri_settle_rows(rows, data, now, hd):
            _TRI_SETTLE_STATE["need_rebuild"] = True
        if made:
            _TRI_SETTLE_STATE["need_rebuild"] = True   # v211: 判定（候補・見込み）が出たらすぐ画面に出す
        _tri_save_ledger(rows)
        return made


# ================= 高オッズEV(2連単) 常駐スケジューラ版（durable台帳）=================
# tri と同じ設計: 締切直前に生オッズでEV判定→/var/data の台帳へ記録→確定後に自動精算。
# GitHubのcron(daily-autorun)に依存せず毎日勝手に貯まる。GitHub Actionで毎日コミットして永続化。
_HO_LEDGER2 = os.path.join(_TRI_DIR, "ho_live_ledger.csv")
_HO_COLS = ["ts", "date", "jcd", "rno", "closed_at", "strat", "combo", "P", "odds",
            "market_p", "EV", "stake", "status", "payout", "ret", "hit", "model_buy"]
_ho_lock = threading.Lock()


def ho_load_ledger():
    rows = []
    try:
        if os.path.exists(_HO_LEDGER2):
            with open(_HO_LEDGER2, newline="", encoding="utf-8") as f:
                rows = list(_csv.DictReader(f))
    except Exception:
        rows = []
    return rows


def _ho_save_ledger(rows):
    os.makedirs(_TRI_DIR, exist_ok=True)
    tmp = _HO_LEDGER2 + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = _csv.DictWriter(f, fieldnames=_HO_COLS)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in _HO_COLS})
    os.replace(tmp, _HO_LEDGER2)


def ho_judge_cycle():
    """高オッズEV(2連単)を常駐で判定→durable台帳へ記録→確定後に精算。"""
    now = _tri_now()
    hd = now.strftime("%Y%m%d")
    day0 = now.date()
    try:
        data = fetch_openapi(hd)
    except Exception:
        return 0
    if not data:
        return 0
    with _ho_lock:
        rows = ho_load_ledger()
        judged = {(r.get("date"), r.get("jcd"), r.get("rno")) for r in rows}
        made = 0
        for jcd in range(1, 25):
            for rno in range(1, 13):
                key = (hd, str(jcd), str(rno))
                if key in judged:
                    continue
                rc = find_race(data, jcd, rno)
                if rc is None:
                    continue
                ex, tri = _payouts(rc)
                if ex is not None:      # 既に確定=締切時オッズが取れない→判定不可でスキップ
                    continue
                closed = _tri_parse_closed(_tri_closed_at(rc), day0)
                if closed is None:
                    continue
                mins = (closed - now).total_seconds() / 60.0
                if not (1.0 <= mins <= 18.0):   # 締切1〜18分前の広めの窓(取りこぼし低減)
                    continue
                boats = extract_boats(rc)
                # tri判定直後はboatrace.jpのレート制限で2連単オッズが取れないことがある。
                # オッズが無くても uvpx50(オッズ非依存) は記録し、pos(オッズ必須)だけ空振りにする。
                odds_map = fetch_exacta_odds(jcd, rno, hd) or {}
                power = predict_power(boats)
                conf, gap = _conf_gap(power)
                exq = _exacta_probs(power)
                ca = closed.strftime("%H:%M")
                base = {"ts": now.strftime("%Y-%m-%d %H:%M:%S"), "date": hd, "jcd": jcd, "rno": rno, "closed_at": ca}
                any_rec = False
                # --- 戦略1(pos): 位置決め打ち 1-4/1-5(自信度ゲート)。1-4/1-5を両方記録し閾値検証可。
                #     model_buy=1 = 現行モデルが実際に買う条件(odds>=20 & EV>=1.2 & P>=0.05)。0=影。
                if conf >= 0.12 and gap >= 0.30:
                    for (i, j) in ((1, 4), (1, 5)):
                        cs = f"{i}-{j}"
                        o = odds_map.get(cs)
                        if o is None:
                            continue
                        p = exq.get((i, j), 0.0)
                        ev = p * o
                        mb = 1 if (o >= 20.0 and ev >= 1.20 and p >= 0.05) else 0
                        rows.append({**base, "strat": "pos", "combo": cs, "P": round(p, 4), "odds": o,
                                     "market_p": round(1.0 / o, 4) if o else "", "EV": round(ev, 3),
                                     "stake": 100, "status": "pending", "payout": "", "ret": "", "hit": "", "model_buy": mb})
                        any_rec = True
                # --- 戦略2(uvpx50): 過小評価キー2連単 P-X 1点(キーmotor2連率>=50・gap>=3・全国2連率>=5)。
                #     過去124日BTで ROI87.8%(最良・依然100%未満)。オッズ無視の機械買い=model_buy=1。
                res_uv = undervalue_pick(rc, None)
                ku = res_uv.get("key")
                if ku and float(ku.get("gap") or 0) >= 3 and float(ku.get("nat2") or 0) >= 5 and float(ku.get("motor2") or 0) >= 50:
                    Pp = res_uv["honmei"]; Xx = ku["frame"]; cs = f"{Pp}-{Xx}"
                    o = odds_map.get(cs)
                    p = exq.get((Pp, Xx), 0.0)
                    rows.append({**base, "strat": "uvpx50", "combo": cs, "P": round(p, 4),
                                 "odds": (o if o is not None else ""),
                                 "market_p": (round(1.0 / o, 4) if o else ""),
                                 "EV": (round(p * o, 3) if o else ""), "stake": 100,
                                 "status": "pending", "payout": "", "ret": "", "hit": "", "model_buy": 1})
                    any_rec = True
                if not any_rec:
                    rows.append({**base, "strat": "", "combo": "SKIP", "P": "", "odds": "", "market_p": "",
                                 "EV": "", "stake": 0, "status": "skip", "payout": "", "ret": "", "hit": "", "model_buy": 0})
                judged.add(key); made += 1
        # 精算(2連単の結果が出たレース)
        for r in rows:
            if r.get("status") != "pending" or r.get("date") != hd:
                continue
            rc = find_race(data, int(r["jcd"]), int(r["rno"]))
            if rc is None:
                continue
            ex, tri = _payouts(rc)
            if ex is None:
                continue
            wc, amt = ex
            hit = (r["combo"] == wc)
            r["payout"] = int(amt) if hit else 0
            r["ret"] = round(float(r["stake"]) * amt / 100.0, 1) if hit else 0.0
            r["hit"] = int(hit)
            r["status"] = "settled"
        _ho_save_ledger(rows)
        return made


# v137(2026-09-24 藤田申告「これは実際に買えてたから台帳に記録して」):
#   9/23 の三国2R・浜名湖8R は、台帳にBOXが記録される前(v126導入前)に判定したが、BOXも実際に買っていた。
#   台帳の rare20 に box2/box4 を書き足して精算する(1点1,000円)。ほかの項目(16点フォメ・展示判定)は変えない。
#   すでに box2/box4 がある行はさわらない(何度動いても同じ結果)。書き足した行には manual_box を付ける。
#   (date, jcd, rno)。追加するときはここに足すだけ。
_MANUAL_BOX_FILL = [("20260923", 10, 2), ("20260923", 6, 8)]
_manual_box_done = False


def _tri_manual_box_fill():
    global _manual_box_done
    if _manual_box_done or not _MANUAL_BOX_FILL:
        return
    with _tri_lock:
        rows = tri_load_ledger(norm=False)   # v224: 書き戻すので読み替えない
        if not rows:
            return
        changed = 0; remaining = 0
        for hd, jcd, rno in _MANUAL_BOX_FILL:
            for r in rows:
                if not (str(r.get("date")) == hd and str(r.get("jcd")) == str(jcd) and str(r.get("rno")) == str(rno)):
                    continue
                try:
                    uv = json.loads(r.get("uv_json") or "{}")
                except Exception:
                    continue
                rr = uv.get("rare20") or {}
                if not rr.get("flag"):
                    continue
                if (rr.get("box2") or {}).get("picks") or (rr.get("box4") or {}).get("picks"):
                    continue          # 記録済み
                try:
                    rc = find_race(fetch_openapi(hd), int(jcd), int(rno))
                except Exception:
                    rc = None
                ex, tri = _payouts(rc) if rc else (None, None)
                if rc is None or tri is None:
                    remaining += 1; continue   # データ未取得 → 次の周で再挑戦
                pk = _rare_upset_pick(rc, thr=20.0)
                for _bk in ("box2", "box4"):
                    bx = dict(pk.get(_bk) or {})
                    if not bx.get("picks"):
                        continue
                    src = ex if bx.get("type") == "2連単" else tri
                    bh = 0; bret = 0.0
                    if src is not None:
                        for p in bx["picks"]:
                            if p.get("combo") == src[0]:
                                bh = 1; bret += (p.get("stake", 0) or 0) * (float(src[1]) / 100.0)
                    bx["hit"] = bh; bx["ret"] = int(bret)
                    rr[_bk] = bx
                if not rr.get("ab"):
                    rr["ab"] = pk.get("ab") or _box_ab(rc)
                rr["manual_box"] = "2026-09-24 藤田申告: 実際に購入(v126導入前の判定)"
                uv["rare20"] = rr
                r["uv_json"] = json.dumps(uv, ensure_ascii=False)
                changed += 1
                print("[manual-box] %s %s %sR box2=%s ret=%s box4=%s ret=%s" % (
                    hd, jcd, rno, (rr.get("box2") or {}).get("boats"), (rr.get("box2") or {}).get("ret"),
                    (rr.get("box4") or {}).get("boats"), (rr.get("box4") or {}).get("ret")), flush=True)
        if changed:
            _tri_save_ledger(rows, full=True)   # v172: 過去ぶんの行を直すので全部書き直す
        if remaining == 0:
            _manual_box_done = True


# ==================== v140(2026-09-28 藤田指摘「結果が出てるのに結果待ちのまま・反映が遅い」) ====================
# 原因: 精算は「判定の周」の最後でしか動かなかった。判定の周は 締切前レースのオッズ取得・G案の再取得・
#   2連単の判定 を順番に回したあと60秒休むので、1周が長いと精算がどんどん後ろにずれる。
#   さらに openapi の取得に失敗するとその周は精算ごと丸ごと飛んでいた。
# 対策: 精算だけを回す専用の周を別スレッドで20秒ごとに回す。
#   - openapi が取れなくても公式の結果ページで精算する。
#   - 公式ページの取得(通信)は台帳のロックの外で先にやり、ロックは書き込みの一瞬だけ。
#   - 1件でも精算したら /final の表示をすぐ作り直す。
#   買い目・判定・精算の計算は一切変えていない(同じ関数 _tri_settle_rows を呼ぶだけ)。
_TRI_SETTLE_STATE = {"last": "", "last_settled": "", "n_last": 0, "waiting": [], "openapi": "", "need_rebuild": False}


def tri_settle_cycle():
    now = _tri_now()
    hd = now.strftime("%Y%m%d")
    try:
        data = fetch_openapi(hd)
        _TRI_SETTLE_STATE["openapi"] = "OK"
    except Exception as e:
        data = None
        _TRI_SETTLE_STATE["openapi"] = "取得失敗 %s" % type(e).__name__
    # 1) ロックの外で、締切から1分過ぎて openapi に結果が無いレースの公式結果ページを先に読む(キャッシュに入る)
    #    v157: github.io に無ければ raw 版も見る。公式ページは並列で読み、実際に買ったレースを先に読む。
    waiting = []; todo = []; raw = None
    for r in tri_load_recent():   # v172
        if r.get("date") != hd or r.get("status") == "settled":
            continue
        cl = _tri_parse_closed(r.get("closed_at"), now.date())
        if cl is None or (now - cl).total_seconds() < 60:
            continue
        try:
            rc = find_race(data, int(r["jcd"]), int(r["rno"])) if data else None
            if rc is not None and _payouts(rc)[1] is not None:
                continue
            if raw is None:
                raw = fetch_openapi_raw(hd) or {}
            rc2 = find_race(raw, int(r["jcd"]), int(r["rno"])) if raw else None
            if rc2 is not None and _payouts(rc2)[1] is not None:
                continue
        except Exception:
            pass
        bought = 0
        try:
            bought = 1 if (r.get("decision") == "買い" or '"status": "買い"' in (r.get("uv_json") or "")) else 0
        except Exception:
            pass
        todo.append((-bought, cl, r))
        waiting.append((r.get("closed_at"), r.get("jcd"), r.get("rno")))
    if todo:
        todo.sort(key=lambda x: (x[0], x[1]))
        try:
            with _cf.ThreadPoolExecutor(max_workers=4) as _ex:   # v184: 6→4
                list(_ex.map(lambda t: fetch_result_official(hd, int(t[2]["jcd"]), int(t[2]["rno"])), todo))
        except Exception as e:
            print("[settle] 公式ページ", e, flush=True)
    # 2) ロックを取って精算(計算は判定の周と同じ関数)
    with _tri_lock:
        rows = tri_load_recent()   # v172
        n = _tri_settle_rows(rows, data, now, hd)
        if n:
            _tri_save_ledger(rows)
    _TRI_SETTLE_STATE["last"] = now.strftime("%H:%M:%S")
    _TRI_SETTLE_STATE["n_last"] = n
    if n:
        _TRI_SETTLE_STATE["last_settled"] = now.strftime("%H:%M:%S")
    # まだ結果待ちのレース(締切から1分以上)と、公式ページの最後の取得状況
    still = []
    for ca, j, rn in waiting:
        e = _RES_ERR.get((hd, int(j), int(rn)))
        still.append({"締切": ca, "場": _VEN.get(int(j), j), "R": rn,
                      "公式ページ": (e[1] + " @" + e[0]) if e else "未取得"})
    _TRI_SETTLE_STATE["waiting"] = still
    if n or _TRI_SETTLE_STATE.get("need_rebuild"):
        _TRI_SETTLE_STATE["need_rebuild"] = False
        try:
            _final_rebuild_bg(mark=True)   # 精算が入ったら表示をすぐ作り直す(v157: 作り直し中でも取りこぼさない)
        except Exception:
            pass
    elif time.time() - _FINAL_CACHE["ts"] > 75:   # v184: 45→75秒（メモリ）
        # v183: これまでは「開いた人に古い版を返してから作り直す」だったため、開くたびに1〜2分前の画面だった。
        #       開催中は誰も見ていなくても45秒ごとに作り直しておく（開いた瞬間に新しい版）。
        try:
            _final_rebuild_bg()
        except Exception:
            pass
    return n


def _tri_settle_loop():
    while True:
        try:
            if 8 <= _tri_now().hour <= 23:
                tri_settle_cycle()
        except Exception as e:
            print("[settle]", e, flush=True)
        time.sleep(20)


def _tri_scheduler_loop():
    while True:
        try:
            _tri_manual_box_fill()   # v137
        except Exception as e:
            print("[manual-box]", e, flush=True)
        try:
            if 8 <= _tri_now().hour <= 23:
                tri_judge_cycle()
        except Exception as e:
            print("[tri-sched]", e, flush=True)
        try:   # v166: 送り損ねた買い通知の見回り
            if 8 <= _tri_now().hour <= 23:
                _push_sweep()
        except Exception as e:
            print("[push-sweep]", e, flush=True)
        try:
            if 8 <= _tri_now().hour <= 23:
                ho_judge_cycle()
        except Exception as e:
            print("[ho-sched]", e, flush=True)
        time.sleep(60)   # v129: 150秒→60秒（結果の反映を早くする。判定は1レース1回なので負荷はほぼ同じ）


# ================= v125: オッズ時系列の記録（資金の流れモデル用）=================
# 2026-09-23 藤田指示。背景（claude/boat-race-fresh-look-0923）:
#   公開データ(出走表・展示・気象)だけのモデルは最終オッズに勝てない(混ぜてもモデルの重み0.003)。
#   残る方向は「締切前にどこへお金が入るか」。そのためにオッズの時系列を全レースで貯める。
# 何をするか（記録専用・買い判定には一切使わない・既存の判定ロジック/台帳には触らない）:
#   締切 20・15・10・7・5・3・2・1分前 と 締切後(確定) の9回、
#     単勝・複勝・2連単・3連単 ＋ 2連複/3連複(並び未確認のため生の数値列) を取得。
#   締切10分前・2分前・締切後は公式「直前情報」ページも取得（部品交換・プロペラ・チルト・体重・
#     展示・スタート展示・気象）。並びが未確認の項目は、行ごとのテキストのまま保存して後で解析する。
#   1行1スナップショットの JSONL（oddsts_YYYYMMDD.jsonl）。
# 量: 1日約150レース×9回×4〜5ページ ≒ 6,000リクエスト/日。1日約6〜8MB(gzip後2MB前後)。
import concurrent.futures as _cf

_SNAP_SLOTS = [20, 15, 10, 7, 5, 3, 2, 1]   # 締切何分前に取るか（降順）
_SNAP_BI_SLOTS = {"10", "2", "final"}     # 直前情報ページも取る枠
_SNAP_FINAL = (-8.0, -1.0)              # 締切後この範囲(分)で確定オッズを取りに行く
_SNAP_PATH = os.path.join(_TRI_DIR, "oddsts_{hd}.jsonl")
_snap_done = set()                      # (hd, jcd, rno, slot)
_EX_LAST = {}                           # v243: (hd, jcd, rno) -> {"ex": {組: 倍}, "mins": 締切何分前, "ts": 時刻}
_snap_loaded = set()                    # 既存ファイルを読み込み済みの日
_snap_lock = threading.Lock()


def fetch_winplace_odds(jcd, rno, hd):
    """boatrace.jp oddstf から 単勝(6)・複勝(6, 下限-上限) を取得。失敗時 None。
    ページ内の td.oddsPoint は 単勝6つ → 複勝6つ の順(艇番昇順)。欠場は None。"""
    url = f"https://boatrace.jp/owpc/pc/race/oddstf?rno={rno}&jcd={jcd:02d}&hd={hd}"
    try:
        r = requests.get(url, headers=UA, timeout=10); r.raise_for_status()
    except Exception:
        return None
    soup = BeautifulSoup(r.text, "lxml")
    cells = [c.get_text(strip=True).replace(",", "") for c in soup.select("td.oddsPoint")]
    if len(cells) < 12:
        return None
    win, place = {}, {}
    for i in range(6):
        try:
            win[str(i + 1)] = float(cells[i])
        except ValueError:
            win[str(i + 1)] = None
        t = cells[6 + i]
        m = re.match(r"^\s*([\d.]+)\s*-\s*([\d.]+)\s*$", t)
        if m:
            place[str(i + 1)] = [float(m.group(1)), float(m.group(2))]
        else:
            try:
                v = float(t); place[str(i + 1)] = [v, v]
            except ValueError:
                place[str(i + 1)] = None
    return {"win": win, "place": place}


def _fetch_points(url, timeout=10):
    """td.oddsPoint の数値を並び順のまま返す（並びの意味は後で解析）。失敗時 None。"""
    try:
        r = requests.get(url, headers=UA, timeout=timeout); r.raise_for_status()
    except Exception:
        return None, None
    soup = BeautifulSoup(r.text, "lxml")
    out = []
    for c in soup.select("td.oddsPoint"):
        t = c.get_text(strip=True).replace(",", "")
        try:
            out.append(float(t))
        except ValueError:
            out.append(t or None)
    return out, r.text


def fetch_exacta_quinella_raw(jcd, rno, hd):
    """odds2tf: 先頭30=2連単(既存の並び)、残り=2連複(並び未確認・生のまま)。"""
    url = f"https://boatrace.jp/owpc/pc/race/odds2tf?rno={rno}&jcd={jcd:02d}&hd={hd}"
    vals, _ = _fetch_points(url)
    if not vals or len(vals) < 30:
        return None, None
    seconds_by_first = {f: [s for s in range(1, 7) if s != f] for f in range(1, 7)}
    ex = {}; idx = 0
    for row_i in range(5):
        for first in range(1, 7):
            v = vals[idx]; idx += 1
            ex[f"{first}-{seconds_by_first[first][row_i]}"] = v if isinstance(v, float) else None
    return ex, vals[30:]


def fetch_trio_raw(jcd, rno, hd):
    """odds3f(3連複20通り)。並び未確認のため生の数値列で返す。"""
    url = f"https://boatrace.jp/owpc/pc/race/odds3f?rno={rno}&jcd={jcd:02d}&hd={hd}"
    vals, _ = _fetch_points(url)
    return vals


def fetch_beforeinfo_text(jcd, rno, hd):
    """直前情報ページを行ごとのテキストで保存（部品交換・プロペラ・チルト・体重・展示・気象）。"""
    url = "https://boatrace.jp/owpc/pc/race/beforeinfo?rno=%d&jcd=%02d&hd=%s" % (int(rno), int(jcd), hd)
    try:
        r = requests.get(url, headers=UA, timeout=10); r.raise_for_status()
    except Exception:
        return None
    soup = BeautifulSoup(r.text, "lxml")
    boats = {}
    for tb in soup.find_all("tbody"):
        tr = tb.find("tr")
        if not tr:
            continue
        tds = tr.find_all("td", recursive=False)
        if not tds:
            continue
        t0 = tds[0].get_text(strip=True)
        if not (t0.isdigit() and 1 <= int(t0) <= 6):
            continue
        if "is-boatColor" not in " ".join(tds[0].get("class") or []):
            continue
        rows = []
        for tr2 in tb.find_all("tr"):
            rows.append([td.get_text(" ", strip=True) for td in tr2.find_all(["td", "th"])])
        boats[t0] = rows
    weather = [el.get_text(" ", strip=True) for el in soup.select('[class*="weather1_body"]')]
    st = [el.get_text(" ", strip=True) for el in soup.select('[class*="table1_boatImage1"]')]
    if not boats and not weather:
        return None
    return {"boats": boats, "weather": weather, "st": st}


def _snap_inv(d):
    """Σ(1/odds)。控除25%なら約1.33。パースずれの検知用に一緒に保存する。"""
    s = 0.0
    for v in (d or {}).values():
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        if v > 0:
            s += 1.0 / v
    return round(s, 4)


def _snap_load_day(hd):
    """再起動しても同じスナップショットを二重に取らないよう、既存ファイルから取得済みを復元。"""
    if hd in _snap_loaded:
        return
    _snap_loaded.add(hd)
    path = _SNAP_PATH.format(hd=hd)
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    j = json.loads(line)
                    _snap_done.add((hd, int(j["jcd"]), int(j["rno"]), str(j["slot"])))
                except Exception:
                    continue
    except Exception as e:
        print("[oddsts] load", e, flush=True)


def _snap_take(hd, jcd, rno, closed, slot, mins):
    wp = fetch_winplace_odds(jcd, rno, hd) or {}
    ex, qu_raw = fetch_exacta_quinella_raw(jcd, rno, hd)
    tri = fetch_trifecta_odds(jcd, rno, hd) or {}
    trio_raw = fetch_trio_raw(jcd, rno, hd)
    bi = fetch_beforeinfo_text(jcd, rno, hd) if str(slot) in _SNAP_BI_SLOTS else None
    if not (wp or ex or tri or bi):
        return False
    _tri_last_note(hd, jcd, rno, tri, mins)   # v261: オッズのタブ用
    if ex and mins is not None and mins >= 0:   # v243: 締切前の最新の2連単を覚える（1-2・1-3・1-4の表示用）
        try:
            _EX_LAST[(str(hd), int(jcd), int(rno))] = {"ex": dict(ex), "mins": float(mins), "ts": _tri_now().strftime("%H:%M")}
        except Exception:
            pass
    rec = {"ts": _tri_now().strftime("%Y-%m-%d %H:%M:%S"), "date": hd, "jcd": jcd, "rno": rno,
           "closed_at": closed.strftime("%H:%M"), "slot": str(slot), "mins": round(mins, 2),
           "win": wp.get("win"), "place": wp.get("place"), "ex": ex or None, "tri": tri or None,
           "qu_raw": qu_raw or None, "trio_raw": trio_raw or None, "bi": bi,
           "chk": {"win": _snap_inv(wp.get("win")), "ex": _snap_inv(ex), "tri": _snap_inv(tri)}}
    line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
    with _snap_lock:
        with open(_SNAP_PATH.format(hd=hd), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    return True


def odds_snapshot_cycle():
    now = _tri_now()
    hd = now.strftime("%Y%m%d")
    _snap_load_day(hd)
    try:
        data = fetch_openapi(hd)
    except Exception:
        return 0
    if not data:
        return 0
    jobs = []
    for jcd in range(1, 25):
        for rno in range(1, 13):
            rc = find_race(data, jcd, rno)
            if rc is None:
                continue
            closed = _tri_parse_closed(_tri_closed_at(rc), now.date())
            if closed is None:
                continue
            mins = (closed - now).total_seconds() / 60.0
            slot = None
            for i, s in enumerate(_SNAP_SLOTS):
                # s分前ちょうど〜次の枠の手前までに1回だけ取る(取り逃したらその枠は空のまま)
                nxt = _SNAP_SLOTS[i + 1] if i + 1 < len(_SNAP_SLOTS) else 0
                if nxt < mins <= s:
                    slot = s
                    break
            if slot is None and _SNAP_FINAL[0] <= mins <= _SNAP_FINAL[1]:
                slot = "final"
            if slot is None:
                continue
            key = (hd, jcd, rno, str(slot))
            if key in _snap_done:
                continue
            _snap_done.add(key)
            jobs.append((hd, jcd, rno, closed, slot, mins))
    if not jobs:
        return 0
    ok = 0
    with _cf.ThreadPoolExecutor(max_workers=6) as pool:
        for r in pool.map(lambda a: _snap_safe(*a), jobs):
            ok += 1 if r else 0
    return ok


def _snap_safe(*a):
    try:
        return _snap_take(*a)
    except Exception as e:
        print("[oddsts]", e, flush=True)
        return False


def _snap_loop():
    while True:
        try:
            if 8 <= _tri_now().hour <= 23:
                odds_snapshot_cycle()
        except Exception as e:
            print("[oddsts]", e, flush=True)
        time.sleep(15)


@app.get("/api/odds/ts.jsonl", response_class=PlainTextResponse)
def api_odds_ts(date: str = ""):
    """v125: その日のオッズ時系列(JSONL)。GitHub Actions が毎晩 data/oddsts/ へコミットする。"""
    hd = date or _tri_now().strftime("%Y%m%d")
    path = _SNAP_PATH.format(hd=hd)
    if not os.path.exists(path):
        return PlainTextResponse("")
    from fastapi.responses import FileResponse as _FR   # v197: 丸ごと読まずにファイルから直接送る(メモリ)
    return _FR(path, media_type="text/plain; charset=utf-8")


@app.get("/api/odds/ts/status")
def api_odds_ts_status(date: str = ""):
    """v125: オッズ時系列の収集状況（直前情報の取得数 bi も表示）。枠(slot)ごとの件数と、Σ(1/odds) の中央値(約1.33なら正常)。"""
    hd = date or _tri_now().strftime("%Y%m%d")
    path = _SNAP_PATH.format(hd=hd)
    if not os.path.exists(path):
        return {"date": hd, "exists": False, "snapshots": 0}
    by, races, chk, nbi = {}, set(), {"win": [], "ex": [], "tri": []}, 0
    last = None
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                j = json.loads(line)
            except Exception:
                continue
            by[j["slot"]] = by.get(j["slot"], 0) + 1
            if j.get("bi"):
                nbi += 1
            races.add((j["jcd"], j["rno"]))
            last = j["ts"]
            for k in chk:
                v = (j.get("chk") or {}).get(k)
                if v:
                    chk[k].append(v)
    med = {k: (sorted(v)[len(v) // 2] if v else None) for k, v in chk.items()}
    return {"date": hd, "exists": True, "races": len(races), "snapshots": sum(by.values()),
            "by_slot": by, "beforeinfo": nbi, "median_sum_inv": med, "last": last, "bytes": os.path.getsize(path)}


_tri_started = False


# v197: 使い終わったメモリをこまめにOSへ返す＋使用量をログに残す(5分ごと)。
#   スレッドが多く、公式ページの解析で細かいメモリを大量に使うため、解放しても手元に残りやすかった。
_MEM_WARN_MB = 430


def _mem_rss_mb():
    try:
        with open("/proc/self/status") as f:
            for ln in f:
                if ln.startswith("VmRSS:"):
                    return int(ln.split()[1]) // 1024
    except Exception:
        pass
    return -1


def _mem_trim_loop():
    import gc as _gc
    try:
        import ctypes as _ct
        _trim = _ct.CDLL("libc.so.6").malloc_trim
    except Exception:
        _trim = None
    n = 0
    while True:
        time.sleep(60)
        try:
            _gc.collect()
            if _trim:
                _trim(0)
            n += 1
            mb = _mem_rss_mb()
            if n % 5 == 0 or mb >= _MEM_WARN_MB:
                print("[mem] RSS %dMB%s" % (mb, "  ※上限512MBに近い" if mb >= _MEM_WARN_MB else ""), flush=True)
        except Exception as e:
            print("[mem]", e, flush=True)


@app.get("/api/mem")
def api_mem():
    """v197: 今のメモリ使用量(MB)。"""
    return {"rss_mb": _mem_rss_mb(), "limit_mb": 512,
            "archive_rows": len(_TRI_ARC_CACHE.get("rows") or [])}


@app.on_event("startup")
def _tri_start():
    global _tri_started
    if _tri_started:
        return
    _tri_started = True
    threading.Thread(target=_tri_scheduler_loop, daemon=True).start()
    threading.Thread(target=_tri_settle_loop, daemon=True).start()   # v140 精算専用(20秒ごと)
    threading.Thread(target=_today_loop, daemon=True).start()
    threading.Thread(target=_snap_loop, daemon=True).start()   # v125 オッズ時系列＋直前情報
    threading.Thread(target=_bi_prefetch_loop, daemon=True).start()   # v183 公式直前情報の先読み
    threading.Thread(target=_mem_trim_loop, daemon=True).start()   # v197 メモリをOSへ返す＋ログ
    print("[tri-sched] 常駐スケジューラ起動 ledger=" + _TRI_LEDGER + " archive=" + _TRI_ARCHIVE + " (v172)", flush=True)


@app.get("/api/tri/settle_status")
def api_tri_settle_status():
    """v140: 精算専用の周の状況。最後に回った時刻・最後に精算した時刻・結果待ちのレースと公式ページの状況。"""
    return dict(_TRI_SETTLE_STATE)


@app.get("/api/tri/settle_now")
def api_tri_settle_now():
    """v140: 今すぐ精算だけを1回まわす(判定はしない)。"""
    return {"ok": True, "settled": tri_settle_cycle(), **_TRI_SETTLE_STATE}


@app.get("/api/tri/run")
def api_tri_run():
    """手動でも今すぐ1周判定できる確認用エンドポイント。"""
    n = tri_judge_cycle()
    return {"ok": True, "made": n, "ledger": _TRI_LEDGER}


@app.get("/api/highodds/live_ledger.csv", response_class=PlainTextResponse)
def api_ho_live_ledger_csv():
    """高オッズ常駐台帳を生CSVで返す(GitHub Actionが毎日コミット→永続化・分析用)。"""
    try:
        if os.path.exists(_HO_LEDGER2):
            with open(_HO_LEDGER2, "r", encoding="utf-8") as f:
                return f.read()
    except Exception:
        pass
    return ",".join(_HO_COLS) + "\n"


@app.get("/api/highodds/live_run")
def api_ho_live_run():
    """手動で高オッズ常駐サイクルを1周回す確認用。"""
    n = ho_judge_cycle()
    return {"ok": True, "made": n, "ledger": _HO_LEDGER2}


_UVPX_CSS = """
*{box-sizing:border-box}body{margin:0;background:#f4f6f9;color:#12263a;
font-family:-apple-system,BlinkMacSystemFont,"Hiragino Kaku Gothic ProN",sans-serif;padding:16px;max-width:900px;margin:0 auto}
h1{font-size:21px;margin:.2em 0}.sub{color:#5c6b7a;font-size:12.5px;line-height:1.6}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}
.bar a{display:inline-block;padding:8px 12px;border-radius:10px;background:#eef2f7;color:#22303f;text-decoration:none;font-size:13px;border:1px solid #dbe2ea}
.kpi{display:flex;gap:10px;flex-wrap:wrap;margin:12px 0}
.kpi div{background:#fff;border:1px solid #dbe2ea;border-radius:12px;padding:10px 14px;min-width:96px}
.kpi .lab{font-size:11px;color:#5c6b7a}.kpi .val{font-size:19px;font-weight:800;margin-top:2px}
.good{color:#1c7a38}.bad{color:#c0392b}
.card{background:#fff;border:1px solid #dbe2ea;border-radius:14px;padding:14px;margin-top:12px}
table{width:100%;border-collapse:collapse;margin-top:6px}
th,td{border-bottom:1px solid #dbe2ea;padding:8px 6px;font-size:13px;text-align:center}
th{color:#5c6b7a;font-weight:600;font-size:11px}
th:first-child,td:first-child,th:nth-child(2),td:nth-child(2){text-align:left}
.combo{font-weight:800;font-size:15px}
.tsub{color:#8a97a5}
.note{background:#fff8e6;border:1px solid #f0e2b8;border-radius:10px;padding:10px;font-size:12px;color:#6b5a1f;margin-top:12px}
"""


@app.get("/uvpx", response_class=HTMLResponse)
def uvpx_page():
    """過小評価キー 2連単(P-X・キーmotor>=50)の当日買い目と通算成績。strat=uvpx50。"""
    rows = ho_load_ledger()
    uv = [r for r in rows if r.get("strat") == "uvpx50"]
    now = _tri_now()
    hd = now.strftime("%Y%m%d")

    def fn(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return 0.0

    def stats(rs):
        s = [r for r in rs if r.get("status") == "settled"]
        stake = sum(fn(r.get("stake")) for r in s)
        ret = sum(fn(r.get("ret")) for r in s)
        h = sum(1 for r in s if str(r.get("hit")) == "1")
        roi = (ret / stake * 100) if stake else 0
        return len(s), h, stake, ret, roi

    def ven(j):
        try:
            return _VEN.get(int(j), j)
        except Exception:
            return j

    today = [r for r in uv if r.get("date") == hd]
    tn, th, tstk, tret, troi = stats(today)
    cn, ch, cstk, cret, croi = stats(uv)

    order = sorted(today, key=lambda r: str(r.get("closed_at") or "z"))
    body_rows = []
    for r in order:
        o = r.get("odds")
        ev = r.get("EV")
        if r.get("status") == "settled":
            if str(r.get("hit")) == "1":
                res = '<span class="good">的中 &yen;' + "{:,}".format(int(fn(r.get("ret")))) + '</span>'
            else:
                res = '<span class="tsub">外れ</span>'
        else:
            res = '<span class="tsub">締切待ち</span>'
        odds_s = (str(o) + "倍") if (o not in (None, "", "0", 0)) else "&mdash;"
        ev_s = str(ev) if (ev not in (None, "")) else "&mdash;"
        body_rows.append(
            "<tr><td>" + str(r.get("closed_at") or "") + "</td><td>" + str(ven(r.get("jcd")))
            + "</td><td>" + str(r.get("rno")) + "R</td><td class=\"combo\">" + str(r.get("combo"))
            + "</td><td>" + odds_s + "</td><td>" + ev_s + "</td><td>" + res + "</td></tr>")
    if not body_rows:
        body_rows = ['<tr><td colspan="7" class="tsub">本日の対象レースはまだありません（キーがmotor&ge;50を満たすレースが締切前後に来ると自動で追加されます）。</td></tr>']

    troi_c = "good" if troi >= 100 else "bad"
    croi_c = "good" if croi >= 100 else "bad"
    nows = now.strftime("%Y-%m-%d %H:%M")

    html = (
        '<!doctype html><html lang="ja"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="refresh" content="180">'
        '<title>過小評価キー 2連単</title><style>' + _UVPX_CSS + '</style></head><body>'
        '<h1>&#127775; 過小評価キー 2連単（P-X）</h1>'
        '<div class="sub">本命(P) &rarr; 過小評価キー(X) の 2連単1点。条件＝キーのモーター2連率&ge;50・gap&ge;3・全国2連率&ge;5。'
        '過去124日BTでROI87.8%（最良だが依然100%未満＝勝ち保証なし）。実オッズ込みで前向き検証中。1点100円。</div>'
        '<div class="bar"><a href="/uvpx">&#8635; 更新</a>'
        '<a href="/today">今日の高オッズEV</a><a href="/final">締切5分前 自動判定</a>'
        '<a href="/undervalue">過小評価キー(3連単)</a><a href="/dashboard">成績</a></div>'
        '<div class="kpi">'
        '<div><div class="lab">当日 記録</div><div class="val">' + str(tn) + '</div></div>'
        '<div><div class="lab">当日 的中</div><div class="val">' + str(th) + '</div></div>'
        '<div><div class="lab">当日 回収率</div><div class="val ' + troi_c + '">' + ("%.0f%%" % troi) + '</div></div>'
        '<div><div class="lab">通算 記録</div><div class="val">' + str(cn) + '</div></div>'
        '<div><div class="lab">通算 的中</div><div class="val">' + str(ch) + '</div></div>'
        '<div><div class="lab">通算 回収率</div><div class="val ' + croi_c + '">' + ("%.1f%%" % croi) + '</div></div>'
        '</div>'
        '<div class="card"><b>本日の買い目（P-X）</b>'
        '<table><tr><th>締切</th><th>場</th><th>R</th><th>買い目</th><th>オッズ</th><th>EV</th><th>結果</th></tr>'
        + "".join(body_rows) + '</table></div>'
        '<div class="note">&#9888; これは紙トレ検証です。過去124日でROI87.8%（最良）でも100%未満＝控除率25%の壁は越えていません。'
        '賭ける直前はオッズを公式で再確認を。金額は最小・据え置きで。通算は数百件貯まってから判断します。'
        '<br>データ更新: ' + nows + '（3分ごと自動更新）</div>'
        '</body></html>')
    return HTMLResponse(html)


@app.get("/api/tri/odds3t.csv", response_class=PlainTextResponse)
def tri_odds3t_csv(date: str = ""):
    """v90: その日の3連単オッズ板CSVを返す。GitHub Actions から取得して data/ へコミットする用。
    例: /api/tri/odds3t.csv?date=20260921"""
    hd = date or _tri_now().strftime("%Y%m%d")
    path = _ODDS_LEDGER.format(hd=hd)
    if not os.path.exists(path):
        return PlainTextResponse(",".join(_ODDS_COLS) + "\n")
    with open(path, encoding="utf-8") as f:
        return PlainTextResponse(f.read())


@app.get("/api/tri/odds3t/status")
def tri_odds3t_status(date: str = ""):
    """v90: 当日のオッズ板収集の状況(レース数・行数・最終更新)。"""
    hd = date or _tri_now().strftime("%Y%m%d")
    path = _ODDS_LEDGER.format(hd=hd)
    if not os.path.exists(path):
        return {"date": hd, "races": 0, "rows": 0, "exists": False}
    races = set(); rows = 0
    with open(path, encoding="utf-8") as f:
        for r in _csv.DictReader(f):
            rows += 1; races.add((r.get("jcd"), r.get("rno")))
    return {"date": hd, "races": len(races), "rows": rows, "exists": True,
            "bytes": os.path.getsize(path),
            "updated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(path)))}


@app.get("/api/tri/ledger.csv", response_class=PlainTextResponse)
def api_tri_ledger_csv(since: str = ""):
    """tri台帳(uv_json入り)を生CSVで返す。GitHub Actionが毎日取得→data/へコミットし、
    レース単位の詳細分析を回せるようにする。秘密情報は含まない(紙トレ記録のみ)。
    v172: 過去ぶん＋直近をまとめて返す(今までと同じ全部)。?since=YYYYMMDD でその日以降だけ。"""
    import io as _io
    from fastapi.responses import StreamingResponse as _SR
    try:
        rows = tri_load_ledger(norm=False)   # v224: 台帳の書き出しは元のまま（読み替えない）
        if since:
            rows = [r for r in rows if str(r.get("date") or "") >= since]
    except Exception:
        rows = []

    def _gen():
        # v197: 50MB超の文字列を一度に作らず、200行ずつ送る(メモリ)。中身は今までと同じ。
        buf = _io.StringIO()
        w = _csv.DictWriter(buf, fieldnames=_TRI_COLS, lineterminator="\n")
        w.writeheader()
        for i, r in enumerate(rows, 1):
            try:
                w.writerow({c: r.get(c, "") for c in _TRI_COLS})
            except Exception:
                continue
            if i % 200 == 0:
                yield buf.getvalue()
                buf.seek(0); buf.truncate(0)
        yield buf.getvalue()

    return _SR(_gen(), media_type="text/plain; charset=utf-8")


@app.get("/api/tri/summary")
def api_tri_summary():
    """成績サマリ(的中率重視 と 過小評価キー)。毎日の自動検証用に集計済みの数字を返す。"""
    rows = tri_load_ledger()
    jst = dt.datetime.now(dt.timezone(dt.timedelta(hours=9)))
    hd = jst.strftime("%Y%m%d")

    def fnum(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return 0.0

    def agg_hit(rs):
        b = [r for r in rs if r.get("decision") == "買い" and r.get("status") == "settled"]
        hits = sum(1 for r in b if str(r.get("hit")) == "1")
        stake = sum(fnum(r.get("total")) for r in b)
        ret = sum(fnum(r.get("ret")) for r in b)
        skip = sum(1 for r in rs if r.get("decision") == "見送り")
        return {"buy": len(b), "hits": hits, "skip": skip, "stake": int(stake), "ret": int(ret),
                "roi": round(ret / stake * 100, 1) if stake else 0}

    def agg_uv(rs, field):
        bset = []
        skip = 0
        for r in rs:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                u = {}
            dec = _uv_dec(u, field)  # v50: 該当フィールドが無い行は除外(旧行がdecisionで混入しないように)
            if dec == "買い" and r.get("status") == "settled" and fnum(u.get("total")) > 0:
                bset.append((r, u))
            elif dec == "見送り":
                skip += 1
        hits = sum(1 for r, u in bset if str(r.get("uv_hit")) == "1")
        stake = sum(fnum(u.get("total")) for r, u in bset)
        ret = sum(fnum(r.get("uv_ret")) for r, u in bset)
        _pairs = [(fnum(u.get("total")), fnum(r.get("uv_ret"))) for r, u in bset]
        _lo, _hi, _se = _roi_ci95(_pairs)
        return {"buy": len(bset), "hits": hits, "skip": skip, "stake": int(stake), "ret": int(ret),
                "roi": round(ret / stake * 100, 1) if stake else 0,
                "roi_lo": (round(_lo, 1) if _lo is not None else None),
                "roi_hi": (round(_hi, 1) if _hi is not None else None)}

    def agg_uvp(rs, name):
        """v84: 実弾4点のうち条件を満たす点だけ買った場合の集計(記録のみ)。"""
        buy = hits = 0; stake = ret = 0.0; pts = 0
        for r in rs:
            if r.get("status") != "settled":
                continue
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            if not u:
                continue
            k, s_, r_ = uvp_result(r, u, name)
            if not k:
                continue
            buy += 1; pts += k; stake += s_; ret += r_
            hits += 1 if r_ > 0 else 0
        return {"buy": buy, "points": pts, "hits": hits, "stake": int(stake), "ret": int(ret),
                "roi": round(ret / stake * 100, 1) if stake else 0}

    def agg_uvfav(rs, field, lo, hi):
        """v91: 本命オッズ帯で切ったA案/B案(記録のみ)。"""
        buy = hits = 0; stake = ret = 0.0
        for r in rs:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            ok, s_, r_ = uvfav_result(r, u or {}, field, lo, hi)
            if not ok:
                continue
            buy += 1; stake += s_; ret += r_
            hits += 1 if r_ > 0 else 0
        return {"buy": buy, "settled": buy, "hits": hits, "stake": int(stake),
                "ret": int(ret), "roi": round(ret / stake * 100, 1) if stake else 0}

    def agg_form(rs, gate=True):
        """v95: E案フォーメーションの集計。"""
        buy = hits = bset = 0; stake = ret = 0.0
        for r in rs:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            gv = (u or {}).get("form") or {}
            if not gv.get("picks"):
                continue
            if gate == "noev":
                if _fnum(gv.get("min_odds")) < _FORM_MIN_ODDS:
                    continue
            elif gate is not None and bool(gv.get("flag")) != gate:
                continue
            buy += 1
            if r.get("status") == "settled":
                bset += 1
                stake += sum((p.get("stake", 0) or 0) for p in gv["picks"])
                ret += _fnum(gv.get("ret"))
                hits += 1 if gv.get("hit") else 0
        return {"buy": buy, "settled": bset, "hits": hits, "stake": int(stake),
                "ret": int(ret), "roi": round(ret / stake * 100, 1) if stake else 0}

    def agg_mkt1(rs, gate=True):
        """v94: 1号艇1着(合成単勝・記録のみ)の集計。"""
        buy = hits = bset = 0; stake = ret = 0.0
        for r in rs:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            kv = (u or {}).get("mkt1") or {}
            if not kv.get("flag"):
                continue
            if gate is not None and bool(kv.get("buy")) != gate:
                continue
            buy += 1
            if r.get("status") == "settled":
                bset += 1; stake += _MKT1_UNIT; ret += _fnum(kv.get("ret"))
                hits += 1 if kv.get("hit") else 0
        return {"buy": buy, "settled": bset, "hits": hits, "stake": int(stake),
                "ret": int(ret), "roi": round(ret / stake * 100, 1) if stake else 0}

    def agg_fix1(rs, field="fix1", gate=True):
        """v93: 1着1号艇固定(記録のみ)の集計。gate=True 通過のみ / False 不通過 / None 全件。"""
        buy = hits = bset = 0; stake = ret = 0.0
        for r in rs:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            fv = (u or {}).get(field) or {}
            if not fv.get("second"):
                continue
            if gate is not None and bool(fv.get("flag")) != gate:
                continue
            buy += 1
            if r.get("status") == "settled":
                bset += 1
                stake += _FIX1_UNIT * int(fv.get("n") or len(fv.get("picks") or []) or 8)
                ret += _fnum(fv.get("ret"))
                hits += 1 if fv.get("hit") else 0
        return {"buy": buy, "settled": bset, "hits": hits, "stake": int(stake),
                "ret": int(ret), "roi": round(ret / stake * 100, 1) if stake else 0}

    def agg_midev(rs, shadow=None):
        """中オッズEV(記録のみ)の集計。shadow=影バケット名 なら派生買い目で集計。"""
        buy = hits = bset = 0; stake = ret = 0.0
        for r in rs:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                continue
            mv = (u or {}).get("midev") or {}
            if shadow:
                sub, s_, r_, st_ = midev_shadow_result(r, mv, shadow)
                if not sub:
                    continue
                buy += 1
                if st_:
                    bset += 1; stake += s_; ret += r_
                    hits += 1 if r_ > 0 else 0
                continue
            if not mv.get("picks"):
                continue
            buy += 1
            if r.get("status") == "settled" and str(mv.get("hit", "")) != "":
                bset += 1
                stake += _fnum(mv.get("total")); ret += _fnum(mv.get("ret"))
                if str(mv.get("hit")) == "1":
                    hits += 1
        return {"buy": buy, "settled": bset, "hits": hits, "stake": int(stake),
                "ret": int(ret), "roi": round(ret / stake * 100, 1) if stake else 0}

    def agg_uv_stop(rs, field="dec_stable", N=5):
        # A案: 安定型を「その日N連敗したらその日以降は買わない」ルールで集計(検証済み99.4%)。
        # settledの買いを日付ごと・時刻順に並べ、連敗がNに達したらその日の残りを除外。
        by_date = {}
        for r in rs:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                u = {}
            if u.get(field) == "買い" and r.get("status") == "settled":
                by_date.setdefault(r.get("date"), []).append((r, u))
        buy = hits = 0; stake = 0.0; ret = 0.0; stopped = 0
        for d, lst in by_date.items():
            lst.sort(key=lambda ru: str(ru[0].get("closed_at") or ru[0].get("ts") or ""))
            run = 0
            for r, u in lst:
                if run >= N:
                    stopped += 1
                    continue
                buy += 1; stake += fnum(u.get("total"))
                h = 1 if str(r.get("uv_hit")) == "1" else 0
                hits += h; ret += fnum(r.get("uv_ret"))
                run = 0 if h else run + 1
        return {"buy": buy, "hits": hits, "stopped": stopped, "stake": int(stake), "ret": int(ret),
                "roi": round(ret / stake * 100, 1) if stake else 0}

    def agg_rare(rs, field="rare", ex_ok_only=False):
        buy = hits = 0; stake = 0.0; ret = 0.0
        for r in rs:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                u = {}
            rr = u.get(field) or {}
            if ex_ok_only and rr.get("ex_skip") is not False:   # v74: 展示3位以下(=見送りでない)と確認できた分だけ
                continue
            if rr.get("flag") and rr.get("picks") and r.get("status") == "settled":
                buy += 1
                stake += sum((p.get("stake", 0) or 0) for p in rr["picks"])
                hits += 1 if rr.get("hit") else 0
                ret += fnum(rr.get("ret"))
        return {"buy": buy, "hits": hits, "stake": int(stake), "ret": int(ret),
                "roi": round(ret / stake * 100, 1) if stake else 0}

    def agg_rare_box(rs, field, box, ex_ok_only=True):
        """v126: 波乱BOXの通算。展示3位以下(ex_skip False)の分だけ。"""
        buy = hits = 0; stake = 0.0; ret = 0.0
        for r in rs:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                u = {}
            rr = u.get(field) or {}
            if ex_ok_only and rr.get("ex_skip") is not False:
                continue
            if ex_ok_only and not _box_ok(rr, r.get("date"), r.get("rno")):   # v132 / v145: 買っていないBOXは数えない
                continue
            bx = rr.get(box) or {}
            if rr.get("flag") and bx.get("picks") and r.get("status") == "settled" and str(bx.get("hit", "")) != "":
                buy += 1
                stake += sum((p.get("stake", 0) or 0) for p in bx["picks"])
                hits += 1 if str(bx.get("hit")) == "1" else 0
                ret += fnum(bx.get("ret"))
        return {"buy": buy, "hits": hits, "stake": int(stake), "ret": int(ret),
                "roi": round(ret / stake * 100, 1) if stake else 0}

    def agg_rare_box_ab(rs, mode):
        """v132: 波乱BOX(2連単＋3連単合計)の A・B 別の通算。"""
        buy = hits = 0; stake = 0.0; ret = 0.0
        for r in rs:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                u = {}
            v = u.get("rare20") or {}
            ab = v.get("ab")
            if not (v.get("flag") and ab and v.get("ex_skip") is False and r.get("status") == "settled"):
                continue
            if mode in ("orA", "orB", "orA4"):   # v135: AかB × 1号艇A級/B級 / v145: orA4=案2(A級勝負×展示4位以下)
                if not ab.get("c1"):
                    continue
                ok = bool(ab.get("A") or ab.get("B")) and ((ab.get("c1") in ("A1", "A2")) == (mode != "orB"))
                if mode == "orA4":
                    ok = ok and _box_plan2(v)
            else:
                ok = (ab.get("A") or ab.get("B")) if mode == "or" else (ab.get("A") and ab.get("B"))
            if not ok:
                continue
            bxs = [b for b in (v.get("box2") or {}, v.get("box4") or {}) if b.get("picks")]
            if not bxs or any(str(b.get("hit", "")) == "" for b in bxs):
                continue
            buy += 1
            stake += sum((p.get("stake", 0) or 0) for b in bxs for p in b["picks"])
            ret += sum(fnum(b.get("ret")) for b in bxs)
            hits += 1 if any(str(b.get("hit")) == "1" for b in bxs) else 0
        return {"buy": buy, "hits": hits, "stake": int(stake), "ret": int(ret),
                "roi": round(ret / stake * 100, 1) if stake else 0}

    def agg_plan(rs, field, ok):
        """v110: G案・I案の通算(ok(v)が真のものが買い)。"""
        buy = hits = 0; stake = 0.0; ret = 0.0
        for r in rs:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                u = {}
            v = u.get(field) or {}
            if ok(v) and r.get("status") == "settled" and str(v.get("hit", "")) != "":
                buy += 1
                stake += sum((p.get("stake", 0) or 0) for p in v.get("picks") or [])
                hits += 1 if str(v.get("hit")) == "1" else 0
                ret += fnum(v.get("ret"))
        return {"buy": buy, "hits": hits, "stake": int(stake), "ret": int(ret),
                "roi": round(ret / stake * 100, 1) if stake else 0}
    _gok = lambda v: v.get("status") == "買い" and bool(v.get("picks"))
    _iok = lambda v: bool(v.get("flag"))

    def agg_fplan(rs):
        buy = hits = 0; stake = 0.0; ret = 0.0
        for r in rs:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                u = {}
            d = u.get("fplan") or {}
            if d.get("picks") and r.get("status") == "settled":
                buy += 1
                stake += sum((p.get("stake", 0) or 0) for p in d["picks"])
                hits += 1 if d.get("hit") else 0
                ret += fnum(d.get("ret"))
        return {"buy": buy, "hits": hits, "stake": int(stake), "ret": int(ret),
                "roi": round(ret / stake * 100, 1) if stake else 0, "live": _F_LIVE}

    def agg_droi(rs):
        buy = hits = 0; stake = 0.0; ret = 0.0
        for r in rs:
            try:
                u = json.loads(r.get("uv_json") or "{}")
            except Exception:
                u = {}
            d = u.get("droi") or {}
            if d.get("picks") and r.get("status") == "settled":
                buy += 1
                stake += sum((p.get("stake", 0) or 0) for p in d["picks"])
                hits += 1 if d.get("hit") else 0
                ret += fnum(d.get("ret"))
        return {"buy": buy, "hits": hits, "stake": int(stake), "ret": int(ret),
                "roi": round(ret / stake * 100, 1) if stake else 0}

    today = [r for r in rows if r.get("date") == hd]
    dates = sorted(set(r.get("date") for r in rows if r.get("date")))
    return {"ok": True, "hd": hd, "dates": dates,
            "today": {"hit": agg_hit(today), "uv40": agg_uv(today, "dec40"), "uv55": agg_uv(today, "dec55"),
                      "uv_stable": agg_uv(today, "dec_stable"), "uv_stable_stop": agg_uv_stop(today),
                      "rare_upset": agg_rare(today),
                      "rare_upset20": agg_rare(today, "rare20"),
                      "rare_upset_exok": agg_rare(today, "rare", True),
                      "rare_box2": agg_rare_box(today, "rare", "box2"), "rare_box4": agg_rare_box(today, "rare", "box4"),
                      "rare20_box2": agg_rare_box(today, "rare20", "box2"), "rare20_box4": agg_rare_box(today, "rare20", "box4"),
                      "rare20_box_AorB": agg_rare_box_ab(today, "or"), "rare20_box_AandB": agg_rare_box_ab(today, "and"),
                      "rare20_box_AorB_Acls": agg_rare_box_ab(today, "orA"), "rare20_box_AorB_Bcls": agg_rare_box_ab(today, "orB"),
                      "rare20_box_plan2": agg_rare_box_ab(today, "orA4"),
                      "uv40_kp6": agg_uv(today, "dec_kp6"), "uv40_kp7": agg_uv(today, "dec_kp7"),
                      "uv40_m50": agg_uv(today, "dec_m50"), "uv40_m60": agg_uv(today, "dec_m60"),
                      "uv40_kp8": agg_uv(today, "dec_kp8"), "uv40_conf20": agg_uv(today, "dec_conf20"),
                      "uv40_ex": agg_uv(today, "dec40_ex"),
                      "uv40_calm": agg_uv(today, "dec40_calm"),
                      "uv40_ev12": agg_uv(today, "dec40_ev12"),
                      "uv40_ev13": agg_uv(today, "dec40_ev13"),
                      "uv40_lane": agg_uv(today, "dec40_lane"),
                      "uv40_stable": agg_uv(today, "dec40_stable"),
                      "uv40_in": agg_uv(today, "dec40_in"),
                      "uv40_in_ev": agg_uv(today, "dec40_in_ev"),
                      "uv_in_ev12": agg_uv(today, "dec_in_ev12"),
                      "uvp": {nm: agg_uvp(today, nm) for nm, _, _ in _UVP_FILTERS},
                      "form": agg_form(today, True), "form_skip": agg_form(today, False),
                      "form_all": agg_form(today, None), "form_noev": agg_form(today, "noev"),
                      "mkt1": agg_mkt1(today, True), "mkt1_all": agg_mkt1(today, None),
                      "fix1": agg_fix1(today, "fix1", True), "fix1_nogate": agg_fix1(today, "fix1", False),
                      "fix1ex": agg_fix1(today, "fix1ex", None),
                      "midev": agg_midev(today),
                      "midev_ev1ev2": agg_midev(today, "midev_ev1ev2"),
                      "midev_n23": agg_midev(today, "midev_n23"),
                      "midev_sel": agg_midev(today, "midev_sel"),
                      "midev_ev2n2": agg_midev(today, "midev_ev2n2"),
                      "midev_ev2h1": agg_midev(today, "midev_ev2h1"),
                      "midev_ev2gap": agg_midev(today, "midev_ev2gap"),
                      "midev_fav825": agg_midev(today, "midev_fav825"),
                      "midev_fav2540": agg_midev(today, "midev_fav2540"),
                      "midev_favlo": agg_midev(today, "midev_favlo"),
                      "midev_favhi": agg_midev(today, "midev_favhi"),
                      "uvfav": {nm: agg_uvfav(today, fl, lo, hi) for nm, _, fl, lo, hi in _UVFAV_FILTERS},
                      "droi": agg_droi(today), "fplan": agg_fplan(today),
                      "gplan": agg_plan(today, "gplan", _gok), "iplan": agg_plan(today, "iplan", _iok),
                      "jplan": agg_plan(today, "jplan", _gok), "splan": agg_plan(today, "splan", _gok), "tplan": agg_plan(today, "tplan", _gok), "oplan": agg_plan(today, "oplan", _gok), "pplan": agg_plan(today, "pplan", _gok), "ibwide": agg_plan(today, "ibwide", _gok), "kplan": agg_plan(today, "kplan", _gok), "lplan": agg_plan(today, "lplan", _gok), "ibplan": agg_plan(today, "ibplan", _gok)},
            "cumulative": {"hit": agg_hit(rows), "uv40": agg_uv(rows, "dec40"), "uv55": agg_uv(rows, "dec55"),
                           "uv_stable": agg_uv(rows, "dec_stable"), "uv_stable_stop": agg_uv_stop(rows),
                           "rare_upset": agg_rare(rows),
                           "rare_upset20": agg_rare(rows, "rare20"),
                           "rare_upset_exok": agg_rare(rows, "rare", True),
                           "rare_box2": agg_rare_box(rows, "rare", "box2"), "rare_box4": agg_rare_box(rows, "rare", "box4"),
                           "rare20_box2": agg_rare_box(rows, "rare20", "box2"), "rare20_box4": agg_rare_box(rows, "rare20", "box4"),
                           "rare20_box_AorB": agg_rare_box_ab(rows, "or"), "rare20_box_AandB": agg_rare_box_ab(rows, "and"),
                           "rare20_box_AorB_Acls": agg_rare_box_ab(rows, "orA"), "rare20_box_AorB_Bcls": agg_rare_box_ab(rows, "orB"),
                           "rare20_box_plan2": agg_rare_box_ab(rows, "orA4"),
                           "uv40_kp6": agg_uv(rows, "dec_kp6"), "uv40_kp7": agg_uv(rows, "dec_kp7"),
                           "uv40_m50": agg_uv(rows, "dec_m50"), "uv40_m60": agg_uv(rows, "dec_m60"),
                           "uv40_kp8": agg_uv(rows, "dec_kp8"), "uv40_conf20": agg_uv(rows, "dec_conf20"),
                           "uv40_ex": agg_uv(rows, "dec40_ex"),
                           "uv40_calm": agg_uv(rows, "dec40_calm"),
                           "uv40_ev12": agg_uv(rows, "dec40_ev12"),
                           "uv40_ev13": agg_uv(rows, "dec40_ev13"),
                           "uv40_lane": agg_uv(rows, "dec40_lane"),
                           "uv40_stable": agg_uv(rows, "dec40_stable"),
                           "uv40_in": agg_uv(rows, "dec40_in"),
                           "uv40_in_ev": agg_uv(rows, "dec40_in_ev"),
                           "uv_in_ev12": agg_uv(rows, "dec_in_ev12"),
                           "uvp": {nm: agg_uvp(rows, nm) for nm, _, _ in _UVP_FILTERS},
                           "form": agg_form(rows, True), "form_skip": agg_form(rows, False),
                           "form_all": agg_form(rows, None), "form_noev": agg_form(rows, "noev"),
                           "mkt1": agg_mkt1(rows, True), "mkt1_all": agg_mkt1(rows, None),
                           "fix1": agg_fix1(rows, "fix1", True), "fix1_nogate": agg_fix1(rows, "fix1", False),
                           "fix1ex": agg_fix1(rows, "fix1ex", None),
                           "midev": agg_midev(rows),
                           "midev_ev1ev2": agg_midev(rows, "midev_ev1ev2"),
                           "midev_n23": agg_midev(rows, "midev_n23"),
                           "midev_sel": agg_midev(rows, "midev_sel"),
                           "midev_ev2n2": agg_midev(rows, "midev_ev2n2"),
                           "midev_ev2h1": agg_midev(rows, "midev_ev2h1"),
                           "midev_ev2gap": agg_midev(rows, "midev_ev2gap"),
                           "midev_fav825": agg_midev(rows, "midev_fav825"),
                           "midev_fav2540": agg_midev(rows, "midev_fav2540"),
                           "midev_favlo": agg_midev(rows, "midev_favlo"),
                           "midev_favhi": agg_midev(rows, "midev_favhi"),
                           "uvfav": {nm: agg_uvfav(rows, fl, lo, hi) for nm, _, fl, lo, hi in _UVFAV_FILTERS},
                           "droi": agg_droi(rows), "fplan": agg_fplan(rows),
                           "gplan": agg_plan(rows, "gplan", _gok), "iplan": agg_plan(rows, "iplan", _iok),
                           "jplan": agg_plan(rows, "jplan", _gok), "splan": agg_plan(rows, "splan", _gok), "tplan": agg_plan(rows, "tplan", _gok), "oplan": agg_plan(rows, "oplan", _gok), "pplan": agg_plan(rows, "pplan", _gok), "ibwide": agg_plan(rows, "ibwide", _gok), "kplan": agg_plan(rows, "kplan", _gok), "lplan": agg_plan(rows, "lplan", _gok), "ibplan": agg_plan(rows, "ibplan", _gok)}}


# ================= 過小評価モーターキー・3連単EVモデル =================
# 戸田7R(5-1-3)の勝ち筋をモデル化。検証: 不人気(選手2連率低)×モーター良の艇は3着以内+4pt(31→35.5%)。
# ボート2連率は3着以内を予測しない(相関0.002)ので参考のみ。妙味はライブオッズでのみ測れる=前向き検証。
def _uv_extract(race):
    """各枠の 全国2連率/モータ2連率/ボート2連率 を取り出す。"""
    ents = []
    _collect_with_key(race, "national_win_rate", ents)
    by = {}
    for e in ents:
        n = e.get("entry_number")
        if not n:
            continue
        by[int(n)] = {
            "nat2": _num(e.get("national_top_2_percent"), np.nan),
            "motor2": _num(e.get("motor_top_2_percent"), np.nan),
            "boat2": _num(e.get("boat_top_2_percent"), np.nan),
        }
    return by


def _marginal_top3(power):
    """各枠が3着以内(1-3着のどこか)に入るモデル確率。"""
    tri = trifecta_probs_pl(power)
    out = {f: 0.0 for f in range(1, 7)}
    for (i, j, k), p in tri.items():
        out[i] += p; out[j] += p; out[k] += p
    return out


def _roi_ci95(pairs):
    """回収率(=Σ払戻/Σ投資)の95%信頼区間。pairs=[(投資,払戻),...]（精算済みのみ）。
    比推定量の分散 Var ≈ n/(n-1) * Σ(r_i - roi*s_i)^2 / S^2 を正規近似したもの。
    払戻の裾が重い(数本の大穴が支配)ため、これは「最低でもこれくらい広い」目安。
    戻り値: (下限%, 上限%, 標準誤差%) / 計算不能なら (None, None, None)。"""
    n = len(pairs)
    S = sum(x[0] for x in pairs)
    R = sum(x[1] for x in pairs)
    if n < 2 or S <= 0:
        return (None, None, None)
    roi = R / S
    v = sum((r - roi * st) ** 2 for st, r in pairs) * n / (n - 1) / (S * S)
    se = math.sqrt(v) if v > 0 else 0.0
    return (max(0.0, 100 * (roi - 1.96 * se)), 100 * (roi + 1.96 * se), 100 * se)


def _uv_stars(gap, basket_ev):
    s = 1
    if gap >= 2: s += 1
    if gap >= 3: s += 1
    if basket_ev >= 1.0: s += 1
    if basket_ev >= 1.3: s += 1
    return min(5, s)


def undervalue_pick(race, odds_map):
    boats = extract_boats(race)
    power = predict_power(boats)                 # モデルP(1着)
    top3 = _marginal_top3(power)                 # モデルP(3着以内)
    mm = _uv_extract(race)
    frames = list(range(1, 7))
    # 人気ランク(全国2連率が高い=人気, rank1=最人気) / 機力ランク(モータ2連率が高い, rank1=最良)
    nat = {f: (mm.get(f, {}).get("nat2") if not np.isnan(mm.get(f, {}).get("nat2", np.nan)) else 0.0) for f in frames}
    mot = {f: (mm.get(f, {}).get("motor2") if not np.isnan(mm.get(f, {}).get("motor2", np.nan)) else 0.0) for f in frames}
    nat_rank = {f: r for r, f in enumerate(sorted(frames, key=lambda x: nat[x], reverse=True), 1)}
    mot_rank = {f: r for r, f in enumerate(sorted(frames, key=lambda x: mot[x], reverse=True), 1)}
    # 過小評価ギャップ = 人気ランク - 機力ランク (正=機力の割に不人気=妙味)
    gap = {f: nat_rank[f] - mot_rank[f] for f in frames}
    # 候補: モーター2連率>=25 かつ ギャップ>=2 かつ 本命級でない(モデルP(1着)が最上位ではない)
    honmei = max(frames, key=lambda f: power.get(f, 0))
    cand = [f for f in frames if mot[f] >= 25 and gap[f] >= 2 and f != honmei]
    if not cand:
        # v65: dec_stable 等が抜けていて画面に「安定型:None」と出ていたため、全バケットを埋める。
        #      進入は買い/見送りに関係なく毎レース見たいので lane もここで返す。
        _lane0 = _lane_map(race)
        _known0 = all(_lane0.get(f) for f in range(1, 7))
        _inv0 = {c: f for f, c in _lane0.items()} if _known0 else {}
        return {"decision": "見送り", "dec40": "見送り", "dec55": "見送り", "stars": 1,
                "dec_stable": "見送り",
                "dec_kp6": "見送り", "dec_kp7": "見送り",
                "dec_m50": "見送り", "dec_m60": "見送り",
                "dec_kp8": "見送り", "dec_conf20": "見送り",
                "dec40_ex": "見送り", "dec40_calm": "見送り",
                "dec40_ev12": "見送り", "dec40_ev13": "見送り", "dec40_lane": "見送り",
                "lane": {"known": _known0,
                         "wakunari": bool(_known0 and all(_lane0[f] == f for f in range(1, 7))),
                         "text": ("-".join(str(_inv0[c]) for c in range(1, 7)) if len(_inv0) == 6 else ""),
                         "key_out": False, "key_in": False, "honmei_moved": False},
                "honmei": honmei, "key": None, "picks": [], "total": 0, "basket_ev": 0,
                "reason": f"過小評価キー(機力良×不人気)が見当たらないため見送り。本命{honmei}号艇。"}
    X = max(cand, key=lambda f: (gap[f], mot[f]))    # ギャップ最大→モーター最良
    # 本命勢P,Q,R = モデルP(1着)上位(Xを除く)
    order = [f for f in sorted(frames, key=lambda f: power.get(f, 0), reverse=True) if f != X]
    P, Q, R = order[0], order[1], order[2]
    # 買い目: Xを3着中心・2着少し・1着1点で絡める(戸田7Rの型)
    combos = [((P, Q, X), 200, "3着(本命順)"), ((Q, P, X), 200, "3着(本命逆)"), ((P, R, X), 200, "3着(3番手)"),
              ((P, X, Q), 150, "2着"), ((Q, X, P), 150, "2着(逆)"), ((P, X, R), 100, "2着(裏)"),
              ((X, P, Q), 100, "1着(上振れ)"), ((X, Q, P), 100, "1着(裏)")]
    # v59(2026-09-06 ユーザ承認): キーを1着に置く2点は実弾から外す(8点1200円→6点1000円)。
    #   ライブ9日(≥40買い286R)の役割別収支: 3着3点77.9% / 2着2点86.7% / 2着(裏)97.6% に対し
    #   1着(上振れ)26.5% / 1着(裏)11.5% ＝572点に57,200円投じて的中2本・払戻10,060円の死に金。
    #   この2点を外すだけで ≥40 は 64.8%→74.3% に改善。ただし常滑370倍(キー1着)の型は今後拾えない。
    # 重要: ゲート計算(odds_ok の max_odds、basket_ev)は従来どおり8点ベースのまま維持する。
    #   6点ベースに変えると odds_ok の意味が変わり、買うレースの集合そのものが過去の検証とズレるため。
    # v62(2026-09-06 ユーザ承認): さらに「3着(本命順)=P-Q-X」「3着(3番手)=P-R-X」も実弾から外す(6点1,000円→4点600円)。
    #   ライブ10日(≥40買い286R・8点記録)の点別収支:
    #     P-Q-X 30.1%(95%区間 6〜54) / P-R-X 24.5%(0〜55) ← 区間上限が100%を大きく下回る=構造的に負け
    #     Q-P-X 114.4% / P-X-Q 102.4% / Q-X-P 106.7% / P-X-R 90.8% ← 残す4点
    #   P-Q-X は8点中いちばん人気(平均41倍・中央値29倍)で的中7本と多いのに1本あたり払戻2,463円=薄い。
    #   ＝「本命1位→2位→キー3着」という最もありがちな並びは群衆が買いすぎ、控除率25%を超えられない。
    #   1日ずつ抜くjackknifeで9日すべて 6点(61〜82%) < 2点除外(83〜121%)。特定日の1発依存ではない。
    #   ただし的中率は13.3%→9.8%に低下（連敗は長くなる）。4点セット自体の95%区間は48〜163%で、
    #   「勝ちが証明された」わけではない。証明できたのは「外した2点が明確に負けている」ことだけ。
    # 重要: ゲート計算(odds_ok の max_odds、basket_ev8)は従来どおり8点ベースのまま維持する。
    _UV_DROP = ("1着(上振れ)", "1着(裏)", "3着(本命順)", "3着(3番手)")
    if _UV_DROP_V156 is not None:   # v156
        _UV_DROP = _UV_DROP_V156
    # v64(2026-09-06 ユーザ指示): 実際に賭ける金額を「1点1,000円の均等」に変更(4点=4,000円/レース)。
    #   ・均等フラットは運用ルールv54の検証どおり(ダッチング=オッズ配分は期待値不変・均等が最善)。
    #   ・重み配分が変わるため過去BTの数字も微妙に変わる: 4点は傾斜600円で105.6% → 均等で103.6%。
    #   ・combos に書いた 200/150/100 は【ゲート計算専用の従来ウェイト】として据え置く。
    #     odds_ok(max_odds) と basket_ev8 を従来8点ベースのまま保つことで、
    #     「買うレースの集合」を過去の検証と地続きにする(ここを動かすと全部の数字が繋がらなくなる)。
    _UV_UNIT = 1000   # 1点あたりの実際の賭け金
    tri = trifecta_probs_pl(power)
    picks = []
    picks_all = []                      # v62: 外した点も含む全8点(後から点別に検証できるようにするため)
    exp_ret = 0.0; total = 0            # 実際に賭ける点(v62=4点600円)
    exp_ret8 = 0.0; total8 = 0          # 判定用の従来8点(据え置き)
    odds_all = []
    for (ijk, stake, pos) in combos:
        cs = f"{ijk[0]}-{ijk[1]}-{ijk[2]}"
        p = tri.get(ijk, 0.0)
        o = odds_map.get(cs) if odds_map else None
        ev = round(p * o, 2) if o else None
        payout = int(round(stake * o)) if o else None
        total8 += stake
        if o:
            exp_ret8 += stake * p * o
            odds_all.append(o)
        bet = _UV_UNIT               # v64: 実際の賭け金は1点1,000円の均等
        rec = {"combo": cs, "pos": pos, "P": round(p, 4), "hit_pct": round(p * 100, 1),
               "odds": o, "ev": ev, "stake": bet,
               "payout": (int(round(bet * o)) if o else None)}
        # v85: 形で外す4点に加えて、点ごとのオッズ上限とEVフロアでも落とす。
        # 朝の候補リストはオッズ未取得(odds_map が空)で呼ばれる。そこでは絞り込めないので
        # 従来どおり4点を暫定表示し、締切前の判定(オッズあり)でだけ絞る。
        _leg_ok = True
        if odds_map and pos not in _UV_DROP:
            if _UV_LEG_ODDS_CAP is not None and (not o or o > _UV_LEG_ODDS_CAP):
                _leg_ok = False
            if _leg_ok and _UV_LEG_ODDS_MIN is not None and (not o or o < _UV_LEG_ODDS_MIN):   # v156
                _leg_ok = False
            if _leg_ok and _UV_LEG_EV_FLOOR is not None and (not o or p * o < _UV_LEG_EV_FLOOR):
                _leg_ok = False
            if _leg_ok and _UV_LEG_EV_CAP is not None and (not o or p * o >= _UV_LEG_EV_CAP):   # v179
                _leg_ok = False
        picks_all.append(dict(rec, bet=(pos not in _UV_DROP and _leg_ok)))
        if pos in _UV_DROP:
            continue                     # 賭けない(ゲート計算には従来どおり参加させる)
        if not _leg_ok:
            continue                     # v85: オッズ上限/EVフロアで落とした点(ゲート計算には参加済み)
        picks.append(rec)
        total += bet
        if o:
            exp_ret += bet * p * o
    basket_ev = round(exp_ret / total, 3) if total else 0
    basket_ev8 = round(exp_ret8 / total8, 3) if total8 else 0   # 影バケットのEVフロア判定用
    max_odds = max(odds_all, default=0)
    odds_ok = (max_odds >= 15)
    # 全国2連率フロア: キーの全国2連率0〜4%は実力的に着に絡めず回収率35%と大負け(過去182日で検証)。
    # 5%以上に限定すると≥40:71→77%・≥55:90→97%へ改善し、100倍以上の大穴もほぼ全て残る(112/121・21/22本)。
    nat_ok = (nat[X] >= 5)
    # キー自身の1着確率(モデルP(1着))。過去182日検証: keyp>=10%は回収率90.5%で全7か月中6か月>keyp<10%=構造的に安定。
    # keyp<10%(買いの85%)は全月100%割れ。大穴の87%はkeyp<10%帯から出るため、安定型では大穴はほぼ消える(トレードオフ)。
    keyp = float(power.get(X, 0.0))
    keyp_ok = (keyp >= 0.10)
    keyp_ok6 = (keyp >= 0.06)   # 追加(v50): ライブ候補フロア keyp>=6%
    keyp_ok7 = (keyp >= 0.07)   # 追加(v50): ライブ候補フロア keyp>=7%
    keyp_ok8 = (keyp >= 0.08)   # 追加(v51): 見送り検証 keyp>=8%
    conf_uv = _conf_gap(power)[0]   # 本命自信度(v51: conf>=0.2 見送り検証用)
    pgap_uv = _conf_gap(power)[1]   # 本命の抜け=パワー1位と2位の差/1位。小さい=本命が飛び抜けてない混戦
    # 3つを並走: ≥40(大穴型) / ≥55(厳選) / 安定型(≥40 かつ keyp≥10%=キーに地力あり)。全て全国2連率≥5%フロア適用。
    # v52(2026-09-02 ユーザ承認): ≥40 を「本命が抜けてない混戦(pgap<=0.50)」だけに限定。
    #   半年BT 76.1%->91.9%・現行超え5/6月・大穴3本抜き85.5%(頑健)。的中率19->15%だが1発が高配当。依然100%未満(約-8%)。
    dec40 = "買い" if (odds_map and gap[X] >= 3 and mot[X] >= 40 and odds_ok and nat_ok and pgap_uv <= 0.50) else "見送り"
    dec55 = "買い" if (odds_map and gap[X] >= 3 and mot[X] >= 55 and odds_ok and nat_ok) else "見送り"
    dec_stable = "買い" if (odds_map and gap[X] >= 3 and mot[X] >= 40 and odds_ok and nat_ok and keyp_ok) else "見送り"
    # v168: A案の実弾ゲート（dec_stable 自体は変えない＝記録は従来どおり。実際に買うかだけ a_gate で決める）
    try:
        _gr = race.get("grade_number") if isinstance(race, dict) else None
        _gr = int(_gr) if _gr is not None else None
    except Exception:
        _gr = None
    _ag_ippan = (_gr is None or _gr == 5) if _A_GATE_IPPAN_ONLY else True
    _ag_nat = (nat[X] < _A_GATE_NAT2_MAX) if _A_GATE_NAT2_MAX is not None else True
    _ag_key1 = bool(_A_SKIP_KEY1 and int(X) == 1)   # v201: キーが1号艇のレースは買わない
    a_gate = {"ok": bool(_ag_ippan and _ag_nat and not _ag_key1), "grade": _gr, "ippan": bool(_ag_ippan),
              "nat2": round(float(nat[X]), 2), "nat2_ok": bool(_ag_nat), "key1": _ag_key1,
              "live": bool(_A_LIVE)}   # v222: False＝この行のA案は記録のみ
    # 追加(v50): ≥40条件 に keyp フロア6%/7% を掛けた影バケット(実際の買いは変えない・記録のみ)
    dec_kp6 = "買い" if (odds_map and gap[X] >= 3 and mot[X] >= 40 and odds_ok and nat_ok and keyp_ok6) else "見送り"
    dec_kp7 = "買い" if (odds_map and gap[X] >= 3 and mot[X] >= 40 and odds_ok and nat_ok and keyp_ok7) else "見送り"
    # 追加(v50-2): motorフロアの影バケット(≥40条件のmotを50/60に上げたもの・記録のみ)
    dec_m50 = "買い" if (odds_map and gap[X] >= 3 and mot[X] >= 50 and odds_ok and nat_ok) else "見送り"
    dec_m60 = "買い" if (odds_map and gap[X] >= 3 and mot[X] >= 60 and odds_ok and nat_ok) else "見送り"
    # 追加(v51): 見送り検証の対決 — keyp>=8% と 本命自信度conf>=0.2 を並走(記録のみ)
    dec_kp8 = "買い" if (odds_map and gap[X] >= 3 and mot[X] >= 40 and odds_ok and nat_ok and keyp_ok8) else "見送り"
    dec_conf20 = "買い" if (odds_map and gap[X] >= 3 and mot[X] >= 40 and odds_ok and nat_ok and conf_uv >= 0.20) else "見送り"
    # 追加(v56): ≥40混戦 から「1号艇の展示タイムが場内下位(5-6位=不調)」を除外する影バケット。
    # 過去BT: 混戦94.8%→展示不調除外で100.4%(月別5/7改善だが6-7月は悪化)。本命(≒1号艇)が仕上がってない=軸が不安、を外す。
    bd_ex = {b.get("frame"): b for b in boats}
    ex1 = bd_ex.get(1, {}).get("ex")
    exs_all = [bd_ex[f].get("ex") for f in range(1, 7) if f in bd_ex and bd_ex[f].get("ex") is not None]
    ex1_rank = (1 + sum(1 for v in exs_all if v < ex1)) if (ex1 is not None and len(exs_all) >= 5) else None
    ex_bad = (ex1_rank is not None and ex1_rank >= 5)   # 1号艇展示5-6位=不調(データ欠損は除外しない=買い側)
    dec40_ex = "買い" if (dec40 == "買い" and not ex_bad) else "見送り"
    # 追加(v57): ≥40混戦 から「荒れ水面(波高≥4cm)」を除外する影バケット。
    # 過去BT(2143R): 混戦94.8%→波<4cmで101.0%(買い数77%残る)/波≥4cmは73.8%と明確に負け。
    # キーは機力(実力)がクリーンなスピード勝負で顕在化する賭け=荒れると結果がランダム化して壊れる。データ欠損は除外しない(=買い側)。
    _prev_uv = (race.get("preview") or {})
    _wave_uv = _prev_uv.get("wave_height")
    wave_rough = False
    if _wave_uv is not None:
        try: wave_rough = (float(_wave_uv) >= 4)
        except (TypeError, ValueError): wave_rough = False
    dec40_calm = "買い" if (dec40 == "買い" and not wave_rough) else "見送り"
    # 追加(v59): ≥40混戦 に「モデル期待値(basket_ev)フロア」を掛けた影バケット。記録のみ・実弾は変えない。
    # ライブ9日(≥40買い286R)で初めて測れた軸(過去データにオッズが無く従来は検証不能だった)。
    #   ev>=1.2=80.5%(148R) / ev>=1.3=85.7%(131R) に対し ev<1.2=48.0%(138R)＝捨てる側が明確に負け。
    #   ただし大穴3本抜きで39%、100%超は9日中3日＝まだ勝ち確定ではないので影バケットで並走観測する。
    # 判定は従来どおり8点ベースの basket_ev8 を使う(6点化前の数値と地続きにして比較可能にするため)。
    dec40_ev12 = "買い" if (dec40 == "買い" and basket_ev8 >= 1.2) else "見送り"
    dec40_ev13 = "買い" if (dec40 == "買い" and basket_ev8 >= 1.3) else "見送り"
    # 追加(v65): 展示進入ゲート。記録のみ(実弾は変えない)。
    #   過去170日(dec40混戦の買い2,052件)の実測:
    #     キーXが展示で外に押し出された      120件 ROI 66.2%  ← 負ける
    #     本命Pが展示で枠番から動いた         77件 ROI 約50%  ← 負ける
    #     キーXが展示で内に入った(前づけ成功)  67件 ROI100.7%
    #     キーXが展示で枠なり              1,865件 ROI 95.8%
    #   この2条件を外すだけで 8点94.2%→97.3%(大穴3本抜き97.5%)、実弾4点101.7%→104.9%。
    #   170日を1日ずつ抜くjackknifeで170/170日とも改善が保たれる(特定日の一発依存ではない)。
    #   理屈: この賭けは「機力のあるキーが3着に飛び込む」に賭けている。キーが外に回されると
    #   その前提が崩れ、本命が動くとレース全体の並びが読めなくなる。
    _lane = _lane_map(race)
    lane_known = all(_lane.get(f) for f in range(1, 7))
    lane_wakunari = bool(lane_known and all(_lane[f] == f for f in range(1, 7)))
    key_pushed_out = bool(lane_known and _lane[X] > X)
    key_moved_in = bool(lane_known and _lane[X] < X)
    honmei_moved = bool(lane_known and _lane[P] != P)
    lane_bad = bool(key_pushed_out or honmei_moved)
    lane_str = _lane_text(race)
    dec40_lane = "買い" if (dec40 == "買い" and not lane_bad) else "見送り"
    if odds_map and not picks:
        # v85: レースとしては条件を満たすが、4点のいずれもオッズ上限/EVフロアを通らなかった
        return {"decision": "見送り", "dec40": dec40, "dec55": dec55, "dec_stable": dec_stable, "a_gate": a_gate,
                "dec_kp6": dec_kp6, "dec_kp7": dec_kp7, "dec_m50": dec_m50, "dec_m60": dec_m60,
                "dec_kp8": dec_kp8, "dec_conf20": dec_conf20, "dec40_ex": dec40_ex,
                "dec40_calm": dec40_calm, "dec40_ev12": dec40_ev12, "dec40_ev13": dec40_ev13,
                "dec40_lane": dec40_lane,
                "lane": {"known": lane_known, "wakunari": lane_wakunari, "text": lane_str,
                         "key_out": key_pushed_out, "key_in": key_moved_in, "honmei_moved": honmei_moved},
                "stars": _uv_stars(gap[X], basket_ev), "honmei": P,
                "key": {"frame": X, "motor2": mot[X], "nat2": nat[X], "top3": round(top3[X], 3),
                        "gap": gap[X], "keyp": round(keyp, 3)},
                "picks": [], "picks_all": picks_all, "total": 0,
                "basket_ev": basket_ev, "basket_ev8": basket_ev8,
                "reason": (f"{X}号艇の過小評価キーは立っているが、買い目4点のいずれも"
                           f"オッズ{int(_UV_LEG_ODDS_CAP)}倍以下"
                           + (f"かつ1点EV{_UV_LEG_EV_FLOOR}以上" if _UV_LEG_EV_FLOOR is not None else "")
                           + "を満たさないため買わない。")}
    reason = (f"{X}号艇＝モーター2連率{mot[X]:.0f}%(機力{mot_rank[X]}位)なのに全国2連率{nat[X]:.0f}%(人気{nat_rank[X]}位)＝"
              f"実力の割に不人気で高オッズ。本命{P}号艇を軸に、{X}を3着中心で絡めて{len(picks)}点。"
              f"モデルは{X}の3着以内を{top3[X]*100:.0f}%と評価。")
    if not nat_ok:
        reason += f" ただしキーの全国2連率{nat[X]:.0f}%は5%未満＝実力不足帯(回収率35%)のため見送り。"
    if nat_ok and pgap_uv > 0.50:
        reason += f" ただし本命の抜け(pgap{pgap_uv:.2f})が大きい=本命が飛び抜けており妙味薄。≥40は混戦(pgap≤0.50)限定のため見送り。"
    if not lane_known:
        reason += " ※展示進入(直前情報)がまだ出ていないため、枠なり前提で計算した暫定値。"
    elif lane_wakunari:
        reason += f" 進入は枠なり({lane_str})。"
    else:
        reason += f" 進入が枠なりでない({lane_str})。"
        if key_pushed_out:
            reason += f"キー{X}号艇が{_lane[X]}コースへ押し出された＝この賭けの前提が崩れる型(過去ROI66%)。"
        elif key_moved_in:
            reason += f"キー{X}号艇が{_lane[X]}コースへ内に入った＝キーには有利な型(過去ROI101%)。"
        if honmei_moved:
            reason += f"本命{P}号艇が{_lane[P]}コースへ動いた＝並びが読めない型(過去ROI約50%)。"
    if not odds_map:
        reason += " オッズ未取得のため買い判断は保留(購入直前に要確認)。"
    return {"decision": dec55, "dec40": dec40, "dec55": dec55, "dec_stable": dec_stable, "a_gate": a_gate,
            "dec_kp6": dec_kp6, "dec_kp7": dec_kp7,
            "dec_m50": dec_m50, "dec_m60": dec_m60,
            "dec_kp8": dec_kp8, "dec_conf20": dec_conf20, "dec40_ex": dec40_ex,
            "dec40_calm": dec40_calm,
            "dec40_ev12": dec40_ev12, "dec40_ev13": dec40_ev13,
            "dec40_lane": dec40_lane,
            "lane": {"known": lane_known, "wakunari": lane_wakunari, "text": lane_str,
                     "key_out": key_pushed_out, "key_in": key_moved_in, "honmei_moved": honmei_moved},
            "stars": _uv_stars(gap[X], basket_ev), "honmei": P,
            "key": {"frame": X, "motor2": mot[X], "nat2": nat[X], "top3": round(top3[X], 3),
                    "gap": gap[X], "keyp": round(keyp, 3)}, "picks": picks,
            "picks_all": picks_all, "total": total,
            "basket_ev": basket_ev, "basket_ev8": basket_ev8, "reason": reason}


@app.get("/api/undervalue")
def api_undervalue(jcd: int = Query(...), rno: int = Query(...), hd: str = Query(...)):
    try:
        data = fetch_openapi(hd)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"openapi取得失敗: {e}"}, status_code=502)
    race = find_race(data, jcd, rno)
    if race is None:
        return JSONResponse({"ok": False, "error": "該当レースが見つかりません"}, status_code=404)
    odds_map = fetch_trifecta_odds(jcd, rno, hd)
    res = undervalue_pick(race, odds_map)
    res.update({"ok": True, "jcd": jcd, "rno": rno, "hd": hd,
                "odds_status": "ライブ（boatrace.jp）" if odds_map else "オッズ未取得"})
    return res


_UNDERVALUE_HTML = """<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>過小評価キー 3連単EV</title>
<style>
:root{--bg:#f4f6f9;--card:#fff;--line:#dbe2ea;--buy:#1c7a38;--skip:#8a97a5;--ink:#1a2330;--sub:#5c6b7a;--accent:#7a5b1c;--key:#b8860b}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"Hiragino Kaku Gothic ProN",sans-serif;padding:16px;max-width:860px;margin:0 auto}
h1{font-size:22px;margin:.2em 0}.sub{color:var(--sub);font-size:13px;line-height:1.6}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}.bar a,.btn{display:inline-block;padding:8px 12px;border-radius:10px;background:#eef2f7;color:#22303f;text-decoration:none;font-size:13px;border:1px solid var(--line);cursor:pointer}
.btn{background:var(--key);color:#fff;border:none;font-weight:700}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px;margin-top:14px}
label{font-size:12px;color:var(--sub)}select,input{padding:8px;border:1px solid var(--line);border-radius:8px;font-size:15px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:end}
.verdict{font-size:20px;font-weight:800}.buy{color:var(--buy)}.skip{color:var(--skip)}
.stars{color:var(--key);font-size:18px}.keybox{background:#fff8e6;border:1px solid #f0e2b8;border-radius:10px;padding:10px;margin:8px 0;font-size:13px}
table{width:100%;border-collapse:collapse;margin-top:8px}th,td{border-bottom:1px solid var(--line);padding:7px;font-size:14px;text-align:center}
th{color:var(--sub);font-weight:600;font-size:12px}.combo{font-weight:800}.tsub{color:var(--sub);font-size:12px}.big{font-size:17px;font-weight:800}
.note{background:#fff8e6;border:1px solid #f0e2b8;border-radius:10px;padding:10px;font-size:12px;color:#6b5a1f;margin-top:12px}
</style></head><body>
<h1>&#127775; 過小評価キー（3連単EV）</h1>
<div class="sub">戸田7R(5-1-3)の勝ち筋をモデル化。<b>選手成績は低いのにモーターが良い＝不人気で高オッズ</b>の艇を“軸ヒモ”にして本命と絡める。
検証済みの本物の優位は<b>+4pt(3着以内31→35.5%)と小さめ</b>。妙味(EV)はライブオッズでのみ測れる前向き検証ツール。</div>
<div class="bar"><a href="/final">締切5分前自動</a><a href="/trifecta">3連単的中率重視</a><a href="/dashboard">成績</a></div>
<div class="card"><div class="row">
  <div><label>場</label><br><select id="jcd">
  <option value="1">桐生</option><option value="2">戸田</option><option value="3">江戸川</option><option value="4">平和島</option>
  <option value="5">多摩川</option><option value="6">浜名湖</option><option value="7">蒲郡</option><option value="8">常滑</option>
  <option value="9">津</option><option value="10">三国</option><option value="11">びわこ</option><option value="12">住之江</option>
  <option value="13">尼崎</option><option value="14">鳴門</option><option value="15">丸亀</option><option value="16">児島</option>
  <option value="17">宮島</option><option value="18">徳山</option><option value="19">下関</option><option value="20">若松</option>
  <option value="21">芦屋</option><option value="22">福岡</option><option value="23">唐津</option><option value="24">大村</option></select></div>
  <div><label>R</label><br><input id="rno" type="number" min="1" max="12" value="7" style="width:70px"></div>
  <div><label>日付</label><br><input id="hd" type="date"></div>
  <div><button class="btn" onclick="go()">判定する</button></div>
</div></div>
<div id="out"></div>
<div class="note">⚠ 検証結果: 「不人気×モーター良」の3着以内優位は約+4pt(小さい)。ボート2連率は3着以内を予測しない(参考のみ)。控除率25%の壁は不変で勝ちは保証しません。妙味が出るのは市場がモーターを安く見たとき＝ライブのオッズ次第。前向きに通算EVを測る道具です。</div>
<script>
const $=id=>document.getElementById(id);
const jst=new Date(Date.now()+9*3600*1000);$("hd").value=jst.toISOString().slice(0,10);
function stars(n){return "★".repeat(n)+"☆".repeat(5-n);}
async function go(){
  $("out").innerHTML='<div class="card">判定中…</div>';
  const hd=$("hd").value.replaceAll("-","");
  const q=new URLSearchParams({jcd:$("jcd").value,rno:$("rno").value,hd:hd});
  try{
    const j=await (await fetch("/api/undervalue?"+q.toString())).json();
    if(!j.ok){$("out").innerHTML='<div class="card">取得できません：'+(j.error||"")+'</div>';return;}
    let h='<div class="card">';
    h+='<div class="verdict '+(j.decision==="買い"?"buy":"skip")+'">'+(j.decision==="買い"?"🟢 買い":"🔴 見送り")+'</div>';
    h+='<div class="stars">'+stars(j.stars)+'</div>';
    if(j.key){h+='<div class="keybox">⭐ 過小評価キー：<b>'+j.key.frame+'号艇</b>　モーター2連率 <b>'+j.key.motor2.toFixed(0)+'%</b>／全国2連率 '+j.key.nat2.toFixed(0)+'%　モデルの3着以内 <b>'+(j.key.top3*100).toFixed(0)+'%</b></div>';}
    h+='<div class="sub">本命 '+j.honmei+'号艇　'+j.reason+'</div>';
    if(j.picks&&j.picks.length){
      h+='<table><tr><th>買い目</th><th>役割</th><th>推定的中率</th><th>オッズ</th><th>EV</th><th>金額</th><th>的中時払戻</th></tr>';
      for(const p of j.picks){
        h+='<tr><td class="combo">'+p.combo+'</td><td class="tsub">'+p.pos+'</td><td>'+p.hit_pct+'%</td><td>'+(p.odds!=null?p.odds+'倍':'—')+'</td><td>'+(p.ev!=null?p.ev:'—')+'</td><td>'+p.stake+'円</td><td>'+(p.payout!=null?p.payout.toLocaleString()+'円':'—')+'</td></tr>';
      }
      h+='</table>';
      h+='<div class="sub" style="margin-top:8px">合計 <span class="big">'+j.total.toLocaleString()+'円</span>　<span class="tsub">モデル期待回収率(参考・保守的) '+(j.basket_ev*100).toFixed(0)+'%　オッズ：'+j.odds_status+'</span></div>';
    }
    h+='</div>';
    $("out").innerHTML=h;
  }catch(e){$("out").innerHTML='<div class="card">エラー：'+e+'</div>';}
}
</script></body></html>"""


@app.get("/undervalue", response_class=HTMLResponse)
def undervalue_page():
    return _UNDERVALUE_HTML


# ============ v190(2026-10-23 藤田「横の棒グラフを今のシステムに追加して」「独自で計算したやつで良い」) ============
#   梅吉AIの「選手別能力指数グラフ」と同じ見た目の横棒グラフを、自モデルの数字で出す。/power
#   能力指数 = predict_power の焼き込みロジットから「コース(枠)の項」を抜いた残り
#             (級・全国勝率・当地勝率・モーター2連率・ST・展示タイム)の合計を 平均50・標準偏差10 に換算。
#             換算係数は data/hist 直近40日 38,520艇で算出(平均0.007／標準偏差0.975)。
#             50 = 全選手の平均(茶色の線)。展示前は展示タイムの項が0(平均扱い)、STは平均STで代用。
#   右側の「1着確率」はコース込みの自モデル P(1着)(=いつもの総合力)。
#   参考(直近60日 9,464R): 能力指数1位の艇の1着率 36.2%／2位24.3%／3位16.2%／4位11.3%／5位7.6%／6位4.3%。
#   表示だけ。判定・買い目・台帳・精算・通知は一切変えない。
# v192(2026-10-23 藤田「梅吉をもっと参考に。棒に差がつきすぎてるのに的中できてない」「グラデーションは見にくい」):
#   梅吉の棒(10/23 156R)は1レース内の標準偏差2.15・幅6.5、自モデルは7.46・22.0で約3.5倍誇張していた。
#   → 散らばりを梅吉と同じにし(_PWX_K)、目盛りを30〜70に。棒は単色(1位だけオレンジ)。
#   10/23 確定99Rの比較: 指数1位の1着 自モデル40.4%／梅吉35.4%、相関0.81 → 中身は変えず見せ方だけ直す。
#   9/1〜10/22 6,588R: 指数1位が2〜6号艇だと差が9〜13でも1着34%(1号艇なら79%) → 枠込みの1着確率を棒の横に出す。
_PWX_MU, _PWX_SD = 0.007, 0.975
_PWX_LO, _PWX_HI = 30.0, 70.0   # v192: 梅吉に合わせて目盛りを狭く(差を誇張しない)
_PWX_K = 2.96   # v192: 1レース内の散らばりを梅吉と同じ(標準偏差≈2.2)にする係数。旧は10/0.975≈10.3
_PWX_COL = {1: ("#ffffff", "#222"), 2: ("#2b2b2b", "#fff"), 3: ("#d9363e", "#fff"),
            4: ("#2f6fe0", "#fff"), 5: ("#f2c230", "#222"), 6: ("#3c9a46", "#fff")}


def _ability_index(b):
    """1艇の能力指数(コース抜き)。平均50・標準偏差10。"""
    f = [_CLASS.get(b.get("cls"), 0.33), _num(b.get("nat"), np.nan), _num(b.get("loc"), np.nan),
         _num(b.get("motor"), np.nan), _num(b.get("st"), np.nan), _num(b.get("ex"), np.nan)]
    s = 0.0
    for k, v in enumerate(f, 1):
        z = (v - _LM[k]) / _LSD[k]
        if not np.isnan(z):
            s += _LB[k] * z
    return 50.0 + _PWX_K * (s - _PWX_MU)


def _pwx_schedule(data):
    """{jcd: {rno: "HH:MM"}}（当日のopenapiから）。"""
    progs = data.get("programs", data) if isinstance(data, dict) else {}
    st = progs.get("stadiums") if isinstance(progs, dict) else None
    out = {}
    items = st.items() if isinstance(st, dict) else enumerate(st or [])
    for key, s in items:
        if not isinstance(s, dict):
            continue
        for rc in _as_items(s.get("races")):
            if not isinstance(rc, dict):
                continue
            try:
                j = int(rc.get("stadium_number") or s.get("stadium_number") or key)
                r = int(rc.get("race_number"))
            except (TypeError, ValueError):
                continue
            ca = _tri_closed_at(rc) or ""
            hm = ca[11:16] if len(ca) >= 16 else ca[:5]
            out.setdefault(j, {})[r] = hm
    return out


def _pwx_racers(race):
    """出走表の表示用(年齢・体重・F/L・平均ST)。"""
    ents = []
    _collect_with_key(race, "national_win_rate", ents)
    return {int(e.get("entry_number", 0)): e for e in ents if e.get("entry_number")}


@app.get("/power", response_class=HTMLResponse)
def power_page(jcd: int = Query(0), rno: int = Query(0), hd: str = Query("")):
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=9)))
    hd = (hd or now.strftime("%Y%m%d")).replace("-", "")
    try:
        data = fetch_openapi(hd)
    except Exception as e:
        return HTMLResponse("<p>出走表の取得に失敗しました（%s）。少し待って再読み込みしてください。</p>" % type(e).__name__, status_code=502)
    sch = _pwx_schedule(data)
    if not sch:
        return HTMLResponse("<p>%s の出走表がまだありません。</p>" % hd, status_code=404)
    nowhm = now.strftime("%H:%M") if hd == now.strftime("%Y%m%d") else ""
    if jcd not in sch:
        # 指定なし → いちばん早く締切が来る未締切レースの場
        cand = [(hm, j, r) for j, rs in sch.items() for r, hm in rs.items() if hm and hm >= nowhm]
        jcd, rno = (min(cand)[1], min(cand)[2]) if cand else (min(sch), 12)
    if rno not in sch[jcd]:
        nx = [r for r, hm in sorted(sch[jcd].items()) if hm and hm >= nowhm]
        rno = nx[0] if nx else max(sch[jcd])
    race = find_race(data, jcd, rno)
    if race is None:
        return HTMLResponse("<p>該当レースが見つかりません。</p>", status_code=404)
    boats = extract_boats(race)
    ents = _pwx_racers(race)
    try:
        p1 = predict_power(boats)
    except Exception:
        p1 = {}
    idx = {b["frame"]: _ability_index(b) for b in boats}
    rank = {f: i + 1 for i, f in enumerate(sorted(idx, key=lambda f: -idx[f]))}
    prank = {f: i + 1 for i, f in enumerate(sorted(p1, key=lambda f: -p1[f]))} if p1 else {}
    has_ex = sum(1 for b in boats if _num(b.get("ex"), None) is not None)
    vname = _VEN.get(jcd, str(jcd))
    q = lambda j, r: "/power?hd=%s&jcd=%d&rno=%d" % (hd, j, r)

    # 場タブ
    vt = "".join('<a class="v%s" href="%s">%s</a>' % (" on" if j == jcd else "", q(j, 0), _VEN.get(j, j))
                 for j in sorted(sch))
    # Rタブ
    rt = ""
    for r in range(1, 13):
        hm = sch[jcd].get(r)
        if not hm:
            continue
        cls = "on" if r == rno else ("done" if nowhm and hm < nowhm else "")
        rt += '<a class="r %s" href="%s"><b>%dR</b><span>%s</span></a>' % (cls, q(jcd, r), r, hm)

    # 出走表
    rows = ""
    _wr = _sex_women_race(race) if _SEX_SHOW else False   # v247
    _pk = (("national_win_rate", "%.2f"), ("national_top_2_percent", "%.1f%%"), ("national_top_3_percent", "%.1f%%"),
           ("local_win_rate", "%.2f"), ("local_top_2_percent", "%.1f%%"), ("local_top_3_percent", "%.1f%%"))
    _pbest = {k: max((_num(x.get(k), 0) or 0 for x in ents.values()), default=0) for k, _ in _pk}

    def _pcell(e, k, fmt):   # v247: 列で一番高い値は太字
        v = _num(e.get(k), 0) if e.get(k) is not None else 0
        if not v:
            return "<td>—</td>"
        return ("<td><b>" + fmt + "</b></td>") % v if v >= _pbest[k] - 1e-9 else ("<td>" + fmt + "</td>") % v
    for b in boats:
        f = b["frame"]; e = ents.get(f, {}); bg, fg = _PWX_COL[f]
        fl = "F%s/L%s" % (e.get("flying_count", 0) or 0, e.get("late_count", 0) or 0)
        ex = _num(b.get("ex"), None)
        sx = (" " + _sex_badge(_racer_sex(e.get("number"), _wr))) if _SEX_SHOW else ""
        rows += ('<tr><td class="ln" style="background:%s;color:%s">%d</td><td class="nm">%s<small>%s</small>%s</td>'
                 '<td>%s</td><td>%s</td><td>%s</td>%s<td>%s</td><td>%s</td></tr>') % (
            bg, fg, f, (b.get("name") or "").replace("　", " "), b.get("cls") or "", sx,
            ("%s歳/%skg" % (e.get("age", "—"), e.get("weight", "—"))), fl,
            ("%.2f" % _num(e.get("average_start_timing"), 0)) if e.get("average_start_timing") is not None else "—",
            "".join(_pcell(e, k, fm) for k, fm in _pk),
            ("%.1f%%" % _num(b.get("motor"), 0)) if b.get("motor") is not None else "—",
            ("%.2f" % ex) if ex is not None else "—")

    # 横棒グラフ
    span = _PWX_HI - _PWX_LO
    pos = lambda v: max(0.0, min(100.0, (v - _PWX_LO) / span * 100))
    grid = "".join('<i style="left:%.2f%%"></i>' % pos(v) for v in range(32, 70, 2))
    bars = ""
    for f in range(1, 7):
        v = idx.get(f, 50.0); bg, fg = _PWX_COL[f]
        top = ' top' if rank.get(f) == 1 else ''
        pp = p1.get(f)
        bars += ('<div class="brow"><div class="ln" style="background:%s;color:%s">%d枠</div>'
                 '<div class="track">%s<i class="avg" style="left:%.2f%%"></i>'
                 '<div class="bar%s" style="width:%.2f%%"></div><em style="left:%.2f%%">%.1f</em></div>'
                 '<div class="p1"><b>%s</b><small>%s</small></div></div>') % (
            bg, fg, f, grid, pos(50), top, pos(v), pos(v), v,
            ("%.1f%%" % (pp * 100)) if pp is not None else "—",
            ("総合%d位" % prank[f]) if f in prank else "")
    axis = "".join('<span style="left:%.2f%%">%d</span>' % (pos(v), v) for v in range(30, 71, 5))
    # v240: 実践データの着順確率（1着・2着まで・3着まで）の棒に置き換える
    _jb = None
    if _JB_SHOW:
        try:
            _m2 = predict_power2(boats, hd, jcd, rno, detail=True)
            if _m2:
                _wd, _wv = _jb_rc(race)
                _jb, _jbP = _jb_probs({f: _m2[f]["zl"] for f in range(1, 7)},
                                      {f: _m2[f].get("c_course") or f for f in range(1, 7)}, _wd, _wv)
        except Exception as _e:
            print("[v240 power]", _e, flush=True)
            _jb = None
    _jb_title = "選手別能力指数グラフ（自モデル）"
    _jb_lg = '<span>能力指数（コース抜き・平均50）</span><span>1着確率（コース込み）</span>'
    _jb_note = None
    if _jb:   # v242(藤田「元に戻して欲しい　それで%だけ出して」): 棒は元の能力指数のまま、右の%だけ実践データの1着確率に
        _ord = sorted(range(1, 7), key=lambda f: -_jb[f][0])
        _jrank = {f: _ord.index(f) + 1 for f in range(1, 7)}
        bars = ""
        for f in range(1, 7):
            v = idx.get(f, 50.0); bg, fg = _PWX_COL[f]
            top = ' top' if rank.get(f) == 1 else ''
            bars += ('<div class="brow"><div class="ln" style="background:%s;color:%s">%d枠</div>'
                     '<div class="track">%s<i class="avg" style="left:%.2f%%"></i>'
                     '<div class="bar%s" style="width:%.2f%%"></div><em style="left:%.2f%%">%.1f</em></div>'
                     '<div class="p1"><b>%.0f%%</b><small>1着%d位</small></div></div>') % (
                bg, fg, f, grid, pos(50), top, pos(v), pos(v), v, _jb[f][0] * 100, _jrank[f])
        _jb_lg = '<span>能力指数（コース抜き・平均50）</span><span>1着の確率（実践データ・枠込み）</span>'
        _jb_note = ('右の％＝実際のレース結果で学習した1着の確率（枠・級・勝率・モーター・ST・展示・コース別成績・今節・風波）。'
                    '学習に使っていない9/1〜11/29の13,624Rで、％が一番高い艇の1着 57.2%%（能力指数1位 52.5%%）。'
                    '「55%%」と出た艇は実際56%%の割合で1着。当たりやすさの目安で、儲かる目印ではありません。'
                    % ())

    ca = _tri_closed_at(race) or ""
    html = """<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>能力指数 %(vn)s%(rno)dR</title>
<style>
:root{--bg:#f5f6f8;--card:#fff;--ink:#1b1f24;--sub:#6b7280;--line:#e3e6ea;--accent:#2a8a9c;--barc:#3a7bd5;--bartop:#e8820c;--avg:#9a5b2e}
@media (prefers-color-scheme:dark){:root{--bg:#121417;--card:#1c1f24;--ink:#e8eaed;--sub:#9aa0a6;--line:#2c3036;--barc:#5b9be8;--bartop:#f59a2e;--avg:#d08a55}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:-apple-system,"Hiragino Sans","Noto Sans JP",sans-serif}
.wrap{max-width:980px;margin:0 auto;padding:12px 16px 40px}
.nav{display:flex;gap:8px;flex-wrap:wrap;font-size:13px;margin-bottom:10px}.nav a{color:var(--accent);text-decoration:none}
h1{font-size:22px;margin:4px 0 2px}.meta{color:var(--sub);font-size:12px;margin-bottom:10px}
.vt{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px}.vt a{padding:5px 10px;border:1px solid var(--line);border-radius:6px;text-decoration:none;color:var(--ink);font-size:13px;background:var(--card)}
.vt a.on{background:var(--accent);color:#fff;border-color:var(--accent)}
.rt{display:grid;grid-template-columns:repeat(6,1fr);gap:6px;margin-bottom:14px}
.rt a{display:flex;flex-direction:column;padding:6px 8px;border-radius:6px;background:var(--accent);color:#fff;text-decoration:none;font-size:13px}
.rt a b{font-size:15px}.rt a.done{opacity:.45}.rt a.on{background:var(--card);color:var(--accent);outline:2px solid var(--accent)}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;margin-bottom:14px}
.card h2{font-size:15px;margin:0 0 10px;text-align:center}
table{width:100%%;border-collapse:collapse;font-size:13px;font-variant-numeric:tabular-nums}
th,td{padding:5px 6px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}th{color:var(--sub);font-weight:500;font-size:11px}
td.nm{text-align:left}td.nm small{color:var(--sub);margin-left:4px}
.ln{width:46px;text-align:center;font-weight:700;border-radius:4px;padding:4px 0;border:1px solid var(--line)}
.tbl{overflow-x:auto}
.brow{display:flex;align-items:center;gap:8px;margin:6px 0}
.track{position:relative;flex:1;height:22px}
.track i{position:absolute;top:-3px;bottom:-3px;width:1px;background:var(--line)}
.track i.avg{width:2px;background:var(--avg);z-index:2}
.bar{position:absolute;left:0;top:3px;height:16px;border-radius:0 3px 3px 0;background:var(--barc);animation:grow .9s ease-out;z-index:1}
.bar.top{background:var(--bartop)}
@keyframes grow{from{width:0}}
.track em{position:absolute;top:2px;margin-left:6px;font-style:normal;font-size:12px;font-weight:700;z-index:3}
.p1{width:72px;text-align:right;font-variant-numeric:tabular-nums}.p1 b{display:block;font-size:13px}.p1 small{color:var(--sub);font-size:10px}
.axis{position:relative;height:16px;margin:2px 80px 0 54px;font-size:10px;color:var(--sub)}.axis span{position:absolute;transform:translateX(-50%%)}
.note{font-size:12px;color:var(--sub);line-height:1.7;margin-top:10px}
.lg{display:flex;justify-content:space-between;font-size:11px;color:var(--sub);margin:0 0 4px 54px}
@media (max-width:600px){.rt{grid-template-columns:repeat(4,1fr)}.p1{width:58px}.axis{margin-right:66px}}
</style></head><body><div class="wrap">
<div class="nav"><a href="/final">&#128337; 締切5分前 自動判定</a><a href="/today">今日の高オッズEV</a><a href="/dashboard">成績</a><a href="%(self)s">&#8635; 更新</a></div>
<h1>%(vn)s %(rno)dR <span style="font-size:13px;color:var(--sub)">締切 %(ca)s</span></h1>
<div class="meta">%(hd)s・%(now)s 取得・展示 %(hx)d/6艇%(exn)s</div>
<div class="vt">%(vt)s</div><div class="rt">%(rt)s</div>
<div class="card"><h2>ボートレーサー</h2><div class="tbl"><table>
<tr><th rowspan="2" style="text-align:center">枠</th><th rowspan="2" style="text-align:left">選手</th><th rowspan="2">年齢/体重</th><th rowspan="2">F/L</th><th rowspan="2">平均ST</th><th colspan="3" style="text-align:center">全国</th><th colspan="3" style="text-align:center">当地</th><th rowspan="2">モーター2連</th><th rowspan="2">展示</th></tr>
<tr><th>勝率</th><th>2連</th><th>3連</th><th>勝率</th><th>2連</th><th>3連</th></tr>
%(rows)s</table></div></div>
<div class="card"><h2>%(jbt)s</h2>
<div class="lg">%(jblg)s</div>
%(bars)s<div class="axis">%(axis)s</div>
<div class="note">%(jbnote)s</div>%(oldnote_open)s青い棒＝自モデルの能力指数（級・全国勝率・当地勝率・モーター2連率・ST・展示タイム。枠の有利不利は入れない）。オレンジの棒＝このレースの1位。<br>
茶色の線＝全選手の平均（50）。1レースの中の散らばりは梅吉と同じくらい（標準偏差およそ2）に合わせています。<br>
右の数字＝いつもの総合力（コースも入れた自モデルの1着確率）と、その順位。<br>
参考（9/1〜10/22 6,588レース）：能力指数1位が1号艇なら1着69〜83%%、2〜6号艇なら16〜37%%（差が大きいほど上がる）。棒は枠の有利不利を見ないので、外の艇の棒が長くても当たりやすさは右の1着確率で見てください。<br>
展示タイムが出る前は展示の項を平均扱い・STは平均STで計算するので、展示後に数字が動きます。%(oldnote_close)s</div></div>
</div></body></html>""" % {
        "vn": vname, "rno": rno, "ca": (ca[11:16] if len(ca) >= 16 else ca), "hd": "%s/%s/%s" % (hd[:4], hd[4:6], hd[6:]),
        "now": now.strftime("%H:%M:%S"), "hx": has_ex, "exn": "" if has_ex >= 6 else "（展示前の値）",
        "vt": vt, "rt": rt, "rows": rows, "bars": bars, "axis": axis, "self": q(jcd, rno),
        "jbt": _jb_title, "jblg": _jb_lg, "jbnote": (_jb_note or ""),   # v240
        "oldnote_open": ('<div class="note" style="display:none">' if _jb_note else '<div class="note">'),
        "oldnote_close": ""}
    if hd == now.strftime("%Y%m%d"):
        html = html.replace("</body>", _CD_JS + "</body>", 1)   # v193
    return HTMLResponse(html)
