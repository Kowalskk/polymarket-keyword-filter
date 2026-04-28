#!/usr/bin/env python3
"""
Polymarket Crypto "Public Sales" Monitor → Telegram Notifier

Polls the Polymarket Gamma API for new Crypto events matching configurable
keywords and sends rich Telegram notifications. Includes an inline-button
menu for managing keywords, viewing status, browsing recent matches, and
tracking a simulated $100 NO-buying backtest per sub-market.

Usage:
    python monitor.py              # Start monitoring
    python monitor.py --test       # Send a test notification
    python monitor.py --dry-run    # Scan without sending Telegram messages
"""

import argparse
import json
import logging
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

# ─── Configuration ────────────────────────────────────────────────────────────

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.getenv("TELEGRAM_CHAT_ID", "")
POLL_INTERVAL      = int(os.getenv("POLL_INTERVAL", "30"))
DEFAULT_KEYWORDS   = [
    kw.strip().lower()
    for kw in os.getenv("KEYWORDS", "public sale,commitments,committed").split(",")
    if kw.strip()
]

GAMMA_API_BASE  = "https://gamma-api.polymarket.com"
CLOB_API_BASE   = "https://clob.polymarket.com"
CRYPTO_TAG_ID   = "21"
BASE_DIR        = Path(__file__).parent
STATE_FILE      = BASE_DIR / "seen_events.json"
KEYWORDS_FILE   = BASE_DIR / "keywords.json"
HISTORY_FILE    = BASE_DIR / "match_history.json"
BACKTEST_DB     = BASE_DIR / "backtest.db"
HISTORY_MAX     = 50
POLYMARKET_BASE = "https://polymarket.com"
USER_AGENT      = "PolymarketCryptoMonitor/3.0"
BET_SIZE_USD    = 100.0   # simulated bet per sub-market
POLY_FEE        = 0.02    # Polymarket 2% taker fee

TG_MAX_RETRIES  = 3
TG_RETRY_BACKOFF = 1.5

# ─── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-7s │ %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("polymarket-monitor")

# ─── Helpers ──────────────────────────────────────────────────────────────────


