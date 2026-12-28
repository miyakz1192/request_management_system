"""要求管理DBで扱う項目の定義。

Excel の列名・種別・状態の対応はここにまとめる。正本ごとに書式が違う場合は、
ここ（将来は設定ファイル）を差し替えて吸収する。
"""

from __future__ import annotations

import hashlib
import json

# 付録A.4 の取り決め。シート名と列名は固定する。
SHEET_NAME = "正本"

# Excel の列名 → DB のカラム名。並び順は表示や差分の順にも使う。
FIELD_MAP = {
    "ID": "id",
    "種別": "kind",
    "タイトル": "title",
    "本文": "body",
    "親ID": "parent_id",
    "状態": "state",
    "版": "version",
    "更新日": "updated_on",
    "重要度": "importance",
    "根拠ルール": "rule",
    "承認日": "approved_on",
    "承認者": "approver",
}
COLUMN_OF = {v: k for k, v in FIELD_MAP.items()}

# これが欠けた Excel は取り込まない。
REQUIRED_COLUMNS = ["ID", "種別", "タイトル", "本文", "親ID", "状態", "版"]

# 中身を表す項目。ここが変わったら、下流（Issue・PR・テスト）を見直す必要がある。
# 状態・版・日付・承認者は中身ではないので含めない。
CONTENT_FIELDS = ["kind", "title", "body", "parent_id", "importance", "rule"]

# 正本の種別 → 本システムの層（要望 / 要求 / 要件）。
KIND_LAYER = {
    "要望": "要望",
    "要求": "要求",
    "機能要件": "要件",
    "非機能要件": "要件",
    "データ要件": "要件",
}
# 親として正しい層。要求の親は要望、要件の親は要求。
PARENT_LAYER = {"要求": "要望", "要件": "要求"}

STATES = ["下書き", "レビュー中", "承認済み", "廃止"]
APPROVED = "承認済み"
REVIEW = "レビュー中"
RETIRED = "廃止"

# 正本の所在。chatgpt の行は取り込み専用で、本システムでは編集も承認もしない。
ORIGIN_CHATGPT = "chatgpt"
ORIGIN_INTERNAL = "internal"
ORIGIN_LABEL = {ORIGIN_CHATGPT: "ChatGPT", ORIGIN_INTERNAL: "本システム"}


def content_hash(record: dict) -> str:
    """中身の項目だけからハッシュを作る。版が上がっていなくても変更に気づくため。"""
    payload = json.dumps([record.get(f, "") for f in CONTENT_FIELDS], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
