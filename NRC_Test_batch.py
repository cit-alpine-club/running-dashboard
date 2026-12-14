"""
複数メンバー・複数週のフォルダ構造に対応したOCR処理
フォルダ構造: screenshots/[メンバー名]/[週フォルダ]/画像ファイル
出力: 各メンバー・各週のフォルダにresults.csvを生成
"""

import sys
import io
import os
import pytesseract
import re
import csv
from collections import Counter
from datetime import datetime
from PIL import Image, ImageEnhance
from pathlib import Path

# Windows コンソールの文字化け対策
if sys.stdout.encoding != 'utf-8':
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

# Tesseract のパスを設定（Windowsのみ）
import platform
if platform.system() == 'Windows':
    pytesseract.pytesseract.tesseract_cmd = r'C:\Program Files\Tesseract-OCR\tesseract.exe'


def _preprocess(img, contrast: float, scale: int):
    img2 = ImageEnhance.Contrast(img).enhance(contrast)
    img2 = img2.convert('L')
    img2 = img2.resize((img2.width * scale, img2.height * scale), Image.LANCZOS)
    return img2


def _ocr_texts(img) -> list[str]:
    """複数の前処理バリアントでOCRを実行し、全テキストのリストを返す。"""
    texts = [pytesseract.image_to_string(img, lang='eng+jpn', config='--psm 6')]
    for contrast, scale in [(2.0, 2), (3.0, 2), (2.0, 3)]:
        texts.append(pytesseract.image_to_string(
            _preprocess(img, contrast, scale), lang='eng+jpn', config='--psm 6'))
    return texts


# ラン結果画面の判定に使う見出し。スプリット画面（ペース・高低差）と
# 月間集計画面（ペース・時間）には2種類しか出ないため、3種類以上を条件にする。
_RESULT_LABELS = ('ペース', '時間', 'テンポ', '高低差', '心拍')

# 距離の大きな斜体数字は縮小した方が正しく読めるため、この幅(px)でも OCR する
SMALL_WIDTHS = (300, 410)


