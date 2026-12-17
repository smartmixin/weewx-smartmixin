# weewx-smartmixin

A [WeeWX](https://weewx.com) extension that uploads your station's archive records to a
[SmartMixin](https://smartmixin.io) push station.

Status: beta (0.3). License: GPL-3.0-only (see `LICENSE`).

## What it does

- Sends each new WeeWX **archive record** (not LOOP packets) to SmartMixin over HTTPS.
- Sends the values exactly as they are in your archive, in your archive's unit system
  (`usUnits` 1, 16 or 17). SmartMixin does the unit conversion. Nothing is rounded or
  recomputed on your computer.
- Sends your station's history the first time it starts: up to 365 days of archive records
  from your WeeWX database (`backfill_days`). See [History](#history-backfill).
- Does not lose records when SmartMixin cannot be reached: the extension waits, then re-reads
  the missed records from your WeeWX database and sends them, oldest first.
  See [When uploads fail](#when-uploads-fail).

## Requirements

- WeeWX 5.0 or later, on Python 3.7 or later.
- WeeWX 4.10 on Python 3 should work, but is not officially supported. Python 2 is not
  supported.
- A SmartMixin push station and its upload key.

## Get your upload key

1. In the SmartMixin app, add a push station for WeeWX.
2. The app shows the station's **upload key**: 24 letters and digits.
3. You can display the key again later from the station's settings, and replace it there
   (rotate) if it ever leaks.

The key only lets a device upload data to that one station. It cannot read anything and gives
no access to your SmartMixin account.

## Install

1. Download `weewx-smartmixin-X.Y.Z.zip` from the
   [latest release](https://github.com/smartmixin/weewx-smartmixin/releases/latest).
2. Install it from the file:

   ```shell
   weectl extension install weewx-smartmixin-X.Y.Z.zip
   ```

   With a Debian/RPM package install of WeeWX, use `sudo` and the configuration in `/etc/weewx`:

   ```shell
   sudo weectl extension install weewx-smartmixin-X.Y.Z.zip --config /etc/weewx/weewx.conf
   ```

   On WeeWX 5, `weectl` can also download the latest release itself, in place of steps 1 and 2:

   ```shell
   weectl extension install https://github.com/smartmixin/weewx-smartmixin/releases/latest/download/weewx-smartmixin.zip
   ```

   or, with a Debian/RPM package install:

   ```shell
   sudo weectl extension install https://github.com/smartmixin/weewx-smartmixin/releases/latest/download/weewx-smartmixin.zip --config /etc/weewx/weewx.conf
   ```

   On WeeWX 4.10: `sudo wee_extension --install weewx-smartmixin-X.Y.Z.zip` (4.10 cannot
   install from a URL).
3. Open `weewx.conf` and replace `replace_me` with your upload key:

   ```ini
   [StdRESTful]
       [[SmartMixin]]
           key = abcd2345efgh6789jkmn0pqr
   ```

4. Restart WeeWX, for example `sudo systemctl restart weewx`.

The log then shows a line like
`SmartMixin: version 0.3.0; uploading archive records to https://ingest.smartmixin.io/api/push/v1/weewx with key abcd...; excluded fields: none; history: up to 365 days`.
The history is sent first (see [History](#history-backfill)), then records are sent at each
archive interval.

Do not pass the key on the `weectl` command line: it would end up in your shell history.

## Configuration

All options go in `[StdRESTful]` `[[SmartMixin]]` of `weewx.conf`.

| Option | Default | What it does |
|---|---|---|
| `key` | `replace_me` | Your upload key. Case does not matter, and `O`, `I`, `L` are read as `0`, `1`, `1`. While it is `replace_me` or empty, nothing is sent. A key of the wrong length or with other characters stops the extension with an error in the log, before any request. |
| `exclude_fields` | (none) | Archive fields that are never sent, as exact WeeWX names separated by commas, e.g. `exclude_fields = lightning_distance, ET`. Names are case-sensitive (`UV`, `ET`). `dateTime`, `usUnits` and `interval` are always sent. |
| `enable` | `true` | `false` turns the extension off without removing it. |
| `timeout` | `15` | Seconds to wait for SmartMixin to answer, from 5 to 120. |
| `log_success` | as WeeWX's `log_success` | Log each upload. |
| `log_failure` | as WeeWX's `log_failure` | Log temporary failures (network, server busy). Errors that need you to act are always logged. |
| `data_binding` | `[StdArchive]` `data_binding`, else `wx_binding` | The database to read missed records from. |
| `backfill` | `true` | Send the history of your archive (see [History](#history-backfill)). `false` sends no history: only records archived from now on, and a catch-up of at most 7 days after an outage. |
| `backfill_days` | `365` | How far back the history goes, in days, from 1 to 3650. Any other value stops the extension with an error in the log, even with `backfill = false`. |
| `skip_upload` | `false` | Dry run: log what would be sent, make no network request at all. The history is not simulated. |
| `server_url` | `https://ingest.smartmixin.io/api/push/v1/weewx` | Only for testing. Must be `https://` (plain `http://` is accepted for `localhost` only). |

Example, for a station whose lightning distance readings are not reliable:

```ini
[StdRESTful]
    [[SmartMixin]]
        key = abcd2345efgh6789jkmn0pqr
        exclude_fields = lightning_distance
```

WeeWX's own uploader options `max_tries`, `retry_wait`, `post_interval`, `stale` and
`max_backlog` do not apply: this extension does not give up on a record after a number of
tries. It keeps trying until SmartMixin accepts the record or refuses it.

## History (backfill)

With `backfill = true` (the default), the extension also sends the records already in your
WeeWX database, up to `backfill_days` back (365 by default).

- **First start.** When SmartMixin has no record from your station yet, the extension sends
  the history first, oldest first, in batches of up to 500 records, at least 2 seconds
  apart, then starts sending new records. A year of 5-minute records takes roughly 10
  minutes; with a 1-minute archive interval, roughly an hour. The log says when it starts:
  `sending history from <date> to <date> (oldest first, up to N records, about M minutes)`.
- **Meanwhile, in the app.** The station's latest reading is the newest record sent so far,
  so for those minutes it can show old values, until the history reaches the present. Older
  days get their daily summaries when SmartMixin processes the data overnight.
- **Upgrading from 0.1, or a larger `backfill_days`.** Records older than the oldest one
  SmartMixin has are sent once, newest first, after any missed recent records. New records
  keep going out at least every 5 minutes while this runs.
- **Restarts are safe.** Stopping WeeWX in the middle of the history loses nothing: the
  extension asks SmartMixin how far it got and continues from there. At most the batch that
  was being sent goes out again, and SmartMixin ignores the records it already has. Raising
  `backfill_days` later sends the extra days.
- **What is not sent.** Gaps inside a period SmartMixin already has are not refilled. Records
  dated before 1 January 2000 are refused by SmartMixin. A batch SmartMixin refuses is not
  sent again (only the very oldest batch of an upgrade's history is tried once more at the
  next restart).
- **Extra fields.** Fields SmartMixin does not use, such as `altimeter`, `cloudbase`,
  `maxSolarRad` or `windrun`, are kept for about a week only. For older history, only the
  values SmartMixin uses are kept.
- `exclude_fields` applies to the history too.

## When uploads fail

Your WeeWX database is the queue. Every archive record is stored there before the extension
sees it, so an outage does not lose records, within the limits below.

- When an upload fails, the extension stops sending and waits: what SmartMixin asks
  (`Retry-After`), or from 1 minute up to 30 minutes on network or server errors.
- It then asks SmartMixin for the newest record it has, reads everything newer from your
  database, and sends it oldest first, in batches of up to 500 records a few seconds apart.
  Then it goes back to sending each new record.
- The same happens when WeeWX starts, so a restart during an outage loses nothing either.
- It catches up at most `backfill_days` back (**365 days** by default). With
  `backfill = false`, it catches up at most **7 days** back, and until SmartMixin has received
  a first record from your station, only the records archived since WeeWX last started.
- It also sends records dated up to 1 hour ahead of your computer's clock, for station
  consoles whose clock runs a little fast. SmartMixin refuses records more than 1 hour in
  the future (`future_timestamp`): keep the station and computer clocks right.
- A batch SmartMixin refuses (`invalid_payload`, `future_timestamp`) is not sent again; the
  log says why. Any other error, including an HTTP 400 from a proxy on the way, is retried.
- If SmartMixin keeps refusing the same records for more than 24 hours with an error this
  version does not know, the extension sends them in smaller requests and skips only the ones
  still refused, each with an error in the log. New records then go out again, and later
  records refused with the same error are skipped without waiting another day. If SmartMixin
  refuses every record it is sent, nothing is skipped: the records stay in your archive and
  are sent once SmartMixin accepts them. The 24 hours start again when WeeWX restarts.

## What SmartMixin can adjust

Nothing to configure here. Each time the extension asks SmartMixin where to resume (at
start, after any failed upload, and at least once a day; if that daily request fails, uploads
go on and it is tried again an hour later), SmartMixin may tell it

- to leave more time between the requests of a catch-up or of the history (up to 10
  minutes). New records are not held back.
- to send less history than `backfill_days` for now, when its servers are busy. This never
  raises `backfill_days` and never shortens the catch-up after an outage. The older history
  is sent when the limit is lifted, except the part a first start had not reached yet when
  the limit came: that part is not sent.
- that a newer version of the extension is available: a warning in the log, at most once a
  day, with SmartMixin's message.

## Log messages

Each message starts with `SmartMixin:`. The key never appears in the log: only its first four
characters do.

| Server code | Meaning | What to do |
|---|---|---|
| `unknown_key` | SmartMixin does not know this key (mistyped, rotated, or the station was deleted). The extension checks again every hour. | Copy the key again from the app into `weewx.conf`, then restart WeeWX. |
| `protocol_mismatch` | This SmartMixin station already receives data another way, e.g. from WeeWX's built-in Weather Underground uploader pointed at SmartMixin. One station takes one kind of upload. | Create a new SmartMixin station for this extension. |
| `insecure_transport` | The upload did not arrive over HTTPS. | Remove `server_url` from `weewx.conf`. |
| `push_stations_disabled` | Uploads are paused on SmartMixin's side. | Nothing. The extension resumes by itself and sends what was missed. |
| `throttled` | Too many requests for this key in a minute. | Nothing; it waits a minute. If it keeps happening, check that only one WeeWX uses this key. |
| `too_many_failures` | Too many wrong keys from your internet address. | Check the key. The extension waits 10 minutes. |
| `invalid_payload` | SmartMixin could not use the records sent. They are skipped. | If it repeats, run with `debug = 3` (it logs what is sent) and contact SmartMixin with the log. |
| `future_timestamp` | Records dated in the future (more than an hour ahead). | Fix the computer's clock: is NTP running? |
| `too_many_records` | A request was too large. The extension splits it and continues. | Nothing. |
| `method_not_allowed` | The server does not take uploads at this address (HTTP 405). The extension checks again every hour. | Remove `server_url` from `weewx.conf`, or fix it. |
| `client_unsupported` | SmartMixin no longer accepts this version of the extension. The extension checks again every hour. | Update the extension (see [Upgrade and uninstall](#upgrade-and-uninstall)), then restart WeeWX. |

Other messages:

- `the server's TLS certificate could not be verified`: check the computer's date and time,
  and that its CA certificates are up to date (`ca-certificates` package).
- `this computer's clock is N seconds ahead of SmartMixin's`: check NTP.
- `the server did not keep everything: ...`: some values were refused (for example out of
  range). The field names are WeeWX's. Shown at most once an hour.
- `sending history from ... to ...`: the history starts (see [History](#history-backfill)).
  With `log_success`, `history: N records sent so far, down to ...` follows every 20
  batches, and `history sent: ...` or `caught up ...` when it is done.
- `update available: ...`: a newer version of the extension is available. Nothing stops
  working; update when you can (see [Upgrade and uninstall](#upgrade-and-uninstall)).
- `SmartMixin limits the history to N days for now`: see
  [What SmartMixin can adjust](#what-smartmixin-can-adjust).
- `the server has refused record ... for more than 24 hours ...; skipped`: see
  [When uploads fail](#when-uploads-fail). Updating the extension may help.
- `the server does not report its oldest record; history before ... is not sent`: the
  SmartMixin server is older than this extension. Records older than what SmartMixin has are
  not sent; everything else works.

## Privacy

- Only archive fields are sent, minus `exclude_fields`. Excluded fields never leave your
  computer. Excluding a field does not delete what was already sent.
- On the SmartMixin map, a public station shows its outdoor data and lightning. You can make
  the station private in the app.
- SmartMixin can also hide fields on its side; that is separate from `exclude_fields` here.

## Security

- `weectl debug` hides the `key` option in its report. Still, do not post your `weewx.conf`
  publicly.
- Each time `weectl` changes `weewx.conf` (installing, upgrading or uninstalling an
  extension), it first saves a copy as `weewx.conf.<date and time>` next to it. The copies
  made after you entered the key contain it, and `weectl` does not remove them. Delete
  them, or treat them like `weewx.conf`.
- If the key leaks, rotate it in the app, paste the new one in `weewx.conf` and restart WeeWX.
  The old key stops working at once.
- The extension only talks HTTPS, verifies the server certificate, and does not follow
  redirects, so the key is never sent anywhere else.

## Upgrade and uninstall

- Upgrade: install the new zip the same way. Your `[[SmartMixin]]` settings, key included,
  are kept.
- Uninstall: `weectl extension uninstall smartmixin`. This removes the whole `[[SmartMixin]]`
  section, **including the key**, from `weewx.conf`. The backup copy `weectl` saves first,
  `weewx.conf.<date and time>`, still contains the key: delete it (see [Security](#security)).

## Development

The whole extension is `bin/user/smartmixin.py`; `install.py` is the `weectl` installer.

```shell
pip install "weewx==5.4.0" --no-deps
pip install -r requirements-test.txt
pytest
```

- Tests never reach a real server: they use a fake server, and a real HTTP server on
  127.0.0.1 for the wire tests.
- `python tools/build_zip.py` writes `dist/weewx-smartmixin-X.Y.Z.zip`.
- CI (`.github/workflows/ci.yml`) runs ruff, the tests on Python 3.7 to 3.13 with WeeWX
  5.0.2, 5.4.0 and 5.6.0, a best-effort WeeWX 4.10.2 job, and installs the zip with `weectl`
  into a fresh station (`tools/check_install.sh`).
- Releasing: `VERSION` must be the same in `install.py` and `bin/user/smartmixin.py`, and the
  version's section in `CHANGELOG.md` must be dated. Then push a `vX.Y.Z` tag on a master commit.
  `.github/workflows/release.yml` runs the whole CI, checks the tag against `VERSION` and the
  CHANGELOG, publishes a GitHub Release with the zip, then installs it from its download URLs.
- `tests/fixtures/ingest_contract_weewx.json` is a copy of the `protocols.weewx` block of the
  backend's `ingest_contract.json`. When the backend contract changes, update the copy in the
  same change; `tests/test_contract.py` checks the extension against it.

## Support and security

- Bugs and questions: [GitHub issues](https://github.com/smartmixin/weewx-smartmixin/issues).
  Logs are safe to share: the extension only ever logs the first four characters of the key.
  Never paste the key itself, or your `weewx.conf`.
- Security problems: see [SECURITY.md](SECURITY.md), not a public issue.

## License

GPL-3.0-only. See `LICENSE`.
