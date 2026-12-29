"""ChatGPT 側に「この形式で正本を書き出してください」と渡す Excel のテンプレートを作る。

今の試作は、ChatGPT の書き出しを予想したダミー（make_dummy_export.py）で進めている。
このテンプレートは逆に、本システムが取り込める形をこちらから示すためのもの。
シート「正本」の列は、取り込み処理（reqdb/model.py の FIELD_MAP）と同じにしてある。

使い方: uv run python scripts/make_export_template.py
"""

from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.datavalidation import DataValidation

FORMAT_VERSION = "1.0"
OUT = Path(__file__).resolve().parent.parent / "samples" / "chatgpt_export_template.xlsx"
DATA_ROWS = 1000  # 入力規則をかける行数

KINDS = ["要望", "要求", "機能要件", "非機能要件", "データ要件"]
STATES = ["下書き", "レビュー中", "承認済み", "廃止"]
IMPORTANCE = ["高", "中", "低"]
CHANGE_TYPES = ["新規", "変更", "訂正", "状態のみ", "廃止", "変更なし"]

# (列名, 必須, 形式, 許される値, 例, 説明, 今の試作で読むか)
COLUMNS = [
    ("ID", "必須", "文字列", "要望 N-、要求 R-、要件 S- に続けて3桁以上の数字",
     "S-006", "一度付けたら変えない。廃止した ID も再利用しない", "読む"),
    ("種別", "必須", "一覧から選ぶ", " / ".join(KINDS),
     "データ要件", "要望・要求はそのまま。要件は機能要件・非機能要件・データ要件のどれか", "読む"),
    ("タイトル", "必須", "文字列（40字以内の目安）", "",
     "個人情報は3年で削除する", "一覧で見て中身が分かる短い名前", "読む"),
    ("本文", "必須", "文字列", "",
     "氏名と連絡先は、受付から3年を過ぎたら削除すること。",
     "要望は「〈役割〉として、〜したい。」、要件は「〜こと。」で書く。1行に1件", "読む"),
    ("親ID", "要望以外は必須", "文字列", "要求なら要望の ID、要件なら要求の ID。要望は空",
     "R-004", "正本にある ID を書く。親は1つだけ", "読む"),
    ("状態", "必須", "一覧から選ぶ", " / ".join(STATES),
     "承認済み", "行は消さず、やめた要件は「廃止」にする", "読む"),
    ("版", "必須", "1以上の整数", "",
     "2", "中身（種別・タイトル・本文・親ID・重要度・根拠ルール）を変えたら1つ上げる。状態だけの変更と訂正では上げない", "読む"),
    ("更新日", "任意", "日付 YYYY-MM-DD", "",
     "2026-12-27", "その行を最後に変えた日", "読む"),
    ("重要度", "任意", "一覧から選ぶ", " / ".join(IMPORTANCE),
     "高", "高 = 安全・法令に関わるもの。空なら未設定", "読む"),
    ("根拠ルール", "任意", "文字列", "",
     "個人情報保護規程 第12条（2026年12月改定）", "規程・法令の条項。なければ空", "読む"),
    ("承認日", "承認済みなら必須", "日付 YYYY-MM-DD", "",
     "2026-12-27", "承認済みのときだけ書く", "読む"),
    ("承認者", "承認済みなら必須", "文字列", "役割名",
     "法務", "個人名ではなく役割名を書く", "読む"),
    ("変更区分", "任意", "一覧から選ぶ", " / ".join(CHANGE_TYPES),
     "変更", "前回の書き出しからの変わり方。訂正 = 誤字など意味が変わらない修正", "読まない（将来使う）"),
    ("変更理由", "任意", "文字列", "",
     "個人情報保護規程の改定で保存期間が3年になったため", "新規・変更・訂正・廃止のときに書く", "読まない（将来使う）"),
]

