# 正規座標別系列の実行用入力と静的検証

2026-11-29、開発PC。系列 joso_jdrt_corrected_dynamic_v1。親は正式登録済みの静的入力 joso_jdrt_corrected_static_20261129_v1。研究セル70件を具体化し、実行用入力を専用workspaceの inputs/registered01 に生成した。この段階では動的実験の正式登録・技術READY・シミュレーション実行は未実施だった。正式登録は後述。

[検証JSON](static_validation.json)・[実行用入力manifest](../../../04_プログラム/output/sumo/regions/08211/experiments/jdrt_realtime_choice_corrected_v1/inputs/registered01/manifest.json)・[入力生成・検証器](../../../04_プログラム/scripts/jdrt_corrected_dynamic_inputs.py)

- 5 seed・14条件型・70セル。うちR0は10セル。同一D・seedのR0を両需要で共用する。R2P900とR2P0を全D・需要・seedに展開した。
- 151起点、108終点、10,647人、3,930台。道路未接続の1起点、域外8,719人の会計、乗員・準備時刻・需要意思、DRT車庫11531#5を照合した。統合した位置表の起点は別の幾何計算で確認した。
- 別ディレクトリで再生成し、24成果物とmanifestがバイト一致。仮の複製でファイル欠落、固定参照の改変、v7系列ID、SHA更新済みの位置キー重複、セル欠落を与え、すべて拒否された。
- v7設定は登録コミットのSHAから変更なし。v7の入力本体は開発PCに存在せず、学校PCは未照会。新系列にREADY、runs、smoke、technicalは作成していない。

オフラインの再検証は 04_プログラム から .\venv\Scripts\python.exe -B -X utf8 -m scripts.jdrt_corrected_dynamic_inputs verify で行う。初回生成の build は未使用の入力先にのみ書き込む。入力本体はGit管理外。別環境で再現する際は、親データ・固定参照・Python環境とオフライン道路網読取ツールを揃える。

## 実行器・検証器・運用CLIの接続と登録準備

2026-11-29、専用設定の共通読込を実行器、run検証器、運用CLIに接続。実行ループは登録コミット eb81394 の制御を基にし、既存の制御関数・独立監査関数を同じSHAで参照する。専用設定・セル・入力を照合し、実行と検証の参照が新系列の場所に限られることを確認した。

全70セルをcoreとsmokeの両方で計画・照合した。v7の設定、セルID、入力経路、READY、および合成した他系列runを拒否。現用設定はcore・smoke・fixtureをネイティブ実行前に拒否する。起動処理の代わりにテスト用関数を使った接続試験では、新系列の書き込みロック中に第1セルが実行器へ渡ることを確認した。

- 運用CLIの読み取り確認は 04_プログラム で .\venv\Scripts\python.exe -B -X utf8 -m scripts.jdrt_corrected_ops status。plan はセルIDとrun IDを受け、使用するSHA・経路・起動引数を表示する。check と validate は対象runが必要。
- [接続検証結果](runtime_binding_validation.json)・[再検証コード](verify_runtime_binding.py)・[運用CLI](../../../04_プログラム/scripts/jdrt_corrected_ops.py)・[70セル正式登録候補](dynamic_registration_candidate.json)。
- 登録適用時は候補の設定、入力manifest、PAP、Registry、セル、実装集合、証跡のSHAを照合し、この記録先に formal_registration.json を別途作成する。候補の段階では作成しない。
- 動的な技術fixtureの生成・全14条件型のsmoke・READY発行・正式セル記録トランザクションの実環境での往復は未確認。技術試験と本実験は許可後に進める。今回のシミュレーション起動は0回。

## 70セルの正式登録

2026-11-29、ユーザーの承認に基づき joso_jdrt_corrected_dynamic_v1 の全70セルを別系列として登録。専用CLIで登録記録を確認し、本実験・smoke・fixtureはいずれも0件、技術未READYかつ起動無効を確認した。v7設定は登録時のSHAと一致し、開発PCでv7入力への書き込みは行っていない。[正式登録記録](formal_registration.json)

