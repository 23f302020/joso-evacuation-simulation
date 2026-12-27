# thesis_analysis — runV2 の柱①・柱②・判定規則の集計

2026-12-20 作成（Claude Opus 5.5）。**runV2 の結果を見る前に作った。** 本人・先生のチェック前。

## 目的

本実験 runV2（`joso_jdrt_corrected_dynamic_v2`、正式登録コミット fa060c9）の結果を、
[論文上の読み方の事前記録](../../03_研究設計文書/jdrt/常総市JDRT_正規座標別系列_v2_論文上の読み方_事前記録_20261220.md)
（以下「事前記録」）の手順どおりに集計する。手順を変えたり足したりしない。
事前記録に無い判断は「解釈を選んだ点」にすべて書いた。

- 作成時点で、作成者は runV2 の出力ディレクトリを開いていない・一覧も取っていない。
  run の場所はプログラムに書かず、コマンドライン引数で受ける。
- 動作確認は、完了済みの正規座標 v1（`jdrt_realtime_choice_corrected_v1/runs`）の出力だけで行った。
- 有意性検定・信頼区間は出さない（事前記録 §1-6）。

## 守っていること

- run ディレクトリは読み取り専用（すべて `'rb'` で開く。`readonly.py`）。書かない・消さない・上書きしない。
- 出力先が run の中、またはその run を並べた `runs` フォルダの中なら止める（`ensure_outside`）。
  出力フォルダは新規作成だけ（既存なら止める）。
- `04_プログラム/scripts/`・`config/` は編集も import もしない（実行中の作業ツリーの版に依存しないため。
  柱①の区分は PAP v2 の文言と fa060c9 の `jdrt_v2_policy.primary_outcome` と同じ規則を `pillar1.py` に書いた）。
- 比較の組は設定ファイル `config_runV2.json` にあり、コードに埋め込まない。

## ファイル

| ファイル | 内容 |
|---|---|
| `cli.py` | コマンド `extract`・`judge`・`geh` |
| `run_metrics.py` | 1試行から柱①・柱②の値を1行にまとめる |
| `pillar1.py` | Type4 の4区分と逃げ遅れの人数・割合 |
| `pillar2.py` | timeLoss・departDelay・記録外の台数、停止台数の時間積分・最大値 |
| `judge.py` | 同じ seed の差、符号の一貫、柱②の判定、平均で最少の条件と順位の入れ替わり |
| `geh.py` | GEH 参考値（通過台数の数え方と式） |
| `readonly.py` | 読み取り専用の開き方、出力先の保護 |
| `config_runV2.json` | seed、積分の点、判定する指標、比較の組、順位を見る組 |
| `tests/` | pytest の単体テスト（合成データだけ。`pytest.ini` はこのフォルダ） |

## 使い方（04_プログラム で実行）

```powershell
# 1) 試行別の表（run ごとに1行）。--runs-root か --run（複数可）で run を渡す
venv\Scripts\python.exe -m thesis_analysis.cli extract --runs-root <runV2 の runs フォルダ> `
  --config thesis_analysis\config_runV2.json --out ..\06_研究結果\thesis_analysis\runV2_<日付>\extract
# 2) 条件別の判定表
venv\Scripts\python.exe -m thesis_analysis.cli judge `
  --metrics ..\06_研究結果\thesis_analysis\runV2_<日付>\extract\run_metrics.csv `
  --config thesis_analysis\config_runV2.json --out ..\06_研究結果\thesis_analysis\runV2_<日付>\judge
# 3) GEH 参考値（C0 の5 seed。観測台数の表は人が用意する。下の「GEH」）
venv\Scripts\python.exe -m thesis_analysis.cli geh --run <C0 の run> --run <…> `
  --observed <edge_id,begin_sec,end_sec,observed[,class_id] の CSV> [--class-map <vehicle_id,class_id の CSV>] `
  --out ..\06_研究結果\thesis_analysis\runV2_<日付>\geh
