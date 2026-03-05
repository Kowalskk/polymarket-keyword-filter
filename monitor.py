#!/usr/bin/env python3
"""
Polymarket Crypto "Public Sales" Monitor → Telegram Notifier

Polls the Polymarket Gamma API for new Crypto events matching keywords
like "public sale", "commitments", "committed" and sends rich Telegram
notifications with the market image and a direct link.

Usage:
    python monitor.py              # Start monitoring
    python monitor.py --test       # Send a test notification
    python monitor.py --dry-run    # Scan without sending Telegram messages
"""

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

# ─── Configuration ────────────────────────────────────────────────────────────

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "30"))
KEYWORDS = [
    kw.strip().lower()
    for kw in os.getenv("KEYWORDS", "public sale,commitments,committed").split(",")
    if kw.strip()
]

GAMMA_API_BASE = "https://gamma-api.polymarket.com"
CRYPTO_TAG_ID = "21"  # Polymarket "Crypto" category tag
STATE_FILE = Path(__file__).parent / "seen_events.json"
POLYMARKET_BASE = "https://polymarket.com"

USER_AGENT = (
    "PolymarketCryptoMonitor/1.0 "
    "(https://github.com/polymarket; compatible)"
)

# ─── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-7s │ %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("polymarket-monitor")

# ─── State Management ────────────────────────────────────────────────────────


class StateManager:
    """Manages the set of already-seen event IDs persisted to a JSON file."""

    def __init__(self, path: Path):
        self.path = path
        self.seen: dict[str, dict] = {}
        self._load()

    def _load(self):
        if self.path.exists():
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    self.seen = json.load(f)
                log.info("Loaded %d previously seen events from state file", len(self.seen))
            except (json.JSONDecodeError, IOError) as exc:
                log.warning("Could not load state file, starting fresh: %s", exc)
                self.seen = {}
        else:
            log.info("No state file found – first run, will scan all active markets")

    def _save(self):
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.seen, f, indent=2, ensure_ascii=False)
        except IOError as exc:
            log.error("Failed to save state file: %s", exc)

    def is_new(self, event_id: str) -> bool:
        return str(event_id) not in self.seen

    def mark_seen(self, event_id: str, title: str):
        self.seen[str(event_id)] = {
            "title": title,
            "first_seen_at": datetime.now(timezone.utc).isoformat(),
        }
        self._save()

    def cleanup(self, max_age_days: int = 30):
        """Remove entries older than max_age_days to prevent file bloat."""
        now = datetime.now(timezone.utc)
        to_remove = []
        for eid, info in self.seen.items():
            try:
                seen_at = datetime.fromisoformat(info["first_seen_at"])
                if (now - seen_at).days > max_age_days:
                    to_remove.append(eid)
            except (KeyError, ValueError):
                continue
        for eid in to_remove:
            del self.seen[eid]
        if to_remove:
            self._save()
            log.info("Cleaned up %d old entries from state file", len(to_remove))


# ─── Gamma API Client ────────────────────────────────────────────────────────


class GammaAPIClient:
    """Thin wrapper around the Polymarket Gamma API."""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})

    def fetch_crypto_events(self, limit: int = 50, offset: int = 0) -> list[dict]:
        """Fetch active, non-closed Crypto events ordered by newest first."""
        url = f"{GAMMA_API_BASE}/events"
        params = {
            "tag_id": CRYPTO_TAG_ID,
            "active": "true",
            "closed": "false",
            "order": "startDate",
            "ascending": "false",
            "limit": str(limit),
            "offset": str(offset),
        }
        resp = self.session.get(url, params=params, timeout=15)
        resp.raise_for_status()
        return resp.json()

    def fetch_all_crypto_events(self) -> list[dict]:
        """Paginate through ALL active Crypto events (used on initial scan)."""
        all_events: list[dict] = []
        offset = 0
        page_size = 100
        while True:
            batch = self.fetch_crypto_events(limit=page_size, offset=offset)
            if not batch:
                break
            all_events.extend(batch)
            if len(batch) < page_size:
                break
            offset += page_size
        return all_events


# ─── Telegram Notifier ───────────────────────────────────────────────────────


