"""月次レポートの集計と送信。"""

from datetime import datetime, timedelta, timezone

import pytest

import alert_log
import config
import monthly_report


def _row(ts, indicator, verdict, price=100.0, p1=None, p24=None, p72=None, kind="immediate"):
    return {"id": ts, "ts": ts, "indicator": indicator, "kind": kind, "verdict": verdict,
            "btc_price": price, "btc_price_1h": p1, "btc_price_24h": p24,
            "btc_price_72h": p72}


def test_previous_month_and_jst_bounds():
    assert monthly_report.previous_month("2026-12-01") == "2026-11"
    assert monthly_report.previous_month("2027-01-01") == "2026-12"
    start, end = monthly_report.month_bounds("2026-11")
    assert start == datetime(2026, 10, 31, 15, tzinfo=timezone.utc)  # 日本時間 11/1 0:00
    assert end == datetime(2026, 11, 30, 15, tzinfo=timezone.utc)


def test_rows_in_month_uses_japan_time():
    rows = [_row("2026-10-31T16:00:00+00:00", "cpi", "強気"),  # 日本時間 11/1 1:00
            _row("2026-10-31T14:00:00+00:00", "cpi", "強気")]  # 日本時間 10/31
    assert len(monthly_report.rows_in_month(rows, "2026-11")) == 1


def test_hit_rate_excludes_neutral_and_missing_prices():
    rows = [
        _row("a", "cpi", "強気", p1=101.0, p24=110.0, p72=90.0),  # 1h・24h 当たり、72h 外れ
        _row("b", "cpi", "弱気", p1=100.0, p24=95.0, p72=99.0),   # 1h は同じ値で外れ
        _row("c", "cpi", "中立", p24=150.0, p72=150.0),            # 除く
        _row("d", "cpi", "強気"),                                    # 価格なしは除く
        _row("e", "spot_etf", "弱気", p24=101.0, kind="daily_flow"),
        _row("f", "morning_summary", None, kind="morning"),         # 集計しない種類
    ]
    stats = {s["indicator"]: s for s in monthly_report.summarize(rows, {24: 0.02, 72: 0.04})}
    assert set(stats) == {"cpi", "spot_etf"}
    cpi = stats["cpi"]
    assert cpi["count"] == 4
    assert cpi["verdicts"] == {"強気": 2, "弱気": 1, "中立": 1}
    assert cpi["hits"]["all"] == {1: [True, False], 24: [True, True], 72: [False, True]}
    assert cpi["hits"]["強気"] == {1: [True], 24: [True], 72: [False]}
    assert cpi["hits"]["弱気"] == {1: [False], 24: [True], 72: [True]}
    # 値動き幅の平均（10%, 5%, 50%）/ 全体平均 2%
    assert round(cpi["ratio_24"], 2) == round((0.10 + 0.05 + 0.50) / 3 / 0.02, 2)
    assert stats["spot_etf"]["hits"]["all"][24] == [False]


def _entry(indicator, hits_24):
    return {"indicator": indicator,
            "hits": {"all": {1: [], 24: hits_24, 72: []}, "強気": {}, "弱気": {}}}


def test_review_candidates_need_20_samples_and_at_most_30_percent():
    assert config.MONTHLY_MIN_SAMPLES == 20 and config.MONTHLY_REVIEW_HIT_RATE == 0.30
    assert config.MONTHLY_REVIEW_HORIZON_HOURS == 24
    exactly_30 = [True] * 6 + [False] * 14          # 20件で30%ちょうど → 候補
    above_30 = [True] * 7 + [False] * 13            # 35% → 候補でない
    too_few = [False] * 19                           # 19件 → 候補でない
    stats = [_entry("vix", exactly_30), _entry("cpi", above_30), _entry("icsa", too_few)]
    assert [e["indicator"] for e in monthly_report.review_candidates(stats)] == ["vix"]