def _ocr_small_texts(img) -> list[str]:
    """画面上半分を縮小して OCR する（距離の読み取り用）。"""
    w, h = img.size
    top = img.crop((0, 0, w, h // 2)).convert('L')
    texts = []
    for width in SMALL_WIDTHS:
        small = top.resize((width, max(1, round(top.height * width / w))), Image.LANCZOS)
        for psm in (6, 11):
            texts.append(pytesseract.image_to_string(small, lang='eng', config=f'--psm {psm}'))
    return texts


def is_run_result(texts: list[str]) -> bool:
    """NRC の「1回のランの結果画面」かどうかを判定する。

    写真・スプリット画面・ランキング・月間集計を集計に含めないためのチェック。
    """
    joined = re.sub(r'\s', '', ''.join(texts))
    if 'カロリ' in joined:
        return True
    return sum(label in joined for label in _RESULT_LABELS) >= 3


def pace_to_seconds(pace: str | None) -> int | None:
    m = re.fullmatch(r"(\d{1,2})'(\d{2})", pace or '')
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def time_to_seconds(time_str: str | None) -> int | None:
    if not re.fullmatch(r'\d{1,2}:\d{2}(:\d{2})?', time_str or ''):
        return None
    secs = 0
    for part in time_str.split(':'):
        secs = secs * 60 + int(part)
    return secs


def is_consistent(distance, pace: str | None, time_str: str | None) -> bool:
    """距離 × ペース ≒ 時間 が成り立つか。"""
    try:
        dist = float(distance)
    except (TypeError, ValueError):
        return False
    pace_sec, time_sec = pace_to_seconds(pace), time_to_seconds(time_str)
    if not dist or not pace_sec or not time_sec:
        return False
    # ペースは秒単位の表示なので、ずれは最大でも「1kmあたり約1秒」に収まる。
    # 距離は 0.01km 単位の表示なので、その分 (ペースの1%) も見込む。
    return abs(dist * pace_sec - time_sec) <= dist + pace_sec * 0.01 + 1


def _distance_candidates(texts: list[str]) -> Counter:
    found = Counter()
    for text in texts:
        # 通常: 5.07  コンマ誤読: 5,07
        for m in re.finditer(r'(?<![\d.,:])(\d{1,3})[.,](\d{1,2})(?![\d:])', text):
            found[float(f'{m.group(1)}.{m.group(2)}')] += 2
        # OCRがスペースを挟む: "5 07" → 5.07（誤検出しやすいので重みを下げる）
        for m in re.finditer(r'(?<![\d.,:])(\d{1,2}) (\d{2})(?![\d:.,])', text):
            found[float(f'{m.group(1)}.{m.group(2)}')] += 1
    found.pop(0.0, None)
    return found


def _pace_candidates(texts: list[str]) -> Counter:
    """ペース (M'SS) の候補。引用符類の誤読を吸収する。"""
    quotes = r"['\"`´‘’“”]"
    found = Counter()
    for text in texts:
        for m in re.finditer(rf'(?<!\d)(\d{{1,2}}) ?{quotes}{{1,2}} ?([0-5]\d)(?!\d|:)', text):
            found[f"{int(m.group(1))}'{m.group(2)}"] += 1
    return found


def _time_candidates(texts: list[str]) -> Counter:
    found = Counter()
    for text in texts:
        for m in re.finditer(r'(?<![\d:])(\d{1,2}:[0-5]\d(?::[0-5]\d)?)(?![\d:])', text):
            found[m.group(1)] += 1
    return found


def extract_run_values(full_texts: list[str], top_texts: list[str]) -> dict:
    """距離・ペース・時間を、互いに矛盾しない組み合わせを優先して選ぶ。

    OCR は前処理ごとに違う読み間違いをするため、全候補を集めて
    「距離 × ペース ≒ 時間」で検算し、成り立つ組のうち最も多く読めたものを採用する。
    """
    texts = top_texts + full_texts
    distances = _distance_candidates(texts)
    paces = _pace_candidates(texts)
    times = _time_candidates(texts)

    consistent = [
        (distances[d] + paces[p] + times[t], d, p, t)
        for d in distances for p in paces for t in times
        if is_consistent(d, p, t)
    ]
    if consistent:
        _, distance, pace, time_str = max(consistent)
        return {'distance': distance, 'pace': pace, 'time': time_str}

    # 検算が成り立つ組がない → 最も多く読めた値を採用（パイプラインの要確認一覧に載る）
    def best(counter: Counter):
        return counter.most_common(1)[0][0] if counter else None

    return {'distance': best(distances), 'pace': best(paces), 'time': best(times)}


def _extract_elevation(texts: list[str]) -> str | None:
    for text in texts:
        m = re.search(r'(\d+)\s*m', text, re.IGNORECASE)
        if m:
            return m.group(1) + ' m'
    return None


# 今回の実行で集計に含めなかった画像 (パス, 理由)
skipped_images: list[tuple[Path, str]] = []


def find_suspicious_rows(rows: list[dict]) -> list[dict]:
    """距離・ペース・時間が欠けている、または計算が合わない記録を返す。

    全項目が '--' の行は「集計対象外」の印なので除く。
    """
    columns = ['距離(km)', '平均ペース', '時間']
    return [
        row for row in rows
        if any(row.get(c, '--') != '--' for c in columns + ['高低差'])
        and not is_consistent(*(row.get(c) for c in columns))
    ]


def report_review_items(all_rows: list[dict]) -> None:
    """人の確認が必要なものをログと GitHub Actions の Summary に出力する。"""
    lines = ['', '### 要確認の記録（距離・ペース・時間が合わない）']
    suspicious = find_suspicious_rows(all_rows)
    lines += [
        f"- ⚠️ {r['投稿者']} {r['日付']}: {r['距離(km)']} km / {r['平均ペース']} / {r['時間']} ({r['ファイル名']})"
        for r in suspicious
    ] or ['- なし']
    lines += ['', '### 集計に含めなかった画像']
    lines += [
        f'- {path.parent.parent.name}/{path.parent.name}/{path.name}: {reason}'
        for path, reason in skipped_images
    ] or ['- なし']

    print('\n'.join(lines))
    summary_file = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary_file:
        with open(summary_file, 'a', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')


def extract_data_from_image(image_path: str) -> dict:
    try:
        img = Image.open(image_path)
        file_path = Path(image_path)

        week_folder_name = file_path.parent.name
        date_match = re.match(r'(\d{4}-\d{2}-\d{2})', week_folder_name)
        date_str = date_match.group(1) if date_match else \
            datetime.fromtimestamp(file_path.stat().st_mtime).strftime('%Y-%m-%d')

        texts = _ocr_texts(img)
        if not is_run_result(texts):
            return {
                'date': date_str, 'filename': file_path.name, 'is_run': False,
                'distance': None, 'pace': None, 'time': None, 'elevation': None,
            }

        w, h = img.size
        top_texts = _ocr_small_texts(img) + _ocr_texts(img.crop((0, 0, w, h // 2)))
        values = extract_run_values(texts, top_texts)
        elevation = _extract_elevation(texts)

        return {
            'date': date_str,
            'filename': file_path.name,
            'is_run': True,
            'distance': values['distance'],
            'pace': values['pace'],
            'time': values['time'],
            'elevation': elevation,
        }

    except Exception as e:
        print(f"  エラー ({Path(image_path).name}): {e}")
        return {
            'date': '',
            'filename': Path(image_path).name,
            'distance': None,
            'pace': None,
            'time': None,
            'elevation': None,
        }


def process_week_folder(week_folder: Path) -> list:
    """
    週ごとのフォルダ内の画像を処理

    Args:
        week_folder: 週フォルダのパス

    Returns:
        処理結果のリスト
    """
    # PNG と JPG ファイルを全て取得
    image_files = sorted(list(week_folder.glob('*.png')) + list(week_folder.glob('*.jpg')))

    if not image_files:
        return []

    # 既存の results.csv から処理済みファイル名を読み込み（再OCRをスキップ）
    output_csv = week_folder / 'results.csv'
    processed_names = set()
    existing_rows = []
    if output_csv.exists():
        with open(output_csv, 'r', newline='', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            for row in reader:
                fname = row.get('ファイル名', '')
                processed_names.add(fname)
                existing_rows.append({
                    'date': row.get('日付', ''),
                    'filename': fname,
                    'distance': None if row.get('距離(km)') == '--' else row.get('距離(km)'),
                    'pace': None if row.get('平均ペース') == '--' else row.get('平均ペース'),
                    'time': None if row.get('時間') == '--' else row.get('時間'),
                    'elevation': None if row.get('高低差') == '--' else row.get('高低差'),
                })

    results = list(existing_rows)
    for image_path in image_files:
        if image_path.name in processed_names:
            continue  # 既処理済み → OCRスキップ
        data = extract_data_from_image(str(image_path))
        if data['distance'] is None and data['pace'] is None and data['time'] is None:
            reason = 'ランの結果画面でない' if data.get('is_run') is False else '数値を読み取れない'
            print(f"  スキップ ({reason}): {image_path.name}")
            skipped_images.append((image_path, reason))
            continue
        results.append(data)

    return results


def process_member_folder(member_folder: Path) -> None:
    """
    メンバーフォルダ内の週フォルダを処理
    
    Args:
        member_folder: メンバーフォルダのパス
    """
    member_name = member_folder.name
    print(f"\n【{member_name}】")
    
    # 週フォルダを取得（サブフォルダのみ）
    week_folders = sorted([f for f in member_folder.iterdir() if f.is_dir()])
    
    if not week_folders:
        # サブフォルダがない場合、このフォルダ直下の画像を処理
        results = process_week_folder(member_folder)
        if results:
            output_csv = member_folder / 'results.csv'
            _write_csv(output_csv, results)
            print(f"  ✓ CSV出力: {output_csv}")
        else:
            print("  スクショが見つかりません")
        return
    
    for week_folder in week_folders:
        results = process_week_folder(week_folder)
        
        if results:
            output_csv = week_folder / 'results.csv'
            _write_csv(output_csv, results)
            print(f"  ✓ {week_folder.name}: {len(results)}ファイル処理完了")
        else:
            print(f"  - {week_folder.name}: スクショなし")

    # メンバー単位の集計CSVを生成
    aggregate_member_csv(member_folder)


def _write_csv(csv_path: Path, results: list) -> None:
    """
    結果をCSVに書き込み
    
    Args:
        csv_path: 出力CSVのパス
        results: 処理結果のリスト
    """
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    
    with open(csv_path, 'w', newline='', encoding='utf-8-sig') as f:
        writer = csv.DictWriter(f, fieldnames=['日付', '距離(km)', '平均ペース', '時間', '高低差', 'ファイル名'])
        writer.writeheader()
        
        for data in results:
            writer.writerow({
                '日付': data['date'],
                '距離(km)': data['distance'] if data['distance'] else '--',
                '平均ペース': data['pace'] if data['pace'] else '--',
                '時間': data['time'] if data['time'] else '--',
                '高低差': data['elevation'] if data['elevation'] else '--',
                'ファイル名': data['filename']
            })


def aggregate_member_csv(member_folder: Path) -> None:
    """
    各メンバーの週別CSVをまとめて、メンバー別集計CSVを生成する。
    """
    summary_rows = []
    seen_filenames: set[str] = set()
    for week_folder in sorted([f for f in member_folder.iterdir() if f.is_dir()]):
        csv_path = week_folder / 'results.csv'
        if not csv_path.exists():
            continue
        with open(csv_path, 'r', newline='', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            for row in reader:
                fname = row.get('ファイル名', '')
                if fname and fname in seen_filenames:
                    continue
                seen_filenames.add(fname)
                summary_rows.append(row)

    if not summary_rows:
        return

    summary_path = member_folder / 'results_summary.csv'
    with open(summary_path, 'w', newline='', encoding='utf-8-sig') as f:
        writer = csv.DictWriter(f, fieldnames=['日付', '距離(km)', '平均ペース', '時間', '高低差', 'ファイル名'])
        writer.writeheader()
        writer.writerows(summary_rows)

    print(f"  ✓ メンバー集計CSV出力: {summary_path}")


def process_all_screenshots(screenshots_dir: str) -> None:
    """
    スクリーンショットフォルダ内のすべてのメンバーを処理
    
    Args:
        screenshots_dir: スクリーンショット親フォルダのパス
    """
    root_dir = Path(screenshots_dir)
    
    # メンバーフォルダを取得
    member_folders = sorted([f for f in root_dir.iterdir() if f.is_dir()])
    
    if not member_folders:
        print("メンバーフォルダが見つかりません")
        return
    
    print(f"処理開始: {len(member_folders)}メンバー\n")
    
    all_rows = []
    for member_folder in member_folders:
        process_member_folder(member_folder)
        summary_path = member_folder / 'results_summary.csv'
        if not summary_path.exists():
            summary_path = member_folder / 'results.csv'
        if summary_path.exists():
            with open(summary_path, 'r', newline='', encoding='utf-8-sig') as f:
                reader = csv.DictReader(f)
                for row in reader:
                    row['投稿者'] = member_folder.name
                    all_rows.append(row)
    
    overall_csv = root_dir / 'results_all_members.csv'
    if all_rows:
        with open(overall_csv, 'w', newline='', encoding='utf-8-sig') as f:
            fieldnames = ['投稿者', '日付', '距離(km)', '平均ペース', '時間', '高低差', 'ファイル名']
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(all_rows)
        print(f"\n✓ 全体集計CSV出力: {overall_csv}")

    report_review_items(all_rows)
    
    print("\n✓ 全メンバーの処理完了")


if __name__ == '__main__':
    # スクリーンショットのディレクトリを指定
    import sys
    if len(sys.argv) > 1:
        screenshot_dir = sys.argv[1]
    else:
        screenshot_dir = './screenshots'
    process_all_screenshots(screenshot_dir)