class TelegramNotifier:
    """Sends rich photo notifications via the Telegram Bot API."""

    API_BASE = "https://api.telegram.org/bot{token}"

    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = chat_id
        self.api_url = self.API_BASE.format(token=token)

    def send_market_alert(self, event: dict) -> bool:
        """
        Send a notification for a matching event.
        Returns True on success.
        """
        title = event.get("title", "Unknown Market")
        slug = event.get("slug", "")
        image_url = event.get("image", "") or event.get("icon", "")
        tags = event.get("tags", [])
        description = event.get("description", "")

        # Build tag breadcrumb (e.g. "Crypto → Crypto, Public Sales, Token Sales")
        tag_labels = [t.get("label", "") for t in tags if t.get("label")]
        tag_line = ", ".join(tag_labels) if tag_labels else "Crypto"

        # Build market URL
        market_url = f"{POLYMARKET_BASE}/event/{slug}" if slug else POLYMARKET_BASE

        # Truncate description
        short_desc = (description[:200] + "…") if len(description) > 200 else description

        # Caption with rich formatting (Telegram HTML)
        caption = (
            f"⚡ <b>New Market</b>\n\n"
            f"<b>{self._escape(title)}</b>\n\n"
            f"📁 {self._escape(tag_line)}\n\n"
        )
        if short_desc:
            caption += f"<i>{self._escape(short_desc)}</i>\n\n"

        # Inline keyboard with direct link
        reply_markup = {
            "inline_keyboard": [
                [{"text": "🔗 Trade This Market on Polymarket", "url": market_url}]
            ]
        }

        # Try sending with photo first, fall back to text if no image
        if image_url:
            return self._send_photo(image_url, caption, reply_markup)
        else:
            return self._send_message(caption, reply_markup)

    def _send_photo(self, photo_url: str, caption: str, reply_markup: dict) -> bool:
        url = f"{self.api_url}/sendPhoto"
        payload = {
            "chat_id": self.chat_id,
            "photo": photo_url,
            "caption": caption,
            "parse_mode": "HTML",
            "reply_markup": json.dumps(reply_markup),
        }
        try:
            resp = requests.post(url, data=payload, timeout=15)
            if resp.status_code == 200 and resp.json().get("ok"):
                return True
            log.warning("Telegram sendPhoto failed: %s", resp.text[:300])
            # Fallback to message without photo
            return self._send_message(caption, reply_markup)
        except requests.RequestException as exc:
            log.error("Telegram request error: %s", exc)
            return False

    def _send_message(self, text: str, reply_markup: dict) -> bool:
        url = f"{self.api_url}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "reply_markup": json.dumps(reply_markup),
            "disable_web_page_preview": False,
        }
        try:
            resp = requests.post(url, data=payload, timeout=15)
            if resp.status_code == 200 and resp.json().get("ok"):
                return True
            log.error("Telegram sendMessage failed: %s", resp.text[:300])
            return False
        except requests.RequestException as exc:
            log.error("Telegram request error: %s", exc)
            return False

    def send_startup_message(self):
        """Send a startup confirmation message."""
        text = (
            "🟢 <b>Polymarket Monitor Started</b>\n\n"
            f"🔍 Keywords: <code>{', '.join(KEYWORDS)}</code>\n"
            f"⏱ Poll interval: <code>{POLL_INTERVAL}s</code>\n"
            f"📂 Category: <code>Crypto</code>\n\n"
            "Scanning existing markets and starting real-time monitoring…"
        )
        self._send_message(text, {"inline_keyboard": []})

    @staticmethod
    def _escape(text: str) -> str:
        """Escape HTML special characters for Telegram."""
        return (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )


# ─── Keyword Matcher ─────────────────────────────────────────────────────────


def matches_keywords(event: dict) -> bool:
    """
    Check if an event's title, description, or sub-market questions
    contain any of the configured keywords (case-insensitive).
    """
    searchable_parts: list[str] = []

    # Event-level fields
    searchable_parts.append(event.get("title", "").lower())
    searchable_parts.append(event.get("description", "").lower())
    searchable_parts.append(event.get("slug", "").lower())

    # Sub-market questions
    for market in event.get("markets", []):
        searchable_parts.append(market.get("question", "").lower())
        searchable_parts.append(market.get("description", "").lower())
        searchable_parts.append(market.get("slug", "").lower())

    combined = " ".join(searchable_parts)

    for keyword in KEYWORDS:
        if keyword in combined:
            return True

    return False


# ─── Main Monitor ────────────────────────────────────────────────────────────


