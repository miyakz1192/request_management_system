#!/bin/sh
# systemd ユーザーユニットを設置して有効にする（sudo は要らない）。
#   reqdb-web.service   閲覧画面（常時起動）
#   reqdb-sync.timer    5 分おきに GitHub と同期し、PR の trace チェックを行う
#
# ポートの drop-in は portreg が置く（portreg apply request_management_system）。
set -eu
here=$(cd "$(dirname "$0")" && pwd)
dest="$HOME/.config/systemd/user"
mkdir -p "$dest"
for f in reqdb-web.service reqdb-sync.service reqdb-sync.timer; do
    install -m 644 "$here/$f" "$dest/$f"
done
/home/miyakz/port_manager/portreg apply request_management_system
systemctl --user daemon-reload
systemctl --user enable --now reqdb-web.service reqdb-sync.timer
systemctl --user --no-pager status reqdb-web.service reqdb-sync.timer | head -20
