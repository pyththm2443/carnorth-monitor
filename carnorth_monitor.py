"""
carnorth_monitor.py - Strictly read-only availability monitor for Hong Kong TD
"港車北上" (Northbound Travel for Hong Kong Vehicles) Designated-Day Booking System.

Hosting modes (matching jalan_mon):
- GitHub Actions: python carnorth_monitor.py --once --engine http --heartbeat --state state/state.json
- QNAP NAS / Docker: python -X utf8 -u carnorth_monitor.py --watch --engine http --state /app/data/state.json
- Local Windows PC: start_monitor.bat (or --once / --test-notify)

Design principles:
- Strictly READ-ONLY: checks public quota calendar (SC-727-2-102) only.
- Zero PII: never stores, touches, or submits HKID, plate, email, or permit numbers.
- Zero CAPTCHA interaction: never navigates to Step 2, never solves CAPTCHAs, never books or cancels.
- Fresh isolated session per check (ephemeral requests.Session or Playwright BrowserContext).
"""

from __future__ import annotations

import argparse
import html as html_lib
import json
import logging
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import requests
from dotenv import load_dotenv

try:
    import winsound
except ImportError:
    winsound = None

HKT = timezone(timedelta(hours=8))
ENTRY_URL = "https://qfs1.td.gov.hk/hzmbz/"
BOOKING_POPUP_URL = "https://qfs1.td.gov.hk/hzmbz/clientLogging.do?method=jumpToTask&target=booking&language=zh"
TERMS_URL = "https://qfs1.td.gov.hk/hzmbz/booking/booking.do?method=jumptoMain&language=zh&screenId=SC-727-2-101"
CHOOSE_SLOT_URL = "https://qfs1.td.gov.hk/hzmbz/booking/booking.do?method=chooseSlotAndPeriod"
LIST_PERIOD_URL = "https://qfs1.td.gov.hk/hzmbz/booking/booking.do?method=listPeriod&date={date}"
EXPECTED_SCREEN_ID = "SC-727-2-102"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_STATE_PATH = BASE_DIR / "state.json"
LOG_DIR = BASE_DIR / "logs"
FAILURE_DIR = LOG_DIR / "failures"


