# Contributing

Bug reports and small, focused pull requests are welcome. For anything larger, open an issue first so we can agree on the approach.

## Set up

```
uv sync
docker run -d -p 5432:5432 -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=hookline_test postgres:17-alpine
```

## Before you open a pull request

```
make check
```

CI runs the same commands. A bug fix should come with a test that fails without it.

Tests run against a real PostgreSQL and a real HTTP server. Please don't mock either.

Never edit a migration that has been released. Add a new file instead.
