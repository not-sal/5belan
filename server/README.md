# 5belan server (web version)

The web version of 5belan: invite-only accounts, chats with DeepSeek in the browser, uploads, generated files, memory,
and sync with the desktop app (5belan 2.50.0 and newer). Meant to run behind Cloudflare Tunnel.

## Build

```sh
docker build -t 5belan-server:1.0.0 .
```

linux/amd64, `python:3.13-slim` base, no compilers in the final image.

## Run (compose)

```yaml
services:
  5belan:
    image: 5belan-server:1.0.0
    user: "10001:10001"
    read_only: true
    tmpfs: ["/tmp:size=512m,noexec"]
    volumes: ["belan-data:/data"]
    environment:
      BELAN_BASE_URL: https://5belan.not-sal.com
      BELAN_DATA_ROOT: /data
      BELAN_LISTEN: 0.0.0.0:8080
      BELAN_TRUST_PROXY: cloudflare
      BELAN_MASTER_KEY_FILE: /run/secrets/belan_master_key
      BELAN_SESSION_KEY_FILE: /run/secrets/belan_session_key
      TZ: Asia/Riyadh
    secrets: [belan_master_key, belan_session_key]
    healthcheck: { test: ["CMD", "/app/healthcheck"], interval: 30s, timeout: 5s, retries: 3 }
```

Generate each key once on the server: `openssl rand -base64 32 > belan_master_key` (same for `belan_session_key`).

## Configuration

| Var | Default | Meaning |
|---|---|---|
| `BELAN_BASE_URL` | `http://localhost:8080` | public address, used in invite and reset links |
| `BELAN_DATA_ROOT` | `/data` | the only persistent state |
| `BELAN_LISTEN` | `0.0.0.0:8080` | |
| `BELAN_TRUST_PROXY` | (empty) | `cloudflare`: client IP from `CF-Connecting-IP` only |
| `BELAN_MAX_UPLOAD_MB` | `95` | Cloudflare free plan rejects bodies over 100 MB |
| `BELAN_LOG_LEVEL` | `info` | JSON lines on stdout, never message text, file contents or secrets |
| `BELAN_ALLOW_PRIVATE_EGRESS` | `false` | the app only calls api.deepseek.com in 1.0.0; the guard is there for later features |
| `BELAN_MAX_JOBS` | `6` | replies written at the same time on the whole server (2 per user) |
| `BELAN_MASTER_KEY_FILE` | required | 32 random bytes, base64. Encrypts users' DeepSeek keys and 2FA secrets (AES-256-GCM) |
| `BELAN_MASTER_KEY_OLD_FILE` | | previous master key, only for `belan-admin rotate-master-key` |
| `BELAN_SESSION_KEY_FILE` | required | signs session ids and the signup 2FA secret |
| `BELAN_SHARED_DEEPSEEK_KEY_FILE` | | optional: one DeepSeek key for users who did not add their own |

## Data layout

```
/data/system/belan.db          SQLite (WAL): users, invites, reset links, sessions, devices, audit
/data/users/<user-id>/         chats/<chat-id>.json, memory.md, settings.json, files/, tombstones.json
```

User ids are opaque (`u` + 16 hex). Every JSON file is written atomically (temp file, fsync, rename).
For a consistent database copy use `belan-admin backup --to /data/backup-staging/belan.db` (SQLite online backup).
The app refuses to start on a data schema newer than it knows.

## First admin and emergencies

```sh
docker compose exec 5belan belan-admin invite --admin     # one-time invite link for the owner (7 days)
docker compose exec 5belan belan-admin reset <username>   # new password + new 2FA code (24 h link)
docker compose exec 5belan belan-admin disable <username>
docker compose exec 5belan belan-admin users
docker compose exec 5belan belan-admin rotate-master-key
docker compose exec 5belan belan-admin backup --to /data/backup-staging/belan.db
```

## HTTP

- `GET /healthz`: 200 `{"ok":true}`, no auth, no database work. `GET /readyz`: 503 until started.
- Replies stream over SSE with a comment every 15 s. A dropped connection can resume (`?from=N`), and the reply keeps
  being written on the server even with no browser open.
- Sessions: `__Host-belan_s` cookie (Secure, HttpOnly, SameSite=Lax), CSRF header on every change, CSP without inline scripts.
- Rate limits per IP and per account; an account locks for 15 minutes after 10 failed logins.
- `/api/sync/*`: the desktop app, with a per-device token (`Authorization: Bearer bd_…`), stored hashed, revocable.
