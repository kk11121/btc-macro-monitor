"""発表日程の取り直し：FRED の期間指定と、新規失業保険申請の先の予定の確認。"""

from datetime import date, datetime, timedelta, timezone

import pytest
import requests

import config
import release_calendar

NOW = datetime(2026, 11, 16, 14, 23, tzinfo=timezone.utc)  # 米東部 11/16 9:23
TODAY_ET = date(2026, 11, 16)


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def _weekly(first: date, last: date) -> list[str]:
    days, day = [], first
    while day <= last:
        days.append(day.isoformat())
        day += timedelta(days=7)
    return days


@pytest.fixture
def fake_fred(monkeypatch):
    """渡された期間で絞り、並び順と件数の上限も守る FRED のふり。"""
    monkeypatch.setenv("FRED_API_KEY", "FRED")
    schedule = {"dates": _weekly(date(2025, 1, 2), date(2028, 12, 28))}  # 先の予定が100件以上
    calls = []

    def fake(url, params, timeout):
        calls.append(params)
        start = params.get("realtime_start", "1776-07-04")
        end = params.get("realtime_end", "9999-12-31")
        days = [d for d in schedule["dates"] if start <= d <= end]
        days = sorted(days, reverse=params.get("sort_order") == "desc")[: params.get("limit", 1000)]
        return _Resp({"release_dates": [{"release_id": params["release_id"], "date": d}
                                        for d in days]})

    monkeypatch.setattr(requests, "get", fake)
    return schedule, calls


def test_refresh_asks_for_past_60_and_next_90_days(make_runtime, fake_fred):
    _, calls = fake_fred
    rt = make_runtime({})
    release_calendar.refresh(rt, NOW)
    assert calls[0]["realtime_start"] == (TODAY_ET - timedelta(days=60)).isoformat()
    assert calls[0]["realtime_end"] == (TODAY_ET + timedelta(days=90)).isoformat()
    assert config.CALENDAR_PAST_DAYS == 60 and config.CALENDAR_FUTURE_DAYS == 90


def test_many_future_dates_do_not_push_out_recent_ones(make_runtime, fake_fred):
    rt = make_runtime({})
    release_calendar.refresh(rt, NOW)
    icsa = rt.store.get("calendar", "releases", "icsa")
    assert "2026-11-12" in icsa and "2026-11-19" in icsa  # 直近の発表と次の発表
    assert min(icsa) >= (TODAY_ET - timedelta(days=60)).isoformat()
    assert max(icsa) <= (TODAY_ET + timedelta(days=90)).isoformat()


def _messages_about_icsa(sender):
    return [m for m in sender.messages if "新規失業保険申請の先8日の予定" in m]


def test_missing_upcoming_icsa_release_alerts_once_and_recovers(make_runtime, sender, fake_fred):
    schedule, _ = fake_fred
    rt = make_runtime({})
    full = list(schedule["dates"])
    horizon = (TODAY_ET + timedelta(days=config.ICSA_UPCOMING_DAYS)).isoformat()
    schedule["dates"] = [d for d in full if not TODAY_ET.isoformat() <= d <= horizon]

    release_calendar.refresh(rt, NOW)
    assert len(_messages_about_icsa(sender)) == 1
    assert "calendar_icsa_upcoming" in rt.store.get("errors")

    release_calendar.refresh(rt, NOW + timedelta(hours=21))
    assert len(_messages_about_icsa(sender)) == 1  # 2回目は出さない

    schedule["dates"] = full
    release_calendar.refresh(rt, NOW + timedelta(hours=42))
    assert len(_messages_about_icsa(sender)) == 2  # 復旧の通知
    assert "calendar_icsa_upcoming" not in rt.store.get("errors", default={})


def test_release_eight_days_ahead_is_enough(make_runtime, sender, fake_fred):
    schedule, _ = fake_fred
    rt = make_runtime({})
    last = (TODAY_ET + timedelta(days=config.ICSA_UPCOMING_DAYS)).isoformat()
    schedule["dates"] = ["2026-11-05", last]
    release_calendar.refresh(rt, NOW)
    assert _messages_about_icsa(sender) == []


def test_scheduled_utc_is_none_for_a_broken_date():
    assert release_calendar.scheduled_utc("2026-11-19", (8, 30)) == "2026-11-19T13:30:00+00:00"
    assert release_calendar.scheduled_utc("2026-07-16", (8, 30)) == "2026-07-16T12:30:00+00:00"
    assert release_calendar.scheduled_utc("not-a-date", (8, 30)) is None
    assert release_calendar.scheduled_utc(None, (8, 30)) is None


def test_minutes_day_is_three_weeks_after_meeting():
    assert release_calendar.minutes_day("2026-10-28") == "2026-11-18"


