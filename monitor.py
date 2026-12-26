#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Jリーグチケットサイトから、J1全クラブの試合ごとの席種価格・完売状況を取得し
CSVに履歴として記録するスクリプト。

【重要な前提と制約】
- クラブの「試合一覧」ページ (https://www.jleague-ticket.jp/club/{code}/) は
  ボット対策(Cloudflare等)で機械的なアクセスが弾かれるケースが確認されています。
  そのため、まずは「対象試合のURLを直接指定する」運用を基本にしています。
  (例: https://www.jleague-ticket.jp/sales/perform/2626898/001)
- 個別試合ページ (/sales/perform/xxxxxxx/001) は通常のHTTPリクエストで取得できることを確認済みです。
- 完売判定は、席種の区画ごとの販売状況マーク(◯=vacant / △=few / ×=no)で行っています。
  ×のときだけ「完売」とします。ページの作りが変わって読めない場合は、
  旧方式(「選択する」リンクの有無)で判定します。
"""

import csv
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta

import pandas as pd
import requests
from bs4 import BeautifulSoup

JST = timezone(timedelta(hours=9))

# ── クラブのフルネーム → 略称(jleague-ticket.jpの表記に準拠) ──
CLUB_ABBR = {
    "鹿島アントラーズ": "鹿島",
    "水戸ホーリーホック": "水戸",
    "浦和レッズ": "浦和",
    "ジェフユナイテッド市原・千葉": "千葉",   # 正式名称(Jリーグチケットの表記。空白入りでも照合時に空白は無視される)
    "ジェフユナイテッド千葉": "千葉",
    "ジェフ千葉": "千葉",
    "柏レイソル": "柏",
    "ＦＣ東京": "FC東京",
    "FC東京": "FC東京",
    "東京ヴェルディ": "東京V",
    "ＦＣ町田ゼルビア": "町田",
    "FC町田ゼルビア": "町田",
    "川崎フロンターレ": "川崎",
    "横浜Ｆ・マリノス": "横浜FM",
    "横浜F・マリノス": "横浜FM",
    "清水エスパルス": "清水",
    "名古屋グランパス": "名古屋",
    "京都サンガF.C.": "京都",
    "京都サンガＦ．Ｃ．": "京都",
    "京都サンガFC": "京都",
    "ガンバ大阪": "G大阪",
    "セレッソ大阪": "C大阪",
    "ヴィッセル神戸": "神戸",
    "ファジアーノ岡山": "岡山",
    "サンフレッチェ広島": "広島",
    "アビスパ福岡": "福岡",
    "Ｖ・ファーレン長崎": "長崎",
    "V・ファーレン長崎": "長崎",
}



# ── J1全20クラブのクラブコード ──────────────────────────────
J1_CLUBS = {
    "ka": "鹿島アントラーズ",
    "mh": "水戸ホーリーホック",  # ※J2実際は水戸だが取得元リストのまま記載。必要に応じて削除可
    "ur": "浦和レッズ",
    "je": "ジェフ千葉",
    "kr": "柏レイソル",
    "to": "FC東京",
    "vn": "東京ヴェルディ",
    "mz": "FC町田ゼルビア",
    "kf": "川崎フロンターレ",
    "ym": "横浜F・マリノス",
    "ss": "清水エスパルス",
    "ng": "名古屋グランパス",
    "ks": "京都サンガF.C.",
    "go": "ガンバ大阪",
    "co": "セレッソ大阪",
    "vi": "ヴィッセル神戸",
    "fo": "ファジアーノ岡山",
    "sh": "サンフレッチェ広島",
    "af": "アビスパ福岡",
    "vv": "V・ファーレン長崎",
}

# ── 監視したい試合URL(フォールバック用) ───────────────
# 通常はGoogleスプレッドシートの「対象試合」シートから読み込む。
# Google Sheets未設定の場合や、そちらにURLが無い場合に、この内蔵リストが使われる。
TARGET_MATCH_URLS = [
    "https://www.jleague-ticket.jp/sales/perform/2626898/001",
    "https://www.jleague-ticket.jp/sales/perform/2625117/001",
]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}

OUTPUT_CSV = "ticket_prices.csv"
OUTPUT_XLSX = "ticket_prices.xlsx"
TARGETS_SHEET_NAME = "対象試合"
CLUB_NAMES_SHEET_NAME = "チーム名"

SOLD_OUT_PATTERNS = ["完売", "SOLD OUT", "販売終了"]
RANGE_PRICE_PATTERN = re.compile(r"([\d,]+)円\s*[~〜～]\s*([\d,]+)円\s*/\s*枚")
SINGLE_PRICE_PATTERN = re.compile(r"基本価格[：:]\s*([\d,]+)円\s*/\s*枚")
SELECT_LINK_TEXT = "選択する"


def retry_on_transient_error(func, *args, max_attempts=6, base_delay=5, **kwargs):
    """
    一時的なエラー(503など)が起きた場合、少し待って自動で再試行する。
    429(1分あたりのクォータ超過)は、クォータがリセットされるまで
    特に長めに待つ(最大60秒程度)。
    最終的にダメだった場合は、そのまま例外を投げる(呼び出し側で通常通り扱われる)。
    """
    import gspread

    TRANSIENT_STATUS_CODES = {429, 500, 502, 503, 504}

    for attempt in range(1, max_attempts + 1):
        try:
            return func(*args, **kwargs)
        except gspread.exceptions.APIError as e:
            status = None
            try:
                status = e.response.status_code
            except Exception:
                pass

            if status == 429:
                # 1分あたりのクォータ超過は、短い待ちを繰り返すより
                # クォータがリセットされる60秒を待つ方が確実
                wait = 60 if attempt < max_attempts else 0
                if attempt < max_attempts:
                    print(f"[RETRY] Google Sheets APIの書き込みクォータ超過。{wait}秒待って再試行します({attempt}/{max_attempts})")
                    time.sleep(wait)
                    continue
                raise

            if status in TRANSIENT_STATUS_CODES and attempt < max_attempts:
                wait = base_delay * attempt
                print(f"[RETRY] Google Sheets APIが一時的にエラー(status={status})。{wait}秒待って再試行します({attempt}/{max_attempts})")
                time.sleep(wait)
                continue
            raise


# ── 警告があれば終了コードを失敗にする仕組み ─────────────────────────
# 「[WARN]」「[ERROR]」で始まるログ行を数え、終了時に1件でもあれば終了コード1で終わる。
# これにより、処理は最後まで続けたうえで、GitHub Actions のジョブは「失敗(×)」になり、
# 「失敗時のみ通知」の設定でメールが届く。
# 再試行して回復した一時的なエラーは「[RETRY]」で出力するので、数えない。
WARNING_PREFIXES = ("[WARN]", "[ERROR]")


class _WarningCounter:
    """標準出力をそのまま流しつつ、警告行を記録する"""

    def __init__(self, stream):
        self._stream = stream
        self._buf = ""
        self.lines: list[str] = []

    def write(self, s):
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.lstrip().startswith(WARNING_PREFIXES):
                self.lines.append(line.strip())
        return self._stream.write(s)

    def flush(self):
        self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


_warning_counter: _WarningCounter | None = None


def start_warning_counter():
    """main() の最初に呼ぶ。以降の [WARN]/[ERROR] 行を数える"""
    global _warning_counter
    if _warning_counter is None:
        _warning_counter = _WarningCounter(sys.stdout)
        sys.stdout = _warning_counter


def exit_with_warning_status(script_name: str):
    """
    main() の最後に呼ぶ。警告が1件でもあれば、一覧をまとめて表示して終了コード1で終わる。
    GitHub Actions 上では「::warning::」行として出力し、実行結果の画面(Summary)にも表示されるようにする。
    """
    lines = _warning_counter.lines if _warning_counter else []
    if not lines:
        print(f"[INFO] {script_name}: 警告なしで終了しました")
        return
    sys.stdout.flush()
    print(f"[SUMMARY] {script_name}: 警告 {len(lines)}件")
    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"
    for line in lines:
        # 「::」で始まる行は Actions のコマンドとして解釈されるため、改行等を除いて1行にする
        msg = line.replace("%", "%25").replace("\r", "").replace("\n", " ")
        print(f"::warning title={script_name}::{msg}" if in_actions else f"  - {line}")
    sys.stdout.flush()
    sys.exit(1)


def get_gspread_client():
    """
    環境変数からGoogleスプレッドシートに接続する。
    設定が無い/ライブラリが無い場合は (None, None) を返す(呼び出し側で黙ってスキップする)。
    """
    sheet_id = os.environ.get("GOOGLE_SHEET_ID")
    creds_path = os.environ.get("GOOGLE_CREDENTIALS_PATH")

    if not sheet_id or not creds_path or not os.path.isfile(creds_path):
        return None, None

    try:
        import gspread
        from google.oauth2.service_account import Credentials
    except ImportError:
        print("[WARN] gspread が未インストールのためスキップします")
        return None, None

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_file(creds_path, scopes=scopes)
    gc = gspread.authorize(creds)

    try:
        sh = retry_on_transient_error(gc.open_by_key, sheet_id)
    except PermissionError as e:
        original = e.__cause__
        if original is not None and hasattr(original, "response"):
            print(f"[ERROR] Google Sheets APIエラー詳細: {original.response.text}")
        else:
            print(f"[ERROR] 元の例外: {repr(original)}")
        raise

    return gc, sh


def load_target_urls() -> list[tuple[int, str]]:
    """
    Googleスプレッドシート内の「対象試合」シートのA列からURLを読み込む。
    戻り値は (シート上の行番号, URL) のリスト(行番号はD/E列への結果書き戻しに使う)。
    シートが無ければ、案内文付きで自動作成する。
    シートにURLが1件も無いときは、何も取得しない(空のリストを返す。手動系統を使っていない期間のため)。
    Google Sheets未設定/接続失敗時だけ、コード内蔵の TARGET_MATCH_URLS にフォールバックする。
    """
    try:
        gc, sh = get_gspread_client()
    except Exception as e:
        print(f"[WARN] Google Sheetsへの接続に失敗したため、内蔵リストを使います: {e}")
        gc, sh = None, None

    fallback = [(0, u) for u in TARGET_MATCH_URLS]

    if gc is None or sh is None:
        print("[INFO] Google Sheets未設定のため、コード内蔵のTARGET_MATCH_URLSを使います")
        return fallback

    import gspread

    try:
        ws = retry_on_transient_error(sh.worksheet, TARGETS_SHEET_NAME)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=TARGETS_SHEET_NAME, rows=100, cols=3)
        ws.update([[
            "URL(試合ページ)",
            "対戦カード(自動入力)",
            "開催日(自動入力)",
        ]])
        print(f"[INFO] 「{TARGETS_SHEET_NAME}」シートが無かったので新規作成しました。URLを貼ってから再実行してください")
        return []

    values = retry_on_transient_error(ws.col_values, 1)
    pairs = [(i + 1, v.strip()) for i, v in enumerate(values) if v.strip().startswith("http")]

    if not pairs:
        print(f"[INFO] 「{TARGETS_SHEET_NAME}」シートにURLが無いため、何も取得しません")
        return []

    print(f"[INFO] 「{TARGETS_SHEET_NAME}」シートから{len(pairs)}件のURLを読み込みました")
    return pairs


def update_target_row_info(row_updates: list[tuple[int, str, str]]):
    """
    「対象試合」シートのD列(対戦カード)・E列(開催日)に、実際に取得できた内容を書き戻す。
    row_updates: [(行番号, 対戦カード, 開催日), ...]
    Google Sheets未設定時や行番号が無い(内蔵リスト使用時)は何もしない。
    """
    row_updates = [r for r in row_updates if r[0] > 0]
    if not row_updates:
        return

    try:
        gc, sh = get_gspread_client()
    except Exception as e:
        print(f"[WARN] D/E列の書き戻しに失敗しました: {e}")
        return

    if gc is None or sh is None:
        return

    import gspread

    try:
        ws = retry_on_transient_error(sh.worksheet, TARGETS_SHEET_NAME)
    except gspread.WorksheetNotFound:
        return

    try:
        cells = []
        for row, card, date in row_updates:
            cells.append(gspread.Cell(row=row, col=2, value=card))
            cells.append(gspread.Cell(row=row, col=3, value=date))
        retry_on_transient_error(ws.update_cells, cells)
        print(f"[INFO] 「{TARGETS_SHEET_NAME}」シートのD/E列を{len(row_updates)}行分更新しました")
    except Exception as e:
        print(f"[WARN] D/E列の書き戻しに失敗しました: {e}")


def load_club_abbr_map() -> dict:
    """
    「チーム名」シートのA列(略称)・B列(クラブのフルネーム)を読み込み、
    {フルネーム: 略称} の変換表として使う。シートが無ければ案内文付きで自動作成する。
    """
    try:
        gc, sh = get_gspread_client()
    except Exception as e:
        print(f"[WARN] クラブ略称マップの読み込みに失敗したため内蔵の変換表のみ使います: {e}")
        return {}

    if gc is None or sh is None:
        return {}

    import gspread

    try:
        ws = retry_on_transient_error(sh.worksheet, CLUB_NAMES_SHEET_NAME)
    except gspread.WorksheetNotFound:
        ws = retry_on_transient_error(
            sh.add_worksheet, title=CLUB_NAMES_SHEET_NAME, rows=50, cols=2
        )
        retry_on_transient_error(ws.update, [["略称", "クラブのフルネーム"]])
        print(f"[INFO] 「{CLUB_NAMES_SHEET_NAME}」シートが無かったので新規作成しました")
        return {}

    rows = retry_on_transient_error(ws.get_all_values)
    mapping = {}
    for row in rows:
        abbr = row[0].strip() if len(row) > 0 else ""
        full = row[1].strip() if len(row) > 1 else ""
        if abbr and full and abbr != "略称":
            mapping[full] = abbr

    if mapping:
        print(f"[INFO] 「{CLUB_NAMES_SHEET_NAME}」シートから{len(mapping)}件のクラブ略称を読み込みました")
    return mapping


def abbreviate_text(text: str, extra_map: dict | None = None) -> str:
    """テキスト中のクラブのフルネームを略称に置き換える。内蔵の変換表(CLUB_ABBR)に加え、
    Googleスプレッドシート由来の変換表(extra_map)があればそちらを優先して適用する。"""
    mapping = dict(CLUB_ABBR)
    if extra_map:
        mapping.update(extra_map)  # スプレッドシート側の指定を優先
    for full, abbr in mapping.items():
        text = text.replace(full, abbr)
    return text


def fetch(url: str) -> str | None:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        resp.raise_for_status()
        return resp.text
    except requests.RequestException as e:
        print(f"[WARN] fetch failed: {url} ({e})")
        return None


def extract_match_meta(html: str, url: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.string.strip() if soup.title and soup.title.string else ""
    # 例: "東京ヴェルディ対柏レイソル　明治安田Ｊ１リーグ(2026/08/14) | Ｊリーグチケット"
    date_match = re.search(r"\((\d{4})/(\d{2})/(\d{2})\)", title)
    match_date = date_match.group(0)[1:-1] if date_match else ""
    match_mmdd = f"{int(date_match.group(2))}{date_match.group(3)}" if date_match else ""

    raw_card = title.split("(")[0].split("|")[0].strip() if title else ""
    # "明治安田Ｊ１リーグ" 等のリーグ名表記を除去
    raw_card = re.sub(r"明治安田.{0,6}リーグ", "", raw_card).strip()

    perform_id_match = re.search(r"/perform/(\d+)/", url)
    perform_id = perform_id_match.group(1) if perform_id_match else ""
    return {
        "perform_id": perform_id,
        "raw_card": raw_card,
        "match_date": match_date,
        "match_mmdd": match_mmdd,
        "url": url,
    }


# 全角数字(席種名の「カウンターシート２」など)を価格に巻き込まないよう、半角数字だけを対象にする
PRICE_IN_TEXT_RE = re.compile(r"([0-9,]+)円\s*(?:[~〜～]\s*([0-9,]+)円)?\s*/\s*枚")


def extract_seat_blocks(html: str) -> list[dict]:
    """
    席種ごとの価格・販売状況を取得する。
    試合ページの席種一覧(<dl>ごとに1席種)をHTMLの構造で読み、
    読めなかった場合だけ旧方式(テキストを行ごとに読む方式)に切り替える。
    """
    seats = extract_seat_blocks_structured(html)
    return seats if seats else extract_seat_blocks_text(html)


def extract_seat_blocks_structured(html: str) -> list[dict]:
    """
    席種一覧の構造:
      <dl>
        <dt data-mark-no="7"> … <h4>席種名</h4> <p>基本価格：2200円～5600円/枚</p> … </dt>
        <dd> … <li class="vacant|few|no"> <h5>席種名　区画名</h5> [選択する] </li> … </dd>
      </dl>
    販売状況は区画ごとの <li> の class で判定する(vacant=◯、few=△、no=×)。
    ×(no)だけを「完売」とし、◯と△は「販売中」とする。
    (以前の方式は、「選択する」が区画名と別の行にあるページで全区画を完売と誤判定していた)
    """
    soup = BeautifulSoup(html, "html.parser")
    seats = []
    for dl in soup.select("dl"):
        if "resale-link" in (dl.get("class") or []):
            continue
        dt, dd = dl.find("dt"), dl.find("dd")
        h4 = dt.find("h4") if dt else None
        if not (dt and dd and h4):
            continue
        name = h4.get_text(strip=True)
        dt_text = dt.get_text(" ", strip=True)
        # 価格は席種名(h4)の下の <p> に書かれている(「基本価格：」と金額が別の<span>のこともある)
        price_text = "".join(p.get_text("", strip=True) for p in dt.find_all("p"))
        pm = PRICE_IN_TEXT_RE.search(price_text)
        if not name or not pm:
            continue
        price_min = pm.group(1).replace(",", "")
        price_max = (pm.group(2) or pm.group(1)).replace(",", "")
        # 変動価格の印は、席種ごとの販売スケジュールにある売り方(券種)の名前に付いている
        # (ヴェルディ:「■《変動》一般発売／ＱＲチケット（Ｊチケ）」。会員割引には付かない)。
        # 注意書きの「価格は変動する場合があります」等に反応しないよう、売り方の名前(.info-schedule-list .title)だけを見る。
        # 席種名の欄(dt)に「変動」がある場合も変動価格とみなす(以前からの判定)
        sale_titles = [t.get_text(" ", strip=True) for t in dd.select(".info-schedule-list .title")]
        is_dynamic = "変動" in dt_text or any("変動" in t for t in sale_titles)
        try:
            order = int(dt.get("data-mark-no"))
        except (TypeError, ValueError):
            order = 9999

        items = []
        for li in dd.select("li"):
            h5 = li.find("h5")
            label = h5.get_text(strip=True) if h5 else name
            area = label[len(name):] if label.startswith(name) else ""
            items.append((li, area.strip(" 　").rstrip("．.")))
        if not items:
            continue
        # 区画名つきの項目がある席種では、区画名の無い項目(マークの無い、区画を選ばない購入枠)は除く。
        # この枠は常に「×」扱いで出てくるため、残すと実際には空席があるのに完売の列が増えてしまう。
        if any(area for _, area in items):
            items = [(li, area) for li, area in items if area]
        for li, area in items:
            cls = li.get("class") or []
            if "no" in cls:
                status = "完売"
            elif "vacant" in cls or "few" in cls:
                status = "販売中"
            else:
                status = "販売中" if SELECT_LINK_TEXT in li.get_text() else "完売"
            seats.append({
                "seat_type": f"{name} {area}" if area else name,
                "seat_order": order,
                "price_min": price_min,
                "price_max": price_max,
                "dynamic": is_dynamic,
                "status": status,
            })
    return seats


def extract_seat_blocks_text(html: str) -> list[dict]:
    """
    (旧方式・予備)ページ全体のテキストから席種ブロックを抽出する。
    各ブロックは概ね次のテキスト構造:
        <席種名見出し>
        基本価格：<価格>円/枚  または  <最小>円～<最大>円/枚
        発売 情報
        ...(発売期間などが続く)
        <席種名> [選択する]   ← 「選択する」が無い場合は完売
    """
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text("\n")
    lines = [l.strip() for l in text.split("\n") if l.strip()]

    seats = []
    current_name = None
    current_order = None
    last_number = None
    BLOCK_NUMBER_RE = re.compile(r"^\d+$")

    for i, line in enumerate(lines):
        if BLOCK_NUMBER_RE.match(line):
            last_number = int(line)
            continue

        range_m = RANGE_PRICE_PATTERN.search(line)
        single_m = None if range_m else SINGLE_PRICE_PATTERN.search(line)

        if (range_m or single_m) and current_name:
            if range_m:
                price_min = range_m.group(1).replace(",", "")
                price_max = range_m.group(2).replace(",", "")
            else:
                price_min = price_max = single_m.group(1).replace(",", "")

            near_window = lines[max(0, i - 2): i + 8]
            is_dynamic = any("変動" in w for w in near_window)

            # このブロックの範囲は「次の番号行(次の席種の開始)」の手前まで
            block_end = len(lines)
            for j in range(i + 1, len(lines)):
                if BLOCK_NUMBER_RE.match(lines[j]):
                    block_end = j
                    break
            block_window = lines[i:block_end]

            block_sold_out = any(p in w for w in block_window for p in SOLD_OUT_PATTERNS)

            # ブロック内の「<席種名> <区画名> [選択する]」という行を、区画ごとに個別の候補として集める
            # (例: 「カテゴリー３・指定 南側（ホーム側）」「カテゴリー３・指定 北側． 選択する」)
            candidates = []
            for w in block_window:
                if w == current_name or not w.startswith(current_name):
                    continue
                has_select = SELECT_LINK_TEXT in w
                area_part = w[len(current_name):].replace(SELECT_LINK_TEXT, "").strip()
                area_part = area_part.rstrip("．.")
                candidates.append((area_part, has_select))

            # 区画名が無い(見出しの単純な繰り返し)候補は、他に区画名ありの候補があれば除外する
            named = [c for c in candidates if c[0]]
            if named:
                candidates = named

            if not candidates:
                # 区画リンクが見つからない場合は、ブロック全体で1件として扱う(従来通り)
                status = "完売" if block_sold_out or not any(
                    SELECT_LINK_TEXT in w for w in block_window
                ) else "販売中"
                seats.append({
                    "seat_type": current_name,
                    "seat_order": current_order if current_order is not None else 9999,
                    "price_min": price_min,
                    "price_max": price_max,
                    "dynamic": is_dynamic,
                    "status": status,
                })
            else:
                for area_part, has_select in candidates:
                    seat_type = f"{current_name} {area_part}" if area_part else current_name
                    status = "完売" if block_sold_out or not has_select else "販売中"
                    seats.append({
                        "seat_type": seat_type,
                        "seat_order": current_order if current_order is not None else 9999,
                        "price_min": price_min,
                        "price_max": price_max,
                        "dynamic": is_dynamic,
                        "status": status,
                    })

            current_name = None
            current_order = None
        elif not range_m and not single_m and 2 <= len(line) <= 30 and not line.startswith("■") \
                and "円" not in line and "選択する" not in line and "発売" not in line \
                and "基本価格" not in line:
            # 席種名候補(短い行、価格や発売情報でないもの)
            current_name = line
            current_order = last_number
    return seats


def check_match(url: str) -> list[dict]:
    html = fetch(url)
    if not html:
        return []
    meta = extract_match_meta(html, url)
    seats = extract_seat_blocks(html)  # 各seatにseat_orderを含む
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    rows = []
    for seat in seats:
        rows.append({
            "checked_at": now,
            "raw_card": meta["raw_card"],
            "match_date": meta["match_date"],
            "match_mmdd": meta["match_mmdd"],
            "perform_id": meta["perform_id"],
            "url": meta["url"],
            **seat,
        })
    return rows


def append_csv(rows: list[dict]):
    if not rows:
        return
    file_exists = os.path.isfile(OUTPUT_CSV)
    with open(OUTPUT_CSV, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        if not file_exists:
            writer.writeheader()
        writer.writerows(rows)


def safe_sheet_name(name: str) -> str:
    """Excelのシート名で使えない文字を除去し31文字に収める"""
    cleaned = re.sub(r'[\\/*?:\[\]]', '_', str(name)).strip()
    return (cleaned or "sheet")[:31]


def build_price_display(df: pd.DataFrame) -> pd.DataFrame:
    def fmt(row):
        base = f"{int(row['price_max']):,}"
        if str(row.get("dynamic")).lower() in ("true", "1"):
            base += " [変動]"
        status = str(row.get("status", ""))
        if status == "完売":
            base += " 完売"
        elif status.startswith("要確認"):
            base += " 要確認"
        return base

    df = df.copy()
    df["price_display"] = df.apply(fmt, axis=1)
    return df


def build_pivots(df: pd.DataFrame, abbr_map: dict | None = None) -> dict[str, pd.DataFrame]:
    """試合(perform_id)ごとに 行=checked_at, 列=seat_type のピボット表を作る。
    シート名は raw_card(ページから読み取った両チームのフルネーム)を、
    クラブ略称変換表(内蔵 + スプレッドシートのB/C列)で略称化して作る。
    シートの並び順は試合開催日(match_date)の昇順、列(席種)はサイト表示の番号(seat_order)順にする。
    """
    groups = list(df.groupby("perform_id", dropna=False))

    def match_sort_key(item):
        _, group = item
        d = str(group["match_date"].iloc[0]) if "match_date" in group.columns else ""
        try:
            return pd.to_datetime(d, format="%Y/%m/%d")
        except (ValueError, TypeError):
            return pd.Timestamp.max

    groups.sort(key=match_sort_key)

    pivots = {}
    for perform_id, group in groups:
        # 同じ日に複数回取得した場合は、その日の最後の取得結果だけを使う(同日は上書き)
        group = group.copy()
        group["check_date"] = group["checked_at"].astype(str).str[:10]
        latest = group.groupby("check_date")["checked_at"].transform("max")
        group = group[group["checked_at"] == latest]
        raw_card = str(group["raw_card"].iloc[0]) if "raw_card" in group.columns else ""
        card = abbreviate_text(raw_card, abbr_map).replace("対", "-")

        mmdd = str(group["match_mmdd"].iloc[0]) if "match_mmdd" in group.columns else ""
        sheet_label = f"{card}_{mmdd}" if mmdd else card
        pivot = group.pivot_table(
            index="checked_at",
            columns="seat_type",
            values="price_display",
            aggfunc="first",
        )

        if "seat_order" in group.columns:
            order_map = group.groupby("seat_type")["seat_order"].min()
            ordered_cols = [c for c in order_map.sort_values().index.tolist() if c in pivot.columns]
            if ordered_cols:
                pivot = pivot[ordered_cols]

        pivots[safe_sheet_name(sheet_label)] = pivot
    return pivots


def export_pivot_xlsx(pivots: dict[str, pd.DataFrame]):
    if not pivots:
        return
    with pd.ExcelWriter(OUTPUT_XLSX, engine="openpyxl") as writer:
        for sheet_name, pivot in pivots.items():
            pivot.to_excel(writer, sheet_name=sheet_name)
    print(f"[INFO] {OUTPUT_XLSX} を出力しました")


def export_google_sheets(pivots: dict[str, pd.DataFrame]):
    """
    環境変数 GOOGLE_SHEET_ID と GOOGLE_CREDENTIALS_PATH が設定されている場合のみ、
    Googleスプレッドシートへ書き出す。未設定なら黙ってスキップする。
    """
    try:
        import gspread
        from gspread_dataframe import set_with_dataframe
    except ImportError:
        print("[WARN] gspread / gspread-dataframe が未インストールのためスキップします")
        return

    gc, sh = get_gspread_client()
    if gc is None or sh is None:
        print("[INFO] Google Sheets連携は未設定のためスキップします")
        return

    # 既存シート一覧を最初に1回だけ取得し、試合ごとの存在確認呼び出しを省略する
    all_ws = retry_on_transient_error(sh.worksheets)
    name_to_ws = {w.title: w for w in all_ws}

    for sheet_name, pivot in pivots.items():
        ws = name_to_ws.get(sheet_name)
        if ws is None:
            ws = retry_on_transient_error(sh.add_worksheet, title=sheet_name, rows=200, cols=50)
            name_to_ws[sheet_name] = ws
        retry_on_transient_error(ws.clear)
        retry_on_transient_error(set_with_dataframe, ws, pivot.reset_index())
        time.sleep(3)  # 書き込みの間隔を空けて1分あたりのクォータ超過を防ぐ

    print(f"[INFO] Googleスプレッドシートに書き出しました")

    # タブの並び順を試合開催日順(pivotsの順)に揃える
    try:
        all_ws = retry_on_transient_error(sh.worksheets)
        name_to_ws = {w.title: w for w in all_ws}

        # 試合ピボット以外のシート(「対象試合」「マニュアル」など)は元の相対位置のまま維持する
        base_order = [w for w in all_ws if w.title not in pivots]
        match_ws_sorted = [name_to_ws[name] for name in pivots.keys() if name in name_to_ws]

        ordered = base_order + match_ws_sorted
        retry_on_transient_error(sh.reorder_worksheets, ordered)
        print("[INFO] 試合シートのみ開催日順に並び替えました(それ以外のシートは動かしていません)")
    except Exception as e:
        print(f"[WARN] シートの並び替えに失敗しました: {e}")


def main():
    start_warning_counter()
    targets = load_target_urls()
    if not targets:
        # 取得する試合が無いときは、CSV・メインのスプレッドシートの試合別シートにも触らずに終わる
        return
    abbr_map = load_club_abbr_map()

    all_rows = []
    row_updates = []
    for row_num, url in targets:
        print(f"[INFO] checking {url}")
        rows = check_match(url)
        all_rows.extend(rows)
        if rows:
            raw_card = rows[0].get("raw_card", "")
            match_date = rows[0].get("match_date", "")
            display_card = abbreviate_text(raw_card, abbr_map).replace("対", "-")
            row_updates.append((row_num, display_card, match_date))
        time.sleep(1.5)  # サイト負荷軽減のためのウェイト

    update_target_row_info(row_updates)

    append_csv(all_rows)
    print(f"[INFO] {len(all_rows)}件を {OUTPUT_CSV} に追記しました")

    if not os.path.isfile(OUTPUT_CSV):
        return

    full_df = pd.read_csv(OUTPUT_CSV, encoding="utf-8-sig")
    if full_df.empty:
        return
    full_df = build_price_display(full_df)

    pivots = build_pivots(full_df, abbr_map)

    export_pivot_xlsx(pivots)
    export_google_sheets(pivots)


if __name__ == "__main__":
    main()
    exit_with_warning_status("monitor.py")