"""
通知の記録（logs/alerts.jsonl、1通知1行）と、通知後の BTC 価格の書き足し。
発表から実績が取れるまでの時間の記録（logs/release_latency.jsonl）もここで扱う。

価格の決め方：基準の時刻（price_at）を含む OKX の1分足の始値（確定した足だけ）。
1・24・72時間後も、基準の時刻にちょうどその時間を足した分の足の始値を使う。
基準の時刻は、発表時刻が決まっている通知（CPI・雇用統計・新規失業保険申請・コアPCE・
FOMC声明・議事録）では発表時刻、それ以外は通知の時刻。取れなかった欄は空のまま残し、
次の実行で再試行する。

price_method がない行（1時間足の終値で埋めていた頃の行）は、4つの価格をすべて
1分足で取り直す。古い値と新しい値を1行に混ぜないよう、取り直しは必要な欄が
すべて取れたときだけ書き込む。
"""

import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable

import config
from fetchers import okx

logger = logging.getLogger(__name__)

PRICE_FIELDS = {0: "btc_price", **{h: f"btc_price_{h}h" for h in config.PRICE_HORIZONS_HOURS}}
PRICE_METHOD = "okx_1m_open"
MINUTE = timedelta(minutes=1)


def _as_utc(value: object) -> datetime:
    """ISO 形式の文字列か datetime を UTC にする。時差のない値は受け付けない。"""
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    if moment.tzinfo is None:
        raise ValueError("price_at has no time zone")
    return moment.astimezone(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def price_basis(candidate: object, notified: datetime) -> tuple[datetime, str]:
    """
    価格の基準の時刻と、その種類（"release" か "notified"）。
    発表時刻が読めない、通知より後、または config.PRICE_AT_MAX_LAG_DAYS より前なら、
    日付のずれとみなして通知の時刻を使う（記録と通知の流れは止めない）。
    """
    if candidate is None:
        return notified, "notified"
    try:
        released = _as_utc(candidate)
    except (TypeError, ValueError, OverflowError):
        logger.warning("発表時刻を読めないので通知の時刻を基準にします: %r", candidate)
        return notified, "notified"
    if not notified - timedelta(days=config.PRICE_AT_MAX_LAG_DAYS) <= released <= notified:
        logger.warning("発表時刻 %s と通知 %s に日付のずれがあるので通知の時刻を基準にします",
                       _iso(released), _iso(notified))
        return notified, "notified"
    return released, "release"


def new_record(record: dict, now: datetime | None = None) -> dict:
    """
    通知の記録の1行。record に "price_at"（発表時刻）があれば価格の基準に使う。
    """
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    at, basis = price_basis(record.get("price_at"), moment)
    base = {"id": uuid.uuid4().hex[:16], "ts": _iso(moment),
            "indicator": None, "kind": "other", "actual": None, "compared": None,
            "verdict": None}
    return {**base, **record, "price_at": _iso(at), "price_basis": basis,
            "price_method": PRICE_METHOD, **{field: None for field in PRICE_FIELDS.values()}}


def append(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, allow_nan=False, default=str)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def read(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            logger.warning("%s の %d 行目を読めないので飛ばします", path.name, number)
    return rows


def write(path: Path, rows: list[dict]) -> None:
    """途中で落ちても壊れないよう、一時ファイルに書いてから置き換える。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    text = "".join(json.dumps(r, ensure_ascii=False, allow_nan=False, default=str) + "\n"
                   for r in rows)
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def _migrated(row: dict) -> dict:
    """古いやり方の行を、価格の欄を空にした新しいやり方の行にする（price_at がなければ ts）。"""
    has_release = row.get("price_at") is not None
    at = _as_utc(row["price_at"] if has_release else row["ts"])
    return {**row, "price_at": _iso(at), "price_basis": "release" if has_release else "notified",
            "price_method": PRICE_METHOD, **{field: None for field in PRICE_FIELDS.values()}}


def _targets(row: dict, now: datetime) -> dict[str, datetime]:
    """空欄で、足が確定している（時刻を含む1分足が閉じた）ものだけ。"""
    at = _as_utc(row["price_at"])
    targets = {}
    for hours, field in PRICE_FIELDS.items():
        if row.get(field) is not None:
            continue
        minute = okx.floor_minute(at + timedelta(hours=hours))
        if minute + MINUTE <= now:
            targets[field] = minute
    return targets


def _plan(rows: list[dict], now: datetime) -> dict[int, tuple[dict, dict[str, datetime], bool]]:
    """埋めにいく行：{行番号: (新しいやり方の行, 欄ごとの分, 古いやり方の行か)}"""
    oldest = now - timedelta(days=config.PRICE_FILL_MAX_AGE_DAYS)
    plan = {}
    for index, row in enumerate(rows):
        try:
            if _as_utc(row["ts"]) < oldest:
                continue
            legacy = row.get("price_method") != PRICE_METHOD
            current = _migrated(row) if legacy else row
            targets = _targets(current, now)
        except (KeyError, TypeError, ValueError, OverflowError):
            logger.warning("通知の記録の %d 行目の時刻を読めないので飛ばします", index + 1)
            continue
        if targets:
            plan[index] = (current, targets, legacy)
    return plan


def _apply(rows: list[dict], plan: dict, opens: dict[datetime, float]) -> tuple[list[dict], int]:
    updated, filled, stuck = list(rows), 0, 0
    for index, (current, targets, legacy) in plan.items():
        got = {field: opens[minute] for field, minute in targets.items() if minute in opens}
        if legacy and len(got) < len(targets):
            stuck += 1
            continue  # 古い値と新しい値を混ぜない。次の実行でまとめて取り直す
        if got or legacy:
            updated[index] = {**current, **got}
            filled += len(got)
    if stuck:
        logger.warning("1分足が足りず取り直せなかった古い行が %d 行（次の実行で再試行）", stuck)
    return updated, filled


def fill_prices(
    path: Path,
    now: datetime | None = None,
    fetch_opens: Callable[[Iterable[datetime]], dict] = okx.fetch_minute_opens,
) -> int:
    """
    空欄の価格を埋め、埋めた欄の数を返す。古すぎる行は相手にしない。
    取得が途中で失敗したら、取れた分だけ書いてから例外を投げ直す（エラー通知に回す）。
    """
    moment = now or datetime.now(timezone.utc)
    rows = read(path)
    plan = _plan(rows, moment)
    if not plan:
        return 0
    minutes = sorted({m for _, targets, _ in plan.values() for m in targets.values()})
    failure = None
    try:
        opens = fetch_opens(minutes)
    except okx.PartialFetchError as exc:
        opens, failure = exc.opens, exc
    updated, filled = _apply(rows, plan, opens)
    if updated != rows:
        write(path, updated)
    if failure is not None:
        logger.warning("OKX の1分足の取得が途中で止まりました（%d 欄は埋めました）", filled)
        raise failure
    return filled


def append_latency(path: Path, entry: dict) -> None:
    append(path, entry)
