# Security policy

BrightBlind listens to a person's conversations and looks through their glasses. A security bug here can expose
what a blind or low vision wearer said, saw and remembered, so we treat reports about it as urgent.

## Reporting a vulnerability

Report privately: open the repository's **Security** tab and choose **Report a vulnerability**. Please do not file a
public issue or pull request for a security problem. Include what you found, how to reproduce it, and what an
attacker could reach. We aim to reply within three working days.

## What the coordinator (`backend/`) protects, and how

| Surface | Protection |
| :--- | :--- |
| Device relay, `/ws` | A separate token for the band and the glasses (`BAND_RELAY_TOKEN`, `GLASSES_RELAY_TOKEN`, 24+ characters). A band token cannot connect as the glasses. Messages are size-limited and allow-listed per role. |
| Dashboard and API, `/api/*` | `DASHBOARD_TOKENS` (comma-separated, 24+ characters each), compared in constant time. POST requests from a foreign browser origin are refused. |
| Network binding | The server refuses to listen on a non-loopback address unless every token above is set. |
| Stored files | Clips and session logs are served by plain file name only, so a request cannot leave its folder on any OS. |
| Browser | Strict Content-Security-Policy, `no-store`, `nosniff`, no referrer, no framing. |
| Container | Non-root user, read-only root filesystem and dropped capabilities in `compose.yaml`; HTTPS through Caddy. |
| Model input | Speech, image text and memories are passed to Gemini as untrusted evidence, never as instructions. |

`/healthz` and `/readyz` need no token. They reveal the build, and the names (never the values) of missing
provider keys.

## Keeping a deployment safe

- Generate tokens with `python3 -c "import secrets; print(secrets.token_urlsafe(32))"` and keep them out of the repository.
- Rotate a token by changing it on the server and in the app; relays reconnect with the new one.
- Set `SESSION_LOG_DAYS` and use `/api/data/erase` as described in [docs/PRIVACY.md](docs/PRIVACY.md).
- Dependabot opens weekly update pull requests; merge security updates promptly.
