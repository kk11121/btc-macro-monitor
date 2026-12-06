"""
BLS の取得範囲（前々年から今年）。1月・2月発表でも前年比の基準月まで届くこと。

BLS のふりをした相手は、送られた startyear〜endyear の範囲だけを返す。
"""

from datetime import date

import pytest
import requests

import config
import macro

CPI_KEYS = ("cpi", "cpi_nsa", "core_cpi", "core_cpi_nsa")


class _Resp:
    ok = True
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _value(year: int, month: int) -> float:
    """毎月 0.25 ずつ上がる指数（前年比がちょうど計算できる形）。"""
    return round(300.0 + ((year - 2023) * 12 + month) * 0.25, 3)


@pytest.fixture
def fake_bls(monkeypatch):
    monkeypatch.setenv("BLS_API_KEY", "BLSKEY")
    settings = {"latest": (2026, 12), "missing": set()}
    calls = []

    def fake(url, json, timeout):
        calls.append(json)
        first, last = int(json["startyear"]), int(json["endyear"])
        latest = settings["latest"]
        series = []
        for sid in json["seriesid"]:
            data = []
            for year in range(last, first - 1, -1):
                for month in range(12, 0, -1):
                    if (year, month) > latest:
                        continue
                    value = "-" if (year, month) in settings["missing"] else str(_value(year, month))
                    data.append({"year": str(year), "period": f"M{month:02d}", "value": value})
            series.append({"seriesID": sid, "data": data})
        return _Resp({"status": "REQUEST_SUCCEEDED", "Results": {"series": series}})

    monkeypatch.setattr(requests, "post", fake)
    return settings, calls


def _cpi_message(release_date: str) -> str:
    snapshot = macro.bls_snapshot("cpi", date.fromisoformat(release_date))
    assert set(snapshot["rows"]) == set(CPI_KEYS)
    return macro.build_report(snapshot, {}, release_date)["message"]


def _yoy(year: int, month: int) -> str:
    rate = (_value(year, month) / _value(year - 1, month) - 1) * 100
    return f"{rate:+.1f}%"


def test_january_release_has_yoy_for_december_and_november(fake_bls):
    settings, calls = fake_bls
    settings["latest"] = (2026, 12)
    text = _cpi_message("2027-01-13")
    assert calls[0]["startyear"] == "2025" and calls[0]["endyear"] == "2027"
    assert f"コア前年比 {_yoy(2026, 12)}（先月 {_yoy(2026, 11)}）" in text
    assert f"総合前年比 {_yoy(2026, 12)}（先月 {_yoy(2026, 11)}）" in text
    assert "―" not in text.split("コア前年比")[1].split("\n")[0]


def test_february_release_has_yoy_for_january_and_december(fake_bls):
    settings, _ = fake_bls
    settings["latest"] = (2027, 1)
    text = _cpi_message("2027-02-11")
    assert f"コア前年比 {_yoy(2027, 1)}（先月 {_yoy(2026, 12)}）" in text
    assert f"総合前年比 {_yoy(2027, 1)}（先月 {_yoy(2026, 12)}）" in text


def test_missing_base_month_is_still_labeled(fake_bls):
    settings, _ = fake_bls
    settings["latest"] = (2026, 10)
    settings["missing"] = {(2025, 10)}
    text = _cpi_message("2026-11-10")
    assert "コア前年比 —（基準月のデータなし）" in text
    assert "総合前年比 —（基準月のデータなし）" in text


def test_series_ids_are_the_configured_ones(fake_bls):
    _, calls = fake_bls
    _cpi_message("2027-01-13")
    assert calls[0]["seriesid"] == [config.BLS_SERIES[key] for key in CPI_KEYS]
