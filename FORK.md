# Snuggerdog fork: thermostat history

This fork adds server-side history recording and `GET /api/history` (see the
README's Control API section), which the Rest Thermostat app's History tab
uses. Everything else is upstream NoLongerEvil-SelfHosted.

## Image

Every push to `feature/thermostat-history` runs the tests, then publishes a
multi-arch (amd64/arm64) image:

- `ghcr.io/snuggerdog/nolongerevil-selfhosted:history` (latest build of the branch)
- `ghcr.io/snuggerdog/nolongerevil-selfhosted:history-<sha>` (pinned build)

To switch an existing install, change only the image. Keep your data volume:
the `history` table is created on startup and existing data is untouched.

```yaml
services:
  nolongerevil:
    image: ghcr.io/snuggerdog/nolongerevil-selfhosted:history
```

History starts recording when this image first runs. Optional settings:
`HISTORY_ENABLED` (default `true`) and `HISTORY_RETENTION_DAYS` (default `10`).

GHCR packages start private. To pull without logging in, set the package's
visibility to Public under GitHub → Your profile → Packages →
nolongerevil-selfhosted → Package settings.
