# Changelog

All notable changes to this extension are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). Versions before 1.0.0 are betas.

## [0.3.0] - Unreleased

Third beta: forward compatibility. Extensions are often never updated, so this version
understands a few things the SmartMixin server may say later. A server that says none of them
gets exactly the 0.2.0 behaviour.

### Added

- Update notice: when SmartMixin reports this version as outdated, one warning a day says so,
  with SmartMixin's message.
- SmartMixin can pace the catch-up and the history (2 to 600 seconds between requests) and
  limit how far back the history goes, for every station at once, without an update. The
  limit never shortens the catch-up after an outage, and never raises `backfill_days`. New
  records are not held back by the pacing.
- `/state` is read at least once a day, even when nothing fails, so the two items above reach
  every station (one more request a day). If that read fails, uploads go on and it is tried
  again an hour later.
- `client_unsupported`: when SmartMixin no longer accepts this version, the error says so,
  with SmartMixin's message, and asks to update the extension.
- Safety valve: if SmartMixin refuses the same records for more than 24 hours with an error
  code this version does not know (HTTP 400), they are sent in smaller requests and only the
  refused records are skipped (each one logged), so new records go out again. Records are
  skipped only when SmartMixin accepted others in the meantime: if it refuses everything,
  nothing is skipped. Once an error code has been seen refusing single records, later
  refusals with it are isolated at once. A 400 that does not come from SmartMixin (a proxy,
  an HTML page) is still retried as before.

### Changed

- "the server accepted ... but its reply was not JSON" is logged at most once an hour.
- The pause between two requests never exceeds its nominal length when the computer's clock
  is set back, and stopping WeeWX is honoured between two requests even when the server is
  slow.

## [0.2.0] - Unreleased

Second beta: history.

### Added

- History backfill. At first start, when SmartMixin has nothing from the station yet, the
  archive of the last `backfill_days` (default 365) is sent oldest first, then live posting
  starts. Archive records older than what SmartMixin already has (an upgrade from 0.1.0, a
  larger `backfill_days`, a restored archive) are sent once, newest first, while new records
  keep going out at least every 5 minutes. Restarts continue where the last run stopped.
- `backfill` (default `true`) and `backfill_days` (1 to 3650, default 365) options.
  `backfill = false` keeps the 0.1.0 behaviour.
- The startup log line says how far back history goes.
- Requests are at least 2 seconds apart (at most 30 a minute), including the chunks of one
  batch and the halves of a split request.
- `method_not_allowed` (HTTP 405) is a known server code: the log asks to check `server_url`.

### Changed

- With `backfill` on, the catch-up after an outage covers up to `backfill_days` instead of 7
  days.

## [0.1.0] - Unreleased

First beta.

### Added

- Uploads each new WeeWX archive record to a SmartMixin push station over HTTPS, as raw
  archive values in the archive's own unit system (SmartMixin converts).
- Resumes after any failure from the server's `/state`: missed records are re-read from the
  WeeWX archive and sent oldest first in batches of up to 500, then live posting resumes.
  Failed uploads are retried until SmartMixin accepts or refuses the records.
- Resumes at startup too, up to 7 days back. History older than what SmartMixin already has
  is not sent by this version.
- Follows the server's `Retry-After`, backs off from 1 to 30 minutes on network and server
  errors, splits requests the server finds too large, and never retries a batch the server
  refused for good.
- `exclude_fields`: archive fields that never leave the computer.
- `skip_upload`: dry run, with no network access at all.
- The upload key never appears in the WeeWX log: only its first four characters do.
- Supports WeeWX 5.0 and later on Python 3.7 and later. WeeWX 4.10 on Python 3 is best effort.