def _escape_html(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _relative_time(iso_ts: str) -> str:
    try:
        ts = datetime.fromisoformat(iso_ts)
    except (ValueError, TypeError):
        return "?"
    secs = int((datetime.now(timezone.utc) - ts).total_seconds())
    if secs < 60:   return f"hace {secs}s"
    if secs < 3600: return f"hace {secs // 60}m"
    if secs < 86400: return f"hace {secs // 3600}h"
    return f"hace {secs // 86400}d"


def _fmt_pnl(pnl: float) -> str:
    sign = "+" if pnl >= 0 else ""
    return f"{sign}{pnl:.2f}$"


def _fmt_roi(roi: float) -> str:
    sign = "+" if roi >= 0 else ""
    return f"{sign}{roi:.1f}%"


# ─── BacktestTracker ─────────────────────────────────────────────────────────


class BacktestTracker:
    """
    SQLite-backed tracker for the NO-buying backtest strategy.

    Schema:
      tracked_markets(
        id            INTEGER PK,
        event_id      TEXT,
        event_title   TEXT,
        market_id     TEXT,          -- Gamma sub-market id
        question      TEXT,          -- sub-market question
        condition_id  TEXT,          -- on-chain condition id (for CLOB resolution)
        no_token_id   TEXT,          -- NO token id
        no_price_open REAL,          -- NO price at detection time (0-1)
        detected_at   TEXT,          -- ISO UTC
        outcome       TEXT,          -- NULL | 'NO' | 'YES' (resolved)
        resolved_at   TEXT,          -- ISO UTC | NULL
        pnl           REAL,          -- NULL until resolved
        status        TEXT           -- 'open' | 'won' | 'lost'
      )
    """

    def __init__(self, path: Path):
        self.path = path
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self._init_db()

    def _init_db(self):
        self.conn.execute("""
            CREATE TABLE IF NOT EXISTS tracked_markets (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id      TEXT NOT NULL,
                event_title   TEXT NOT NULL,
                market_id     TEXT NOT NULL,
                question      TEXT NOT NULL,
                condition_id  TEXT,
                no_token_id   TEXT,
                no_price_open REAL NOT NULL,
                detected_at   TEXT NOT NULL,
                outcome       TEXT,
                resolved_at   TEXT,
                pnl           REAL,
                status        TEXT NOT NULL DEFAULT 'open'
            )
        """)
        self.conn.commit()

    def track_event(self, event: dict) -> int:
        """
        Extract sub-markets from a Gamma event, pick the 3 with the highest
        NO price (= most expensive = market thinks YES unlikely = highest odds
        for our NO bet), and save them. Returns number of sub-markets saved.
        """
        event_id    = str(event.get("id", ""))
        event_title = event.get("title", "Unknown")
        markets     = event.get("markets", [])

        candidates = []
        for m in markets:
            outcome_prices = m.get("outcomePrices") or []
            # outcomePrices = [yes_price, no_price] as strings
            try:
                no_price = float(outcome_prices[1]) if len(outcome_prices) > 1 else None
            except (ValueError, TypeError):
                no_price = None
            if no_price is None or no_price <= 0:
                continue

            clob_ids = m.get("clobTokenIds") or []
            if isinstance(clob_ids, str):
                try:
                    clob_ids = json.loads(clob_ids)
                except Exception:
                    clob_ids = []
            no_token_id  = clob_ids[1] if len(clob_ids) > 1 else None
            condition_id = m.get("conditionId") or m.get("condition_id") or m.get("id") or ""

            candidates.append({
                "market_id":     str(m.get("id", "")),
                "question":      m.get("question", m.get("title", "")),
                "condition_id":  str(condition_id),
                "no_token_id":   no_token_id,
                "no_price_open": no_price,
            })

        # Sort by NO price descending, take top 3 (most expensive NO = highest FDV threshold)
        candidates.sort(key=lambda x: x["no_price_open"], reverse=True)
        top3 = candidates[:3]

        now = datetime.now(timezone.utc).isoformat()
        saved = 0
        for c in top3:
            # Don't duplicate
            exists = self.conn.execute(
                "SELECT 1 FROM tracked_markets WHERE event_id=? AND market_id=?",
                (event_id, c["market_id"])
            ).fetchone()
            if exists:
                continue
            self.conn.execute("""
                INSERT INTO tracked_markets
                  (event_id, event_title, market_id, question, condition_id,
                   no_token_id, no_price_open, detected_at, status)
                VALUES (?,?,?,?,?,?,?,?,'open')
            """, (
                event_id, event_title, c["market_id"], c["question"],
                c["condition_id"], c["no_token_id"], c["no_price_open"], now,
            ))
            saved += 1
            log.info(
                "  📊 Tracked sub-market: NO@%.2f — %s",
                c["no_price_open"], c["question"][:60]
            )
        self.conn.commit()
        return saved

    def get_open(self) -> list[dict]:
        rows = self.conn.execute("""
            SELECT event_title, question, no_price_open, detected_at
            FROM tracked_markets WHERE status='open'
            ORDER BY detected_at DESC
        """).fetchall()
        return [
            {"event_title": r[0], "question": r[1],
             "no_price_open": r[2], "detected_at": r[3]}
            for r in rows
        ]

    def get_closed(self, limit: int = 20) -> list[dict]:
        rows = self.conn.execute("""
            SELECT event_title, question, no_price_open, outcome, pnl, resolved_at
            FROM tracked_markets WHERE status IN ('won','lost')
            ORDER BY resolved_at DESC LIMIT ?
        """, (limit,)).fetchall()
        return [
            {"event_title": r[0], "question": r[1], "no_price_open": r[2],
             "outcome": r[3], "pnl": r[4], "resolved_at": r[5]}
            for r in rows
        ]

    def summary(self) -> dict:
        r = self.conn.execute("""
            SELECT
              COUNT(*) FILTER (WHERE status='open')   AS open_count,
              COUNT(*) FILTER (WHERE status='won')    AS won,
              COUNT(*) FILTER (WHERE status='lost')   AS lost,
              COALESCE(SUM(pnl) FILTER (WHERE status IN ('won','lost')), 0) AS total_pnl,
              COALESCE(SUM(pnl) FILTER (WHERE status='won'), 0)  AS gross_wins,
              COALESCE(SUM(ABS(pnl)) FILTER (WHERE status='lost'), 0) AS gross_losses
            FROM tracked_markets
        """).fetchone()
        closed  = (r[1] or 0) + (r[2] or 0)
        capital = closed * BET_SIZE_USD
        roi     = (r[3] / capital * 100) if capital > 0 else 0.0
        return {
            "open":        r[0] or 0,
            "won":         r[1] or 0,
            "lost":        r[2] or 0,
            "total_pnl":   r[3] or 0.0,
            "roi":         roi,
            "gross_wins":  r[4] or 0.0,
            "gross_losses": r[5] or 0.0,
        }

    def resolve_open_markets(self, api: "GammaAPIClient") -> int:
        """
        Check Gamma API for resolution of open tracked markets.
        Returns number of markets resolved.
        """
        open_rows = self.conn.execute(
            "SELECT id, condition_id, question, no_price_open FROM tracked_markets WHERE status='open'"
        ).fetchall()
        if not open_rows:
            return 0

        resolved_count = 0
        for row_id, condition_id, question, no_price_open in open_rows:
            if not condition_id:
                continue
            try:
                market = api.fetch_market_by_condition_id(condition_id)
                if not market:
                    continue
                if not market.get("resolved") and not market.get("closed"):
                    continue

                # Determine outcome
                outcome_prices = market.get("outcomePrices") or []
                outcome = market.get("outcome") or ""
                if not outcome and len(outcome_prices) == 2:
                    try:
                        yes_p = float(outcome_prices[0])
                        no_p  = float(outcome_prices[1])
                        if yes_p >= 0.99:
                            outcome = "YES"
                        elif no_p >= 0.99:
                            outcome = "NO"
                    except (ValueError, TypeError):
                        pass

                if not outcome:
                    continue  # not clearly resolved yet

                # P&L calculation: we bet $100 on NO
                # shares = (100 * (1 - fee)) / no_price_open
                shares = (BET_SIZE_USD * (1 - POLY_FEE)) / no_price_open
                if outcome == "NO":
                    # NO wins → $1 per share
                    pnl = shares * 1.0 - BET_SIZE_USD
                    status = "won"
                else:
                    # YES wins → NO worth $0
                    pnl = -BET_SIZE_USD
                    status = "lost"

                now = datetime.now(timezone.utc).isoformat()
                self.conn.execute("""
                    UPDATE tracked_markets
                    SET outcome=?, resolved_at=?, pnl=?, status=?
                    WHERE id=?
                """, (outcome, now, pnl, status, row_id))
                resolved_count += 1
                log.info(
                    "  ✅ Resolved: %s → %s | P&L: %s",
                    question[:50], outcome, _fmt_pnl(pnl)
                )
            except Exception as exc:
                log.warning("Error resolving market %s: %s", condition_id, exc)

        if resolved_count:
            self.conn.commit()
        return resolved_count


# ─── State Manager ───────────────────────────────────────────────────────────


class StateManager:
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
        now = datetime.now(timezone.utc)
        to_remove = [
            eid for eid, info in self.seen.items()
            if (now - datetime.fromisoformat(info["first_seen_at"])).days > max_age_days
        ]
        for eid in to_remove:
            del self.seen[eid]
        if to_remove:
            self._save()


# ─── Keywords Manager ────────────────────────────────────────────────────────


class KeywordsManager:
    def __init__(self, path: Path, defaults: list[str]):
        self.path = path
        self.keywords: list[str] = []
        self._load(defaults)

    def _load(self, defaults: list[str]):
        if self.path.exists():
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.keywords = [k.strip().lower() for k in data if k.strip()]
                log.info("Loaded %d keywords", len(self.keywords))
                return
            except (json.JSONDecodeError, IOError) as exc:
                log.warning("Could not load keywords file: %s", exc)
        self.keywords = list(defaults)
        self._save()

    def _save(self):
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.keywords, f, indent=2, ensure_ascii=False)
        except IOError as exc:
            log.error("Failed to save keywords file: %s", exc)

    def list(self) -> list[str]:
        return list(self.keywords)

    def add(self, keyword: str) -> bool:
        kw = keyword.strip().lower()
        if not kw or kw in self.keywords:
            return False
        self.keywords.append(kw)
        self._save()
        return True

    def remove(self, keyword: str) -> bool:
        kw = keyword.strip().lower()
        if kw not in self.keywords:
            return False
        self.keywords.remove(kw)
        self._save()
        return True


