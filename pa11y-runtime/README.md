<h1 align="center">Pa11y image runtime</h1>

<p align="center"><strong>The pinned Pa11y build manifest that the Aelira Core API images install.</strong></p>

<p align="center">
  <a href="../scripts/smoke_pa11y_runtime.py">Smoke check</a> ·
  <a href="../README.md">Aelira Core README</a>
</p>

> **Not a published package.** The production and development API images install this private build manifest with `npm ci`. It is not a separately published package.

## Pinned versions

| Component | Version |
|---|---|
| Pa11y | 10.0.0 |
| Puppeteer (resolved) | 25.19.0 |
| @pa11y/html_codesniffer (scoped, was `html_codesniffer` in Pa11y 9) | 2.6.0 |
| `@puppeteer/browsers` (exact override) | 3.3.0 |
| Node | 22.12 or newer required by the override; the images use pinned Node 26, at 26.12.1 or later |

## Why the override exists

The exact `@puppeteer/browsers` 3.3.0 override matches Puppeteer 25.19.0's own pinned version and keeps the older FTP and ZIP downloader dependency chain out of the lock. It requires Node 22.12 or newer. Pa11y 10 also removed the need for the former `zod` override: `chromium-bidi` 157.0.8090-0 requires zod `^4.6.5` natively, so GHSA-mrhx-c7xc-m3w5 is satisfied by requirement, not force.

The API uses its installed Chromium, the Chrome for Testing build pinned in [`scripts/chrome-for-testing.json`](../scripts/chrome-for-testing.json), with browser downloads disabled. Optional downloader peers are intentionally absent from the lock.

## Changing the override

A change to this override requires all of the following:

- a clean locked installation
- an advisory audit
- successful native builds on both supported architectures

Both Dockerfiles run `scripts/smoke_pa11y_runtime.py` as the final non-root user. It exercises the real Pa11y CLI and the guarded HTML_CodeSniffer consumer against Chromium, and it also rejects the excluded FTP and ZIP packages.

These checks prove bounded runtime compatibility, not accessibility conformance.
