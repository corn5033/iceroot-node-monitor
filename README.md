# IceRoot Heartwood Node Monitor & Alert Bot

Zero-dependency real-time web dashboard and alerting tool for **IceRoot Heartwood Core** (`v0.2.2+`) relay and forger operators.

Built with Python 3 standard library only and precompiled Tailwind CSS v4 (`static/app.css`) — no runtime `pip install`, no runtime `node_modules`, no external CDN dependencies. Runs out of the box on Ubuntu/Debian VPS, Windows 11 + WSL2, and macOS.

### Developing CSS (Optional)

`static/app.css` is prebuilt and committed, so end users only need Python 3. To edit styles in `src/input.css` or `static/index.html`:

```bash
npm install
npm run build:css
```

## Features

- **Live Chain & Sync Metrics:** Block height, target height, sync progress bar, finalized height, finality lag, block freshness, and sync speed from `POST /api/network/status`.
- **53-Seat Round Slot Monitor:** Visual slot grid ordered by `forging_position` (1–53) from `POST /api/round/validators`, highlighting produced slots and your own watched validator.
- **Rolling SVG History Chart:** Tracks block progression and finality lag directly in the browser.
- **Local Service Health:** Reads `heartwood status --network <net>` (natively on Linux or through WSL on Windows) to display PID, status, uptime, restart count, and RAM for both `relay` and `forger`.
- **One-Click Sync Proof Copy:** Copies the raw `/api/network/status` JSON directly to clipboard for validator grant applications and diagnostics.
- **Discord & Telegram Alerts:** Cooldown-protected notifications on:
  - Relay API unreachable / recovered
  - Sync lost / recovered
  - Block height stall (configurable threshold, default 45s)
  - `relay` or `forger` restart / downtime
  - Watched validator entering or leaving the 53-seat active set

## Quickstart

### Linux (Ubuntu 24.04 / Debian 13)

```bash
git clone https://github.com/corn5033/iceroot-node-monitor.git
cd iceroot-node-monitor
python3 monitor_server.py --validator tenjirou
```

Open `http://127.0.0.1:8787` in your browser (or forward via SSH tunnel `ssh -L 8787:127.0.0.1:8787 user@your-vps`).

### Windows 11 + WSL2 Ubuntu

```powershell
python monitor_server.py --validator tenjirou --wsl-distro Ubuntu
```

Open `http://127.0.0.1:8787`.

## Alerting Setup (Discord / Telegram)

Pass webhooks via environment variables or CLI flags:

```bash
export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."
export TELEGRAM_BOT_TOKEN="123456:ABC..."
export TELEGRAM_CHAT_ID="987654321"

python3 monitor_server.py --validator tenjirou --network testnet
```

Click **Test Alert** in the dashboard header to verify delivery.

## CLI Options

| Flag | Env Var | Default | Description |
| --- | --- | --- | --- |
| `--host` | `ICEROOT_MONITOR_HOST` | `127.0.0.1` | Bind host (keep loopback by default) |
| `--port` | `ICEROOT_MONITOR_PORT` | `8787` | Dashboard HTTP port |
| `--api-url` | `ICEROOT_API_URL` | `http://127.0.0.1:17669` | Local Heartwood Node API URL |
| `--network` | `ICEROOT_NETWORK` | `testnet` | Network identifier (`testnet`, `mainnet`) |
| `--validator` | `ICEROOT_VALIDATOR` | `tenjirou` | Validator name to highlight and watch |
| `--poll` | `ICEROOT_POLL_SEC` | `5` | Poll interval in seconds |
| `--stall-sec` | `ICEROOT_STALL_SEC` | `45` | Seconds without new block before stall alert |
| `--wsl-distro` | `ICEROOT_WSL_DISTRO` | `Ubuntu` | WSL distro name when running on Windows |

## Systemd User Service (Linux / WSL2)

```ini
[Unit]
Description=IceRoot Heartwood Node Monitor
After=network-online.target

[Service]
Type=simple
WorkingDirectory=%h/iceroot-node-monitor
Environment=ICEROOT_VALIDATOR=tenjirou
# Environment=DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/...
ExecStart=/usr/bin/python3 %h/iceroot-node-monitor/monitor_server.py
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

## Security Notes

- The dashboard binds strictly to `127.0.0.1` by default and never touches node keys, consensus keys, or passphrases.
- Keep Heartwood Core's Node API (`127.0.0.1:17669`) on loopback; use SSH local port forwarding to view the dashboard on remote servers.

## License

Apache-2.0 — created by validator **tenjirou** for the IceRoot community.
