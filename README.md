# Golden Cross Scanner

Scans every US-listed stock (all of NASDAQ, NYSE and NYSE American, which covers the S&P 500, Nasdaq-100,
Dow 30 and Russell 2000) plus the TSX 60, the major indexes themselves and the index/sector ETFs (about 6,000 tickers,
around 6 minutes per run), for **golden crosses** (50-day SMA crossing above the 200-day SMA).
It emails you three times every trading day:

| Run | New York time |
|---|---|
| Before the open | 8:40 AM |
| Midday | 12:40 PM |
| Before the close | 3:10 PM |

Each email has two lists, for indexes/ETFs and for stocks:

- **Approaching a cross**: the 50-day is below the 200-day, within 1%, and the gap has been narrowing over the last
  5 trading days. Includes a rough estimate of the days until the cross.
- **Recently crossed**: the cross happened within the last 5 trading days and the 50-day is still above.
  Crosses that happened today are tagged.

The full results are attached as a CSV. Runs are skipped on weekends and NYSE holidays.

It runs on **GitHub Actions** (free for this usage), so it keeps working without your computer or Claude.

## Setup (about 5 minutes)

1. **Make a Gmail app password.** At https://myaccount.google.com/apppasswords create one named
   "Golden cross scanner". It needs 2-Step Verification turned on. Copy the 16-character password.
2. **Add repository secrets.** In this repo on GitHub, go to Settings → Secrets and variables → Actions →
   New repository secret, and add:
   - `GMAIL_ADDRESS`: the Gmail address that sends the email
   - `GMAIL_APP_PASSWORD`: the app password from step 1
   - `EMAIL_TO` (optional): where to send it, if different. Comma-separate several addresses.
3. **Test it.** Go to Actions → Golden cross scan → Run workflow. You should get an email within about 10–15 minutes.
   Tick "dry run" to skip the email and download the report from the run page instead.

The schedule then runs automatically on its own.

## Changing the settings

Settings are in `scanner/config.py`: moving-average lengths, the "approaching" %, the "recent" window,
the price/volume noise filter (by default stocks under $1 or under 100K average daily volume are skipped), and
the index/ETF watchlist. Run times are in `.github/workflows/scan.yml` and `scanner/main.py` (keep both in sync).

## Things to know

- **Data source:** Yahoo Finance daily prices via `yfinance`. The stock lists come from nasdaqtrader.com
  (every NASDAQ and NYSE listing) and Wikipedia (S&P 500, TSX 60). The Nasdaq-100, Dow 30 and Russell 2000
  (iShares) lists are used only to label each stock's indexes. If a source is down, the last saved list in
  `data/universe.json` is used, and the email says so when that changes what gets scanned.
- **Intraday runs** use the current price as today's close, so a cross shown at midday can still reverse by 4 PM.
  The pre-open run uses yesterday's close.
- **FinViz:** each US ticker links to its FinViz page (`fv`). FinViz isn't scraped, because its terms forbid
  automated access and its free data is delayed. Its moving averages match Yahoo's.
- **GitHub schedules can run 5–30 minutes late** at busy times. That's why the pre-close run starts at 3:10.
- GitHub pauses scheduled workflows in repos with no activity for 60 days. The scanner commits refreshed ticker
  lists, which usually keeps the repo active. If the emails stop, check the Actions tab for a re-enable button.

Not investment advice.

## Running locally

```bash
pip install -r requirements.txt
DRY_RUN=1 FORCE=1 python -m scanner.main   # writes out/report.html and out/golden_crosses.csv
python -m pytest
```

## Online dashboard

Every scan also writes `docs/data.json`, and the workflow publishes `docs/` to GitHub Pages at
`https://<your-username>.github.io/golden-cross-scanner/`. It shows the approaching and recently-crossed
lists with filters and search; per stock, a price chart with the 50/200-day lines before and after the
cross, the expected cross date, performance since the cross, recent news and the next earnings date
(flagged when within two weeks); a tracker of every stock ever flagged (`data/history.json`); and how often
"approaching" turned into a cross over the past year.

One-time setup: repo **Settings > Pages > Build and deployment > Source: GitHub Actions**.
