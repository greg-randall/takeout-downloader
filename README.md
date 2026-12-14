# takeout-downloader

Downloads a big Google Takeout export (hundreds of ~2 GB zip parts) by clicking each part's Download button in your own Chrome, one after another, saving straight into a folder you choose. Finished parts are skipped, so you can stop and re-run at any time.

This project is not affiliated with, endorsed by, or sponsored by Google. "Google", "Google Takeout" and "Chrome" are trademarks of Google LLC, used here only to say what the tool works with.

## How it works

`takeout_driver.py` uses Playwright to attach to a Chrome you started with a remote-debugging port. It reads the list of parts from the Takeout download page, clicks Download on the next missing one, and watches the output folder to see what is finished, what is still downloading and how fast. If Google asks you to sign in again, it waits for you, or types the password from `.env` if you pass `--auto-signin`.

Chrome writes each part to the output folder as `<name>.crdownload` and renames it to `<name>` when it completes. Most parts are `takeout-*.zip`, but the page can also list large single files (for example a `.MOV` video) that are not zipped; they are handled the same way, by the name the page gives. A part counts as done only if a file with its name exists and its size equals the byte size the page lists for that part. A file with the right name and the wrong size is never re-clicked (that would create a `(1)` duplicate); the script stops and tells you.

## Requirements

- Windows, Google Chrome, Python 3 with `playwright`, `python-dotenv` and `tqdm`
- The output folder must already exist, on a drive that stays connected for the whole run

```
python3 -m pip install playwright python-dotenv tqdm
```

No `playwright install` is needed, because it attaches to your Chrome rather than launching its own browser. Install into the same Python you run the script with: `python` and `python3` can be different installs on one machine, and a library installed for one is invisible to the other.

## Start Chrome with the debugging port

Chrome has to be fully closed first. If any Chrome process is still running, even one hidden in the system tray, the new window joins it and ignores the debugging port. Closing the windows is often not enough, so end every Chrome process from PowerShell. This closes all your Chrome windows, including your normal browsing, so save anything you need first:

```
Stop-Process -Name chrome -Force -ErrorAction SilentlyContinue
```

Check that none are left (this should print nothing):

```
Get-Process chrome -ErrorAction SilentlyContinue
```

Then start Chrome with the debugging port:

```
& "C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir="C:\chrome-takeout-profile"
```

- Recent Chrome refuses the debugging port on your normal profile, so `--user-data-dir` must point at a separate folder. It is created on first use and keeps your sign-in between runs.
- In that window, sign in to Google and open the export's download page (the page that lists the parts). Leave that tab open.
- The first time, Chrome may ask to allow `takeout.google.com` to download multiple files. Click Allow.

## Run it

```
python3 takeout_driver.py --output-folder "<folder to save into>"
```

Try one file first:

```
python3 takeout_driver.py --output-folder "<folder to save into>" --limit 1
```

| Option | Meaning |
|---|---|
| `--output-folder` | Required. Where Chrome saves, and the folder the script reads to see what is done. No default. |
| `--max-inflight N` | Downloads running at once. Default 1. On the connection this was developed on, total speed stayed at about 7 MB/s whether 1, 2 or 3 downloads ran, so more at once did not help. |
| `--limit N` | Stop after N clicks. 0 means no limit. |
| `--auto-signin` | Type `TAKEOUT_PASSWORD` from `.env` when Google asks you to sign in. |
| `--env-file` | Path to the `.env` file. Default: next to the script. |
| `--signin-delay-min`, `--signin-delay-max` | Random wait, in seconds, before typing the password. Default 10 to 20. |
| `--signin-wait` | How long to wait for a sign-in. Default 900 s. |
| `--start-timeout` | How long to wait for a click to start a download. Default 90 s. |
| `--stall-min` | Stop if a download has had no new bytes for this many minutes. Default 45. A slow but moving download, however large, never trips it. |
| `--log-dir` | Where the logs go. Default `logs/` next to the script. |
| `--click-gap` | Seconds between clicks. Default 3. |
| `--cdp` | Chrome's debugging address. Default `http://127.0.0.1:9222`. |

