"""Entry point: python -m scanner.main

Env vars:
  SLOT               pre-open | midday | pre-close | auto: name the run directly (still skips market holidays)
  CRON               the cron line that started the run (GitHub sets it via github.event.schedule)
  FORCE=1            run now, ignoring the schedule and market-holiday checks
  GMAIL_ADDRESS, GMAIL_APP_PASSWORD   Gmail account to send from (an app password, not your login)
  EMAIL_TO           where to send; defaults to GMAIL_ADDRESS. Comma-separate several.
  DRY_RUN=1          write out/report.html and out/golden_crosses.csv instead of emailing
"""
from __future__ import annotations

import logging
import os
import smtplib
import sys
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from . import config, dashboard, data, report, signals, universe

log = logging.getLogger("scanner")
ET = ZoneInfo("America/New_York")

# GitHub cron runs in UTC and ignores daylight saving, so each slot has two cron lines:
# one for EDT (UTC-4, summer) and one for EST (UTC-5, winter). Only the one matching
# New York's current offset goes ahead. Keep in sync with .github/workflows/scan.yml.
SCHEDULES = {
    "40 12 * * 1-5": ("pre-open", -4),   # 8:40 ET
    "40 13 * * 1-5": ("pre-open", -5),
    "40 16 * * 1-5": ("midday", -4),     # 12:40 ET
    "40 17 * * 1-5": ("midday", -5),
    "10 19 * * 1-5": ("pre-close", -4),  # 15:10 ET
    "10 20 * * 1-5": ("pre-close", -5),
}


def decide_slot(now_et: datetime, cron: str, force: bool) -> str | None:
    if force or not cron:
        return "manual"
    if cron not in SCHEDULES:
        log.info("unknown cron %r; running as manual", cron)
        return "manual"
    slot, offset = SCHEDULES[cron]
    current = int(now_et.utcoffset().total_seconds() // 3600)
    if current != offset:
        log.info("cron %r is for UTC%+d but New York is UTC%+d; skipping (the other line covers it)", cron, offset, current)
        return None
    return slot


def is_trading_day(now_et: datetime) -> bool:
    try:
        import exchange_calendars as xcals
        return bool(xcals.get_calendar("XNYS").is_session(now_et.date().isoformat()))
    except Exception as e:  # noqa: BLE001
        log.warning("calendar check failed (%s); assuming weekday = trading day", e)
        return now_et.weekday() < 5


def scan() -> tuple[pd.DataFrame, dict, list[str], dict]:
    members, warnings = universe.load()
    for t, name in config.WATCHLIST.items():
        members.setdefault(t, {"name": name, "indexes": []})
        members[t]["name"] = name
        members[t]["indexes"] = ["Index/ETF"]
    tickers = sorted(members)
    log.info("scanning %d tickers", len(tickers))

    prices = data.history(tickers)
    rows, filtered, no_data = [], 0, 0
    for t in tickers:
        df = prices.get(t)
        if df is None:
            no_data += 1
            continue
        res = signals.analyze(df["Close"], df.get("Volume"))
        if res is None:
            no_data += 1
            continue
        watch = t in config.WATCHLIST
        if not watch and (res["price"] < config.MIN_PRICE or (res["avg_volume"] or 0) < config.MIN_AVG_VOLUME):
            filtered += 1
            continue
        res.update(ticker=t, name_=members[t]["name"], indexes=", ".join(members[t]["indexes"]), is_watchlist=watch)
        rows.append(res)

    if rows:
        # "Days ago" counts trading days up to the newest date in the scan, so a ticker whose
        # feed lags a day can't call an old cross "today".
        import numpy as np
        ref = max(r["date"] for r in rows)
        stale = sum(1 for r in rows if r["date"] < ref)
        for r in rows:
            if r["status"] == "crossed":
                r["days_since_cross"] = int(np.busday_count(r["cross_date"], ref))
                if r["days_since_cross"] > config.RECENT_DAYS:
                    r["status"] = None
        if stale > len(rows) * 0.2:
            warnings.append(f"Yahoo's latest prices were a day or more behind for {stale:,} of {len(rows):,} tickers "
                            f"(newest data: {ref}). Treat this run's results with caution.")
    if no_data > len(tickers) * 0.3:
        warnings.append(f"Yahoo returned no usable data for {no_data:,} of {len(tickers):,} tickers; results may be incomplete.")
    stats = {"scanned": len(tickers), "filtered": filtered, "no_data": no_data}
    cols = ["ticker", "name_", "indexes", "is_watchlist", "status", "days_since_cross", "est_days_to_cross", "avg_volume"]
    return (pd.DataFrame(rows) if rows else pd.DataFrame(columns=cols)), stats, warnings, prices


def _smtp_send(msg: EmailMessage, sender: str, password: str) -> None:
    """Send through Gmail, trying the SSL port first and STARTTLS on 587 if Google drops the connection."""
    errors = []
    for port in (465, 587):
        try:
            if port == 465:
                s = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60)
            else:
                s = smtplib.SMTP("smtp.gmail.com", 587, timeout=60)
                s.ehlo()
                s.starttls()
            with s:
                s.ehlo()
                s.login(sender, password)
                s.send_message(msg)
            return
        except smtplib.SMTPAuthenticationError as e:
            raise SystemExit(f"Gmail rejected the sign-in for {sender} ({e.smtp_code}). The app password is wrong "
                             "or was made in a different Google account. Make a new one and update the "
                             "GMAIL_APP_PASSWORD secret.") from e
        except (smtplib.SMTPException, OSError) as e:
            log.warning("port %d failed: %r", port, e)
            errors.append(f"port {port}: {e!r}")
    raise SystemExit("Could not send through Gmail. " + "; ".join(errors))


