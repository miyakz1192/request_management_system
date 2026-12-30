#!/bin/sh
# GitHub との同期と PR の trace チェックを順に行う。reqdb-sync.timer から呼ばれる。
#
#   1. issues     承認済みの要件を Issue にする・書き直す・閉じる（GitHub に書く）
#   2. prs        PR の Closes #N を読んで要件とつなぐ（読むだけ）
#   3. collect    main と open の PR のコードを読み、GitHub Actions のテスト結果を取り込む（読むだけ）
#   4. check-prs  open の PR を判定し、コメントと commit status を書く（GitHub に書く）
#
# GitHub に書かせたくないときは、1 と 4 の行を消す（読むだけの 2・3 は残してよい）。
# 1 つが失敗しても残りは行い、最後に失敗を終了コードで返す（journal で分かるように）。
cd "$(dirname "$0")/.." || exit 1
PY=.venv/bin/python
rc=0
$PY -m reqdb issues || rc=1
$PY -m reqdb prs || rc=1
$PY -m reqdb collect || rc=1
$PY -m reqdb check-prs || rc=1
exit $rc
