"""
OKX の BTC 足（検証用の価格）。確定した足（confirm が 1）だけを使う。

- 1分足の始値：通知の記録の価格（基準の時刻を含む1分足の始値）
- 1時間足の始値と終値：月次レポートの比べる相手（始値）と値動き幅の平均（終値）
"""

import logging
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

import requests

from fetchers.validation import finite_float

logger = logging.getLogger(__name__)

HISTORY_URL = "https://www.okx.com/api/v5/market/history-candles"
INSTRUMENT = "BTC-USDT"
PAGE_LIMIT = 100       # OKX の1回の上限
EXTRA_PAGES = 2        # 期間から決めたページ数への余裕（足の抜けや端の分）
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
# history-candles の上限は2秒に20回。1回ごとにこの秒数を空けて超えないようにする
MINUTE_REQUEST_INTERVAL = 0.12
CANDLE_ERRORS = (RuntimeError, ValueError, TypeError, IndexError)  # 取得と足の読み取りの失敗


class PartialFetchError(RuntimeError):
    """途中で取得に失敗した。それまでに取れた分を opens に持つ。"""

    def __init__(self, message: str, opens: dict[datetime, float]) -> None:
        super().__init__(message)
        self.opens = opens


def floor_hour(moment: datetime) -> datetime:
    return moment.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def floor_minute(moment: datetime) -> datetime:
    return moment.astimezone(timezone.utc).replace(second=0, microsecond=0)


def _opened(candle: list) -> datetime:
    return datetime.fromtimestamp(int(candle[0]) / 1000, timezone.utc)


def _is_confirmed(candle: list) -> bool:
    return str(candle[8]) == "1"


def _page(after_ms: int, bar: str = "1H", limit: int = PAGE_LIMIT) -> list[list]:
    """after より古い足を新しい順に最大 limit 本。"""
    try:
        resp = requests.get(
            HISTORY_URL,
            params={"instId": INSTRUMENT, "bar": bar, "after": str(after_ms), "limit": limit},
            timeout=30,
        )
    except requests.RequestException as exc:
        raise RuntimeError(f"OKX request failed: {type(exc).__name__}") from None
    if not resp.ok:
        raise RuntimeError(f"OKX HTTP {resp.status_code}")
    body = resp.json()
    if body.get("code") != "0":
        raise RuntimeError(f"OKX error code {body.get('code')}")
    return body.get("data") or []


def _pages_for(first: datetime, last: datetime) -> int:
    hours = int((last - first) / HOUR) + 1
    return math.ceil(hours / PAGE_LIMIT) + EXTRA_PAGES


def fetch_hourly_candles(
    start: datetime, end: datetime, sleep: Callable[[float], None] = time.sleep,
) -> dict[datetime, dict[str, float]]:
    """
    start から end までに始まった1時間足の始値と終値を、足の開始時刻（UTC）ごとに返す。
    ページ数は期間から決めるので、累計の期間が長くなっても途中で切れない。

    Returns:
        {開始時刻: {"open": float, "close": float}}
    """
    first, last = floor_hour(start), floor_hour(end)
    first_ms = int(first.timestamp() * 1000)
    candles: dict[datetime, dict[str, float]] = {}
    after_ms = int((last + HOUR).timestamp() * 1000)
    for index in range(_pages_for(first, last)):
        if index:
            sleep(MINUTE_REQUEST_INTERVAL)
        page = _page(after_ms)
        if not page:
            break
        for candle in page:
            opened = _opened(candle)
            if first <= opened <= last and _is_confirmed(candle):
                candles[opened] = {"open": finite_float(candle[1]),
                                   "close": finite_float(candle[4])}
        oldest_ms = min(int(candle[0]) for candle in page)
        if oldest_ms <= first_ms:
            break
        after_ms = oldest_ms
    else:
        logger.warning("OKX の1時間足を %s まで取り切れませんでした", first.isoformat())
    return candles


def fetch_hourly_closes(start: datetime, end: datetime) -> dict[datetime, float]:
    """start から end までに始まった1時間足の終値（確定した足だけ）。"""
    return {t: c["close"] for t, c in fetch_hourly_candles(start, end).items()}


def _minute_open(minute: datetime) -> float | None:
    """その分の1分足の始値。足がない・まだ確定していないなら None。"""
    after_ms = int((minute + MINUTE).timestamp() * 1000)
    for candle in _page(after_ms, bar="1m", limit=1):
        if _opened(candle) == minute and _is_confirmed(candle):
            return finite_float(candle[1])
    return None


def fetch_minute_opens(
    moments: Iterable[datetime],
    sleep: Callable[[float], None] = time.sleep,
) -> dict[datetime, float]:
    """
    各時刻を含む1分足の始値を、分の開始時刻（UTC）ごとに返す。分ごとに1回呼ぶ。
    途中で失敗したら、それまでに取れた分を PartialFetchError に持たせて投げる。
    """
    minutes = sorted({floor_minute(m) for m in moments})
    opens: dict[datetime, float] = {}
    for index, minute in enumerate(minutes):
        if index:
            sleep(MINUTE_REQUEST_INTERVAL)
        try:
            value = _minute_open(minute)
        except CANDLE_ERRORS as exc:
            raise PartialFetchError(f"{type(exc).__name__}: {exc}", opens) from None
        if value is not None:
            opens[minute] = value
    return opens
