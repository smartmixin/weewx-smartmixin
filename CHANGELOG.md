# Changelog

All notable changes to this extension are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). Versions before 1.0.0 are betas.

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
