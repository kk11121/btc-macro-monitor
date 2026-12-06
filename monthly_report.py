"""
月次レポート（reports/YYYY-MM.md と Discord）。1日（日本時間）の朝のまとめの中で前月分を送る。

- 指標ごとの通知件数
- 当たり率（1・24・72時間後）：強気のあとに上がり、弱気のあとに下がった割合。
  中立と価格がない行は除く。強気だけ・弱気だけの当たり率も出す
- 比べる相手：その期間の1時間足のすべての開始時点 t で、t+1h・t+24h・t+72h の足の始値が
  t の足の始値より高かった割合（強気と比べる）と低かった割合（弱気と比べる）。
  同じ値はどちらにも数えない。後の足がまだない時点は数えない
- 累計：記録の最初の行からその月の終わりまでの同じ集計
- 動きの大きさ：通知後の値動き幅の平均を、その月の全時間帯の平均（1時間足の終値）で割った倍率
- 見直し候補：累計で当たり率が低い指標（件数と当たり率の条件は config.py）
"""

import logging
import os
import statistics
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, NamedTuple

import alert_log
import config
from fetchers import okx
from release_calendar import JST
from runtime import Runtime

logger = logging.getLogger(__name__)

REPORTS_DIR = Path(__file__).parent / "reports"
SCORED_KINDS = ("immediate", "daily_flow")
HIT_HORIZONS = config.PRICE_HORIZONS_HOURS
RATIO_HORIZONS = (24, 72)
SIDES = ("強気", "弱気")
INDICATOR_LABELS = {
    "vix": "VIX", "cpi": "CPI", "employment": "雇用統計", "icsa": "新規失業保険申請",
    "core_pce": "コアPCE", "fomc_statement": "FOMC声明", "fomc_minutes": "FOMC議事録",
    "fomc_outlook": "FOMC金利見通し", "spot_etf": "現物BTC ETF",
    "exchange_netflow": "取引所BTC純流入",
}
KIND_LABELS = {"immediate": "即時通知", "daily_flow": "日次フロー", "morning": "朝のまとめ",
               "monthly": "月次レポート", "error": "取得エラー", "recovery": "復旧"}


class Section(NamedTuple):
    """集計する期間（その月か累計）。"""

    start: datetime
    end: datetime
    rows: list[dict]
    stats: list[dict]
    direction: dict[int, dict]


# ── 期間 ──────────────────────────────────────────────────────────────────


def previous_month(today: str) -> str:
    first = date.fromisoformat(today).replace(day=1)
    return (first - timedelta(days=1)).strftime("%Y-%m")


def month_bounds(month: str) -> tuple[datetime, datetime]:
    """日本時間の月の始まりと終わり（UTC）。"""
    start = datetime.fromisoformat(f"{month}-01T00:00:00").replace(tzinfo=JST)
    following = (start + timedelta(days=32)).replace(day=1)
    return start.astimezone(timezone.utc), following.astimezone(timezone.utc)


def _row_time(row: dict) -> datetime | None:
    """行の時刻。読めない・時差がない行は None（集計から外し、警告を出す）。"""
    try:
        moment = datetime.fromisoformat(row["ts"])
    except (KeyError, TypeError, ValueError):
        moment = None
    if moment is None or moment.tzinfo is None:
        logger.warning("通知の記録の時刻を読めない行を飛ばします: %r", row.get("ts"))
        return None
    return moment


def rows_between(rows: list[dict], start: datetime, end: datetime) -> list[dict]:
    return [r for r in rows if (t := _row_time(r)) is not None and start <= t < end]


def rows_in_month(rows: list[dict], month: str) -> list[dict]:
    return rows_between(rows, *month_bounds(month))


def cumulative_start(rows: list[dict], month_start: datetime, month_end: datetime) -> datetime:
    """累計の始まり：記録の最初の行の時刻。月末までの記録がなければその月の始まり。"""
    moments = [m for m in (_row_time(r) for r in rows) if m is not None and m < month_end]
    return min(moments) if moments else month_start


# ── 集計 ──────────────────────────────────────────────────────────────────


def _move(row: dict, hours: int) -> float | None:
    base, later = row.get("btc_price"), row.get(f"btc_price_{hours}h")
    if not base or later is None:
        return None
    return later / base - 1


def _is_hit(row: dict, hours: int) -> bool | None:
    move = _move(row, hours)
    if move is None or row.get("verdict") not in SIDES:
        return None
    return move > 0 if row["verdict"] == "強気" else move < 0