class MonitorCheckError(Exception):
    """Classified check failure for backoff, diagnostics, and alerting."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


@dataclass
class PeriodStatus:
    date: str
    label: str
    active: bool
    ballot: bool
    value: Any = None
    day_quota_code: str = ""

    @property
    def bookable(self) -> bool:
        return bool(self.active and not self.ballot)


@dataclass
class CheckResult:
    checked_at_hkt: datetime
    engine: str = "http"
    elapsed_sec: float = 0.0
    day_quota_codes: dict[str, str] = field(default_factory=dict)
    periods_by_date: dict[str, list[PeriodStatus]] = field(default_factory=dict)
    available_wanted: list[dict[str, Any]] = field(default_factory=list)
    active_target_dates: list[str] = field(default_factory=list)
    skipped_dates: dict[str, str] = field(default_factory=dict)


def now_hkt() -> datetime:
    return datetime.now(HKT)


def normalize_period_label(label: str) -> str:
    """Normalize '12:00–17:59', '12:00-17:59', and '12:00 - 17:59' identically."""
    cleaned = re.sub(r"\s*[–—-]\s*", " - ", label.strip())
    return re.sub(r"\s+", " ", cleaned)


def setup_logging(verbose: bool = False) -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    FAILURE_DIR.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("carnorth")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    fmt.converter = lambda ts: datetime.fromtimestamp(ts, HKT).timetuple()

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(fmt)
    logger.addHandler(stream_handler)

    try:
        file_handler = logging.FileHandler(LOG_DIR / "monitor.log", encoding="utf-8")
        file_handler.setFormatter(fmt)
        logger.addHandler(file_handler)
    except OSError:
        pass

    return logger


def load_json(path: Path, default: dict[str, Any] | None = None) -> dict[str, Any]:
    if not path.exists():
        if default is not None:
            return json.loads(json.dumps(default))
        raise FileNotFoundError(f"找不到設定檔：{path}")
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


def default_state() -> dict[str, Any]:
    return {
        "total_checks": 0,
        "consecutive_failures": 0,
        "last_check_at": None,
        "last_ok_at": None,
        "last_status_summary": "",
        "last_available_keys": [],
        "last_available_alert_at": None,
        "acked_release_signature": None,
        "last_heartbeat_at": None,
        "last_overnight_summary_date": None,
        "last_failure_alert_at": None,
        "overnight": {
            "checks": 0,
            "failures": 0,
            "releases": [],
        },
    }


def is_quiet_hours(dt: datetime, reporting_cfg: dict[str, Any]) -> bool:
    start = int(reporting_cfg.get("quiet_start_hour_hkt", 23))
    end = int(reporting_cfg.get("quiet_end_hour_hkt", 7))
    hour = dt.hour
    if start > end:
        return hour >= start or hour < end
    return start <= hour < end


def parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=HKT)
        return dt.astimezone(HKT)
    except ValueError:
        return None


def prune_failure_artifacts(keep: int = 30) -> None:
    if not FAILURE_DIR.exists():
        return
    files = sorted(FAILURE_DIR.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[keep:]:
        try:
            old.unlink()
        except OSError:
            pass


def save_html_artifact(content: str, kind: str, logger: logging.Logger) -> None:
    stamp = now_hkt().strftime("%Y%m%d_%H%M%S")
    path = FAILURE_DIR / f"{stamp}_{kind}.html"
    try:
        FAILURE_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", errors="replace")
        logger.info("已保存診斷網頁快照：%s", path.name)
    except OSError as exc:
        logger.debug("保存診斷快照失敗：%s", exc)
    prune_failure_artifacts(keep=30)


def save_browser_artifact(page: Any, kind: str, logger: logging.Logger) -> None:
    stamp = now_hkt().strftime("%Y%m%d_%H%M%S")
    prefix = FAILURE_DIR / f"{stamp}_{kind}"
    try:
        FAILURE_DIR.mkdir(parents=True, exist_ok=True)
        if page and not page.is_closed():
            page.screenshot(path=str(prefix) + ".png", full_page=True)
            Path(str(prefix) + ".html").write_text(page.content(), encoding="utf-8", errors="replace")
            logger.info("已保存診斷截圖與網頁快照：%s.*", prefix.name)
    except Exception as exc:
        logger.debug("保存診斷快照失敗：%s", exc)
    prune_failure_artifacts(keep=30)


def get_effective_booked_dates(cfg: dict[str, Any]) -> set[str]:
    booked = {str(x).strip() for x in cfg.get("booked_dates", []) if str(x).strip()}
    env_booked = os.getenv("BOOKED_DATES", "").strip()
    if env_booked:
        for item in env_booked.split(","):
            if item.strip():
                booked.add(item.strip())
    return booked


def active_targets_for_now(
    cfg: dict[str, Any], current: datetime
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    booked = get_effective_booked_dates(cfg)
    active: list[dict[str, Any]] = []
    skipped: dict[str, str] = {}

    sorted_targets = sorted(cfg.get("targets", []), key=lambda t: t.get("day_priority", 99))
    for target in sorted_targets:
        date_str = target["date"]
        if date_str in booked:
            skipped[date_str] = "已標記完成預約"
            continue
        deadline = parse_iso_dt(target.get("deadline_hkt"))
        if deadline and current >= deadline:
            skipped[date_str] = f"已過截止時間 ({deadline.strftime('%m-%d %H:%M')} HKT)"
            continue
        active.append(target)

    return active, skipped


def classify_text_issue(url: str, html_text: str, fallback_msg: str) -> MonitorCheckError:
    lower = html_text[:6000].lower()
    if any(k in lower for k in ["系統維護", "暫停服務", "maintenance", "system busy", "服務暫停"]):
        return MonitorCheckError("MAINTENANCE", f"官網可能處於維護/繁忙狀態 (url={url})")
    if any(k in lower for k in ["逾時", "session expired", "timeout", "重新登入"]):
        return MonitorCheckError("SESSION_REDIRECT", f"頁面出現逾時/Session 失效 (url={url})")
    if url.rstrip("/") == ENTRY_URL.rstrip("/") and "jumptoapp('booking')" in html_text:
        return MonitorCheckError("SESSION_REDIRECT", f"被彈回主頁入口 ({url})")
    return MonitorCheckError("DOM_CHANGED", f"{fallback_msg} (url={url})")


def append_wanted_hits(
    target: dict[str, Any],
    parsed_periods: list[PeriodStatus],
    result: CheckResult,
    logger: logging.Logger,
) -> None:
    date_str = target["date"]
    by_label = {p.label: p for p in parsed_periods}
    for rank_idx, wanted_raw in enumerate(target.get("periods", []), start=1):
        wanted = normalize_period_label(wanted_raw)
        ps = by_label.get(wanted)
        if ps is None:
            logger.warning("日期 %s 找不到預期時段 %r（實得：%s）", date_str, wanted, list(by_label))
            continue
        if ps.bookable:
            result.available_wanted.append(
                {
                    "date": date_str,
                    "period": ps.label,
                    "day_priority": target.get("day_priority", 99),
                    "period_priority": rank_idx,
                    "key": f"{date_str} {ps.label}",
                }
            )


# ---------------------------------------------------------------------------
# Engine 1: Lightweight Pure HTTP Engine (~0.8s, zero Chromium, ideal for GitHub Actions & NAS)
# ---------------------------------------------------------------------------


def check_via_http(
    cfg: dict[str, Any],
    active_targets: list[dict[str, Any]],
    result: CheckResult,
    logger: logging.Logger,
) -> CheckResult:
    timeout = float(cfg.get("http_timeout_seconds", 20))
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-HK,zh-TW;q=0.9,zh;q=0.8,en;q=0.7",
        }
    )

    try:
        # 1. Official entry page (establishes JSESSIONID)
        r1 = session.get(ENTRY_URL, timeout=timeout)
        _check_http_status(r1, "官網首頁", logger)

        # 2. Booking task entry (equivalent to jumptoapp('booking'))
        r2 = session.get(BOOKING_POPUP_URL, headers={"Referer": ENTRY_URL}, timeout=timeout)
        _check_http_status(r2, "預約系統須知頁", logger)

        # 3. Terms page (SC-727-2-101)
        r3 = session.get(TERMS_URL, headers={"Referer": r2.url}, timeout=timeout)
        _check_http_status(r3, "條款及條件頁", logger)

        # 4. Accept terms -> Step 1 quota calendar (SC-727-2-102)
        r4 = session.post(
            CHOOSE_SLOT_URL,
            data={"readFlag": "on"},
            headers={"Referer": r3.url},
            timeout=timeout,
        )
        _check_http_status(r4, "配額日曆頁", logger)

        if EXPECTED_SCREEN_ID not in r4.text:
            save_html_artifact(r4.text, "DOM_CHANGED", logger)
            raise classify_text_issue(r4.url, r4.text, f"未能到達配額日曆頁 ({EXPECTED_SCREEN_ID})")

        # Parse displayed year/month and quotaList cache
        month_quotas: dict[tuple[int, int], str] = {}
        cal_match = re.search(r"writeCalendar\(\s*(\d{4})\s*,\s*(\d{1,2})\s*,\s*quotaList\s*\)", r4.text)
        ql_match = re.search(r"var\s+quotaList\s*=\s*'([^']+)'", r4.text)
        if cal_match and ql_match:
            month_quotas[(int(cal_match.group(1)), int(cal_match.group(2)))] = ql_match.group(1)

        current_cal_url = r4.url

        # 5. Query each active target date
        for target in active_targets:
            date_str = target["date"]
            y, m, d = [int(x) for x in date_str.split("-")]

            # If target date is in another calendar month, refresh calendar to that month first
            if (y, m) not in month_quotas:
                rm = session.post(
                    f"{CHOOSE_SLOT_URL}&year={y}&month={m}",
                    headers={"Referer": current_cal_url},
                    timeout=timeout,
                )
                _check_http_status(rm, f"切換月份 {y}-{m:02d}", logger)
                if EXPECTED_SCREEN_ID not in rm.text:
                    save_html_artifact(rm.text, "DOM_CHANGED", logger)
                    raise classify_text_issue(rm.url, rm.text, f"切換月份 {y}-{m:02d} 失敗")
                ql_m = re.search(r"var\s+quotaList\s*=\s*'([^']+)'", rm.text)
                if ql_m:
                    month_quotas[(y, m)] = ql_m.group(1)
                current_cal_url = rm.url

            ql = month_quotas.get((y, m), "")
            quota_code = ql[d - 1] if 1 <= d <= len(ql) else "?"
            result.day_quota_codes[date_str] = quota_code

            if quota_code in ("C", "D"):
                result.periods_by_date[date_str] = []
                continue

            rp = session.post(
                LIST_PERIOD_URL.format(date=date_str),
                headers={
                    "Referer": current_cal_url,
                    "X-Requested-With": "XMLHttpRequest",
                    "Accept": "application/json, text/javascript, */*; q=0.01",
                },
                timeout=timeout,
            )
            _check_http_status(rp, f"listPeriod({date_str})", logger)

            try:
                raw_periods = rp.json()
            except Exception as exc:
                save_html_artifact(rp.text, "SESSION_REDIRECT", logger)
                raise MonitorCheckError(
                    "SESSION_REDIRECT",
                    f"listPeriod({date_str}) 未回傳有效 JSON（可能 Session 失效或被導向主頁）：{exc}",
                ) from exc

            if not isinstance(raw_periods, list) or len(raw_periods) == 0:
                save_html_artifact(rp.text, "DOM_CHANGED", logger)
                raise MonitorCheckError(
                    "DOM_CHANGED",
                    f"listPeriod({date_str}) 回傳空陣列或異常格式：{raw_periods!r}",
                )

            parsed_periods = [
                PeriodStatus(
                    date=date_str,
                    label=normalize_period_label(str(item.get("label", ""))),
                    active=bool(item.get("active", False)),
                    ballot=bool(item.get("ballot", False)),
                    value=item.get("value"),
                    day_quota_code=quota_code,
                )
                for item in raw_periods
            ]
            result.periods_by_date[date_str] = parsed_periods
            append_wanted_hits(target, parsed_periods, result, logger)
            time.sleep(0.25)

        result.available_wanted.sort(key=lambda x: (x["day_priority"], x["period_priority"]))
        return result

    except MonitorCheckError:
        raise
    except requests.Timeout as exc:
        raise MonitorCheckError("NETWORK_TIMEOUT", f"HTTP 連線逾時：{exc}") from exc
    except requests.RequestException as exc:
        raise MonitorCheckError("NETWORK_ERROR", f"HTTP 連線錯誤：{exc}") from exc
    finally:
        session.close()


def _check_http_status(resp: requests.Response, stage: str, logger: logging.Logger) -> None:
    if resp.status_code in (403, 429):
        save_html_artifact(resp.text, "HTTP_BLOCK", logger)
        raise MonitorCheckError("HTTP_BLOCK", f"{stage} 回傳 HTTP {resp.status_code}")
    if resp.status_code >= 500:
        save_html_artifact(resp.text, "MAINTENANCE", logger)
        raise MonitorCheckError("MAINTENANCE", f"{stage} 回傳伺服器錯誤 HTTP {resp.status_code}")
    if resp.status_code != 200:
        save_html_artifact(resp.text, "NETWORK_ERROR", logger)
        raise MonitorCheckError("NETWORK_ERROR", f"{stage} 回傳非 200 狀態碼 HTTP {resp.status_code}")


# ---------------------------------------------------------------------------
# Engine 2: Optional Playwright Browser Fallback (lazy-imported)
# ---------------------------------------------------------------------------


def check_via_browser(
    cfg: dict[str, Any],
    active_targets: list[dict[str, Any]],
    result: CheckResult,
    logger: logging.Logger,
) -> CheckResult:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright

    headless = bool(cfg.get("headless", True))
    browser_channel = cfg.get("browser_channel", "chrome")
    timeout_ms = int(cfg.get("page_timeout_ms", 25000))

    browser = None
    context = None
    app_page = None

    try:
        with sync_playwright() as p:
            launch_kwargs: dict[str, Any] = {"headless": headless}
            if browser_channel:
                launch_kwargs["channel"] = browser_channel
            browser = p.chromium.launch(**launch_kwargs)
            context = browser.new_context(
                locale="zh-HK",
                timezone_id="Asia/Hong_Kong",
                viewport={"width": 1366, "height": 900},
            )
            page = context.new_page()
            page.set_default_timeout(timeout_ms)

            resp = page.goto(ENTRY_URL, wait_until="networkidle")
            if resp is None:
                raise MonitorCheckError("NETWORK_ERROR", "無法取得官網首頁回應")
            if resp.status in (403, 429):
                raise MonitorCheckError("HTTP_BLOCK", f"官網首頁回傳 HTTP {resp.status}")
            if resp.status >= 500:
                raise MonitorCheckError("MAINTENANCE", f"官網首頁回傳伺服器錯誤 HTTP {resp.status}")

            booking_link = page.locator("a[onclick*=\"jumptoapp('booking')\"]").first
            if booking_link.count() == 0:
                save_browser_artifact(page, "DOM_CHANGED", logger)
                raise classify_text_issue(page.url, page.content(), "首頁找不到預約系統連結")

            with context.expect_page(timeout=timeout_ms) as popup_info:
                booking_link.click()
            app_page = popup_info.value
            app_page.set_default_timeout(timeout_ms)
            app_page.wait_for_load_state("networkidle")

            start_btn = app_page.get_by_text("預約指定日子及出行時間", exact=False).first
            if start_btn.count() == 0:
                save_browser_artifact(app_page, "DOM_CHANGED", logger)
                raise classify_text_issue(app_page.url, app_page.content(), "須知頁找不到預約按鈕")
            start_btn.click()
            app_page.wait_for_load_state("networkidle")

            read_flag = app_page.locator("#readFlag1")
            if read_flag.count() == 0:
                save_browser_artifact(app_page, "DOM_CHANGED", logger)
                raise classify_text_issue(app_page.url, app_page.content(), "條款頁找不到同意剔選框")
            read_flag.check()

            continue_btn = app_page.locator("input[type='submit'][value*='繼續']").first
            with app_page.expect_navigation(wait_until="networkidle", timeout=timeout_ms):
                continue_btn.click()

            title = app_page.title() or ""
            if EXPECTED_SCREEN_ID not in title or app_page.locator("#calendar").count() == 0:
                save_browser_artifact(app_page, "DOM_CHANGED", logger)
                raise classify_text_issue(app_page.url, app_page.content(), f"未能到達 {EXPECTED_SCREEN_ID}")

            modal_btn = app_page.locator("#bookingStep1ConfirmModal button")
            try:
                if modal_btn.count() > 0:
                    modal_btn.first.wait_for(state="visible", timeout=3000)
                    modal_btn.first.click()
                    time.sleep(0.25)
            except PlaywrightTimeoutError:
                pass

            for target in active_targets:
                date_str = target["date"]
                cell = app_page.locator(f"#date-{date_str}")
                if cell.count() == 0:
                    save_browser_artifact(app_page, "DOM_CHANGED", logger)
                    raise MonitorCheckError("DOM_CHANGED", f"日曆頁找不到日期格 #date-{date_str}")

                cls = cell.get_attribute("class") or ""
                m = re.search(r"quota-([A-Z])", cls)
                quota_code = m.group(1) if m else "?"
                result.day_quota_codes[date_str] = quota_code

                if quota_code in ("C", "D"):
                    result.periods_by_date[date_str] = []
                    continue

                clickable = cell.locator("div[onclick]").first
                with app_page.expect_response(
                    lambda r, d=date_str: "method=listPeriod" in r.url and d in r.url,
                    timeout=timeout_ms,
                ) as period_resp_info:
                    clickable.click()

                period_resp = period_resp_info.value
                if period_resp.status != 200:
                    raise MonitorCheckError("NETWORK_ERROR", f"listPeriod({date_str}) HTTP {period_resp.status}")

                raw_periods = period_resp.json()
                app_page.locator("#periods .select-row").first.wait_for(state="attached", timeout=5000)
                dom_enabled_values = set(
                    app_page.eval_on_selector_all(
                        "#periods input[name='pick-period']",
                        "els => els.filter(e => !e.disabled).map(e => String(e.value))",
                    )
                )

                parsed_periods: list[PeriodStatus] = []
                for item in raw_periods:
                    label = normalize_period_label(str(item.get("label", "")))
                    val = item.get("value")
                    active = bool(item.get("active", False)) and (str(val) in dom_enabled_values)
                    ballot = bool(item.get("ballot", False))
                    parsed_periods.append(
                        PeriodStatus(
                            date=date_str,
                            label=label,
                            active=active,
                            ballot=ballot,
                            value=val,
                            day_quota_code=quota_code,
                        )
                    )

                result.periods_by_date[date_str] = parsed_periods
                append_wanted_hits(target, parsed_periods, result, logger)
                time.sleep(0.35)

            result.available_wanted.sort(key=lambda x: (x["day_priority"], x["period_priority"]))
            return result

    except MonitorCheckError:
        raise
    except PlaywrightTimeoutError as exc:
        save_browser_artifact(app_page, "TIMEOUT", logger)
        raise MonitorCheckError("NETWORK_TIMEOUT", f"瀏覽器逾時：{exc}") from exc
    except PlaywrightError as exc:
        save_browser_artifact(app_page, "PLAYWRIGHT", logger)
        raise MonitorCheckError("NETWORK_ERROR", f"瀏覽器執行錯誤：{exc}") from exc
    finally:
        try:
            if context:
                context.close()
        except Exception:
            pass
        try:
            if browser:
                browser.close()
        except Exception:
            pass


def run_readonly_quota_check(
    cfg: dict[str, Any], engine: str, logger: logging.Logger
) -> CheckResult:
    t0 = time.monotonic()
    current = now_hkt()
    active_targets, skipped_dates = active_targets_for_now(cfg, current)
    result = CheckResult(
        checked_at_hkt=current,
        engine=engine,
        active_target_dates=[t["date"] for t in active_targets],
        skipped_dates=skipped_dates,
    )

    if not active_targets:
        logger.info("目前沒有尚需監察的目標日期（全部已標記預約或已過截止時間）。")
        return result

    if engine == "browser":
        res = check_via_browser(cfg, active_targets, result, logger)
    else:
        res = check_via_http(cfg, active_targets, result, logger)

    res.elapsed_sec = time.monotonic() - t0
    return res


# ---------------------------------------------------------------------------
# Alerting & Formatting (jalan_mon-compatible Telegram HTML + optional channels)
# ---------------------------------------------------------------------------


def play_windows_alarm(beeps: int, logger: logging.Logger) -> None:
    if winsound is None:
        return

    def _ring() -> None:
        try:
            for _ in range(max(1, beeps)):
                winsound.Beep(1400, 220)
                winsound.Beep(1900, 260)
                time.sleep(0.18)
        except Exception as exc:
            logger.debug("Windows 響鈴失敗：%s", exc)

    threading.Thread(target=_ring, daemon=True).start()


def launch_clean_chrome_incognito(alerts_cfg: dict[str, Any], logger: logging.Logger) -> None:
    chrome_cfg = alerts_cfg.get("open_chrome_incognito_on_available", {})
    if not chrome_cfg.get("enabled", False):
        return
    chrome_path = chrome_cfg.get("chrome_path", r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    if not Path(chrome_path).exists():
        return
    try:
        subprocess.Popen(
            [chrome_path, "--incognito", "--new-window", ENTRY_URL],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        logger.info("已自動開啟全新獨立 Chrome 無痕視窗指向官方入口：%s", ENTRY_URL)
    except Exception as exc:
        logger.warning("開啟 Chrome 無痕視窗失敗：%s", exc)


def get_telegram_credentials(cfg: dict[str, Any]) -> tuple[str, str]:
    tg = cfg.get("alerts", {}).get("telegram", {})
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or tg.get("bot_token") or "").strip()
    chat_id = (os.getenv("TELEGRAM_CHAT_ID") or str(tg.get("chat_id") or "")).strip()
    return token, chat_id


def send_telegram_html(
    cfg: dict[str, Any],
    html_text: str,
    silent: bool,
    logger: logging.Logger,
) -> bool:
    tg = cfg.get("alerts", {}).get("telegram", {})
    if not tg.get("enabled", True):
        return False
    token, chat_id = get_telegram_credentials(cfg)
    if not token or not chat_id or token.startswith("YOUR_") or token.startswith("your_"):
        logger.warning("Telegram 尚未設定 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID（請檢查 .env 或環境變數）。")
        return False

    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": html_text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "disable_notification": silent,
            },
            timeout=15,
        )
        if r.status_code == 200 and r.json().get("ok"):
            logger.info("Telegram 通知已送出 (silent=%s)", silent)
            return True
        logger.error("Telegram API 失敗 HTTP %s: %s", r.status_code, r.text[:300])
    except Exception as exc:
        logger.error("Telegram 例外：%s", exc)
    return False


def send_pushover(
    cfg: dict[str, Any],
    title: str,
    message: str,
    urgent: bool,
    logger: logging.Logger,
) -> bool:
    po = cfg.get("alerts", {}).get("pushover", {})
    token = (os.getenv("PUSHOVER_APP_TOKEN") or po.get("app_token") or "").strip()
    user = (os.getenv("PUSHOVER_USER_KEY") or po.get("user_key") or "").strip()
    if not po.get("enabled", False) and not (token and user):
        return False
    if not token or not user or token.startswith("YOUR_"):
        return False

    payload: dict[str, Any] = {
        "token": token,
        "user": user,
        "title": title,
        "message": message,
        "url": ENTRY_URL,
        "url_title": "開啟港車北上預約入口",
    }
    if urgent:
        payload["priority"] = 2
        payload["retry"] = max(30, int(po.get("emergency_retry_seconds", 30)))
        payload["expire"] = min(10800, int(po.get("emergency_expire_seconds", 600)))
        payload["sound"] = po.get("emergency_sound", "persistent")
    else:
        payload["priority"] = 0

    try:
        r = requests.post("https://api.pushover.net/1/messages.json", data=payload, timeout=15)
        if r.status_code == 200:
            logger.info("Pushover 通知已送出 (urgent=%s)", urgent)
            return True
        logger.error("Pushover 失敗 HTTP %s: %s", r.status_code, r.text[:300])
    except Exception as exc:
        logger.error("Pushover 例外：%s", exc)
    return False


def send_whatsapp_callmebot(cfg: dict[str, Any], message: str, logger: logging.Logger) -> bool:
    wa = cfg.get("alerts", {}).get("whatsapp_callmebot", {})
    if not wa.get("enabled", False):
        return False
    phone = (wa.get("phone") or "").strip()
    apikey = (wa.get("apikey") or "").strip()
    if not phone or not apikey or apikey.startswith("YOUR_"):
        return False

    url = (
        f"https://api.callmebot.com/whatsapp.php?"
        f"phone={quote_plus(phone)}&text={quote_plus(message)}&apikey={quote_plus(apikey)}"
    )
    try:
        r = requests.get(url, timeout=20)
        if r.status_code == 200:
            logger.info("WhatsApp (CallMeBot) 通知已送出")
            return True
        logger.error("WhatsApp CallMeBot 失敗 HTTP %s: %s", r.status_code, r.text[:300])
    except Exception as exc:
        logger.error("WhatsApp CallMeBot 例外：%s", exc)
    return False


def send_webhook(
    cfg: dict[str, Any],
    title: str,
    message: str,
    urgent: bool,
    extra: dict[str, Any] | None,
    logger: logging.Logger,
) -> bool:
    wh = cfg.get("alerts", {}).get("webhook", {})
    if not wh.get("enabled", False):
        return False
    url = (wh.get("url") or "").strip()
    if not url or "example" in url:
        return False
    headers = dict(wh.get("headers") or {})
    body = {
        "title": title,
        "message": message,
        "urgent": urgent,
        "timestamp_hkt": now_hkt().isoformat(),
        "entry_url": ENTRY_URL,
        "details": extra or {},
    }
    try:
        r = requests.post(url, json=body, headers=headers, timeout=15)
        if 200 <= r.status_code < 300:
            logger.info("Webhook 通知已送出")
            return True
        logger.error("Webhook 失敗 HTTP %s: %s", r.status_code, r.text[:300])
    except Exception as exc:
        logger.error("Webhook 例外：%s", exc)
    return False


def ping_healthchecks(cfg: dict[str, Any], logger: logging.Logger, fail: bool = False) -> None:
    url = (os.getenv("HEALTHCHECKS_PING_URL") or cfg.get("alerts", {}).get("healthchecks_ping_url") or "").strip()
    if not url:
        return
    target = url.rstrip("/") + ("/fail" if fail else "")
    try:
        requests.get(target, timeout=10)
    except Exception as exc:
        logger.debug("Healthchecks ping 失敗：%s", exc)


def dispatch_alert(
    cfg: dict[str, Any],
    title: str,
    plain_message: str,
    html_message: str,
    urgent: bool,
    open_chrome: bool,
    logger: logging.Logger,
    extra: dict[str, Any] | None = None,
) -> None:
    # Remote notifications first (loud when urgent, silent for heartbeats/summaries)
    send_telegram_html(cfg, html_message, silent=(not urgent), logger=logger)
    send_pushover(cfg, title, plain_message, urgent=urgent, logger=logger)
    send_whatsapp_callmebot(cfg, f"{title}\n{plain_message}", logger=logger)
    send_webhook(cfg, title, plain_message, urgent=urgent, extra=extra, logger=logger)

    # Local Windows sound + optional clean Incognito Chrome window (no-op on Linux/Docker)
    alerts_cfg = cfg.get("alerts", {})
    if urgent and alerts_cfg.get("windows_sound", {}).get("enabled", True):
        beeps = int(alerts_cfg.get("windows_sound", {}).get("beeps_on_available", 10))
        play_windows_alarm(beeps, logger)
    if open_chrome:
        launch_clean_chrome_incognito(alerts_cfg, logger)


def format_available_alert(result: CheckResult, is_reminder: bool = False) -> tuple[str, str, str]:
    hits = result.available_wanted
    top = hits[0]
    prefix = "🔁 仍有名額提醒" if is_reminder else "🚨 港車北上放位！"
    title = f"{prefix} {top['date']} {top['period']}"

    by_day: dict[str, list[str]] = {}
    for h in hits:
        by_day.setdefault(h["date"], []).append(h["period"])

    ts = result.checked_at_hkt.strftime("%Y-%m-%d %H:%M:%S HKT")
    day_order = list(by_day.keys())

    plain_lines = [f"偵測時間：{ts}", ""]
    html_lines = [
        f"{'🔁' if is_reminder else '🚨'} <b>{'港車北上仍有名額提醒' if is_reminder else '港車北上放出名額！'}</b>",
        "",
        f"🕒 <b>發現時間：</b>{html_lib.escape(ts)}",
    ]

    if len(day_order) >= 2:
        note = "⚠️ 兩日同時有位！請按規則：先訂 25 號，再另開新無痕分頁訂 24 號"
        plain_lines.append(note)
        html_lines.append(f"<b>{html_lib.escape(note)}</b>")

    for idx, d in enumerate(day_order, start=1):
        best = by_day[d][0]
        others = by_day[d][1:]
        other_txt = f"（其餘可選：{', '.join(others)}）" if others else ""
        plain_lines.append(f"{idx}. 優先搶：{d} {best} {other_txt}".strip())
        html_lines.append(
            f"📅 <b>第 {idx} 優先：</b><code>{html_lib.escape(d)} {html_lib.escape(best)}</code>"
            + (f" {html_lib.escape(other_txt)}" if other_txt else "")
        )

    tip = "電腦 Chrome 會自動剔條款＋關彈窗＋預選時段；手機請先剔條款衝入 Step 2（即自動鎖位 10 分鐘）！"
    plain_lines.extend(
        [
            "",
            f"iOS／手機直入：{TERMS_URL}",
            f"電腦 Chrome（配插件）：{TERMS_URL}",
            f"官方主頁（後備）：{ENTRY_URL}",
            tip,
        ]
    )
    html_lines.extend(
        [
            "",
            f"💡 {html_lib.escape(tip)}",
            "",
            f'📱 <a href="{TERMS_URL}">iOS／手機直入（直達條款頁，免彈窗）</a>',
            f'💻 <a href="{TERMS_URL}">電腦 Chrome 直入（自動剔條款＋關彈窗＋預選）</a>',
            f'🔗 <a href="{ENTRY_URL}">官方主頁入口（後備）</a>',
        ]
    )
    return title, "\n".join(plain_lines), "\n".join(html_lines)


def format_status_lines(result: CheckResult, cfg: dict[str, Any]) -> str:
    lines = [
        f"檢查時間：{result.checked_at_hkt.strftime('%Y-%m-%d %H:%M:%S')} HKT "
        f"({result.engine}, {result.elapsed_sec:.2f}s)"
    ]
    targets_by_date = {t["date"]: t for t in cfg.get("targets", [])}

    for date_str in sorted(targets_by_date.keys()):
        if date_str in result.skipped_dates:
            lines.append(f"- {date_str}: 略過（{result.skipped_dates[date_str]}）")
            continue
        qcode = result.day_quota_codes.get(date_str, "?")
        periods = result.periods_by_date.get(date_str, [])
        wanted_set = {normalize_period_label(x) for x in targets_by_date[date_str].get("periods", [])}
        if not periods:
            lines.append(f"- {date_str} [quota-{qcode}]: 無可選時段")
            continue
        parts = []
        for p in periods:
            mark = "★" if p.label in wanted_set else ""
            state_txt = "有位" if p.bookable else ("抽籤" if p.ballot else "已滿")
            parts.append(f"{mark}{p.label}={state_txt}")
        lines.append(f"- {date_str} [quota-{qcode}]: " + " | ".join(parts))

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# State Machine & Reporting
# ---------------------------------------------------------------------------


def process_successful_check(
    cfg: dict[str, Any],
    state: dict[str, Any],
    result: CheckResult,
    logger: logging.Logger,
    allow_reports: bool = True,
    force_alert_if_open: bool = False,
) -> None:
    now = result.checked_at_hkt
    reporting = cfg.get("reporting", {})
    quiet = is_quiet_hours(now, reporting)

    state["total_checks"] = int(state.get("total_checks", 0)) + 1
    state["consecutive_failures"] = 0
    state["last_check_at"] = now.isoformat()
    state["last_ok_at"] = now.isoformat()
    state["last_status_summary"] = format_status_lines(result, cfg)

    if quiet:
        state["overnight"]["checks"] = int(state["overnight"].get("checks", 0)) + 1

    ping_healthchecks(cfg, logger, fail=False)

    current_keys = [h["key"] for h in result.available_wanted]
    prev_keys = list(state.get("last_available_keys", []))
    signature = "|".join(current_keys)

    if current_keys:
        logger.warning("🚨 偵測到目標放位：%s", ", ".join(current_keys))
        if quiet:
            releases = state["overnight"].setdefault("releases", [])
            releases.append(f"{now.strftime('%H:%M')} {', '.join(current_keys)}")
            state["overnight"]["releases"] = releases[-20:]

        is_new_release = set(current_keys) - set(prev_keys) != set()
        repeat_mins = int(reporting.get("repeat_available_alert_minutes", 5))
        last_alert_dt = parse_iso_dt(state.get("last_available_alert_at"))
        should_remind = (
            not is_new_release
            and state.get("acked_release_signature") != signature
            and (last_alert_dt is None or (now - last_alert_dt) >= timedelta(minutes=repeat_mins))
        )

        if is_new_release or should_remind or force_alert_if_open:
            title, plain_msg, html_msg = format_available_alert(
                result, is_reminder=(not is_new_release and not force_alert_if_open)
            )
            dispatch_alert(
                cfg,
                title=title,
                plain_message=plain_msg,
                html_message=html_msg,
                urgent=True,
                open_chrome=is_new_release,
                logger=logger,
                extra={"available": result.available_wanted},
            )
            state["last_available_alert_at"] = now.isoformat()
            if is_new_release:
                state["acked_release_signature"] = None
    else:
        logger.info("5 個目標時段目前全部已滿。\n%s", state["last_status_summary"])
        if prev_keys:
            logger.info("先前放位時段已重新額滿：%s", ", ".join(prev_keys))
        state["acked_release_signature"] = None

    state["last_available_keys"] = current_keys

    if not allow_reports:
        return

    # Overnight summary around 07:05 HKT
    summary_hm = str(reporting.get("overnight_summary_time_hkt", "07:05"))
    try:
        sh, sm = [int(x) for x in summary_hm.split(":")]
    except ValueError:
        sh, sm = 7, 5
    today_str = now.strftime("%Y-%m-%d")
    if (
        not quiet
        and (now.hour, now.minute) >= (sh, sm)
        and state.get("last_overnight_summary_date") != today_str
    ):
        ov = state.get("overnight", {})
        if int(ov.get("checks", 0)) > 0 or int(ov.get("failures", 0)) > 0:
            rel_list = ov.get("releases") or []
            rel_txt = "\n".join(f"• {r}" for r in rel_list) if rel_list else "（無目標時段放位）"
            plain_msg = (
                f"通宵監察總結（23:00–07:00 HKT）\n"
                f"總檢查：{ov.get('checks', 0)}｜失敗：{ov.get('failures', 0)}\n"
                f"通宵放位紀錄：\n{rel_txt}\n\n"
                f"最新狀態：\n{state['last_status_summary']}"
            )
            html_msg = (
                f"🌅 <b>港車北上通宵監察總結（23:00–07:00）</b>\n\n"
                f"📊 檢查次數：{ov.get('checks', 0)} ｜ 失敗：{ov.get('failures', 0)}\n"
                f"📋 <b>通宵放位紀錄：</b>\n{html_lib.escape(rel_txt)}\n\n"
                f"<pre>{html_lib.escape(state['last_status_summary'])}</pre>"
            )
            dispatch_alert(
                cfg,
                title="🌅 港車北上通宵監察總結",
                plain_message=plain_msg,
                html_message=html_msg,
                urgent=False,
                open_chrome=False,
                logger=logger,
            )
            state["last_heartbeat_at"] = now.isoformat()
        state["last_overnight_summary_date"] = today_str
        state["overnight"] = {"checks": 0, "failures": 0, "releases": []}

    # Routine 3-hour heartbeat (silent during 23:00–07:00 HKT; silent push on Telegram)
    hb_hours = float(reporting.get("heartbeat_interval_hours", 3))
    last_hb = parse_iso_dt(state.get("last_heartbeat_at"))
    if not quiet and hb_hours > 0 and (last_hb is None or (now - last_hb) >= timedelta(hours=hb_hours)):
        plain_msg = (
            f"定時狀態匯報（每 {int(hb_hours)} 小時）\n"
            f"累計檢查：{state['total_checks']}｜連續失敗：0\n\n"
            f"{state['last_status_summary']}"
        )
        html_msg = (
            f"💓 <b>港車北上監察定時回報</b>\n"
            f"📊 累計檢查：{state['total_checks']} ｜ 連續失敗：0\n\n"
            f"<pre>{html_lib.escape(state['last_status_summary'])}</pre>"
        )
        dispatch_alert(
            cfg,
            title="💓 港車北上監察正常運作中",
            plain_message=plain_msg,
            html_message=html_msg,
            urgent=False,
            open_chrome=False,
            logger=logger,
        )
        state["last_heartbeat_at"] = now.isoformat()


def process_failed_check(
    cfg: dict[str, Any],
    state: dict[str, Any],
    err: MonitorCheckError,
    logger: logging.Logger,
) -> None:
    now = now_hkt()
    reporting = cfg.get("reporting", {})
    quiet = is_quiet_hours(now, reporting)

    state["consecutive_failures"] = int(state.get("consecutive_failures", 0)) + 1
    state["last_check_at"] = now.isoformat()
    if quiet:
        state["overnight"]["failures"] = int(state["overnight"].get("failures", 0)) + 1

    logger.error(
        "檢查失敗 [%s] (連續第 %d 次)：%s",
        err.kind,
        state["consecutive_failures"],
        err.message,
    )
    ping_healthchecks(cfg, logger, fail=True)

    threshold = int(reporting.get("failure_alert_threshold", 3))
    immediate_kinds = {"DOM_CHANGED", "HTTP_BLOCK"}
    last_fail_alert = parse_iso_dt(state.get("last_failure_alert_at"))
    cooldown_ok = last_fail_alert is None or (now - last_fail_alert) >= timedelta(minutes=30)

    if (err.kind in immediate_kinds or state["consecutive_failures"] >= threshold) and cooldown_ok:
        ts = now.strftime("%Y-%m-%d %H:%M:%S HKT")
        plain_msg = (
            f"時間：{ts}\n"
            f"類型：{err.kind}\n"
            f"連續失敗次數：{state['consecutive_failures']}\n"
            f"原因：{err.message}"
        )
        html_msg = (
            f"⚠️ <b>港車北上監察異常 ({html_lib.escape(err.kind)})</b>\n\n"
            f"🕒 時間：{html_lib.escape(ts)}\n"
            f"❗ 連續失敗：{state['consecutive_failures']} 次\n"
            f"📝 原因：{html_lib.escape(err.message)}"
        )
        dispatch_alert(
            cfg,
            title=f"⚠️ 港車北上監察異常 ({err.kind})",
            plain_message=plain_msg,
            html_message=html_msg,
            urgent=(err.kind in immediate_kinds and not quiet),
            open_chrome=False,
            logger=logger,
        )
        state["last_failure_alert_at"] = now.isoformat()


def compute_sleep_seconds(cfg: dict[str, Any], consecutive_failures: int) -> int:
    base = int(cfg.get("check_interval_seconds", 300))
    jitter = int(cfg.get("jitter_seconds", 45))
    max_backoff = int(cfg.get("max_backoff_seconds", 1800))

    if consecutive_failures <= 0:
        low = max(60, base - jitter)
        high = base + jitter
        return random.randint(low, high)

    backoff = min(max_backoff, base * (2 ** min(consecutive_failures, 4)))
    return random.randint(int(backoff * 0.9), int(backoff * 1.1))


def main() -> int:
    load_dotenv(BASE_DIR / ".env")

    parser = argparse.ArgumentParser(
        description="港車北上「指定日子預約」只讀配額監察程式 (SC-727-2-102)"
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="設定檔路徑 (預設 config.json)")
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE_PATH, help="狀態檔路徑 (預設 state.json)")
    parser.add_argument("--engine", choices=["http", "browser"], default=None, help="查詢引擎：http（預設，免瀏覽器）或 browser（Playwright）")
    parser.add_argument("--once", action="store_true", help="只執行一次即時檢查並退出")
    parser.add_argument("--watch", action="store_true", help="持續定時監察模式（未指定 --once 時為預設）")
    parser.add_argument("--max-minutes", type=float, default=None, help="最長連續運行分鐘數（用於 GitHub Actions 接力模式，時間將到前會安全結束並保存狀態）")
    parser.add_argument("--heartbeat", action="store_true", help="搭配 --once 時亦執行定時心跳與 07:05 通宵總結（GitHub Actions 用）")
    parser.add_argument("--headed", action="store_true", help="搭配 --engine browser 顯示視窗除錯")
    parser.add_argument("--test-notify", "--test-alerts", dest="test_alerts", action="store_true", help="發送測試通知（不會連線官網）")
    parser.add_argument("--mark-booked", metavar="YYYY-MM-DD", help="標記某日已成功預約，停止該日警報")
    parser.add_argument("--unmark-booked", metavar="YYYY-MM-DD", help="取消某日已預約標記，恢復監察")
    parser.add_argument("--ack", action="store_true", help="確認目前放位警報，暫停重複提醒")
    parser.add_argument("--verbose", action="store_true", help="輸出詳細除錯紀錄")
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    logger = setup_logging(verbose=args.verbose)
    cfg = load_json(args.config)
    if args.headed:
        cfg["headless"] = False

    engine = args.engine or str(cfg.get("engine", "http"))
    state = load_json(args.state, default=default_state())
    for k, v in default_state().items():
        state.setdefault(k, v)

    if args.mark_booked:
        booked = set(cfg.get("booked_dates", []))
        booked.add(args.mark_booked)
        cfg["booked_dates"] = sorted(booked)
        save_json_atomic(args.config, cfg)
        logger.info("已將 %s 標記為完成預約。目前 booked_dates=%s", args.mark_booked, cfg["booked_dates"])
        return 0

    if args.unmark_booked:
        booked = set(cfg.get("booked_dates", []))
        booked.discard(args.unmark_booked)
        cfg["booked_dates"] = sorted(booked)
        save_json_atomic(args.config, cfg)
        logger.info("已取消 %s 的已預約標記。目前 booked_dates=%s", args.unmark_booked, cfg["booked_dates"])
        return 0

    if args.ack:
        sig = "|".join(state.get("last_available_keys", []))
        state["acked_release_signature"] = sig
        save_json_atomic(args.state, state)
        logger.info("已確認目前放位提醒（signature=%r），直至時段變更前不再重複提醒。", sig)
        return 0

    if args.test_alerts:
        ts = now_hkt().strftime("%Y-%m-%d %H:%M:%S HKT")
        logger.info("發送測試通知到已啟用渠道…")
        plain = f"時間：{ts}\nTelegram 連線與格式正常！（此為測試訊息，非實際放位）"
        html_msg = (
            "✅ <b>港車北上配額監察測試通知</b>\n\n"
            "Telegram Bot 連線與格式設定正常！（此為測試訊息，非實際放位）\n"
            f"🕒 測試時間：{html_lib.escape(ts)}\n\n"
            f'📱 <a href="{TERMS_URL}">iOS／手機直入（直達條款頁，免彈窗）</a>\n'
            f'💻 <a href="{TERMS_URL}">電腦 Chrome 直入（自動剔條款＋關彈窗＋預選）</a>\n'
            f'🔗 <a href="{ENTRY_URL}">官方主頁入口（後備）</a>'
        )
        dispatch_alert(
            cfg,
            title="✅ 港車北上配額監察測試通知",
            plain_message=plain,
            html_message=html_msg,
            urgent=False,
            open_chrome=False,
            logger=logger,
        )
        return 0

    stop_event = threading.Event()

    def _handle_sig(signum, _frame):
        logger.info("收到中止訊號 (%s)，正在安全退出…", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_sig)

    logger.info("=== 港車北上只讀監察啟動 (engine=%s) ===", engine)
    logger.info(
        "間隔：%ds (±%ds)｜已預約日子：%s｜狀態檔：%s｜上限：%s",
        cfg.get("check_interval_seconds", 300),
        cfg.get("jitter_seconds", 45),
        sorted(get_effective_booked_dates(cfg)),
        args.state,
        f"{args.max_minutes:.1f}m" if args.max_minutes else "無上限",
    )

    run_start_mono = time.monotonic()
    max_seconds = (args.max_minutes * 60.0) if args.max_minutes and args.max_minutes > 0 else None

    while not stop_event.is_set():
        try:
            cfg = load_json(args.config)
            if args.headed:
                cfg["headless"] = False
            engine = args.engine or str(cfg.get("engine", "http"))
        except Exception as exc:
            logger.warning("重新讀取 config.json 失敗，沿用舊設定：%s", exc)

        try:
            disk_state = load_json(args.state, default=default_state())
            state["acked_release_signature"] = disk_state.get("acked_release_signature")
        except Exception:
            pass

        try:
            result = run_readonly_quota_check(cfg, engine=engine, logger=logger)
            process_successful_check(
                cfg,
                state,
                result,
                logger,
                allow_reports=(not args.once or args.heartbeat),
                force_alert_if_open=(args.once and not args.heartbeat),
            )
            save_json_atomic(args.state, state)
        except MonitorCheckError as err:
            process_failed_check(cfg, state, err, logger)
            save_json_atomic(args.state, state)
            if args.once:
                return 2
        except Exception as exc:
            err = MonitorCheckError("UNEXPECTED", str(exc))
            process_failed_check(cfg, state, err, logger)
            save_json_atomic(args.state, state)
            if args.once:
                return 2

        if args.once:
            return 0

        active_now, _ = active_targets_for_now(cfg, now_hkt())
        if not active_now:
            logger.info("所有目標日子已完成預約或已過截止時間，監察程式自動結束。")
            return 0

        sleep_sec = compute_sleep_seconds(cfg, int(state.get("consecutive_failures", 0)))
        if max_seconds is not None:
            elapsed_total = time.monotonic() - run_start_mono
            if elapsed_total + sleep_sec >= max_seconds:
                logger.info(
                    "已運行 %.1f 分鐘，即將達本輪上限 (%.1f 分鐘)，安全結束並保存狀態供下一輪接力。",
                    elapsed_total / 60.0,
                    args.max_minutes,
                )
                return 0

        next_run = now_hkt() + timedelta(seconds=sleep_sec)
        logger.info("下一次檢查預計於 %s HKT（約 %d 秒後）", next_run.strftime("%H:%M:%S"), sleep_sec)
        stop_event.wait(timeout=sleep_sec)

    logger.info("監察程式已安全關閉。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
