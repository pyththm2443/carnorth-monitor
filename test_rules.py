"""Offline unit tests for carnorth_monitor priority, deadlines, quiet hours, and alert formatting."""

from datetime import datetime
from pathlib import Path
import json

import carnorth_monitor as cm


def load_example_cfg():
    return json.loads((Path(__file__).parent / "config.example.json").read_text(encoding="utf-8"))


def test_deadlines_and_booked_dates():
    cfg = load_example_cfg()

    active, skipped = cm.active_targets_for_now(cfg, datetime(2026, 12, 23, 11, 59, tzinfo=cm.HKT))
    assert [t["date"] for t in active] == ["2026-12-25", "2026-12-24"]
    assert skipped == {}

    active, skipped = cm.active_targets_for_now(cfg, datetime(2026, 12, 23, 12, 0, tzinfo=cm.HKT))
    assert [t["date"] for t in active] == ["2026-12-25"]
    assert "2026-12-24" in skipped

    active, skipped = cm.active_targets_for_now(cfg, datetime(2026, 12, 24, 12, 0, tzinfo=cm.HKT))
    assert active == []
    assert set(skipped.keys()) == {"2026-12-24", "2026-12-25"}

    cfg["booked_dates"] = ["2026-12-25"]
    active, skipped = cm.active_targets_for_now(cfg, datetime(2026, 12, 20, 10, 0, tzinfo=cm.HKT))
    assert [t["date"] for t in active] == ["2026-12-24"]
    assert "2026-12-25" in skipped


def test_quiet_hours():
    rep = {"quiet_start_hour_hkt": 23, "quiet_end_hour_hkt": 7}
    assert cm.is_quiet_hours(datetime(2026, 12, 13, 23, 0, tzinfo=cm.HKT), rep) is True
    assert cm.is_quiet_hours(datetime(2026, 12, 14, 3, 30, tzinfo=cm.HKT), rep) is True
    assert cm.is_quiet_hours(datetime(2026, 12, 14, 6, 59, tzinfo=cm.HKT), rep) is True
    assert cm.is_quiet_hours(datetime(2026, 12, 14, 7, 0, tzinfo=cm.HKT), rep) is False
    assert cm.is_quiet_hours(datetime(2026, 12, 14, 22, 59, tzinfo=cm.HKT), rep) is False


def test_priority_alert_formatting():
    res = cm.CheckResult(
        checked_at_hkt=datetime(2026, 12, 14, 3, 15, 0, tzinfo=cm.HKT),
        available_wanted=[
            {"date": "2026-12-25", "period": "06:00 - 11:59", "day_priority": 1, "period_priority": 1, "key": "2026-12-25 06:00 - 11:59"},
            {"date": "2026-12-25", "period": "00:00 - 05:59", "day_priority": 1, "period_priority": 3, "key": "2026-12-25 00:00 - 05:59"},
            {"date": "2026-12-24", "period": "18:00 - 23:59", "day_priority": 2, "period_priority": 1, "key": "2026-12-24 18:00 - 23:59"},
            {"date": "2026-12-24", "period": "12:00 - 17:59", "day_priority": 2, "period_priority": 2, "key": "2026-12-24 12:00 - 17:59"},
        ],
    )
    title, plain, html_msg = cm.format_available_alert(res)
    assert "2026-12-25 06:00 - 11:59" in title
    assert "先訂 25 號，再另開新無痕分頁訂 24 號" in plain
    assert "1. 優先搶：2026-12-25 06:00 - 11:59" in plain
    assert "2. 優先搶：2026-12-24 18:00 - 23:59" in plain
    assert 'href="https://qfs1.td.gov.hk/hzmbz/booking/booking.do?method=jumptoMain&language=zh&screenId=SC-727-2-101"' in html_msg
    assert "iOS／手機直入" in html_msg
    assert "電腦 Chrome 直入" in html_msg
    assert 'href="https://qfs1.td.gov.hk/hzmbz/"' in html_msg
    assert "2026-12-25 06:00 - 11:59" in html_msg


def test_label_normalization():
    assert cm.normalize_period_label("12:00–17:59") == "12:00 - 17:59"
    assert cm.normalize_period_label("12:00-17:59") == "12:00 - 17:59"
    assert cm.normalize_period_label(" 06:00 - 11:59 ") == "06:00 - 11:59"


if __name__ == "__main__":
    test_deadlines_and_booked_dates()
    test_quiet_hours()
    test_priority_alert_formatting()
    test_label_normalization()
    print("ALL UNIT TESTS PASSED")