# ─── Match History ───────────────────────────────────────────────────────────


class MatchHistory:
    def __init__(self, path: Path, max_entries: int = HISTORY_MAX):
        self.path = path
        self.max_entries = max_entries
        self.entries: list[dict] = []
        self._load()

    def _load(self):
        if self.path.exists():
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    self.entries = json.load(f)
            except (json.JSONDecodeError, IOError) as exc:
                log.warning("Could not load match history: %s", exc)
                self.entries = []

    def _save(self):
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.entries, f, indent=2, ensure_ascii=False)
        except IOError as exc:
            log.error("Failed to save match history: %s", exc)

    def add(self, event: dict):
        slug = event.get("slug", "")
        entry = {
            "id": str(event.get("id", "")),
            "title": event.get("title", "Unknown"),
            "slug": slug,
            "url": f"{POLYMARKET_BASE}/event/{slug}" if slug else POLYMARKET_BASE,
            "matched_at": datetime.now(timezone.utc).isoformat(),
        }
        self.entries.insert(0, entry)
        self.entries = self.entries[:self.max_entries]
        self._save()

    def latest(self, n: int = 10) -> list[dict]:
        return self.entries[:n]

    def total(self) -> int:
        return len(self.entries)


# ─── Gamma API Client ────────────────────────────────────────────────────────


class GammaAPIClient:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})

    def fetch_crypto_events(self, limit: int = 50, offset: int = 0) -> list[dict]:
        resp = self.session.get(f"{GAMMA_API_BASE}/events", params={
            "tag_id": CRYPTO_TAG_ID, "active": "true", "closed": "false",
            "order": "startDate", "ascending": "false",
            "limit": str(limit), "offset": str(offset),
        }, timeout=15)
        resp.raise_for_status()
        return resp.json()

    def fetch_all_crypto_events(self) -> list[dict]:
        all_events, offset, page = [], 0, 100
        while True:
            batch = self.fetch_crypto_events(limit=page, offset=offset)
            if not batch:
                break
            all_events.extend(batch)
            if len(batch) < page:
                break
            offset += page
        return all_events

    def fetch_market_by_condition_id(self, condition_id: str) -> dict | None:
        """Fetch a single sub-market by condition_id to check resolution."""
        try:
            resp = self.session.get(f"{GAMMA_API_BASE}/markets", params={
                "conditionId": condition_id
            }, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, list) and data:
                return data[0]
            if isinstance(data, dict) and data:
                return data
        except requests.RequestException as exc:
            log.debug("fetch_market_by_condition_id error: %s", exc)
        return None


# ─── Keyword Matcher ─────────────────────────────────────────────────────────


def matches_keywords(event: dict, keywords: list[str]) -> bool:
    if not keywords:
        return False
    parts = [
        event.get("title", "").lower(),
        event.get("description", "").lower(),
        event.get("slug", "").lower(),
    ]
    for m in event.get("markets", []):
        parts += [m.get("question", "").lower(), m.get("slug", "").lower()]
    combined = " ".join(parts)
    return any(kw in combined for kw in keywords)