def _hits(rows: list[dict], hours: int) -> list[bool]:
    return [h for h in (_is_hit(r, hours) for r in rows) if h is not None]


def baseline_moves(closes: dict[datetime, float], start: datetime,
                   end: datetime) -> dict[int, float | None]:
    """期間の全時間帯から、24時間後・72時間後の値動き幅（絶対値）の平均を出す。"""
    result = {}
    for hours in RATIO_HORIZONS:
        moves = [abs(closes[t + timedelta(hours=hours)] / price - 1)
                 for t, price in closes.items()
                 if start <= t < end and (t + timedelta(hours=hours)) in closes and price]
        result[hours] = statistics.fmean(moves) if moves else None
    return result


def baseline_direction(opens: dict[datetime, float], start: datetime, end: datetime,
                       horizons: tuple[int, ...] = HIT_HORIZONS) -> dict[int, dict]:
    """
    期間の1時間足のすべての開始時点で、後の足の始値が高かった割合と低かった割合。

    Returns:
        {時間: {"up": 割合か None, "down": 割合か None, "points": 数えた時点の数}}
    """
    result = {}
    for hours in horizons:
        pairs = [(price, opens[t + timedelta(hours=hours)]) for t, price in opens.items()
                 if start <= t < end and (t + timedelta(hours=hours)) in opens]
        points = len(pairs)
        up = sum(1 for before, after in pairs if after > before)
        down = sum(1 for before, after in pairs if after < before)
        result[hours] = {"up": up / points if points else None,
                         "down": down / points if points else None, "points": points}
    return result


def summarize(rows: list[dict], baseline: dict[int, float | None]) -> list[dict]:
    """指標ごとの件数・当たり率（全体・強気だけ・弱気だけ）・倍率。"""
    scored = [r for r in rows if r.get("kind") in SCORED_KINDS]
    stats = []
    for indicator in sorted({r.get("indicator") for r in scored}, key=str):
        group = [r for r in scored if r.get("indicator") == indicator]
        by_side = {side: [r for r in group if r.get("verdict") == side] for side in SIDES}
        entry = {"indicator": indicator, "count": len(group),
                 "verdicts": {v: sum(1 for r in group if r.get("verdict") == v)
                              for v in ("強気", "弱気", "中立")},
                 "hits": {"all": {h: _hits(group, h) for h in HIT_HORIZONS},
                          **{side: {h: _hits(by_side[side], h) for h in HIT_HORIZONS}
                             for side in SIDES}}}
        for hours in RATIO_HORIZONS:
            moves = [abs(m) for m in (_move(r, hours) for r in group) if m is not None]
            base = baseline.get(hours)
            entry[f"ratio_{hours}"] = (statistics.fmean(moves) / base
                                       if moves and base else None)
        stats.append(entry)
    return stats


def review_candidates(stats: list[dict]) -> list[dict]:
    """累計で、判定に使う時間の当たり率の件数が十分あり、当たり率が基準以下の指標。"""
    result = []
    for entry in stats:
        hits = entry["hits"]["all"].get(config.MONTHLY_REVIEW_HORIZON_HOURS, [])
        if len(hits) >= config.MONTHLY_MIN_SAMPLES and \
                sum(hits) / len(hits) <= config.MONTHLY_REVIEW_HIT_RATE:
            result.append(entry)
    return result


# ── 表示 ──────────────────────────────────────────────────────────────────


def _label(indicator: str | None) -> str:
    return INDICATOR_LABELS.get(indicator or "", indicator or "不明")


def _rate(values: list[bool]) -> str:
    return "―" if not values else f"{sum(values) / len(values):.0%}（{len(values)}件）"


def _ratio(value: float | None) -> str:
    return "―" if value is None else f"{value:.2f}倍"


def _share(value: float | None) -> str:
    return "―" if value is None else f"{value:.0%}"


def _review_condition() -> str:
    return (f"累計で{config.MONTHLY_REVIEW_HORIZON_HOURS}時間後の当たり率の件数が"
            f"{config.MONTHLY_MIN_SAMPLES}件以上、かつ当たり率"
            f"{config.MONTHLY_REVIEW_HIT_RATE:.0%}以下")


