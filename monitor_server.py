#!/usr/bin/env python3
"""IceRoot Heartwood Core Node Monitor & Alert Bot.

Zero-dependency Python 3 monitoring server for Heartwood Core relay and forger
nodes. Serves a local real-time web dashboard and dispatches Discord/Telegram
alerts on downtime, sync loss, block stalls, service restarts, or seat changes.
"""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

STATIC_DIR = Path(__file__).resolve().parent / "static"
ROOT_DECIMALS = 10**18
STATIC_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def http_post_json(url: str, payload: dict[str, Any], timeout: float = 5.0) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "iceroot-node-monitor/0.1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}


def parse_heartwood_status(output: str) -> list[dict[str, Any]]:
    """Parse tabular output from `heartwood status --network <net>`."""
    services: list[dict[str, Any]] = []
    for line in output.splitlines():
        line = line.strip()
        if not line or line.startswith("ID ") or line.startswith("---"):
            continue
        # Example:
        # 18941  heartwood-testnet-relay  0.2.2  online (systemd)  26m 41s  0  1.2%  577.5 MB
        m = re.match(
            r"^(\S+)\s+(heartwood-\S+)\s+(\S+)\s+(online(?:\s+\([^)]+\))?|stopped|errored|unknown)\s+(.+?)\s+(\d+)\s+(\S+)\s+(.+)$",
            line,
        )
        if m:
            services.append(
                {
                    "pid": m.group(1),
                    "name": m.group(2),
                    "version": m.group(3),
                    "status": m.group(4),
                    "uptime": m.group(5).strip(),
                    "restarts": int(m.group(6)),
                    "cpu": m.group(7),
                    "ram": m.group(8).strip(),
                }
            )
    return services


def fetch_local_services(network: str, wsl_distro: str | None) -> dict[str, Any]:
    """Query local `heartwood status` natively on Linux or through WSL on Windows."""
    cmd: list[str]
    if platform.system().lower() == "windows":
        if not wsl_distro:
            return {"available": False, "services": [], "error": "WSL distro disabled"}
        cmd = [
            "wsl",
            "-d",
            wsl_distro,
            "--",
            "bash",
            "-lc",
            f'export PATH="$HOME/.local/bin:$PATH"; heartwood status --network {network}',
        ]
    else:
        cmd = ["heartwood", "status", "--network", network]

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
        if proc.returncode != 0 and not proc.stdout.strip():
            return {
                "available": False,
                "services": [],
                "error": (proc.stderr or "heartwood CLI not found").strip()[:200],
            }
        return {
            "available": True,
            "services": parse_heartwood_status(proc.stdout),
            "error": None,
        }
    except Exception as exc:
        return {"available": False, "services": [], "error": str(exc)[:200]}


class AlertDispatcher:
    """Sends alerts to Discord webhooks and/or Telegram Bot API with deduplication."""

    def __init__(
        self,
        discord_webhook: str | None,
        telegram_token: str | None,
        telegram_chat_id: str | None,
        cooldown_sec: int = 300,
    ) -> None:
        self.discord_webhook = (discord_webhook or "").strip() or None
        self.telegram_token = (telegram_token or "").strip() or None
        self.telegram_chat_id = (telegram_chat_id or "").strip() or None
        self.cooldown_sec = cooldown_sec
        self._last_sent: dict[str, float] = {}
        self.history: collections.deque[dict[str, Any]] = collections.deque(maxlen=50)
        self._lock = threading.Lock()

    @property
    def channels(self) -> dict[str, bool]:
        return {
            "discord": bool(self.discord_webhook),
            "telegram": bool(self.telegram_token and self.telegram_chat_id),
        }

    def emit(self, key: str, severity: str, title: str, message: str, force: bool = False) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            if not force:
                prev = self._last_sent.get(key, 0.0)
                if now - prev < self.cooldown_sec:
                    return {"sent": False, "reason": "cooldown"}
            self._last_sent[key] = now

            delivered: list[str] = []
            errors: list[str] = []

            if self.discord_webhook:
                color = {"critical": 0xEF4444, "warning": 0xF59E0B, "ok": 0x22C55E}.get(severity, 0x38BDF8)
                try:
                    http_post_json(
                        self.discord_webhook,
                        {
                            "embeds": [
                                {
                                    "title": f"[IceRoot Monitor] {title}",
                                    "description": message,
                                    "color": color,
                                    "timestamp": utc_now_iso(),
                                }
                            ]
                        },
                        timeout=6.0,
                    )
                    delivered.append("discord")
                except Exception as exc:
                    errors.append(f"discord: {exc}")

            if self.telegram_token and self.telegram_chat_id:
                tg_url = f"https://api.telegram.org/bot{self.telegram_token}/sendMessage"
                try:
                    http_post_json(
                        tg_url,
                        {
                            "chat_id": self.telegram_chat_id,
                            "text": f"[IceRoot Monitor] {title}\n{message}",
                            "disable_web_page_preview": True,
                        },
                        timeout=6.0,
                    )
                    delivered.append("telegram")
                except Exception as exc:
                    errors.append(f"telegram: {exc}")

            entry = {
                "timestamp": utc_now_iso(),
                "key": key,
                "severity": severity,
                "title": title,
                "message": message,
                "delivered": delivered,
                "errors": errors,
            }
            self.history.appendleft(entry)
            return {"sent": True, "entry": entry}


