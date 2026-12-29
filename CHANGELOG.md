# Changelog

This project follows [semantic versioning](https://semver.org).

## 1.0.0 (2026-12-30)

First release.

- Events with idempotency keys, sent to every endpoint that wants them
- Signed requests that follow the Standard Webhooks specification
- Retries with growing delays, `Retry-After`, and dead deliveries that can be replayed
- Any number of workers over one PostgreSQL queue, with takeover when a worker dies
- Protection against URLs that point into the private network
- Web console, Docker setup and command line
