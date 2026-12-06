"""通知の記録（logs/alerts.jsonl）と、通知後の BTC 価格の書き足し。"""

import json
from datetime import datetime, timedelta, timezone

import pytest

import alert_log
from fetchers import okx
from runtime import Runtime
from state_store import StateStore

T0 = datetime(2026, 11, 13, 10, 23, tzinfo=timezone.utc)


def _runtime(tmp_path, sender, dry_run=False):
    store = StateStore(tmp_path / "state.json", dry_run=dry_run)
    store.load()
    return Runtime(store, tmp_path / "h.json", sender=sender, dry_run=dry_run,
                   log_dir=tmp_path / "logs")


def test_send_appends_one_line_with_empty_prices(tmp_path, sender):
    rt = _runtime(tmp_path, sender)
    rt.send("本文", {"indicator": "vix", "kind": "immediate", "actual": 23.0,
                   "compared": {"previous": 20.0}, "verdict": "弱気"})
    rows = alert_log.read(rt.alert_log_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["indicator"] == "vix" and row["kind"] == "immediate" and row["verdict"] == "弱気"
    assert len(row["id"]) == 16
    for field in ("btc_price", "btc_price_1h", "btc_price_24h", "btc_price_72h"):
        assert row[field] is None


def test_failed_send_is_not_recorded(tmp_path, sender):
    rt = _runtime(tmp_path, sender)
    sender.fail_on = ["本文"]
    try:
        rt.send("本文", {"indicator": "vix"})
    except Exception:
        pass
    assert alert_log.read(rt.alert_log_path) == []


def test_dry_run_records_nothing(tmp_path, sender):
    rt = _runtime(tmp_path, sender, dry_run=True)
    rt.send("本文", {"indicator": "vix"})
    assert not (tmp_path / "logs" / "alerts.jsonl").exists()


def test_error_and_recovery_notices_are_recorded(tmp_path, sender):
    rt = _runtime(tmp_path, sender)

    def fail():
        raise RuntimeError("down")

    rt.guard("dxy", "DXY", fail)
    rt.guard("dxy", "DXY", lambda: None)
    kinds = [(r["indicator"], r["kind"]) for r in alert_log.read(rt.alert_log_path)]
    assert kinds == [("dxy", "error"), ("dxy", "recovery")]


def _row(ts, **fields):
    base = alert_log.new_record({"indicator": "cpi", "kind": "immediate"}, ts)
    return {**base, **fields}


MIDNIGHT = datetime(2026, 11, 13, tzinfo=timezone.utc)
MINUTE = timedelta(minutes=1)


def _value(moment):
    """偽の OKX の1分足の始値：11/13 0:00 からの分数。"""
    return float((moment - MIDNIGHT) // MINUTE)


def _opens(calls=None, missing=()):
    def fetch(moments):
        moments = list(moments)
        if calls is not None:
            calls.append(moments)
        return {m: _value(m) for m in moments if m not in missing}
    return fetch


# ── 価格の基準の時刻 ───────────────────────────────────────────────────────────


def test_new_record_without_release_time_uses_notification_time():
    row = alert_log.new_record({"indicator": "vix"}, T0)
    assert row["price_at"] == T0.isoformat(timespec="seconds")
    assert row["price_basis"] == "notified"
    assert row["price_method"] == "okx_1m_open"
    for field in ("btc_price", "btc_price_1h", "btc_price_24h", "btc_price_72h"):
        assert row[field] is None


def test_new_record_uses_release_time_shortly_before_notification():
    released = datetime(2026, 11, 19, 13, 30, tzinfo=timezone.utc)
    row = alert_log.new_record({"indicator": "icsa", "price_at": released.isoformat()},
                               released + timedelta(minutes=2, seconds=3))
    assert row["price_at"] == "2026-11-19T13:30:00+00:00"
    assert row["price_basis"] == "release"


@pytest.mark.parametrize("offset", [timedelta(minutes=5), -timedelta(days=8)])
def test_new_record_falls_back_when_release_time_is_after_or_too_old(offset, caplog):
    row = alert_log.new_record({"price_at": (T0 + offset).isoformat()}, T0)
    assert row["price_at"] == T0.isoformat(timespec="seconds")
    assert row["price_basis"] == "notified"
    assert "日付のずれ" in caplog.text


@pytest.mark.parametrize("broken", ["not-a-date", 12345, "2026-11-13T10:00:00"])
def test_new_record_falls_back_when_release_time_is_unreadable(broken):
    row = alert_log.new_record({"price_at": broken}, T0)
    assert row["price_basis"] == "notified"
    assert row["price_at"] == T0.isoformat(timespec="seconds")


def test_send_still_records_when_release_time_is_unreadable(tmp_path, sender):
    rt = _runtime(tmp_path, sender)
    rt.send("本文", {"indicator": "cpi", "price_at": object()})
    assert sender.messages == ["本文"]
    assert alert_log.read(rt.alert_log_path)[0]["price_basis"] == "notified"


# ── 1分足で埋める ──────────────────────────────────────────────────────────────


def test_fill_prices_uses_open_of_minute_containing_release_time(tmp_path):
    released = datetime(2026, 11, 13, 13, 30, tzinfo=timezone.utc)
    path = tmp_path / "alerts.jsonl"
    alert_log.write(path, [_row(released + timedelta(seconds=125),
                                price_at=released.isoformat(), price_basis="release")])
    calls = []
    filled = alert_log.fill_prices(path, released + timedelta(hours=3), _opens(calls))
    row = alert_log.read(path)[0]
    assert filled == 2  # 発表時点と1時間後だけ確定している
    assert row["btc_price"] == _value(released)                    # 13:30 の足の始値
    assert row["btc_price_1h"] == _value(released + timedelta(hours=1))
    assert row["btc_price_24h"] is None and row["btc_price_72h"] is None
    assert calls == [[released, released + timedelta(hours=1)]]


def test_fill_prices_waits_until_the_minute_is_closed(tmp_path):
    path = tmp_path / "alerts.jsonl"
    alert_log.write(path, [_row(T0 + timedelta(seconds=30))])
    assert alert_log.fill_prices(path, T0 + timedelta(seconds=59), _opens()) == 0
    assert alert_log.fill_prices(path, T0 + MINUTE, _opens()) == 1
    assert alert_log.read(path)[0]["btc_price"] == _value(T0)


def test_fill_prices_retries_missing_and_fills_later_horizons(tmp_path):
    path = tmp_path / "alerts.jsonl"
    alert_log.write(path, [_row(T0)])
    assert alert_log.fill_prices(path, T0 + timedelta(hours=3), lambda m: {}) == 0
    assert alert_log.read(path)[0]["btc_price"] is None  # 空欄のまま残す
    filled = alert_log.fill_prices(path, T0 + timedelta(hours=80), _opens())
    row = alert_log.read(path)[0]
    assert filled == 4
    assert row["btc_price_72h"] == _value(T0 + timedelta(hours=72))


def _legacy(ts, **prices):
    """price_method がない（1時間足の終値で埋めた）古い行。"""
    return {"id": "old", "ts": ts.isoformat(timespec="seconds"), "indicator": "vix",
            "kind": "immediate", "actual": 1.0, "compared": None, "verdict": "弱気",
            "btc_price": 1.0, "btc_price_1h": 2.0, "btc_price_24h": 3.0, "btc_price_72h": 4.0,
            **prices}


def test_fill_prices_refetches_every_price_of_legacy_rows(tmp_path):
    ts = T0 + timedelta(seconds=39)
    path = tmp_path / "alerts.jsonl"
    alert_log.write(path, [_legacy(ts)])
    filled = alert_log.fill_prices(path, T0 + timedelta(hours=100), _opens())
    row = alert_log.read(path)[0]
    assert filled == 4
    assert row["price_at"] == ts.isoformat(timespec="seconds")
    assert row["price_basis"] == "notified" and row["price_method"] == "okx_1m_open"
    assert row["btc_price"] == _value(T0)
    assert row["btc_price_1h"] == _value(T0 + timedelta(hours=1))
    assert row["btc_price_24h"] == _value(T0 + timedelta(hours=24))
    assert row["btc_price_72h"] == _value(T0 + timedelta(hours=72))
    assert row["actual"] == 1.0 and row["verdict"] == "弱気"  # ほかの欄はそのまま


def test_legacy_row_is_left_as_is_until_every_due_price_is_fetched(tmp_path):
    path = tmp_path / "alerts.jsonl"
    alert_log.write(path, [_legacy(T0)])
    missing = {T0 + timedelta(hours=24)}
    assert alert_log.fill_prices(path, T0 + timedelta(hours=100), _opens(missing=missing)) == 0
    assert alert_log.read(path) == [_legacy(T0)]  # 古い値と新しい値を混ぜない


def test_legacy_row_not_yet_due_keeps_new_prices_on_the_next_run(tmp_path):
    path = tmp_path / "alerts.jsonl"
    alert_log.write(path, [_legacy(T0)])
    assert alert_log.fill_prices(path, T0 + timedelta(hours=30), _opens()) == 3
    row = alert_log.read(path)[0]
    assert row["btc_price_72h"] is None and row["btc_price_24h"] == _value(T0 + timedelta(hours=24))
    calls = []
    assert alert_log.fill_prices(path, T0 + timedelta(hours=80), _opens(calls)) == 1
    assert calls == [[T0 + timedelta(hours=72)]]  # 埋まった欄は取り直さない


def test_partial_fetch_saves_what_was_fetched_and_reraises(tmp_path):
    path = tmp_path / "alerts.jsonl"
    alert_log.write(path, [_row(T0)])

    def flaky(moments):
        moments = list(moments)
        raise okx.PartialFetchError("OKX HTTP 429", {moments[0]: 7.0})

    with pytest.raises(okx.PartialFetchError):
        alert_log.fill_prices(path, T0 + timedelta(hours=3), flaky)
    row = alert_log.read(path)[0]
    assert row["btc_price"] == 7.0 and row["btc_price_1h"] is None


def test_fill_prices_skips_rows_older_than_limit(tmp_path):
    path = tmp_path / "alerts.jsonl"
    alert_log.write(path, [_row(T0 - timedelta(days=200))])
    calls = []
    assert alert_log.fill_prices(path, T0, _opens(calls)) == 0
    assert calls == []


def test_read_skips_broken_lines(tmp_path):
    path = tmp_path / "alerts.jsonl"
    path.write_text(json.dumps({"ts": "x"}) + "\n{broken\n", encoding="utf-8")
    assert len(alert_log.read(path)) == 1


def test_latency_is_written_only_outside_dry_run(tmp_path, sender):
    rt = _runtime(tmp_path, sender)
    rt.log_latency({"release": "cpi", "seconds": 42})
    assert "42" in rt.latency_log_path.read_text(encoding="utf-8")
    dry = _runtime(tmp_path / "d", sender, dry_run=True)
    dry.log_latency({"release": "cpi", "seconds": 1})
    assert not (tmp_path / "d" / "logs").exists()


def test_legacy_rows_left_unconverted_are_warned(tmp_path, caplog):
    path = tmp_path / "alerts.jsonl"
    alert_log.write(path, [_legacy(T0)])
    alert_log.fill_prices(path, T0 + timedelta(hours=100), _opens(missing={T0}))
    assert "取り直せなかった古い行が 1 行" in caplog.text