def send(subject: str, body: str, csv_bytes: bytes) -> None:
    sender = os.environ["GMAIL_ADDRESS"].strip()
    # App passwords are shown with spaces; strip those and any stray line breaks from pasting.
    password = "".join(os.environ["GMAIL_APP_PASSWORD"].split())
    log.info("sending as %s (password: %d characters, expected 16)", sender, len(password))
    if not sender.endswith("@gmail.com") or " " in sender:
        log.warning("GMAIL_ADDRESS doesn't look like a Gmail address: %r", sender)
    if len(password) != 16 or not password.isascii():
        log.warning("GMAIL_APP_PASSWORD should be the 16 letters Google shows; this one is %d characters", len(password))
    to = [a.strip() for a in os.environ.get("EMAIL_TO", "").split(",") if a.strip()] or [sender]
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, sender, ", ".join(to)
    msg.set_content("This report is HTML; open it in an email client that shows HTML.")
    msg.add_alternative(body, subtype="html")
    msg.add_attachment(csv_bytes, maintype="text", subtype="csv", filename="golden_crosses.csv")
    _smtp_send(msg, sender, password)
    log.info("emailed %s", ", ".join(to))


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    now = datetime.now(ET)
    force = os.environ.get("FORCE") == "1"
    slot = os.environ.get("SLOT") or decide_slot(now, os.environ.get("CRON", ""), force)
    if slot == "auto":  # name the run from New York time
        slot = "pre-open" if now.hour < 10 else "midday" if now.hour < 14 else "pre-close"
    if slot is None:
        return 0
    if not force and not is_trading_day(now):
        log.info("%s is not a trading day; nothing to do", now.date())
        return 0

    results, stats, warnings, prices = scan()
    run_time = now.strftime("%a %b %d, %Y %I:%M %p ET")
    subject, body, csv_bytes = report.build(results, slot, run_time, stats, warnings)
    log.info(subject)

    if os.environ.get("DASHBOARD", "1") == "1":
        try:
            dashboard.build(results, prices, stats, warnings, slot, run_time)
        except Exception:  # noqa: BLE001 - the email matters more than the dashboard
            log.exception("dashboard build failed; sending the email anyway")
        if os.environ.get("DASHBOARD_URL"):
            body = body.replace("</body>", f'<p class="note"><a href="{os.environ["DASHBOARD_URL"]}">Open the '
                                "dashboard</a> for charts, news and the tracker.</p></body>")

    if os.environ.get("DRY_RUN") == "1" or not os.environ.get("GMAIL_APP_PASSWORD"):
        out = Path("out")
        out.mkdir(exist_ok=True)
        (out / "report.html").write_text(body)
        (out / "golden_crosses.csv").write_bytes(csv_bytes)
        (out / "subject.txt").write_text(subject)
        # Short version for an email body (top rows only); the full report goes along as an attachment.
        _, short, _ = report.build(results, slot, now.strftime("%a %b %d, %Y %I:%M %p ET"), stats, warnings,
                                   limit=int(os.environ.get("EMAIL_ROWS", 25)))
        (out / "email.html").write_text(short.replace("</body>", '<p class="note">Full lists: open the attached '
                                        'report.html or golden_crosses.csv.</p></body>'))
        log.info("dry run: wrote %s", out.resolve())
    else:
        send(subject, body, csv_bytes)
    return 0


if __name__ == "__main__":
    sys.exit(main())