def test_review_horizon_comes_from_config(monkeypatch):
    monkeypatch.setattr(config, "MONTHLY_REVIEW_HORIZON_HOURS", 72)
    entry = {"indicator": "vix",
             "hits": {"all": {1: [], 24: [True] * 20, 72: [False] * 20}, "強気": {}, "弱気": {}}}
    assert monthly_report.review_candidates([entry]) == [entry]


def test_baseline_moves_over_the_period():
    start, end = monthly_report.month_bounds("2026-11")
    closes = {start + timedelta(hours=h): 100.0 + (h % 2) for h in range(24 * 40)}
    baseline = monthly_report.baseline_moves(closes, start, end)
    assert baseline[24] == 0.0  # 24時間ごとに同じ値に戻る
    assert baseline[72] == 0.0


def test_baseline_direction_counts_up_down_and_ties_as_not_up():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    end = start + timedelta(hours=4)
    # 始値：100, 101, 101, 99, 100, 102（5本目以降は期間の外だが、後の足として使う）
    opens = {start + timedelta(hours=h): v for h, v in enumerate([100, 101, 101, 99, 100, 102])}
    result = monthly_report.baseline_direction(opens, start, end, horizons=(1, 2))
    # 1時間後：101>100 上、101=101 同じ、99<101 下、100>99 上 → 上 2/4、下 1/4
    assert result[1] == {"up": 0.5, "down": 0.25, "points": 4}
    # 2時間後：101>100 上、99<101 下、100<101 下、102>99 上
    assert result[2] == {"up": 0.5, "down": 0.5, "points": 4}


def test_baseline_direction_skips_points_without_a_later_candle():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    opens = {start + timedelta(hours=h): 100.0 + h for h in range(30)}
    result = monthly_report.baseline_direction(opens, start, start + timedelta(hours=30),
                                               horizons=(24, 72))
    assert result[24] == {"up": 1.0, "down": 0.0, "points": 6}
    assert result[72] == {"up": None, "down": None, "points": 0}


def _candles(start, end):
    """始値が毎時 1 ずつ上がり、終値も同じ偽の OKX の1時間足。"""
    candles, t = {}, start.replace(minute=0, second=0, microsecond=0)
    while t <= end:
        value = 100.0 + (t - datetime(2026, 11, 1, tzinfo=timezone.utc)).total_seconds() / 3600
        candles[t] = {"open": value, "close": value}
        t += timedelta(hours=1)
    return candles


def _cpi_rows():
    return [
        _row("2026-10-20T13:31:00+00:00", "cpi", "強気", p1=101.0, p24=99.0, p72=99.0),
        _row("2026-11-10T13:31:00+00:00", "cpi", "弱気", p1=99.0, p24=95.0, p72=97.0),
    ]


@pytest.fixture
def monthly_rt(make_runtime, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "kk11121/btc-macro-monitor")
    rt = make_runtime({})
    rt.alert_log_path = tmp_path / "alerts.jsonl"
    return rt


def test_run_writes_report_sends_summary_and_marks_month(monthly_rt, sender, tmp_path):
    rt = monthly_rt
    alert_log.write(rt.alert_log_path, _cpi_rows())
    reports = tmp_path / "reports"
    requested = []

    def fetch(start, end):
        requested.append((start, end))
        return _candles(start, end)

    monthly_report.run(rt, "2026-12-01", fetch_candles=fetch, reports_dir=reports)
    text = (reports / "2026-11.md").read_text(encoding="utf-8")
    assert "# 月次レポート 2026年11月" in text
    assert "| CPI | 1 | 0 | 1 | 0 | 100%（1件） | 100%（1件） | 100%（1件） |" in text
    assert "## 強気・弱気別の当たり率" in text
    assert "| CPI | ― | ― | ― | 100%（1件） | 100%（1件） | 100%（1件） |" in text
    assert "| 上がっていた割合 | 100%（" in text and "| 下がっていた割合 | 0%（" in text
    assert "## 累計（2026-10-20〜2026-11-30）" in text
    assert "| CPI | 2 | 1 | 1 | 0 | 100%（2件） | 50%（2件） | 50%（2件） |" in text
    # 累計の期間は記録の最初の行からその月の終わり（＋72時間後の足）まで
    assert requested == [(datetime(2026, 10, 20, 13, 31, tzinfo=timezone.utc),
                          datetime(2026, 11, 30, 15, tzinfo=timezone.utc)
                          + timedelta(hours=72))]
    message = next(m for m in sender.messages if "月次レポート" in m)
    assert "CPI 1件" in message
    assert "当たり率 1h 100%（1件）・24h 100%（1件）・72h 100%（1件）" in message
    assert "累計24h 50%（2件）" in message
    assert "比べる相手（上がっていた割合）1h 100%・24h 100%・72h 100%" in message
    assert "https://github.com/kk11121/btc-macro-monitor/blob/main/reports/2026-11.md" in message
    assert rt.store.get("monthly", "last_month") == "2026-11"
    monthly_report.run(rt, "2026-12-01", fetch_candles=fetch, reports_dir=reports)
    assert sum("月次レポート" in m for m in sender.messages) == 1  # 同じ月は2回送らない