[PAP](../../../03_研究設計文書/jdrt/常総市JDRT_正規座標別系列_動的実験_PAP_v1.md)・[Parameter Registry](../../../03_研究設計文書/jdrt/常総市JDRT_正規座標別系列_動的実験_ParameterRegistry_v1.md)・[専用設定](../../../04_プログラム/config/jdrt_realtime_choice_corrected_v1.json)・[70セル一覧](../../../04_プログラム/config/jdrt_realtime_choice_corrected_v1_cells.json)



## 2026-11-30 技術試験・READY・セル記録

正式登録の設定・入力と実装SHAを保全した上で、専用の技術CLIを追加。CLIは登録済み実装に、fixtureアダプター・反例・技術CLI・既存の反例原本と記録ヘルパーのSHAを加えて技術試験と以降のrunを照合する。新系列以外の設定や証跡は受け付けない。

以下のサブコマンドは 04_プログラム から .\venv\Scripts\python.exe -B -X utf8 -m scripts.jdrt_corrected_technical に続ける。

| 段階 | 手順 |
|---|---|
| オフライン確認 | plan は32fixtureの道路定義を一時領域で作成し、代表seedの14条件を展開する。status は登録と現時点の本実験・smoke・fixture・READYを読み取る。 |
| 技術試験 | 実行許可後に fixture --run-id ID と smoke --run-id ID を別々の未使用IDで実施する。fixtureは段階依存順に作成し、既存のケース評価と新系列のrun検証を両方通す。smokeは同じseedの14条件を全件検証する。途中で不合格なら停止し、その時点の証跡を保全する。 |
| READY | preflight --fixture-id ID --smoke-id ID は実行済みの独立検証、入力証跡、単体検査、ネイティブ実行環境、停止・歩行者反例、ストレージと単一書き込みロックを照合する。独立READY検証が全項目で合格した場合に専用READYを保存する。 |
| 本実験と記録 | 本実験が許可された後、start-next --run-id ID は同じ版のREADYと直前セルまでの採用を確認して順に1セルを開始する。record --run-id ID は対象を独立再検証し、同系列の文書5件とJSONL台帳をロック・復元用journal付きで更新する。未解決のPREPARED journalがあれば先に照合する。 |

実行許可の記録は別系列の execution_authorization.json。正式登録のSHA、専用設定SHA、入力manifest SHA、技術側を含む実装SHA集合、登録ID、技術試験と本実験それぞれの許可に結び付ける。今回この記録は作成せず、起動は無効のまま。技術試験を開始する際は、この正式登録に対応するツールチェーンを指定する。

外部コマンドをGitの原本読取に制限したテスト9件が合格。32件のfixture XML生成、14条件の選定、模擬ディスパッチ、READYの保留・発行分岐、他系列参照の拒否、セル記録の再実行・ロールバック・単一書き込みを確認した。READY発行分岐のテストは一時領域で独立検証結果を差し替えたもの。実環境ではfixture・smoke・本実験は0件で、READYは未発行。

[技術計画JSON](technical_offline_plan.json)・[オフライン検証結果](technical_workflow_unit.json)・[検証コード](verify_technical_workflow.py)・[技術CLI](../../../04_プログラム/scripts/jdrt_corrected_technical.py)


## 2026-11-30 技術試験の実行結果

技術試験のみを実行した。最初の ctech261130a はfixture入力生成の変数名衝突で、SUMO起動前に停止。修正後の ctech261130b は32件中31件がケース別評価と独立検証に合格した。c32は直接接続の検査が内部の横断歩道を経由する歩行者接続を見落とし、入力生成で停止した。