# テスト
cd thesis_analysis; ..\venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
```

- `extract` は manifest の `status` が `COMPLETED` の run だけを読む。それ以外と、読めなかった run は
  `skipped_runs.csv` に理由つきで残す（その条件は `judge` で「未判定」になる）。
- 条件名は manifest の `setting`、seed は `seed`（fa060c9 の実行器が `**cell` として manifest に書く）。
  manifest に `setting` が無い run（v1）は `--label-map`（`run_id,setting,seed`）で名前を付ける。
- 同じ（条件, seed）の run が2件以上あると `judge` は止まる（どちらかを選ばない）。
  **人が、検証 PASS の run だけを渡すこと**（このプログラムは検証台帳を見ない）。
- 処理時間の目安（v1、10 run）：`extract` 約2分。runV2 は背景車があるので行数が多く、これより長い。

### 出力

| ファイル | 中身 |
|---|---|
| `extract/run_metrics.csv` | 試行別の値（列は下の対応表） |
| `extract/skipped_runs.csv` | 読まなかった・読めなかった run と理由 |
| `judge/seed_differences.csv` | 比較 × 指標 × seed の「対象・基準・差」 |
| `judge/comparison_judgement.csv` | 比較 × 指標の判定（一貫して増加／一貫して減少／判別できない／未判定）、正・負・0 の seed 数、5 seed 平均 |
| `judge/pillar2_judgement.csv` | 比較ごとの柱②（改善／悪化／判別できない／未判定） |
| `judge/ranking_summary.csv`・`ranking_by_seed.csv` | 組ごとの平均で最少の条件、順位の入れ替わり回数、seed ごとの順位 |
| `geh/geh_<run>.csv`・`geh_summary.csv` | 区間×時台の観測・run の通過台数・GEH、基準以内の割合（参考） |

## 事前記録との対応

| 事前記録 | 実装 | 状態 |
|---|---|---|
| §1-1 同じ seed の差（対象−基準）、基準の組 | `judge.seed_differences`、`config_runV2.json` の `comparisons` | 実装 |
| §1-2 5 seed で符号が同じ→一貫。差0があれば一貫でない | `judge.consistency` | 実装 |
| §1-3 最少の条件は5 seed 平均、順位の入れ替わり回数 | `judge.ranking`、`rank_groups` | 実装（組と回数の数え方は解釈） |
| §1-4 5 seed そろう前に結論しない | 設定の seed のどれかが欠ける・値が空 → 「未判定」 | 実装 |
| §1-5 W07・PQW07 は4区分の間の移動として読む | 判定表の `reading_note` 列に書くだけ | 実装（読み方の注記のみ） |
| §1-6 検定・信頼区間を出さない | 出さない | 実装 |
| §2.1 tripinfo の timeLoss、edge_observations の traffic_halting_count、最大同時停止台数 | `pillar2.read_tripinfo`・`halting_series`・`series_max` | 実装 |
| §2.2 主＝自家用車＋背景交通、DRT 別掲、歩行者なし | `MAIN_KINDS=('car','background')`、`DRT_KINDS=('drt',)`。種類は `vehicle_results.csv` の `kind`。tripinfo の `<personinfo>`（歩行者）は読まない | 実装 |
| §2.3-1 総量と1台あたり | `p2_main_timeloss_total_s`・`p2_main_timeloss_per_vehicle_s` | 実装 |
| §2.3-2・3 18:50 走行中（arrival=-1）と vaporized="traci" を含める | 区別せず全部足す。件数を `p2_main_unfinished_arrival_minus1`・`p2_main_vaporized_traci` に併記 | 実装 |
| §2.3-3' 記録外の台数 (a)(b) | `p2_main_unrecorded_pending_*`（a）、`p2_main_unrecorded_background_not_inserted`（b） | 実装（数え方は解釈2・4） |
| §2.3-4 departDelay は別合計、(a) の待ちは別に | `p2_main_departdelay_total_s`、`p2_main_unrecorded_pending_wait_total_s` | 実装（(a) の待ちの式は解釈3） |
| §2.3-5 主判定は総量 | `pillar2_rule.timeloss_column` | 実装 |
| §2.4-1・2 car＋background の全辺合計、0〜21,540 の360点×60秒（左端） | `p2_main_traffic_halting_integral_veh_s` | 実装。点が1つでも欠ければ止める（0 で補わない）。manifest の `end_sec`・`snapshot_sec` が 21,600・60 でなければ止める |
| §2.4-3 halting_count は付録D の参考 | `p2_main_ref_halting_count_*`（車＋背景）、`p2_main_with_drt_ref_halting_count_*`（駐車中の DRT を含む） | 実装（判定に使わない） |
| §2.4-4 交差点内部の辺は数えない限界 | edge_observations の仕様どおり（補わない）。論文側で明記 | 文書側 |
| §2.5 両指標一貫減少＝改善、一貫増加＝悪化、他は判別できない | `judge.pillar2_verdict` | 実装。片方が未判定なら未判定 |
| §2.5 5分類（両面の改善 など）の柱②の欄 | `pillar2_judgement.csv` の値をそのまま使える | 5分類への当てはめ自体は未実装（下） |
| §3-1 合否は入力作成時の routeSampler の値 | このプログラムは扱わない | 対象外 |
| §3-2・3 C0 の run の中の通過台数で GEH（参考） | `geh.count_entries`・`geh_rows` | 一部実装（下の「GEH」） |
| §3-4 参考値は合否・除外に使わない | `geh_summary.csv` に注記。判定には一切つながない | 実装 |
| 柱①（PAP v2 主指標・4区分・分母固定） | `type4_*`（4区分の人数・割合、逃げ遅れの人数・割合）。manifest の `summary.type4_outcomes` と照合した結果を `type4_manifest_crosscheck` に | 実装 |

## 解釈を選んだ点（事前記録の文言に最も忠実な読みを選んだ）

1. **車の種類の決め方**：tripinfo の `id` を `vehicle_results.csv` の `kind` に結ぶ（実装仕様 5.3 の「結ぶのが確実」）。
   tripinfo にあって vehicle_results に無い ID の数を `tripinfo_ids_not_in_vehicle_results` に出す（0 のはず）。
2. **記録外 (a) 入場待ちのまま**：`events.jsonl` に出発要求（`private_departure_requested`・`background_departure_requested`）
   がある（＝SUMO に入れた）のに tripinfo に無い車。`vehicle_results.csv` の `status` では判定しない
   （`pending` は「入れた直後で、まだ道路上で観測されていない」状態も含むため）。
3. **(a) の待ち時間**：`end_sec`（21,600秒）− 出発要求の時刻、の合計。SUMO の departDelay（実際の出発 − 予定の出発）を
   18:50 で打ち切ったものに当たるとみなした。
4. **記録外 (b)**：`events.jsonl` の `background_not_inserted` の車で tripinfo に無いもの。
5. **記録外の「その他」**：tripinfo に無く、(a)(b) のどちらでもない対象の車。事前記録 3' は2種だけを挙げるので、
   判定にも (a)(b) の列にも入れず、`p2_main_unrecorded_other_*` に数えるだけにした。
   **v1 では、この「その他」が全 run で0でなかった**（経路が無く SUMO に入らなかった私有車。下の v1 確認）。
   runV2 でも同じ扱いの私有車があるはず（実装仕様 2.6「経路が無ければ…車は SUMO に入れない」）。
   事前記録 3' に3種目として書き足すかは人の判断（**結果を見る前に決めること**）。
6. **最大同時停止台数**：§2.1 の「361時点の中の最大値」に従い、積分（360点）と違って 21,600秒の点も含める。
7. **halting_count の参考**：§2.4-3 は「駐車中の DRT を含む halting_count」と書くので、DRT を含む版
   （`main_with_drt`）を作った。同じ車（car＋background）の halting_count 版（`main`）も並べた。どちらも判定に使わない。
   DRT の traffic_halting_count 版（`p2_drt_traffic_halting_*`）は §2.2 の別掲として出す。
8. **柱①で判定する指標**：PAP v2 の主指標「人数と割合」の両方を §1 の規則で判定する。同じ人口水準の比較では人数と割合の
   符号は同じ。在宅水準の感度（HL・HH）と中央の比較では分母が違うので、割合も別に出す。
   4区分のうち逃げ遅れ以外は値だけ出し、判定しない。
9. **比較の組（`config_runV2.json`）**：
   - 台数系列 N04〜N21 → C0（事前記録 §1-1）。
   - P07・Q07・W07・PQW07 → N07 と C0 の両方（§1-1）。PAP の H2（P07 と N14）・H5（PQW07 と N14・N21）は
     事前記録 §1-1 に無いので入れていない。必要なら設定に1行足す（結果を見る前に決めること）。
   - 感度：C0_HL・C0_HH・C0_T0 → C0、N07_HL・N07_HH・N07_T0・N07_X50・N07_K1H30・N07_K7N・N07_K7X13・N07_LV71 → N07
     （PAP「N07 と同じで1つの項目だけを変える」・条件表の「役割」）。
   - PAP H-S「在宅水準と K6 の前提で、台数の効果の向きが変わらないか」に合わせ、同じ前提の中の台数の効果
     N07_HL−C0_HL・N07_HH−C0_HH・N07_T0−C0_T0 も入れた（`family=sensitivity_fleet_effect`）。
     PAP の「基準」がどちらを指すかは文言から一意に決まらないので、両方を出す。**人が確かめる点。**
   - B0・B1 は v1 の再現確認なので比較の組に入れない（`not_compared`）。
   - PAP の条件名は `C0_HL` などの完全名（依頼文の HL・HH・T0 などはこれの略と読んだ）。23設定すべてが設定ファイルに
     現れることを確かめた。
10. **順位を見る組（§1-3）**：台数系列（C0・N04・N07・N11・N14・N21）と、7台の運用（N07・P07・Q07・W07・PQW07）。
    事前記録は組を書いていないので、PAP の H1 と H2〜H5 から選んだ。判定する4指標それぞれで出す。
11. **順位の入れ替わり回数**：「平均で最少の条件（同値なら集合）」と「その seed で最少の条件（同値なら集合）」が違う seed の数
    （0〜5）。同値の最少は入れ替わりとして数える（保守側）。seed ごとの全順位も `ranking_by_seed.csv` に出すので、
    別の数え方（ペアの逆転の数など）は表から作れる。組の条件のどれかが5 seed そろわなければ「未判定」。
12. **未判定**：設定の5 seed のどれかについて、対象か基準の run が無い（COMPLETED で渡されていない）か、値が空。
13. **柱②の総合**：§2.5 の2指標のどちらかが未判定なら、柱②も未判定（§1-4）。

## GEH（事前記録 §3）

- **実装したこと**：`actor_observations.csv.gz` から、指定の辺に新しく入った車を重複なく数える部分と、GEH の式
  （fa060c9 `jdrt_v2_background.geh` と同じ。sqrt(2(M−O)²/(M+O))、両方0なら0）。
  - 新しく入った＝その車の直前の行の `road_id` が別（交差点内部の `:` 辺を含む）か、その車の最初の行。
  - 重複なく＝同じ車・同じ辺は1回（最初に入った時刻の時台に数える）。
  - `observation_kind` が `departure_pending`・`reentry_pending`・`missing` の行は道路上にいないので使わない。
  - 時台は観測台数の表の `begin_sec ≤ 入った時刻 < end_sec`（シミュレーションの時計の秒。0秒＝12:50）。
- **v1 で確かめられたこと**：列（`time_sec, actor_id, kind, road_id, observation_kind`）があり、1 run のファイル全体を
  塊で読み切れること。v1 に背景車は無いので、`kind=car` で数え方の動き（入った車が数えられる）だけを確かめた。
  v1 の `observation_kind` には `onroad`・`departure_pending` が現れた。
- **実装していない・人が用意するもの**：
  1. **観測台数の表**（区間の辺 × 時台〔× 車種〕の観測台数）。runV2 の入力（`inputs/<id>/` の routeSampler の
     counts 類）にあるはずだが、その場所は runV2 の実験フォルダの中なので、この作業では開いていない。
     列 `edge_id,begin_sec,end_sec,observed[,class_id]` に直して `--observed` で渡す。
  2. **背景車ごとの車種**：登録の GEH は車種（小型・大型）別（`jdrt_v2_background.fit_rows`）。run の出力
     （`vehicle_results.csv` の `vehicle_class` は DRT だけ、`actor_observations` には車種が無い）からは
     背景車の車種が分からない。観測に車種があるのに `--class-map`（`vehicle_id,class_id`）が無いと止まる。
     車種を合算して比べる読み替えはしない（「同じ式で」から外れるため）。対応表の作り方（入力の背景行と
     `background_<行>_<番号>` の対応。実行器は開始時閉鎖の除外と係数を掛けた後の行番号を使う）は人が確かめること。
  3. 観測区間の向き（上り・下り）と SUMO の辺の対応は、観測台数の表の `edge_id` で表す前提。

## v1 での動作確認（値は動作確認の記録だけ。論文の値ではない）

対象：`jdrt_realtime_choice_corrected_v1/runs` の R0・facility_first（5 seed）と R1・facility_first・u50（5 seed）の10 run。
出力：`06_研究結果/thesis_analysis/v1_動作確認_20261220/`（`extract/`・`judge/`、使ったラベル表と確認用の設定も置いた）。

| 確かめたこと | 結果 |
|---|---|
| `extract` が10 run すべてで止まらずに終わる | 終わった（`skipped_runs.csv` は空） |
| tripinfo の `<tripinfo>`（timeLoss・departDelay・arrival・vaporized） | すべてあった。`<personinfo>`（歩行者）もあり、読み飛ばした |
| tripinfo の ID が `vehicle_results.csv` にあるか | 全 run で欠け0 |
| `vaporized="traci"` の行 | 全 run にあった（閉鎖などで取り除いた私有車。§2.3-3 の事実と合う） |
| `arrival="-1"` の行 | DRT のある run で、DRT の行だけにあった（18:50 に駐車・待機中の DRT。§2.3-2 と合う） |
| 記録外 (a)・(b) | v1 では全 run で0（v1 には背景車が無く、入場待ちのまま終わった私有車も無かった） |
| 記録外「その他」 | 全 run で0でなかった。中身は、経路が無く SUMO に入らなかった私有車（乗員の状態 `no_route`・`initial_or_current_closed`・`no_origin_connection`。1 run で確かめた） |
| `edge_observations.csv.gz` の列 `time_sec, mode, traffic_halting_count, halting_count` | あった。0〜21,600 の361時点がすべてあり、積分・最大値が止まらずに出た |
| mode | v1 は `car`・`drt`・`walk`（`background` は無い）。car の traffic_halting_count 版と halting_count 版は全 run で同じ値になった（v1 の私有車は駐車しないため） |
| `person_results.csv` の `person_type`・`status` | あった。4区分を数えられた |
| manifest の `summary.type4_outcomes` | v1 には無い（`type4_manifest_crosscheck` は `not_available`）。runV2 の manifest にはある（実装仕様 2.11）ので、runV2 では数え直しとの照合ができる |
| manifest の `setting` | v1 には無い（ラベル表で付けた）。runV2 にはある（`**cell`） |
| `vehicle_results.csv` の `vehicle_class` | v1 には無い（使っていないので影響なし） |
| `judge` | 1組（R1u50 − R0）・5 seed で、差・判定・柱②・順位の表が出た。差0の seed がある指標があり、その指標は「判別できない」の側に分類された（§1-2 の規則が実データの形でも動く） |
| GEH の通過台数の数え方 | 1 run・4辺・`kind=car` で、ファイル全体を読んで入った車を数えられた |

v1 で確かめられないこと：`background` の行（tripinfo・edge_observations・actor_observations・events の
`background_departure_requested`／`background_not_inserted`）、記録外 (a)・(b) が0でない場合、
`observation_kind=parked`（駐車中の DRT が runV2 で traffic_halting_count から外れること）、manifest の `type4_outcomes` との照合。
これらは合成データの単体テストだけで確かめている。

## 未実装の点

- 導入価値の5分類（§2.5）への当てはめ：柱①の側の「改善」の決め方（人数と割合のどちらか・両方か）が事前記録に無いため。
  柱①・柱②の判定表から人が当てはめる。
- PAP の「シミュレーションの中で動いた人のうち何%か」：「動いた」の定義が出力の列で一意に決まらないため。
- PAP の「域外へ出た人を除いた割合」：4区分の人数・割合はすべて出すので、表から作れる。別の列にはしていない。
- PAP の副指標のうち柱②以外（Type3 の区分、完了時間、待ち時間、乗車時間、輸送人数、実車・空車距離、失敗理由、図40 の速度）。
  事前記録の対象外。
- GEH の観測台数の表と背景車の車種の対応表の作成（上の「GEH」）。
- 検証 PASS の run だけを選ぶ処理：検証台帳は書き込み制限の対象で、このプログラムからは読まない。人が run を選んで渡す。

## 2026-12-20 追記（事前記録の追記に合わせた変更）

ユーザー判断「おすすめで」による事前記録の追記（§1-1・§2.3-3'(c)・§2.6・§2.7）を実装した。

- `config_runV2.json`：PAP の仮説 H2・H5 の相手（P07−N14、PQW07−N14、PQW07−N21、family `hypothesis`）を追加。記録外 (c) `p2_main_unrecorded_other_total` を参考列に追加。`pillar1_rule` と `value_class_rule` を追加。
- `judge.py`：`pillar1_verdict`（逃げ遅れ人数で判定）と `value_class`（5分類）を追加。`pillar2_judgement.csv` に `pillar1`・`value_class` 列が付く。
- テスト：5分類の当てはめのテストを1件追加（計19件）。
- 「記録外の解釈 2（その他）」は事前記録 §2.3-3'(c) として正式に決まった。
- v1 の動作確認：`06_研究結果/thesis_analysis/v1_動作確認_20261220/judge_5分類追加/`（列が出ることの確認だけ。値は論文に使わない）。

## 2026-12-21 追記

- 事前記録 §2.6 の追記に合わせ、`pillar1.py` と `config_runV2.json` の参考列に「域外退出を除いた見方」（`type4_left_behind_or_exit_count`・`_rate`）を加えた。判定には使わない。既存のテストに確認を2行足した。

## 2026-12-27 追記（集計の準備。結果の値を見る前）

定義の正本：[副指標の集計定義の事前記録](../../03_研究設計文書/jdrt/常総市JDRT_正規座標別系列_v2_副指標の集計定義_事前記録_20261227.md)。
`extract`・`judge` の計算と判定は変えていない。上の「未実装の点」と「GEH」の人が用意するもののうち、次の3つを作った。

```powershell
# 合格した run だけを使う（--ledger は extract・geh・secondary に共通。台帳は読むだけ）
venv\Scripts\python.exe -m thesis_analysis.cli extract --runs-root <runs> --ledger <r6 の台帳.jsonl> --config ... --out ...
# 副指標（柱②以外。記述だけ）
venv\Scripts\python.exe -m thesis_analysis.cli secondary --runs-root <runs> --ledger <台帳> --config thesis_analysis\config_runV2.json --out ...
# GEH の入力表を作り、C0 の5試行で参考値を出す
venv\Scripts\python.exe -m thesis_analysis.cli geh-inputs --inputs <sch16a のフォルダ> --closure-version wide --factor 0.8 --out <表の出力先>
venv\Scripts\python.exe -m thesis_analysis.cli geh --runs-root <runs> --ledger <台帳> --setting C0 --observed <observed.csv> --class-map <class_map.csv> --out ...
```

- `--ledger`：PASS でない行、同じセルや run の重複、run のフォルダの不足があれば止まる。台帳に無い run は使わない。
- `geh-inputs` に要るファイル：`hazard.csv`・`admin_closures.csv`・`background_routes.csv`・`background_sampling/summary.json`。
- 確かめたこと：単体テスト28件（うち新規9件）。`draft15` で作った車種の対応表が、v2 の実行器の関数（`load_for_setting`・`scale_background`・`timed_departures`）で作った13,255台と完全に一致。副指標の列は、完了済みの v1 の12試行で読めた。
- 確かめていないこと：runV2 の実際の出力での動作。本実験の入力 `sch16a` の内容。