def test_failed_icsa_fetch_does_not_also_send_the_upcoming_alert(make_runtime, sender,
                                                                  monkeypatch):
    rt = make_runtime({"calendar": {"releases": {"icsa": ["2026-10-01"]}}})

    def fetch(release_id, start, end):
        if release_id == config.RELEASES["icsa"]["release_id"]:
            raise RuntimeError("down")
        return ["2026-12-10"]

    monkeypatch.setattr(release_calendar.fred, "fetch_release_dates", fetch)
    release_calendar.refresh(rt, NOW)
    assert "calendar_icsa" in rt.store.get("errors")
    assert "calendar_icsa_upcoming" not in rt.store.get("errors")
    assert len(sender.messages) == 1  # 原因1つに通知1つ


def test_upcoming_check_uses_the_eastern_date():
    # 11/27 2:00 UTC は米東部ではまだ 11/26 の夜。11/26〜12/4 の範囲で見る
    late_evening = datetime(2026, 11, 27, 2, tzinfo=timezone.utc)
    release_calendar.check_upcoming(["2026-12-04"], late_evening, 8)
    with pytest.raises(ValueError):
        release_calendar.check_upcoming(["2026-12-05"], late_evening, 8)


# ── 月次の発表（CPI・雇用統計・コアPCE）の先の予定 ─────────────────────────────

MONTHLY = {"cpi": "CPI", "employment": "雇用統計", "core_pce": "コアPCE"}


def _fred_by_release(monkeypatch, schedules):
    """release_id ごとに日程を返す FRED のふり（期間で絞る）。"""
    by_id = {config.RELEASES[key]["release_id"]: days for key, days in schedules.items()}

    def fetch(release_id, start, end):
        days = [d for d in by_id[release_id] if start.isoformat() <= d <= end.isoformat()]
        if not days:
            raise ValueError("no dates")
        return days

    monkeypatch.setattr(release_calendar.fred, "fetch_release_dates", fetch)


def _upcoming_messages(sender, label):
    return [m for m in sender.messages
            if f"{label}の先{config.RELEASE_UPCOMING_DAYS}日の予定" in m]


def test_monthly_upcoming_window_is_40_days_in_config():
    assert config.RELEASE_UPCOMING_DAYS == 40


@pytest.mark.parametrize("key", list(MONTHLY))
def test_monthly_release_without_upcoming_date_alerts_with_its_own_key(
    make_runtime, sender, monkeypatch, key
):
    rt = make_runtime({})
    within = (TODAY_ET + timedelta(days=config.RELEASE_UPCOMING_DAYS)).isoformat()
    schedules = {k: ["2026-11-05", within] for k in MONTHLY}
    schedules["icsa"] = ["2026-11-12", "2026-11-19"]
    schedules[key] = ["2026-11-05"]  # 先の予定がない（雇用統計の今の状態）
    _fred_by_release(monkeypatch, schedules)

    release_calendar.refresh(rt, NOW)
    errors = rt.store.get("errors")
    assert f"calendar_{key}_upcoming" in errors
    assert [k for k in errors if k.endswith("_upcoming")] == [f"calendar_{key}_upcoming"]
    assert len(_upcoming_messages(sender, MONTHLY[key])) == 1

    release_calendar.refresh(rt, NOW + timedelta(hours=21))
    assert len(_upcoming_messages(sender, MONTHLY[key])) == 1  # 2回目は出さない

    schedules[key] = ["2026-11-05", within]  # FRED に予定が入った
    _fred_by_release(monkeypatch, schedules)
    release_calendar.refresh(rt, NOW + timedelta(hours=42))
    assert len(_upcoming_messages(sender, MONTHLY[key])) == 2  # 復旧の通知
    assert f"calendar_{key}_upcoming" not in rt.store.get("errors", default={})


def test_monthly_release_41_days_ahead_is_too_far(make_runtime, sender, monkeypatch):
    rt = make_runtime({})
    beyond = (TODAY_ET + timedelta(days=config.RELEASE_UPCOMING_DAYS + 1)).isoformat()
    within = (TODAY_ET + timedelta(days=config.RELEASE_UPCOMING_DAYS)).isoformat()
    _fred_by_release(monkeypatch, {"cpi": ["2026-11-10", beyond], "employment": [within],
                                   "core_pce": [within], "icsa": ["2026-11-19"]})
    release_calendar.refresh(rt, NOW)
    assert [k for k in rt.store.get("errors") if k.endswith("_upcoming")] == [
        "calendar_cpi_upcoming"]


def test_failed_monthly_fetch_does_not_also_send_its_upcoming_alert(make_runtime, sender,
                                                                     monkeypatch):
    rt = make_runtime({"calendar": {"releases": {"employment": ["2026-11-06"]}}})
    within = (TODAY_ET + timedelta(days=5)).isoformat()

    def fetch(release_id, start, end):
        if release_id == config.RELEASES["employment"]["release_id"]:
            raise RuntimeError("down")
        return [within]

    monkeypatch.setattr(release_calendar.fred, "fetch_release_dates", fetch)
    release_calendar.refresh(rt, NOW)
    errors = rt.store.get("errors")
    assert "calendar_employment" in errors and "calendar_employment_upcoming" not in errors
    assert len(sender.messages) == 1