def _count_table(stats: list[dict], with_ratios: bool) -> list[str]:
    header = ["指標", "件数", "強気", "弱気", "中立",
              *(f"当たり率（{h}時間後）" for h in HIT_HORIZONS)]
    if with_ratios:
        header += [f"値動き幅の倍率（{h}時間）" for h in RATIO_HORIZONS]
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for e in stats:
        v = e["verdicts"]
        cells = [_label(e["indicator"]), str(e["count"]), str(v["強気"]), str(v["弱気"]),
                 str(v["中立"]), *(_rate(e["hits"]["all"][h]) for h in HIT_HORIZONS)]
        if with_ratios:
            cells += [_ratio(e[f"ratio_{h}"]) for h in RATIO_HORIZONS]
        lines.append("| " + " | ".join(cells) + " |")
    if not stats:
        lines.append("| （通知なし） | 0 | 0 | 0 | 0 |" + " ― |" * (len(header) - 5))
    return lines


def _side_table(stats: list[dict]) -> list[str]:
    header = ["指標", *(f"{side}（{h}時間後）" for side in SIDES for h in HIT_HORIZONS)]
    lines = ["強気の当たり率は「上がっていた割合」と、弱気の当たり率は「下がっていた割合」と比べる。",
             "", "| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for e in stats:
        cells = [_label(e["indicator"]),
                 *(_rate(e["hits"][side][h]) for side in SIDES for h in HIT_HORIZONS)]
        lines.append("| " + " | ".join(cells) + " |")
    if not stats:
        lines.append("| （通知なし） |" + " ― |" * (len(header) - 1))
    return lines


def _direction_table(direction: dict[int, dict]) -> list[str]:
    def row(name: str, key: str) -> str:
        cells = [f"{_share(direction[h][key])}（{direction[h]['points']}点）"
                 for h in HIT_HORIZONS]
        return f"| {name} | " + " | ".join(cells) + " |"

    return ["1時間足の開始時点ごとに、後の足の始値をその時点の足の始値と比べた割合。"
            "同じ値はどちらにも数えない。後の足がまだない時点は数えない。", "",
            "| | " + " | ".join(f"{h}時間後" for h in HIT_HORIZONS) + " |",
            "|---|" + "---|" * len(HIT_HORIZONS),
            row("上がっていた割合", "up"), row("下がっていた割合", "down")]


def _jst_day(moment: datetime) -> str:
    return moment.astimezone(JST).date().isoformat()


def _cumulative_lines(cumulative: Section) -> list[str]:
    last_day = _jst_day(cumulative.end - timedelta(seconds=1))
    return [f"## 累計（{_jst_day(cumulative.start)}〜{last_day}）", "",
            "記録の最初の通知からこの月の終わりまで（日本時間）。比べる相手も同じ期間の"
            "1時間足のすべての時点で数える。", "",
            "### 指標ごとの件数と当たり率", "", *_count_table(cumulative.stats, False), "",
            "### 強気・弱気別の当たり率", "", *_side_table(cumulative.stats), "",
            "### 比べる相手", "", *_direction_table(cumulative.direction), ""]


def _review_lines(candidates: list[dict]) -> list[str]:
    hours = config.MONTHLY_REVIEW_HORIZON_HOURS
    items = [f"- {_label(e['indicator'])}：累計の{hours}時間後の当たり率 "
             f"{_rate(e['hits']['all'][hours])}。config.py の向きを見直す候補"
             for e in candidates]
    return ["## 見直し候補（判定と逆に動くことが多い指標）", "",
            f"条件：{_review_condition()}（中立と価格がない通知は件数に入れない）。", "",
            *(items or [f"- なし（{_review_condition()}の指標はない）"]), ""]


def _tail_lines(rows: list[dict]) -> list[str]:
    kinds: dict[str, int] = {}
    for r in rows:
        kinds[r.get("kind", "other")] = kinds.get(r.get("kind", "other"), 0) + 1
    pending = sum(1 for r in rows if r.get("kind") in SCORED_KINDS
                  and r.get("btc_price_72h") is None)
    return ["## 通知の種類ごとの件数", "",
            *([f"- {KIND_LABELS.get(k, k)}：{n}件" for k, n in sorted(kinds.items())]
              or ["- なし"]),
            "", "## 集計待ち", "",
            f"- 72時間後の価格がまだない通知：{pending}件（月末近くの通知は翌月に出そろう）", ""]


def build_markdown(month: str, monthly: Section, cumulative: Section) -> str:
    year, number = month.split("-")
    return "\n".join([
        f"# 月次レポート {year}年{int(number)}月", "",
        f"対象：{month} の日本時間の1か月。当たり率と倍率は即時通知と日次フローで集計し、"
        "中立と価格がそろわない通知は除く。", "",
        "価格は通知の記録の基準の時刻（発表時刻が決まっている通知は発表時刻、それ以外は"
        "通知の時刻）を含む OKX の1分足の始値。値動き幅の倍率の分母は、その月の1時間足の"
        "終値から出した全時間帯の平均。", "",
        "## 指標ごとの件数と当たり率", "", *_count_table(monthly.stats, True), "",
        "## 強気・弱気別の当たり率", "", *_side_table(monthly.stats), "",
        "## 比べる相手（その月の1時間足のすべての時点）", "",
        *_direction_table(monthly.direction), "",
        *_cumulative_lines(cumulative),
        *_review_lines(review_candidates(cumulative.stats)),
        *_tail_lines(monthly.rows),
    ])


def _direction_text(direction: dict[int, dict], key: str) -> str:
    return "・".join(f"{h}h {_share(direction[h][key])}" for h in HIT_HORIZONS)


def build_discord(month: str, monthly: Section, cumulative: Section, link: str | None) -> str:
    year, number = month.split("-")
    hours = config.MONTHLY_REVIEW_HORIZON_HOURS
    total = {e["indicator"]: e for e in cumulative.stats}
    lines = [f"**【BTC Monitor】月次レポート {year}年{int(number)}月**"]
    if not monthly.stats:
        lines.append(" 集計対象の通知なし")
    for e in monthly.stats:
        rates = "・".join(f"{h}h {_rate(e['hits']['all'][h])}" for h in HIT_HORIZONS)
        overall = total.get(e["indicator"], {}).get("hits", {}).get("all", {}).get(hours, [])
        lines.append(f" {_label(e['indicator'])} {e['count']}件 ／ 当たり率 {rates} ／ "
                     f"累計{hours}h {_rate(overall)} ／ 倍率 {_ratio(e['ratio_24'])}")
    lines.append(f" 比べる相手（上がっていた割合）{_direction_text(monthly.direction, 'up')}"
                 f" ／ 下がっていた割合 {_direction_text(monthly.direction, 'down')}")
    candidates = review_candidates(cumulative.stats)
    if candidates:
        lines.append(" 見直し候補：" + "、".join(_label(e["indicator"]) for e in candidates))
    if link:
        lines.append(f"🔗 {link}")
    return "\n".join(lines)


def _report_link(month: str) -> str | None:
    repository = os.environ.get("GITHUB_REPOSITORY")
    if not repository:
        return None
    return f"https://github.com/{repository}/blob/main/reports/{month}.md"


# ── 実行 ──────────────────────────────────────────────────────────────────


def build_sections(
    all_rows: list[dict], month: str,
    fetch_candles: Callable[[datetime, datetime], dict],
) -> tuple[Section, Section]:
    """その月と累計の集計。1時間足は累計の始まりから月末の72時間後までまとめて取る。"""
    start, end = month_bounds(month)
    cum_start = cumulative_start(all_rows, start, end)
    candles = fetch_candles(min(cum_start, start), end + timedelta(hours=max(HIT_HORIZONS)))
    opens = {t: c["open"] for t, c in candles.items()}
    closes = {t: c["close"] for t, c in candles.items()}
    rows = rows_between(all_rows, start, end)
    monthly = Section(start, end, rows, summarize(rows, baseline_moves(closes, start, end)),
                      baseline_direction(opens, start, end))
    cum_rows = rows_between(all_rows, cum_start, end)
    cumulative = Section(cum_start, end, cum_rows, summarize(cum_rows, {}),
                         baseline_direction(opens, cum_start, end))
    return monthly, cumulative


def run(
    rt: Runtime,
    today: str,
    force: bool = False,
    fetch_candles: Callable[[datetime, datetime], dict] = okx.fetch_hourly_candles,
    reports_dir: Path = REPORTS_DIR,
) -> None:
    """前月分を送る。同じ月は2回送らない（force なら送り直す）。"""
    month = previous_month(today)
    if not force and rt.store.get("monthly", "last_month") == month:
        logger.info("月次レポート（%s）は送信済み", month)
        return
    all_rows = alert_log.read(rt.alert_log_path) if rt.alert_log_path else []
    monthly, cumulative = build_sections(all_rows, month, fetch_candles)
    markdown = build_markdown(month, monthly, cumulative)
    if not rt.dry_run:
        reports_dir.mkdir(parents=True, exist_ok=True)
        (reports_dir / f"{month}.md").write_text(markdown, encoding="utf-8")
    message = build_discord(month, monthly, cumulative, _report_link(month))
    rt.send(message, {"indicator": "monthly_report", "kind": "monthly", "actual": month})
    rt.store.set(("monthly",), {"last_month": month})