class NodeMonitor:
    """Background collector polling Heartwood Core API and local systemd services."""

    def __init__(
        self,
        api_url: str,
        network: str,
        validator_name: str,
        poll_interval: int,
        stall_threshold_sec: int,
        wsl_distro: str | None,
        alerts: AlertDispatcher,
    ) -> None:
        self.api_url = api_url.rstrip("/")
        self.network = network
        self.validator_name = validator_name.strip().lower()
        self.poll_interval = max(2, poll_interval)
        self.stall_threshold_sec = max(24, stall_threshold_sec)
        self.wsl_distro = wsl_distro
        self.alerts = alerts

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._history: collections.deque[dict[str, Any]] = collections.deque(maxlen=72)
        self._snapshot: dict[str, Any] = {
            "updated_at": None,
            "api_online": False,
            "api_error": "Initializing...",
            "config": {
                "api_url": self.api_url,
                "network": self.network,
                "validator": self.validator_name,
                "poll_interval": self.poll_interval,
                "alert_channels": self.alerts.channels,
            },
        }

        # State tracking for transition alerts
        self._was_online: bool | None = None
        self._was_synced: bool | None = None
        self._was_seated: bool | None = None
        self._last_height: int | None = None
        self._last_height_change_ts: float = time.time()
        self._prev_restarts: dict[str, int] = {}
        self._prev_poll_height: int | None = None
        self._prev_poll_ts: float | None = None

    def start(self) -> None:
        self.poll_once()
        t = threading.Thread(target=self._run, daemon=True, name="iceroot-poller")
        t.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self.poll_interval):
            self.poll_once()

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._snapshot)
            snap["history"] = list(self._history)
            snap["alerts"] = list(self.alerts.history)
            return snap

    def poll_once(self) -> None:
        now = time.time()
        net_payload = {"network_identifier": {"blockchain": "iceroot", "network": self.network}}

        status_raw: dict[str, Any] | None = None
        round_raw: dict[str, Any] | None = None
        api_error: str | None = None

        try:
            status_raw = http_post_json(f"{self.api_url}/api/network/status", net_payload, timeout=5.0)
            try:
                round_raw = http_post_json(f"{self.api_url}/api/round/validators", net_payload, timeout=5.0)
            except Exception:
                round_raw = None
        except Exception as exc:
            api_error = str(exc)

        services_info = fetch_local_services(self.network, self.wsl_distro)

        # Check service restarts
        for svc in services_info.get("services", []):
            name = svc["name"]
            restarts = svc["restarts"]
            if name in self._prev_restarts and restarts > self._prev_restarts[name]:
                self.alerts.emit(
                    f"restart:{name}",
                    "warning",
                    f"Service Restarted: {name}",
                    f"Restart count increased from {self._prev_restarts[name]} to {restarts} (status: {svc['status']}).",
                )
            if "online" not in svc["status"]:
                self.alerts.emit(
                    f"down:{name}",
                    "critical",
                    f"Service Down: {name}",
                    f"Status is currently `{svc['status']}`.",
                )
            self._prev_restarts[name] = restarts

        if status_raw is None:
            if self._was_online is not False:
                self.alerts.emit(
                    "api:down",
                    "critical",
                    "Relay API Unreachable",
                    f"Failed to reach {self.api_url}/api/network/status: {api_error}",
                )
            self._was_online = False
            with self._lock:
                self._snapshot = {
                    "updated_at": utc_now_iso(),
                    "api_online": False,
                    "api_error": api_error,
                    "services": services_info,
                    "config": {
                        "api_url": self.api_url,
                        "network": self.network,
                        "validator": self.validator_name,
                        "poll_interval": self.poll_interval,
                        "alert_channels": self.alerts.channels,
                    },
                }
            return

        if self._was_online is False:
            self.alerts.emit(
                "api:recovered",
                "ok",
                "Relay API Recovered",
                f"Connection to {self.api_url} restored.",
                force=True,
            )
        self._was_online = True

        sync = status_raw.get("sync_status", {})
        meta = status_raw.get("metadata", {})
        curr_blk = status_raw.get("current_block_identifier", {})
        gen_blk = status_raw.get("genesis_block_identifier", {})

        height = int(sync.get("current_index", curr_blk.get("index", 0)))
        target = int(sync.get("target_index", 0))
        synced = bool(sync.get("synced", False))
        stage = str(sync.get("stage", "unknown"))
        finalized = int(meta.get("finalized_height", 0))
        finality_lag = max(0, height - finalized) if finalized > 0 else 0
        sync_pct = round(min(100.0, (100.0 * height / target)), 2) if target > 0 else 0.0

        # Block speed (blocks/sec)
        blocks_per_sec = 0.0
        if self._prev_poll_height is not None and self._prev_poll_ts is not None:
            dt = now - self._prev_poll_ts
            if dt > 0:
                blocks_per_sec = round(max(0.0, (height - self._prev_poll_height) / dt), 2)
        self._prev_poll_height = height
        self._prev_poll_ts = now

        # Block stall detection
        if self._last_height is None or height > self._last_height:
            self._last_height = height
            self._last_height_change_ts = now
        stall_sec = int(now - self._last_height_change_ts)

        if synced and stall_sec >= self.stall_threshold_sec:
            self.alerts.emit(
                "chain:stall",
                "warning",
                "Block Height Stalled",
                f"Height stayed at {height} for {stall_sec}s (slot time is 8s).",
            )

        if self._was_synced is True and not synced:
            self.alerts.emit(
                "sync:lost",
                "warning",
                "Relay Lost Sync",
                f"Height {height} / target {target} (stage: {stage}).",
            )
        elif self._was_synced is False and synced:
            self.alerts.emit(
                "sync:recovered",
                "ok",
                "Relay Synced",
                f"Caught up at height {height} (round {meta.get('round')}).",
                force=True,
            )
        self._was_synced = synced

        # Block timestamp age
        blk_ts_ms = int(status_raw.get("current_block_timestamp", 0))
        blk_age_sec = max(0, int(now - (blk_ts_ms / 1000.0))) if blk_ts_ms > 0 else None

        # Round validators formatting
        round_num = int(round_raw.get("round", meta.get("round", 0))) if round_raw else int(meta.get("round", 0))
        validators_list: list[dict[str, Any]] = []
        watched_info: dict[str, Any] = {
            "name": self.validator_name,
            "seated": False,
            "rank": None,
            "forging_position": None,
            "blocks_produced": 0,
            "vote_weight_root": None,
            "address": None,
        }

        if round_raw and isinstance(round_raw.get("validators"), list):
            for v in round_raw["validators"]:
                try:
                    weight_root = round(int(v.get("vote_weight", "0")) / ROOT_DECIMALS, 2)
                except ValueError:
                    weight_root = 0.0
                item = {
                    "rank": v.get("rank"),
                    "name": v.get("name", ""),
                    "address": v.get("address", ""),
                    "forging_position": int(v.get("forging_position", 0)),
                    "blocks_produced": int(v.get("blocks_produced", 0)),
                    "vote_weight_root": weight_root,
                }
                validators_list.append(item)
                if self.validator_name and item["name"].lower() == self.validator_name:
                    watched_info = {
                        "name": item["name"],
                        "seated": True,
                        "rank": item["rank"],
                        "forging_position": item["forging_position"],
                        "blocks_produced": item["blocks_produced"],
                        "vote_weight_root": weight_root,
                        "address": item["address"],
                    }

        if self.validator_name:
            if self._was_seated is False and watched_info["seated"]:
                self.alerts.emit(
                    "validator:seated",
                    "ok",
                    f"Validator Seated: {self.validator_name}",
                    f"Entered round {round_num} at rank #{watched_info['rank']}, slot position #{watched_info['forging_position']}.",
                    force=True,
                )
            elif self._was_seated is True and not watched_info["seated"]:
                self.alerts.emit(
                    "validator:unseated",
                    "warning",
                    f"Validator Left Seated Set: {self.validator_name}",
                    f"Not in seated 53 for round {round_num}.",
                    force=True,
                )
            self._was_seated = watched_info["seated"]

        validators_by_slot = sorted(validators_list, key=lambda x: x["forging_position"])
        validators_by_rank = sorted(validators_list, key=lambda x: x["rank"] or 999)
        produced_in_round = sum(1 for v in validators_list if v["blocks_produced"] > 0)

        point = {
            "ts": utc_now_iso(),
            "height": height,
            "finalized": finalized,
            "finality_lag": finality_lag,
            "blocks_per_sec": blocks_per_sec,
        }

        with self._lock:
            self._history.append(point)
            self._snapshot = {
                "updated_at": utc_now_iso(),
                "api_online": True,
                "api_error": None,
                "node": {
                    "chain_id": meta.get("chain_id"),
                    "release": meta.get("release"),
                    "software_version": meta.get("software_version"),
                    "protocol_version": meta.get("protocol_version"),
                    "height": height,
                    "target": target,
                    "sync_pct": sync_pct,
                    "synced": synced,
                    "stage": stage,
                    "finalized_height": finalized,
                    "finality_lag": finality_lag,
                    "round": round_num,
                    "seats": meta.get("seats", 53),
                    "produced_in_round": produced_in_round,
                    "block_hash": curr_blk.get("hash"),
                    "genesis_hash": gen_blk.get("hash"),
                    "block_age_sec": blk_age_sec,
                    "stall_sec": stall_sec,
                    "blocks_per_sec": blocks_per_sec,
                },
                "raw_sync_proof": status_raw,
                "watched_validator": watched_info,
                "round_slots": validators_by_slot,
                "validators": validators_by_rank,
                "services": services_info,
                "config": {
                    "api_url": self.api_url,
                    "network": self.network,
                    "validator": self.validator_name,
                    "poll_interval": self.poll_interval,
                    "alert_channels": self.alerts.channels,
                },
            }