RULES = [
    ("書き出す範囲", "毎回、正本の全件を書き出す。前回からの差分だけにしない。"
                     "本システムは前回の書き出しと比べて、新規・変更・廃止を判定する。"),
    ("行を消さない", "やめた要望・要求・要件も、状態を「廃止」にして行を残す。"
                     "行が消えると、本システムは廃止とみなして警告する。"),
    ("ID", "要望は N-、要求は R-、要件は S- に続けて3桁以上の数字（例 N-001、R-004、S-016）。"
           "一度付けた ID は変えず、廃止した ID も別の要件に使い回さない。"),
    ("階層", "要望 → 要求 → 要件 の3層。要求の親は要望、要件の親は要求。要望に親は付けない。"),
    ("版の上げ方", "中身（種別・タイトル・本文・親ID・重要度・根拠ルール）を変えたら版を1つ上げる。"
                   "状態・承認日・承認者だけの変更では上げない。"),
    ("訂正", "誤字など意味が変わらない修正は版を上げず、変更区分を「訂正」にする。"),
    ("承認", "承認済みの行には承認日と承認者（役割名）を書く。それ以外の状態では空にする。"),
    ("1行1件", "1行に要望・要求・要件を1件だけ書く。複数の内容を1行にまとめない。"),
    ("使わないもの", "セルの結合、数式、色や太字で意味を表すこと、セルのコメント、非表示の行や列。"
                     "シート名と1行目の列名は変えない。列の並べ替えや追加はしてよい。"),
    ("日付", "YYYY-MM-DD の形（例 2026-12-27）。"),
    ("個人情報", "承認者などに個人名を書かず、役割名（法務、窓口リーダーなど）を書く。"),
    ("ファイル名", "requirements_export_YYYYMMDD.xlsx（書き出した日付）。"),
]

PROMPT = """添付の Excel テンプレート（chatgpt_export_template.xlsx）の形式で、あなたが管理している要望・要求・要件の正本を、全件書き出してください。

守ってほしいこと:
1. シート「正本」の2行目から、1行に1件ずつ書く。シート名と1行目の列名は変えない。
2. 全件を書き出す。前回からの差分だけにしない。やめたものも、状態を「廃止」にして行を残す。
3. ID は要望 N-、要求 R-、要件 S- に続けて3桁以上の数字。一度付けた ID は変えず、使い回さない。
4. 親ID は、要求なら要望の ID、要件なら要求の ID を書く。要望は空にする。
5. 種別・状態・重要度・変更区分は、シート「列の定義」にある値だけを使う。
6. 中身（種別・タイトル・本文・親ID・重要度・根拠ルール）を変えたら版を1つ上げる。状態だけの変更と、誤字などの訂正では上げない（訂正は変更区分を「訂正」にする）。
7. 承認済みの行には承認日（YYYY-MM-DD）と承認者（役割名。個人名は書かない）を書く。
8. シート「書き出し情報」に、書き出した日時と件数を書く。
9. ファイル名は requirements_export_YYYYMMDD.xlsx にして、ダウンロードできる形で渡す。

細かい決まりは、シート「書き方のルール」と「列の定義」を見てください。記入例はシート「記入例」にあります。"""

# 記入例。サンプルの題材（問い合わせ受付・振り分け）から、ルールが分かる行を選んだ。
EXAMPLES = [
    {"ID": "N-003", "種別": "要望", "タイトル": "個人情報を持ち続けたくない",
     "本文": "法務として、お客様の個人情報を必要以上に持ち続けたくない。", "親ID": "",
     "状態": "承認済み", "版": 1, "更新日": "2026-12-15", "重要度": "高", "根拠ルール": "",
     "承認日": "2026-12-15", "承認者": "法務", "変更区分": "変更なし", "変更理由": ""},
    {"ID": "R-004", "種別": "要求", "タイトル": "保存期間を過ぎた個人情報を消したい",
     "本文": "保存期間を過ぎた問い合わせの個人情報を消したい。", "親ID": "N-003",
     "状態": "承認済み", "版": 1, "更新日": "2026-12-15", "重要度": "高", "根拠ルール": "",
     "承認日": "2026-12-15", "承認者": "法務", "変更区分": "変更なし", "変更理由": ""},
    {"ID": "S-006", "種別": "データ要件", "タイトル": "個人情報は3年で削除する",
     "本文": "氏名と連絡先は、受付から3年を過ぎたら削除すること。", "親ID": "R-004",
     "状態": "承認済み", "版": 2, "更新日": "2026-12-27", "重要度": "高",
     "根拠ルール": "個人情報保護規程 第12条（2026年12月改定）",
     "承認日": "2026-12-27", "承認者": "法務", "変更区分": "変更",
     "変更理由": "個人情報保護規程の改定で、保存期間が1年から3年になったため"},
    {"ID": "S-001", "種別": "機能要件", "タイトル": "問い合わせを登録できる",
     "本文": "受付 API で、件名・本文・氏名・連絡先（メールアドレス）を指定して問い合わせを登録できること。",
     "親ID": "R-001", "状態": "承認済み", "版": 1, "更新日": "2026-12-27", "重要度": "中",
     "根拠ルール": "", "承認日": "2026-12-15", "承認者": "窓口リーダー", "変更区分": "訂正",
     "変更理由": "連絡先がメールアドレスであることを明記した（意味は変わらない）"},
    {"ID": "S-010", "種別": "機能要件", "タイトル": "未対応を部署別に一覧する",
     "本文": "未対応の問い合わせを部署別に一覧で表示すること。", "親ID": "R-006",
     "状態": "廃止", "版": 2, "更新日": "2026-12-27", "重要度": "中", "根拠ルール": "",
     "承認日": "", "承認者": "", "変更区分": "廃止", "変更理由": "（例）別の管理画面で代替することになったため"},
    {"ID": "S-016", "種別": "機能要件", "タイトル": "振り分けに失敗したら「その他」に入れる",
     "本文": "自動の振り分けに失敗した問い合わせは「その他」に分類し、担当者に知らせること。", "親ID": "R-001",
     "状態": "承認済み", "版": 1, "更新日": "2026-12-27", "重要度": "中", "根拠ルール": "",
     "承認日": "2026-12-27", "承認者": "窓口リーダー", "変更区分": "新規",
     "変更理由": "（例）振り分けに失敗した問い合わせの扱いが決まっていなかったため"},
    {"ID": "S-013", "種別": "非機能要件", "タイトル": "分類の正解率を月次で計測する",
     "本文": "手動で分類を変更した件数から、自動振り分けの正解率を月次で計測できること。", "親ID": "R-008",
     "状態": "レビュー中", "版": 1, "更新日": "2026-12-20", "重要度": "中", "根拠ルール": "",
     "承認日": "", "承認者": "", "変更区分": "変更なし", "変更理由": ""},
]