class PolymarketMonitor:
    """Main monitor orchestrating fetch → filter → notify → state."""

    def __init__(self, dry_run: bool = False):
        self.api = GammaAPIClient()
        self.state = StateManager(STATE_FILE)
        self.dry_run = dry_run
        self.notifier: TelegramNotifier | None = None

        if not dry_run:
            if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
                log.error(
                    "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set. "
                    "Copy .env.example to .env and fill in your credentials."
                )
                sys.exit(1)
            self.notifier = TelegramNotifier(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)

    def initial_scan(self):
        """
        On startup: fetch ALL active Crypto events and notify about any
        that match keywords and haven't been seen before.
        """
        log.info("🔍 Running initial scan of all active Crypto markets…")
        try:
            events = self.api.fetch_all_crypto_events()
        except requests.RequestException as exc:
            log.error("Initial scan failed: %s", exc)
            return

        log.info("Fetched %d active Crypto events", len(events))
        matches = [e for e in events if matches_keywords(e)]
        new_matches = [e for e in matches if self.state.is_new(e["id"])]

        log.info(
            "Keyword matches: %d total, %d new (not previously seen)",
            len(matches),
            len(new_matches),
        )

        for event in new_matches:
            self._handle_match(event)

        if not new_matches:
            log.info("No new matching markets found in initial scan")

    def poll_once(self):
        """Fetch the latest Crypto events and process any new matches."""
        try:
            events = self.api.fetch_crypto_events(limit=50)
        except requests.RequestException as exc:
            log.warning("API request failed, will retry: %s", exc)
            return

        for event in events:
            if matches_keywords(event) and self.state.is_new(event["id"]):
                self._handle_match(event)

    def _handle_match(self, event: dict):
        """Process a matching, unseen event: notify + mark as seen."""
        title = event.get("title", "Unknown")
        event_id = str(event["id"])

        log.info("🎯 MATCH: [%s] %s", event_id, title)

        if self.dry_run:
            log.info("  (dry-run mode — skipping Telegram notification)")
            tags = [t.get("label", "") for t in event.get("tags", [])]
            log.info("  Tags: %s", ", ".join(tags))
            log.info("  URL: %s/event/%s", POLYMARKET_BASE, event.get("slug", ""))
        else:
            success = self.notifier.send_market_alert(event)
            if not success:
                log.warning("  Failed to send notification for event %s, will retry next poll", event_id)
                return  # Don't mark as seen so we retry

        self.state.mark_seen(event_id, title)

    def run(self):
        """Main loop: initial scan + continuous polling."""
        log.info("=" * 60)
        log.info("  Polymarket Crypto Public Sales Monitor")
        log.info("  Keywords: %s", ", ".join(KEYWORDS))
        log.info("  Poll interval: %ds", POLL_INTERVAL)
        log.info("  Dry-run: %s", self.dry_run)
        log.info("=" * 60)

        # Send startup message to Telegram
        if self.notifier:
            self.notifier.send_startup_message()

        # Initial scan: check all existing active markets
        self.initial_scan()

        # Periodic cleanup of old state entries
        self.state.cleanup(max_age_days=30)

        # Continuous polling loop
        log.info("Starting continuous monitoring (Ctrl+C to stop)…")
        while True:
            try:
                time.sleep(POLL_INTERVAL)
                self.poll_once()
            except KeyboardInterrupt:
                log.info("Shutting down gracefully…")
                break
            except Exception as exc:
                log.error("Unexpected error: %s", exc, exc_info=True)
                log.info("Retrying in %ds…", POLL_INTERVAL * 2)
                time.sleep(POLL_INTERVAL * 2)


# ─── Test Mode ────────────────────────────────────────────────────────────────


def run_test():
    """Send a test notification using real data from the Cambria market."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.error("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env first!")
        sys.exit(1)

    notifier = TelegramNotifier(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)

    # Fetch a real Crypto event to use as test data
    api = GammaAPIClient()
    log.info("Fetching a sample Crypto event for testing…")
    try:
        events = api.fetch_crypto_events(limit=10)
        # Try to find one with keywords, or just use the first one
        test_event = None
        for ev in events:
            if matches_keywords(ev):
                test_event = ev
                break
        if not test_event and events:
            test_event = events[0]

        if test_event:
            log.info("Using event: %s", test_event.get("title"))
            success = notifier.send_market_alert(test_event)
            if success:
                log.info("✅ Test notification sent successfully!")
            else:
                log.error("❌ Failed to send test notification")
        else:
            log.warning("No events found to use as test data")
    except requests.RequestException as exc:
        log.error("API error during test: %s", exc)
        sys.exit(1)


# ─── Entry Point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Polymarket Crypto Public Sales Monitor → Telegram"
    )
    parser.add_argument(
        "--test",
        action="store_true",
        help="Send a test notification and exit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and print matches without sending Telegram notifications",
    )
    args = parser.parse_args()

    if args.test:
        run_test()
    else:
        monitor = PolymarketMonitor(dry_run=args.dry_run)
        monitor.run()