def make_handler(monitor: NodeMonitor):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                index_file = STATIC_DIR / "index.html"
                if not index_file.exists():
                    self._send_json(404, {"error": "static/index.html missing"})
                    return
                body = index_file.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/snapshot":
                self._send_json(200, monitor.get_snapshot())
                return

            if path == "/healthz":
                snap = monitor.get_snapshot()
                self._send_json(200, {"ok": True, "api_online": snap.get("api_online", False)})
                return

            rel = path.lstrip("/")
            if rel:
                candidate = (STATIC_DIR / rel).resolve()
                if STATIC_DIR in candidate.parents and candidate.is_file() and candidate.suffix in STATIC_TYPES:
                    body = candidate.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", STATIC_TYPES[candidate.suffix])
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    self.wfile.write(body)
                    return

            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/api/test-alert":
                snap = monitor.get_snapshot()
                node = snap.get("node", {})
                res = monitor.alerts.emit(
                    "test:manual",
                    "ok",
                    "Test Alert Triggered",
                    f"Node height: {node.get('height', 'N/A')} | Synced: {node.get('synced', 'N/A')} | Validator: {monitor.validator_name or 'none'}",
                    force=True,
                )
                self._send_json(200, res)
                return
            self._send_json(404, {"error": "not_found"})

    return Handler


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="IceRoot Heartwood Core Node Monitor & Alert Bot")
    p.add_argument("--host", default=os.getenv("ICEROOT_MONITOR_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.getenv("ICEROOT_MONITOR_PORT", "8787")))
    p.add_argument("--api-url", default=os.getenv("ICEROOT_API_URL", "http://127.0.0.1:17669"))
    p.add_argument("--network", default=os.getenv("ICEROOT_NETWORK", "testnet"))
    p.add_argument("--validator", default=os.getenv("ICEROOT_VALIDATOR", "tenjirou"))
    p.add_argument("--poll", type=int, default=int(os.getenv("ICEROOT_POLL_SEC", "5")))
    p.add_argument("--stall-sec", type=int, default=int(os.getenv("ICEROOT_STALL_SEC", "45")))
    p.add_argument("--wsl-distro", default=os.getenv("ICEROOT_WSL_DISTRO", "Ubuntu"))
    p.add_argument("--discord-webhook", default=os.getenv("DISCORD_WEBHOOK_URL", ""))
    p.add_argument("--telegram-token", default=os.getenv("TELEGRAM_BOT_TOKEN", ""))
    p.add_argument("--telegram-chat-id", default=os.getenv("TELEGRAM_CHAT_ID", ""))
    return p.parse_args()


def main() -> int:
    args = parse_args()
    alerts = AlertDispatcher(
        discord_webhook=args.discord_webhook,
        telegram_token=args.telegram_token,
        telegram_chat_id=args.telegram_chat_id,
    )
    monitor = NodeMonitor(
        api_url=args.api_url,
        network=args.network,
        validator_name=args.validator,
        poll_interval=args.poll,
        stall_threshold_sec=args.stall_sec,
        wsl_distro=args.wsl_distro or None,
        alerts=alerts,
    )
    monitor.start()

    server = ThreadingHTTPServer((args.host, args.port), make_handler(monitor))
    print(f"IceRoot Node Monitor listening on http://{args.host}:{args.port} (API: {args.api_url}, validator: {args.validator or 'none'})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        monitor.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