# ─── Telegram Bot ────────────────────────────────────────────────────────────


class TelegramBot:
    API_BASE = "https://api.telegram.org/bot{token}"

    def __init__(self, token: str, chat_id: str):
        self.token    = token
        self.chat_id  = str(chat_id)
        self.api_url  = self.API_BASE.format(token=token)
        self.update_offset: int | None = None
        self.pending: dict[str, dict] = {}

        # Wired in by monitor
        self.keywords: KeywordsManager | None = None
        self.history:  MatchHistory | None = None
        self.backtest: BacktestTracker | None = None
        self.on_keyword_added     = None
        self.on_keyword_added_dry = None

        self.started_at   = datetime.now(timezone.utc)
        self.last_poll_at: datetime | None = None
        self.seen_count   = 0

    # ── HTTP ─────────────────────────────────────────────────────────────

    def _request(self, method: str, payload: dict) -> dict | None:
        url = f"{self.api_url}/{method}"
        for attempt in range(1, TG_MAX_RETRIES + 1):
            try:
                resp = requests.post(url, data=payload, timeout=15)
                if resp.status_code == 429:
                    wait = int(resp.json().get("parameters", {}).get("retry_after", TG_RETRY_BACKOFF * attempt))
                    time.sleep(wait)
                    continue
                if resp.status_code == 200 and resp.json().get("ok"):
                    return resp.json()
                log.warning("Telegram %s failed: %s", method, resp.text[:150])
                return None
            except requests.RequestException as exc:
                log.warning("Telegram network error attempt %d: %s", attempt, exc)
                time.sleep(TG_RETRY_BACKOFF * attempt)
        return None

    def send_message(self, text: str, reply_markup: dict | None = None) -> dict | None:
        p = {"chat_id": self.chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        if reply_markup is not None:
            p["reply_markup"] = json.dumps(reply_markup)
        return self._request("sendMessage", p)

    def send_photo(self, photo_url: str, caption: str, reply_markup: dict | None = None) -> dict | None:
        p = {"chat_id": self.chat_id, "photo": photo_url, "caption": caption, "parse_mode": "HTML"}
        if reply_markup is not None:
            p["reply_markup"] = json.dumps(reply_markup)
        return self._request("sendPhoto", p)

    def edit_message(self, message_id: int, text: str, reply_markup: dict | None = None) -> dict | None:
        p = {"chat_id": self.chat_id, "message_id": message_id, "text": text,
             "parse_mode": "HTML", "disable_web_page_preview": True}
        if reply_markup is not None:
            p["reply_markup"] = json.dumps(reply_markup)
        return self._request("editMessageText", p)

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self._request("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})

    # ── Market alert ─────────────────────────────────────────────────────

    def send_market_alert(self, event: dict) -> bool:
        title       = event.get("title", "Unknown Market")
        slug        = event.get("slug", "")
        image_url   = event.get("image", "") or event.get("icon", "")
        tags        = event.get("tags", [])
        description = event.get("description", "")

        tag_line   = ", ".join(t.get("label", "") for t in tags if t.get("label")) or "Crypto"
        market_url = f"{POLYMARKET_BASE}/event/{slug}" if slug else POLYMARKET_BASE
        short_desc = (description[:200] + "…") if len(description) > 200 else description

        # Show top 3 tracked NO prices
        tracked_lines = ""
        if self.backtest:
            open_rows = self.backtest.get_open()
            event_rows = [r for r in open_rows if r.get("event_title") == title]
            if event_rows:
                tracked_lines = "\n\n📊 <b>Tracked (NO bet $100)</b>\n"
                for r in event_rows[:3]:
                    q = r["question"][:45]
                    tracked_lines += f"  • NO@<code>{r['no_price_open']:.2f}</code> — {_escape_html(q)}\n"

        caption = (
            f"⚡ <b>New Market</b>\n\n"
            f"<b>{_escape_html(title)}</b>\n\n"
            f"📁 {_escape_html(tag_line)}\n\n"
        )
        if short_desc:
            caption += f"<i>{_escape_html(short_desc)}</i>"
        caption += tracked_lines

        markup = {"inline_keyboard": [[{"text": "🔗 Trade on Polymarket", "url": market_url}]]}

        if image_url:
            res = self.send_photo(image_url, caption, markup)
            if res:
                return True
        return self.send_message(caption, markup) is not None

    def send_resolve_notification(self, row: dict):
        """Notify when a tracked sub-market resolves."""
        icon = "✅" if row["status"] == "won" else "❌"
        text = (
            f"{icon} <b>Backtest Update</b>\n\n"
            f"<b>{_escape_html(row['event_title'])}</b>\n"
            f"<i>{_escape_html(row['question'][:70])}</i>\n\n"
            f"Outcome: <b>{row['outcome']}</b>\n"
            f"NO entry: <code>{row['no_price_open']:.2f}</code>\n"
            f"P&L: <b>{_fmt_pnl(row['pnl'])}</b>"
        )
        self.send_message(text)

    def send_startup_message(self):
        kws = self.keywords.list() if self.keywords else []
        self.send_message(
            "🟢 <b>Polymarket Monitor v3</b>\n\n"
            f"🔍 Keywords: <code>{_escape_html(', '.join(kws))}</code>\n"
            f"⏱ Poll: <code>{POLL_INTERVAL}s</code>\n"
            f"📊 Backtest: <code>$100 NO</code> en top-3 sub-mercados\n\n"
            "Envíame cualquier mensaje para abrir el menú."
        )

    # ── Menu ─────────────────────────────────────────────────────────────

    @staticmethod
    def _main_menu_markup() -> dict:
        return {"inline_keyboard": [
            [{"text": "📋 Keywords",        "callback_data": "menu:keywords"},
             {"text": "📊 Status",          "callback_data": "menu:status"}],
            [{"text": "🕒 Últimos matches", "callback_data": "menu:last"}],
            [{"text": "📈 Backtest",        "callback_data": "menu:bt_open"}],
            [{"text": "❓ Ayuda",           "callback_data": "menu:help"}],
        ]}

    def _main_menu_text(self) -> str:
        return "🤖 <b>Polymarket Tracker</b>\n\nElige una opción:"

    def _keywords_view(self) -> tuple[str, dict]:
        kws = self.keywords.list() if self.keywords else []
        body = "\n".join(f"• <code>{_escape_html(k)}</code>" for k in kws) or "<i>Sin keywords.</i>"
        markup = {"inline_keyboard": [
            [{"text": "➕ Añadir", "callback_data": "kw:add"},
             {"text": "➖ Quitar", "callback_data": "kw:remove"}],
            [{"text": "⬅ Volver", "callback_data": "menu:main"}],
        ]}
        return f"📋 <b>Keywords activas</b>\n\n{body}", markup

    def _remove_view(self) -> tuple[str, dict]:
        kws = self.keywords.list() if self.keywords else []
        rows = [[{"text": f"❌ {k}", "callback_data": f"kw:del:{k}"}] for k in kws]
        rows.append([{"text": "⬅ Volver", "callback_data": "menu:keywords"}])
        return ("Pulsa la keyword a eliminar:" if kws else "<i>No hay keywords.</i>"), {"inline_keyboard": rows}

    def _status_view(self) -> tuple[str, dict]:
        now    = datetime.now(timezone.utc)
        uptime = now - self.started_at
        h, rem = divmod(int(uptime.total_seconds()), 3600)
        m, s   = divmod(rem, 60)
        since  = f"hace {int((now - self.last_poll_at).total_seconds())}s" if self.last_poll_at else "—"
        kws    = self.keywords.list() if self.keywords else []
        total  = self.history.total() if self.history else 0
        bt     = self.backtest.summary() if self.backtest else {}
        text = (
            "📊 <b>Status</b>\n\n"
            f"🟢 Bot activo\n"
            f"⏱ Uptime: <code>{h}h {m}m {s}s</code>\n"
            f"🔄 Último poll: <code>{since}</code>\n"
            f"🔍 Keywords: <code>{len(kws)}</code>\n"
            f"🎯 Matches: <code>{total}</code>\n"
            f"👁 Eventos vistos: <code>{self.seen_count}</code>\n\n"
            f"📈 Backtest — open: <code>{bt.get('open',0)}</code> | "
            f"won: <code>{bt.get('won',0)}</code> | lost: <code>{bt.get('lost',0)}</code>\n"
            f"💰 P&L: <code>{_fmt_pnl(bt.get('total_pnl',0))}</code> "
            f"ROI: <code>{_fmt_roi(bt.get('roi',0))}</code>"
        )
        markup = {"inline_keyboard": [
            [{"text": "🔄 Refrescar", "callback_data": "menu:status"},
             {"text": "⬅ Volver",    "callback_data": "menu:main"}],
        ]}
        return text, markup

    def _last_view(self) -> tuple[str, dict]:
        latest = self.history.latest(10) if self.history else []
        if not latest:
            return ("🕒 <b>Últimos matches</b>\n\n<i>Aún no hay matches.</i>",
                    {"inline_keyboard": [[{"text": "⬅ Volver", "callback_data": "menu:main"}]]})
        text = "🕒 <b>Últimos matches</b>\n\n"
        rows = []
        for e in latest:
            label = e["title"][:47] + "…" if len(e["title"]) > 50 else e["title"]
            text += f"• <b>{_escape_html(label)}</b> — <i>{_relative_time(e.get('matched_at',''))}</i>\n"
            rows.append([{"text": f"🎯 {label}", "url": e["url"]}])
        rows.append([{"text": "⬅ Volver", "callback_data": "menu:main"}])
        return text, {"inline_keyboard": rows}

    def _bt_open_view(self) -> tuple[str, dict]:
        rows = self.backtest.get_open() if self.backtest else []
        if not rows:
            text = "📈 <b>Backtest — Posiciones abiertas</b>\n\n<i>Sin posiciones abiertas aún.</i>"
        else:
            text = f"📈 <b>Backtest — {len(rows)} abiertas</b>\n\n"
            for r in rows[:15]:
                q    = r["question"][:50]
                when = _relative_time(r["detected_at"])
                text += (
                    f"• <code>NO@{r['no_price_open']:.2f}</code> — "
                    f"{_escape_html(q)} <i>({when})</i>\n"
                )
        markup = {"inline_keyboard": [
            [{"text": "📉 Ver cerradas", "callback_data": "menu:bt_closed"},
             {"text": "📊 Resumen",     "callback_data": "menu:bt_summary"}],
            [{"text": "⬅ Volver",       "callback_data": "menu:main"}],
        ]}
        return text, markup

    def _bt_closed_view(self) -> tuple[str, dict]:
        rows = self.backtest.get_closed(20) if self.backtest else []
        if not rows:
            text = "📉 <b>Backtest — Cerradas</b>\n\n<i>Sin posiciones cerradas aún.</i>"
        else:
            text = "📉 <b>Backtest — Últimas cerradas</b>\n\n"
            for r in rows[:15]:
                icon = "✅" if r["outcome"] == "NO" else "❌"
                q    = r["question"][:45]
                text += (
                    f"{icon} <code>NO@{r['no_price_open']:.2f}</code> → "
                    f"<b>{_fmt_pnl(r['pnl'])}</b> — {_escape_html(q)}\n"
                )
        markup = {"inline_keyboard": [
            [{"text": "📈 Ver abiertas",  "callback_data": "menu:bt_open"},
             {"text": "📊 Resumen",      "callback_data": "menu:bt_summary"}],
            [{"text": "⬅ Volver",        "callback_data": "menu:main"}],
        ]}
        return text, markup

    def _bt_summary_view(self) -> tuple[str, dict]:
        s = self.backtest.summary() if self.backtest else {}
        closed   = s.get("won", 0) + s.get("lost", 0)
        wr       = (s.get("won", 0) / closed * 100) if closed > 0 else 0.0
        deployed = closed * BET_SIZE_USD
        text = (
            "📊 <b>Backtest — Resumen</b>\n\n"
            f"💰 Capital por apuesta: <code>${BET_SIZE_USD:.0f}</code> en NO\n"
            f"📂 Posiciones abiertas: <code>{s.get('open',0)}</code>\n"
            f"✅ Ganadas: <code>{s.get('won',0)}</code>\n"
            f"❌ Perdidas: <code>{s.get('lost',0)}</code>\n"
            f"🎯 Win rate: <code>{wr:.1f}%</code>\n\n"
            f"💵 Capital desplegado: <code>${deployed:.0f}</code>\n"
            f"💰 P&L neto: <code>{_fmt_pnl(s.get('total_pnl',0))}</code>\n"
            f"📈 ROI: <code>{_fmt_roi(s.get('roi',0))}</code>"
        )
        markup = {"inline_keyboard": [
            [{"text": "📈 Abiertas",  "callback_data": "menu:bt_open"},
             {"text": "📉 Cerradas", "callback_data": "menu:bt_closed"}],
            [{"text": "⬅ Volver",    "callback_data": "menu:main"}],
        ]}
        return text, markup

    def _help_view(self) -> tuple[str, dict]:
        text = (
            "❓ <b>Ayuda</b>\n\n"
            "Vigilo Polymarket (Crypto) y aviso cuando aparece un mercado con tus keywords.\n\n"
            "Cuando detecto uno, guardo automáticamente los <b>3 sub-mercados con NO más caro</b> "
            "(los umbrales más altos = los que el mercado considera menos probables) "
            "y simulo una apuesta de <b>$100 en NO</b> para backtestear la estrategia.\n\n"
            "<b>Menú</b>\n"
            "• <b>Keywords</b> — añade/quita palabras clave\n"
            "• <b>Status</b> — uptime, contadores, P&L rápido\n"
            "• <b>Últimos matches</b> — mercados detectados\n"
            "• <b>Backtest</b> — posiciones abiertas, cerradas y resumen"
        )
        return text, {"inline_keyboard": [[{"text": "⬅ Volver", "callback_data": "menu:main"}]]}

    # ── Update handling ───────────────────────────────────────────────────

    def poll_updates(self):
        params = {"timeout": 0, "allowed_updates": json.dumps(["message", "callback_query"])}
        if self.update_offset is not None:
            params["offset"] = self.update_offset
        try:
            resp = requests.get(f"{self.api_url}/getUpdates", params=params, timeout=10)
            if resp.status_code != 200:
                return
            data = resp.json()
            if not data.get("ok"):
                return
            for update in data.get("result", []):
                self.update_offset = update["update_id"] + 1
                try:
                    self._handle_update(update)
                except Exception as exc:
                    log.error("Error handling update: %s", exc, exc_info=True)
        except requests.RequestException as exc:
            log.debug("getUpdates error: %s", exc)

    def _is_authorized(self, chat_id) -> bool:
        return str(chat_id) == self.chat_id

    def _handle_update(self, update: dict):
        if "callback_query" in update:
            self._handle_callback(update["callback_query"])
        elif "message" in update:
            self._handle_message(update["message"])

    def _handle_message(self, msg: dict):
        chat_id = msg.get("chat", {}).get("id")
        if not self._is_authorized(chat_id):
            return
        text    = (msg.get("text") or "").strip()
        pending = self.pending.get(str(chat_id))

        if pending and pending.get("awaiting") == "add_keyword":
            self.pending.pop(str(chat_id), None)
            if not text:
                self.send_message("⚠ Texto vacío, cancelado.")
                return
            if self.keywords and self.keywords.add(text):
                kw = text.strip().lower()
                self.send_message(f"✅ Keyword añadida: <code>{_escape_html(kw)}</code>\n\n🔍 Escaneando…")
                if self.on_keyword_added_dry:
                    try:
                        n = self.on_keyword_added_dry(kw)
                        if n == 0:
                            self.send_message(
                                f"ℹ️ Sin mercados existentes con <code>{_escape_html(kw)}</code>. "
                                "El bot avisará cuando aparezca uno.",
                                self._main_menu_markup()
                            )
                        elif n <= 10:
                            if self.on_keyword_added:
                                self.on_keyword_added(kw)
                            self.send_message(f"✅ <b>{n}</b> mercado(s) notificado(s).", self._main_menu_markup())
                        else:
                            self.pending[str(chat_id)] = {"awaiting": "confirm_rescan", "keyword": kw}
                            self.send_message(
                                f"⚠️ <b>{n} mercados</b> encontrados con <code>{_escape_html(kw)}</code>.\n\n"
                                "¿Notificar todos?",
                                {"inline_keyboard": [[
                                    {"text": f"✅ Sí ({n})", "callback_data": f"rescan:confirm:{kw}"},
                                    {"text": "❌ No",        "callback_data": f"rescan:skip:{kw}"},
                                ]]}
                            )
                    except Exception as exc:
                        self.send_message(f"⚠ Error: {_escape_html(str(exc))}", self._main_menu_markup())
            else:
                self.send_message(f"⚠ Ya existe o inválida.", self._main_menu_markup())
            return

        self.send_message(self._main_menu_text(), self._main_menu_markup())

    def _handle_callback(self, cb: dict):
        chat_id    = cb.get("message", {}).get("chat", {}).get("id")
        message_id = cb.get("message", {}).get("message_id")
        data       = cb.get("data", "")
        if not self._is_authorized(chat_id):
            self.answer_callback(cb["id"], "No autorizado")
            return
        self.answer_callback(cb["id"])

        dispatch = {
            "menu:main":       lambda: self.edit_message(message_id, self._main_menu_text(), self._main_menu_markup()),
            "menu:keywords":   lambda: self.edit_message(message_id, *self._keywords_view()),
            "menu:status":     lambda: self.edit_message(message_id, *self._status_view()),
            "menu:last":       lambda: self.edit_message(message_id, *self._last_view()),
            "menu:help":       lambda: self.edit_message(message_id, *self._help_view()),
            "menu:bt_open":    lambda: self.edit_message(message_id, *self._bt_open_view()),
            "menu:bt_closed":  lambda: self.edit_message(message_id, *self._bt_closed_view()),
            "menu:bt_summary": lambda: self.edit_message(message_id, *self._bt_summary_view()),
            "kw:add": lambda: (
                self.pending.__setitem__(str(chat_id), {"awaiting": "add_keyword"}),
                self.edit_message(message_id,
                    "✏️ Envíame la palabra a añadir como keyword.",
                    {"inline_keyboard": [[{"text": "⬅ Cancelar", "callback_data": "kw:cancel"}]]})
            ),
            "kw:cancel": lambda: (
                self.pending.pop(str(chat_id), None),
                self.edit_message(message_id, *self._keywords_view())
            ),
            "kw:remove": lambda: self.edit_message(message_id, *self._remove_view()),
        }

        if data in dispatch:
            dispatch[data]()
        elif data.startswith("kw:del:"):
            kw = data[len("kw:del:"):]
            if self.keywords:
                self.keywords.remove(kw)
            self.edit_message(message_id, *self._remove_view())
        elif data.startswith("rescan:confirm:"):
            kw = data[len("rescan:confirm:"):]
            self.edit_message(message_id, f"⏳ Notificando mercados con <code>{_escape_html(kw)}</code>…")
            if self.on_keyword_added:
                try:
                    n = self.on_keyword_added(kw)
                    self.edit_message(message_id, f"✅ <b>{n}</b> mercado(s) notificado(s).", self._main_menu_markup())
                except Exception as exc:
                    self.edit_message(message_id, f"⚠ Error: {_escape_html(str(exc))}", self._main_menu_markup())
        elif data.startswith("rescan:skip:"):
            kw = data[len("rescan:skip:"):]
            self.edit_message(message_id,
                f"ℹ️ Omitido. Avisaré de nuevos mercados con <code>{_escape_html(kw)}</code>.",
                self._main_menu_markup())
        else:
            log.warning("Unknown callback: %s", data)


# ─── Main Monitor ────────────────────────────────────────────────────────────


class PolymarketMonitor:
    def __init__(self, dry_run: bool = False):
        self.api      = GammaAPIClient()
        self.state    = StateManager(STATE_FILE)
        self.keywords = KeywordsManager(KEYWORDS_FILE, DEFAULT_KEYWORDS)
        self.history  = MatchHistory(HISTORY_FILE)
        self.backtest = BacktestTracker(BACKTEST_DB)
        self.dry_run  = dry_run
        self.bot: TelegramBot | None = None

        if not dry_run:
            if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
                log.error("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in .env")
                sys.exit(1)
            self.bot = TelegramBot(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)
            self.bot.keywords             = self.keywords
            self.bot.history              = self.history
            self.bot.backtest             = self.backtest
            self.bot.seen_count           = len(self.state.seen)
            self.bot.on_keyword_added     = self.rescan_for_keyword
            self.bot.on_keyword_added_dry = self.rescan_for_keyword_dry

    # ── Rescan helpers ────────────────────────────────────────────────────

    def rescan_for_keyword_dry(self, keyword: str) -> int:
        kw     = keyword.strip().lower()
        events = self.api.fetch_all_crypto_events()
        return sum(1 for e in events if matches_keywords(e, [kw]) and self.state.is_new(e["id"]))

    def rescan_for_keyword(self, keyword: str) -> int:
        kw     = keyword.strip().lower()
        events = self.api.fetch_all_crypto_events()
        count  = 0
        for event in events:
            if matches_keywords(event, [kw]) and self.state.is_new(event["id"]):
                self._handle_match(event)
                count += 1
        return count

    # ── Scan / poll ───────────────────────────────────────────────────────

    def initial_scan(self):
        log.info("🔍 Running initial scan of all active Crypto markets…")
        try:
            events = self.api.fetch_all_crypto_events()
        except requests.RequestException as exc:
            log.error("Initial scan failed: %s", exc)
            return
        log.info("Fetched %d events", len(events))
        kws = self.keywords.list()
        new = [e for e in events if matches_keywords(e, kws) and self.state.is_new(e["id"])]
        log.info("New matches: %d", len(new))
        for event in new:
            self._handle_match(event)

    def poll_once(self):
        try:
            events = self.api.fetch_crypto_events(limit=50)
        except requests.RequestException as exc:
            log.warning("API poll failed: %s", exc)
            return
        kws = self.keywords.list()
        for event in events:
            if matches_keywords(event, kws) and self.state.is_new(event["id"]):
                self._handle_match(event)
        if self.bot:
            self.bot.last_poll_at = datetime.now(timezone.utc)
            self.bot.seen_count   = len(self.state.seen)

    def resolve_check(self):
        """Periodically check if open backtest positions have resolved."""
        try:
            n = self.backtest.resolve_open_markets(self.api)
            if n > 0:
                log.info("Resolved %d backtest positions", n)
                # Notify each resolved position
                if self.bot:
                    closed = self.backtest.get_closed(n)
                    for row in closed[:n]:
                        self.bot.send_resolve_notification(row)
        except Exception as exc:
            log.warning("resolve_check error: %s", exc)

    def _handle_match(self, event: dict):
        title    = event.get("title", "Unknown")
        event_id = str(event["id"])
        log.info("🎯 MATCH: [%s] %s", event_id, title)

        # Track sub-markets for backtest BEFORE notifying
        tracked = self.backtest.track_event(event)
        if tracked:
            log.info("  📊 %d sub-markets tracked for backtest", tracked)

        if self.dry_run:
            log.info("  (dry-run)")
        else:
            success = self.bot.send_market_alert(event) if self.bot else False
            if not success:
                log.warning("  Notification failed, will retry next poll")
                return

        self.state.mark_seen(event_id, title)
        self.history.add(event)

    def run(self):
        log.info("=" * 60)
        log.info("  Polymarket Crypto Public Sales Monitor v3")
        log.info("  Keywords: %s", ", ".join(self.keywords.list()))
        log.info("  Poll: %ds | Backtest: $%.0f NO top-3 sub-markets", POLL_INTERVAL, BET_SIZE_USD)
        log.info("=" * 60)

        if self.bot:
            self.bot.send_startup_message()

        self.initial_scan()
        self.state.cleanup(max_age_days=30)

        last_market_poll  = 0.0
        last_resolve_check = 0.0
        RESOLVE_INTERVAL  = 3600  # check resolutions every hour

        log.info("Monitoring started (Ctrl+C to stop)…")
        while True:
            try:
                if self.bot:
                    self.bot.poll_updates()

                now = time.monotonic()
                if now - last_market_poll >= POLL_INTERVAL:
                    self.poll_once()
                    last_market_poll = now

                if now - last_resolve_check >= RESOLVE_INTERVAL:
                    self.resolve_check()
                    last_resolve_check = now

                time.sleep(2)
            except KeyboardInterrupt:
                log.info("Shutting down…")
                break
            except Exception as exc:
                log.error("Unexpected error: %s", exc, exc_info=True)
                time.sleep(POLL_INTERVAL)


# ─── Test Mode ────────────────────────────────────────────────────────────────


def run_test():
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.error("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env first!")
        sys.exit(1)
    bot = TelegramBot(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)
    bot.keywords = KeywordsManager(KEYWORDS_FILE, DEFAULT_KEYWORDS)
    bot.history  = MatchHistory(HISTORY_FILE)
    bot.backtest = BacktestTracker(BACKTEST_DB)
    api = GammaAPIClient()
    try:
        events     = api.fetch_crypto_events(limit=10)
        kws        = bot.keywords.list()
        test_event = next((e for e in events if matches_keywords(e, kws)), events[0] if events else None)
        if test_event:
            log.info("Test event: %s", test_event.get("title"))
            bot.send_market_alert(test_event)
    except requests.RequestException as exc:
        log.error("API error: %s", exc)
        sys.exit(1)


# ─── Entry Point ──────────────────────────────────────────────────────────────


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--test",    action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.test:
        run_test()
    else:
        PolymarketMonitor(dry_run=args.dry_run).run()
