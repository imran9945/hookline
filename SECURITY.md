# Security

Please report a vulnerability privately through [GitHub's private reporting form](https://github.com/imran9945/hookline/security/advisories/new), not in a public issue.
Include the steps to reproduce it and what an attacker could do with it.

Only the latest version on `main` gets fixes.

## What Hookline protects

| Risk | What it does |
|---|---|
| A customer registers a private URL to read internal services | Every address is checked at the moment of connecting, so a DNS change after registration doesn't help. HTTPS only, ports 443 and 8443, no redirects |
| Someone forges or repeats a webhook | HMAC-SHA256 signature over the id, time and body |
| The database leaks | API keys are stored as hashes. Signing secrets are encrypted with a key that isn't in the database |
| One customer reads another's data | Every query is limited to the caller. Other people's ids answer 404, the same as ids that don't exist |
| A receiver is slow or sends endless data | One time limit for the whole exchange, and at most 2 KB of the reply is read |

## What it does not do

- Event data is stored as plain text. Encrypt the disk, and run `hookline prune` on a schedule.
- It does not terminate TLS. Put the API behind a reverse proxy.
