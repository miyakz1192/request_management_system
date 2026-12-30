# request_management_system

## Overview
- Created: 2026-12-24
- Purpose: 要望・要求・要件をトレース管理し、GitHub のコード・テストとつなぐ仕組みの PoC。正本が ChatGPT にある場合は Excel 書き出しを要求管理DB に取り込み、その行は取り込み専用にする（提案書 付録A）

## ポート
- 割り当ては **8108**。正は `~/port_manager/ports.toml` だけ。
- コードや README に番号を直書きしない。`portreg show request_management_system` で確認する。
- 起動は `portreg exec request_management_system -- <コマンド>`（PORT と BIND が入る）。
- 常用の画面は systemd ユーザーユニット `reqdb-web.service`（定義は `deploy/`）。手で同じポートに起動しない。
  コードを変えたら `systemctl --user restart reqdb-web`。`reqdb-sync.timer` が 5 分おきに GitHub と同期する。
- LAN公開: 済（2026-12-29、lily2-butler の proxy 経由。認証なし・家の LAN 全体）。廃止・ポート変更時は lily2-butler に知らせる。
- Tailscale 公開: 済（2026-12-30、lily2-butler の proxy manyapps-proxy-ts8108 経由。lily2 の tailscale アドレスで受ける。認証なし・tailnet の端末だけ。利用者が出先の端末で表示を確認）。廃止・ポート変更時は lily2-butler に知らせる。

## Conventions
- 応答・コミットメッセージ・コード内コメントは日本語
- 設計・要件が固まったら、上の Purpose を具体的に書き直す