def test_review_candidate_is_judged_on_cumulative_rows(monthly_rt, sender, tmp_path):
    rt = monthly_rt
    october = [_row(f"2026-10-{d:02d}T13:31:00+00:00", "vix", "弱気", p24=110.0)
               for d in range(1, 21)]                                    # 10月に20回外れ
    november = [_row("2026-11-05T13:31:00+00:00", "vix", "弱気", p24=90.0)]  # 11月は当たり
    alert_log.write(rt.alert_log_path, october + november)
    monthly_report.run(rt, "2026-12-01", fetch_candles=_candles, reports_dir=tmp_path)
    text = (tmp_path / "2026-11.md").read_text(encoding="utf-8")
    assert "- VIX：累計の24時間後の当たり率 5%（21件）" in text
    assert "見直し候補：VIX" in sender.messages[0]


def test_report_explains_review_condition_when_none(monthly_rt, tmp_path):
    alert_log.write(monthly_rt.alert_log_path, _cpi_rows())
    monthly_report.run(monthly_rt, "2026-12-01", fetch_candles=_candles, reports_dir=tmp_path)
    text = (tmp_path / "2026-11.md").read_text(encoding="utf-8")
    assert "- なし（累計で24時間後の当たり率の件数が20件以上、かつ当たり率30%以下の指標はない）" in text


def test_run_force_resends(make_runtime, sender, tmp_path):
    rt = make_runtime({"monthly": {"last_month": "2026-11"}})
    rt.alert_log_path = tmp_path / "alerts.jsonl"
    monthly_report.run(rt, "2026-12-01", force=True, fetch_candles=lambda s, e: {},
                       reports_dir=tmp_path)
    assert any("月次レポート 2026年11月" in m for m in sender.messages)
    assert "集計対象の通知なし" in sender.messages[0]


def test_dry_run_writes_nothing(make_runtime, sender, tmp_path, capsys):
    rt = make_runtime({}, dry_run=True)
    rt.alert_log_path = tmp_path / "alerts.jsonl"
    alert_log.write(rt.alert_log_path, _cpi_rows())
    reports = tmp_path / "reports"
    monthly_report.run(rt, "2026-12-01", fetch_candles=_candles, reports_dir=reports)
    assert not reports.exists()
    assert "月次レポート 2026年11月" in capsys.readouterr().out


def test_unreadable_timestamps_are_skipped_with_a_warning(caplog):
    start, end = monthly_report.month_bounds("2026-11")
    rows = [_row("2026-11-10T13:31:00+00:00", "cpi", "弱気"),
            _row("broken", "cpi", "弱気"), _row("2026-11-10T13:31:00", "cpi", "弱気")]
    assert len(monthly_report.rows_between(rows, start, end)) == 1
    assert monthly_report.cumulative_start(rows, start, end) == datetime(
        2026, 11, 10, 13, 31, tzinfo=timezone.utc)
    assert "読めない" in caplog.text