While it runs, the bottom of the terminal shows an overall progress bar in bytes with an estimated time remaining, and under it one bar per file that is downloading right now, with its own speed. A file's bar disappears when the file finishes. The overall estimate uses the average speed since the run started, so time spent waiting on sign-ins is included. A file whose `.crdownload` has not grown for two minutes is flagged as possibly stalled. Other messages (what it clicked, sign-in prompts, errors) print above the bars. Stop it with Ctrl+C; Chrome and any downloads already running are left alone.

## Auto sign-in (optional)

Google asks you to sign in again every few downloads. To have the script type the password: copy `.env.example` to `.env`, put your password after `TAKEOUT_PASSWORD=` with no quotes, and pass `--auto-signin`. `.gitignore` excludes `.env`, but check `git status` before any commit.

It makes one attempt per prompt. If a password field is still showing 20 s after submitting, it turns itself off for the run so a wrong password cannot lock the account, and waits for you. It cannot handle 2-step verification or an account chooser; it leaves those to you. With `--verbose` it also logs the page's inputs and buttons (never field values) before typing. Turn it on if Google changes the sign-in page and typing stops working. The password field is found by `type="password"` and submitted with Enter. This has been tried on one personal account over a handful of prompts, so treat it as lightly tested.

## Logs

Every run writes into `logs/` (git-ignored):

- `driver-<date>-<time>.log` has everything the console printed, plus a quiet heartbeat line every minute (parts complete, files downloading, combined speed) and every HTTP error from Google. 401, 403, 429 and 5xx also print on the console.
- `parts.csv` gets one row per part that finished while the script was watching: click time, first seen downloading, finished, seconds, and average MB/s. A part that was already downloading when the script started has no click time, and its speed covers only the part it saw, so ignore that row's speed.
- `stop-<date>-<time>.json` is written whenever the script stops without finishing, including a crash or Ctrl+C. It has the reason, the arguments, the last 60 log lines, the download folder status, and each open tab's URL and title with the query string removed. Takeout and sign-in tabs also get a `stop-<date>-<time>-tabN.png` screenshot.
- Each sign-in prompt line says how long ago the previous one was and how many parts finished since.

The password is never logged. Screenshots of a sign-in page can show your account email, so look before sharing anything from `logs/`. A screenshot shows the page only, not Chrome's own toolbar, so a "downloads blocked" bar will not appear in it.

## Troubleshooting

- **`Cannot attach to Chrome`**: Chrome was not started with the command above, or an ordinary Chrome process was already running and swallowed it. End every Chrome process with the `Stop-Process` command above and start it again.
- **`No open tab on takeout.google.com with download rows`**: open the export's download page in that Chrome window.
- **`No download started within 90s`**: look in Chrome for a sign-in page or an "allow multiple downloads" prompt, and check `chrome://downloads`. The script stops rather than clicking more.
- **A GUID-named file appears in `%TEMP%\playwright-artifacts-*`**: the download-behaviour override did not take effect. Do not close Chrome until it finishes, then move it into the output folder under the right part name.
- **It stops on a size mismatch**: a file with a part's name is the wrong size (an interrupted or damaged download). Check it or delete it, then run again.
- **A part will not resume in Chrome**: cancel it, delete any leftover `.crdownload` for it from the output folder, and run the script again. A leftover partial is treated as "already downloading" and skipped.
- **A download is paused**: the script only sees file sizes, so a paused `.crdownload` counts as in flight. Resume it or delete it.

## Disclaimer and license

It only clicks the same Download buttons you would click, in your own signed-in Chrome, but Google can change the Takeout page at any time and this may stop working, and you are responsible for following Google's terms for your account. The software is provided as is, with no warranty. If you use `--auto-signin`, your password sits in a plain-text `.env` file on your machine.

Released under the MIT License; see `LICENSE`.