HEAD_FILL = PatternFill("solid", fgColor="1F4E78")
HEAD_FONT = Font(bold=True, color="FFFFFF")
REQ_FILL = PatternFill("solid", fgColor="DDEBF7")
OPT_FILL = PatternFill("solid", fgColor="F2F2F2")
TITLE_FONT = Font(bold=True, size=14)
WRAP = Alignment(wrap_text=True, vertical="top")
THIN = Border(*(Side(style="thin", color="BFBFBF"),) * 4)
WIDTH = {"ID": 9, "種別": 12, "タイトル": 28, "本文": 50, "親ID": 9, "状態": 11, "版": 6,
         "更新日": 12, "重要度": 8, "根拠ルール": 30, "承認日": 12, "承認者": 14,
         "変更区分": 11, "変更理由": 36}


def _header(ws, names: list[str], widths: dict[str, int] | None = None) -> None:
    ws.append(names)
    for i, name in enumerate(names, start=1):
        c = ws.cell(row=1, column=i)
        c.fill, c.font, c.alignment = HEAD_FILL, HEAD_FONT, Alignment(vertical="center")
        ws.column_dimensions[c.column_letter].width = (widths or {}).get(name, 16)
    ws.freeze_panes = "A2"


def _list_rule(ws, col: str, values: list[str], title: str) -> None:
    dv = DataValidation(type="list", formula1='"' + ",".join(values) + '"', allow_blank=True,
                        showErrorMessage=True, errorTitle=title,
                        error=f"{title}は次から選んでください: {' / '.join(values)}")
    dv.add(f"{col}2:{col}{DATA_ROWS + 1}")
    ws.add_data_validation(dv)


def _data_sheet(ws, rows: list[dict]) -> None:
    names = [c[0] for c in COLUMNS]
    _header(ws, names, WIDTH)
    letter = {n: ws.cell(row=1, column=i).column_letter for i, n in enumerate(names, start=1)}
    for r in rows:
        ws.append([r.get(n, "") for n in names])
    for row in ws.iter_rows(min_row=2, max_row=max(ws.max_row, 2)):
        for c in row:
            c.alignment = WRAP
    _list_rule(ws, letter["種別"], KINDS, "種別")
    _list_rule(ws, letter["状態"], STATES, "状態")
    _list_rule(ws, letter["重要度"], IMPORTANCE, "重要度")
    _list_rule(ws, letter["変更区分"], CHANGE_TYPES, "変更区分")
    dv = DataValidation(type="whole", operator="greaterThanOrEqual", formula1="1",
                        showErrorMessage=True, errorTitle="版", error="版は1以上の整数で書いてください")
    dv.add(f"{letter['版']}2:{letter['版']}{DATA_ROWS + 1}")
    ws.add_data_validation(dv)
    # 日付は文字列（YYYY-MM-DD）で受け取る。Excel の日付型に変わらないよう書式を文字列にする。
    for name in ("ID", "親ID", "更新日", "承認日"):
        for i in range(2, DATA_ROWS + 2):
            ws[f"{letter[name]}{i}"].number_format = "@"