正規座標版のアダプターを修正し、c32単体を diag261130c32a として実行した。左折車が交差点内で停止したのは39.0秒、歩行者が横断歩道上で停止したのは40.5秒と41.0秒で、両者の停止は重ならなかった。したがって、優先交通中の同時停止と、車体後端が横断歩道を離れた後の歩行再開は立証できず、ケース別評価と独立検証で不合格となった。警告・衝突・テレポートは0件。合格条件は維持した。

不合格時の停止手順に従い、smokeは0/14、READYは未発行、本実験は0/70。前の技術実装SHAの31合格と診断の全出力を保全した。v7設定・入力と70セルの正式登録記録は変更なし。[技術試験結果と証跡](technical_execution_20261130.json)


## 2026-12-01 c32単独再検証

元のc32では左折接続に交差点内の待機点がなく、先行ログでは左折車の交差点内停止が39.0秒、歩行者の横断歩道上停止が40.5・41.0秒で重ならなかった。修正途中では、左折車が早く入ると歩行者が横断歩道手前で待ち、歩行者が先に渡り始めると左折車が入口側で譲るケースを確認した。

最終版は正規座標版c32に限り、左折接続の内部待機位置を入口から8.0 m、歩行者の準備時刻を4秒、車体長を3.75 mに設定した。横断歩道幅は元の4.0 mに戻した。ケース別評価と独立検証はともにPASS。優先交通中の17.5秒に同時停止し、40.5秒に歩行再開。直前40.0秒の後端余裕は0.0526 m、再開時の車体と歩行者中心の距離は4.624 m。衝突、テレポート、jammed警告は0件。既存の判定条件で、変更・欠落した歩行者引数とjammed警告の反例3件も拒否された。

実行範囲はc32だけ。他31件の道路定義のSHA、正式登録、v7の設定と入力は保全した。旧31件の合格と今回の合格は実装SHAが異なる。全fixtureの再試験、smoke、本実験、READY発行は行っていない。

[再検証結果と全試行](c32_revalidation_20261201.json)・[反例3件の結果](c32_only_counterexamples_20261201.json)・[更新後のオフライン計画](technical_offline_plan_c32_20261201.json)


## 2026-12-01 修正版の技術バッチ

修正版の同一実装SHAで fixture ctech261201a の32件と smoke csmoke261201a の14条件が独立検証に合格した。c32のネイティブ観測に対する反例3件も拒否された。前の技術版の結果の流用は行っていない。

READYの事前審査は、作業ドライブの空き容量が1セルの予約条件を下回り停止した。登録済み式で必要 160.17 GiB、観測時の空き 117.03 GiB、不足 43.15 GiB。必要量は14条件で最も大きい推計に固定余裕5 GiBを加えた値で、全70セルの保存可能量を示すものではない。READY証跡は未発行。v7設定・入力と正式登録記録に変更なし。本実験は0/70、起動許可なし。

[技術バッチ結果と容量計算](technical_batch_result_20261201.json)・[c32の実バッチ反例](c32_batch_counterexamples_20261201.json)


## 2026-12-01 空き容量の再確認と学校PCへの引き継ぎ

開発PCの空きは 117.34 GiB、READY判定に必要な空きは 160.17 GiB。研究フォルダと主要キャッシュの読み取りサンプルによる圧縮回収の合計見込みは約23 GiB、別ドライブの空きは約11 GiB。データや証跡の削除・移動や設定の変更は行わず、READYの再試行は見送った。

合格済みfixture・smokeと、その再利用に必要な設定・参照元・ツールチェーンを、元のSHAを保って引き継ぎZIPにまとめた。全2,530件を開発PCで照合した。学校PCではコピー後の空き容量と実行環境指紋の一致を確認し、通った場合のみREADY判定を行う。学校PCへの転送・判定と本実験は未実施。[引き継ぎ手順](学校PC_READY引継ぎ_20261201.md)・[再計測記録](ready_storage_followup_20261201.json)