def build() -> Workbook:
    wb = Workbook()

    ws = wb.active
    ws.title = "はじめに"
    ws.column_dimensions["A"].width = 110
    lines = [
        ("要求管理DB への正本の書き出し書式", TITLE_FONT),
        (f"書式の版 {FORMAT_VERSION}", None),
        ("", None),
        ("ChatGPT の正本管理エージェント（または正本の担当者）に、要望・要求・要件の正本をこの形式で"
         "書き出してもらい、本システム（要求管理DB）に取り込むためのテンプレートです。", None),
        ("", None),
        ("シートの役割", Font(bold=True)),
        ("・正本 … ここに書き出す。2行目から1行に1件。シート名と1行目の列名は変えない", None),
        ("・列の定義 … 各列の必須・形式・許される値・例", None),
        ("・書き方のルール … ID・版・廃止などの決まり", None),
        ("・記入例 … ルールが分かる例（新規・変更・訂正・廃止・レビュー中）。取り込まれないので消さなくてよい", None),
        ("・書き出し情報 … 書き出した日時と件数", None),
        ("", None),
        ("ChatGPT への依頼文（このテンプレートを添付して、下の文をそのまま渡す）", Font(bold=True)),
        (PROMPT, None),
        ("", None),
        ("本システム側の扱い", Font(bold=True)),
        ("・取り込むのはシート「正本」だけ。必須の列が欠けている、ID が重複している、種別・状態に"
         "一覧にない値がある、版が整数でない場合は、何も取り込まずに止める。", None),
        ("・ChatGPT が正本の行は、本システムでは編集も承認もしない。直すときは ChatGPT 側の正本を直し、"
         "書き出し直す。", None),
        ("・「変更区分」「変更理由」は、今の試作では読まない（取り込み時に「知らない列は無視した」と出る）。"
         "将来、訂正の扱いと変更履歴の説明に使う。", None),
    ]
    for text, font in lines:
        ws.append([text])
        c = ws.cell(row=ws.max_row, column=1)
        c.alignment = WRAP
        if font:
            c.font = font
    ws.row_dimensions[14].height = 330

    _data_sheet(wb.create_sheet("正本"), [])

    ws = wb.create_sheet("列の定義")
    heads = ["列名", "必須", "形式", "許される値", "例", "説明", "今の試作で読むか"]
    _header(ws, heads, {"列名": 12, "必須": 16, "形式": 22, "許される値": 40, "例": 34,
                        "説明": 54, "今の試作で読むか": 18})
    for col in COLUMNS:
        ws.append(list(col))
        fill = REQ_FILL if col[1] == "必須" else OPT_FILL
        for c in ws[ws.max_row]:
            c.alignment, c.border = WRAP, THIN
        ws.cell(row=ws.max_row, column=1).fill = fill

    ws = wb.create_sheet("書き方のルール")
    _header(ws, ["項目", "決まり"], {"項目": 16, "決まり": 100})
    for item, rule in RULES:
        ws.append([item, rule])
        for c in ws[ws.max_row]:
            c.alignment, c.border = WRAP, THIN

    _data_sheet(wb.create_sheet("記入例"), EXAMPLES)

    ws = wb.create_sheet("書き出し情報")
    _header(ws, ["項目", "値", "説明"], {"項目": 16, "値": 30, "説明": 60})
    for row in [
        ("書式の版", FORMAT_VERSION, "このテンプレートの版。変えない"),
        ("正本の名前", "", "例: 問い合わせ受付・振り分け 要求正本"),
        ("書き出し日時", "", "YYYY-MM-DD HH:MM"),
        ("書き出した者", "", "例: ChatGPT 正本管理エージェント（役割名）"),
        ("件数", "", "シート「正本」の行数（見出しを除く）"),
        ("前回の書き出し日時", "", "分かれば書く"),
    ]:
        ws.append(list(row))
        for c in ws[ws.max_row]:
            c.alignment, c.border = WRAP, THIN
    return wb


def main() -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    build().save(OUT)
    print(f"作成: {OUT}")


if __name__ == "__main__":
    main()
