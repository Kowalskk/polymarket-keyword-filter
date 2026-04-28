#!/usr/bin/env python3
"""
Polymarket Crypto "Public Sales" Monitor → Telegram Notifier

Polls the Polymarket Gamma API for new Crypto events matching configurable
keywords and sends rich Telegram notifications. Includes an inline-button
menu (any message to the bot opens it) for managing keywords, viewing
status, and browsing recent matches.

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
DEFAULT_KEYWORDS = [
    kw.strip().lower()
    for kw in os.getenv("KEYWORDS", "public sale,commitments,committed").split(",")
    if kw.strip()
]

GAMMA_API_BASE = "https://gamma-api.polymarket.com"
CRYPTO_TAG_ID = "21"  # Polymarket "Crypto" category tag
BASE_DIR = Path(__file__).parent
STATE_FILE = BASE_DIR / "seen_events.json"
KEYWORDS_FILE = BASE_DIR / "keywords.json"
HISTORY_FILE = BASE_DIR / "match_history.json"
HISTORY_MAX = 50
POLYMARKET_BASE = "https://polymarket.com"

USER_AGENT = "PolymarketCryptoMonitor/2.0"

# Telegram retry
TG_MAX_RETRIES = 3
TG_RETRY_BACKOFF = 1.5

# ─── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-7s │ %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("polymarket-monitor")

# ─── State Manager (seen events) ─────────────────────────────────────────────


class StateManager:
    """Persists IDs of already-notified events to a JSON file."""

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


# ─── Keywords Manager ────────────────────────────────────────────────────────


class KeywordsManager:
    """Persists user-editable keywords in keywords.json (falls back to .env)."""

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
                log.info("Loaded %d keywords from %s", len(self.keywords), self.path.name)
                return
            except (json.JSONDecodeError, IOError) as exc:
                log.warning("Could not load keywords file: %s", exc)
        self.keywords = list(defaults)
        self._save()
        log.info("Initialized keywords from defaults: %s", ", ".join(self.keywords))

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
    """Keeps the last N matches for the /Last menu."""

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
        self.entries = self.entries[: self.max_entries]
        self._save()

    def latest(self, n: int = 10) -> list[dict]:
        return self.entries[:n]

    def total(self) -> int:
        return len(self.entries)


# ─── Gamma API Client ────────────────────────────────────────────────────────


class GammaAPIClient:
    """Thin wrapper around the Polymarket Gamma API."""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})

    def fetch_crypto_events(self, limit: int = 50, offset: int = 0) -> list[dict]:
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


# ─── Telegram Bot (notifications + inline menu) ──────────────────────────────


def _relative_time(iso_ts: str) -> str:
    """Return a short relative time string (e.g. 'hace 2h', 'hace 3d')."""
    try:
        ts = datetime.fromisoformat(iso_ts)
    except (ValueError, TypeError):
        return "?"
    delta = datetime.now(timezone.utc) - ts
    secs = int(delta.total_seconds())
    if secs < 60:
        return f"hace {secs}s"
    if secs < 3600:
        return f"hace {secs // 60}m"
    if secs < 86400:
        return f"hace {secs // 3600}h"
    return f"hace {secs // 86400}d"


def _escape_html(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


class TelegramBot:
    """Sends notifications AND handles incoming menu interactions."""

    API_BASE = "https://api.telegram.org/bot{token}"

    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = str(chat_id)
        self.api_url = self.API_BASE.format(token=token)
        self.update_offset: int | None = None
        # Per-chat state: e.g. {"awaiting": "add_keyword"}
        self.pending: dict[str, dict] = {}
        # Wired in by main monitor:
        self.keywords: KeywordsManager | None = None
        self.history: MatchHistory | None = None
        self.on_keyword_added = None  # callable(keyword) -> int (matches found)
        self.on_keyword_added_dry = None  # callable(keyword) -> int (count only, no notify)
        self.on_keyword_confirm = None  # callable(keyword) -> None (notify all pending)
        self.started_at = datetime.now(timezone.utc)
        self.last_poll_at: datetime | None = None
        self.match_count = 0
        self.seen_count = 0

    # ── Low-level request with retry ─────────────────────────────────────

    def _request(self, method: str, payload: dict, files: dict | None = None) -> dict | None:
        url = f"{self.api_url}/{method}"
        for attempt in range(1, TG_MAX_RETRIES + 1):
            try:
                resp = requests.post(url, data=payload, files=files, timeout=15)
                if resp.status_code == 429:
                    try:
                        wait = int(resp.json().get("parameters", {}).get("retry_after", TG_RETRY_BACKOFF * attempt))
                    except Exception:
                        wait = int(TG_RETRY_BACKOFF * attempt)
                    log.warning("Telegram 429, sleeping %ds", wait)
                    time.sleep(wait)
                    continue
                if resp.status_code == 200 and resp.json().get("ok"):
                    return resp.json()
                log.warning("Telegram %s failed (%d): %s", method, resp.status_code, resp.text[:200])
                return None
            except requests.RequestException as exc:
                log.warning("Telegram %s network error attempt %d/%d: %s",
                            method, attempt, TG_MAX_RETRIES, exc)
                time.sleep(TG_RETRY_BACKOFF * attempt)
        return None

    # ── Outgoing messages ────────────────────────────────────────────────

    def send_message(self, text: str, reply_markup: dict | None = None) -> dict | None:
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup)
        return self._request("sendMessage", payload)

    def send_photo(self, photo_url: str, caption: str, reply_markup: dict | None = None) -> dict | None:
        payload = {
            "chat_id": self.chat_id,
            "photo": photo_url,
            "caption": caption,
            "parse_mode": "HTML",
        }
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup)
        return self._request("sendPhoto", payload)

    def edit_message(self, message_id: int, text: str, reply_markup: dict | None = None) -> dict | None:
        payload = {
            "chat_id": self.chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup)
        return self._request("editMessageText", payload)

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self._request("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})

    # ── Market alert ─────────────────────────────────────────────────────

    def send_market_alert(self, event: dict) -> bool:
        title = event.get("title", "Unknown Market")
        slug = event.get("slug", "")
        image_url = event.get("image", "") or event.get("icon", "")
        tags = event.get("tags", [])
        description = event.get("description", "")

        tag_labels = [t.get("label", "") for t in tags if t.get("label")]
        tag_line = ", ".join(tag_labels) if tag_labels else "Crypto"
        market_url = f"{POLYMARKET_BASE}/event/{slug}" if slug else POLYMARKET_BASE
        short_desc = (description[:200] + "…") if len(description) > 200 else description

        caption = (
            f"⚡ <b>New Market</b>\n\n"
            f"<b>{_escape_html(title)}</b>\n\n"
            f"📁 {_escape_html(tag_line)}\n\n"
        )
        if short_desc:
            caption += f"<i>{_escape_html(short_desc)}</i>\n\n"

        reply_markup = {
            "inline_keyboard": [
                [{"text": "🔗 Trade on Polymarket", "url": market_url}]
            ]
        }

        if image_url:
            res = self.send_photo(image_url, caption, reply_markup)
            if res:
                return True
            # fallback to plain text
        return self.send_message(caption, reply_markup) is not None

    # ── Startup ──────────────────────────────────────────────────────────

    def send_startup_message(self):
        kws = self.keywords.list() if self.keywords else []
        text = (
            "🟢 <b>Polymarket Monitor Started</b>\n\n"
            f"🔍 Keywords: <code>{_escape_html(', '.join(kws))}</code>\n"
            f"⏱ Poll interval: <code>{POLL_INTERVAL}s</code>\n"
            f"📂 Category: <code>Crypto</code>\n\n"
            "Envíame cualquier mensaje para abrir el menú."
        )
        self.send_message(text)

    # ── Menu views ───────────────────────────────────────────────────────

    @staticmethod
    def _main_menu_markup() -> dict:
        return {
            "inline_keyboard": [
                [{"text": "📋 Keywords", "callback_data": "menu:keywords"},
                 {"text": "📊 Status", "callback_data": "menu:status"}],
                [{"text": "🕒 Últimos matches", "callback_data": "menu:last"}],
                [{"text": "❓ Ayuda", "callback_data": "menu:help"}],
            ]
        }

    def _main_menu_text(self) -> str:
        return "🤖 <b>Polymarket Tracker</b>\n\nElige una opción:"

    def _keywords_view(self) -> tuple[str, dict]:
        kws = self.keywords.list() if self.keywords else []
        if kws:
            body = "\n".join(f"• <code>{_escape_html(k)}</code>" for k in kws)
        else:
            body = "<i>Sin keywords configuradas.</i>"
        text = f"📋 <b>Keywords activas</b>\n\n{body}"
        markup = {
            "inline_keyboard": [
                [{"text": "➕ Añadir", "callback_data": "kw:add"},
                 {"text": "➖ Quitar", "callback_data": "kw:remove"}],
                [{"text": "⬅ Volver", "callback_data": "menu:main"}],
            ]
        }
        return text, markup

    def _remove_view(self) -> tuple[str, dict]:
        kws = self.keywords.list() if self.keywords else []
        rows = [[{"text": f"❌ {k}", "callback_data": f"kw:del:{k}"}] for k in kws]
        rows.append([{"text": "⬅ Volver", "callback_data": "menu:keywords"}])
        text = "Pulsa la keyword a eliminar:" if kws else "<i>No hay keywords para quitar.</i>"
        return text, {"inline_keyboard": rows}

    def _status_view(self) -> tuple[str, dict]:
        now = datetime.now(timezone.utc)
        uptime = now - self.started_at
        hours, rem = divmod(int(uptime.total_seconds()), 3600)
        minutes, seconds = divmod(rem, 60)
        if self.last_poll_at:
            since = int((now - self.last_poll_at).total_seconds())
            last_poll = f"hace {since}s"
        else:
            last_poll = "—"
        kws = self.keywords.list() if self.keywords else []
        total_matches = self.history.total() if self.history else 0
        text = (
            "📊 <b>Status</b>\n\n"
            f"🟢 Bot activo\n"
            f"⏱ Uptime: <code>{hours}h {minutes}m {seconds}s</code>\n"
            f"🔄 Último poll: <code>{last_poll}</code>\n"
            f"🔍 Keywords: <code>{len(kws)}</code>\n"
            f"🎯 Matches totales: <code>{total_matches}</code>\n"
            f"👁 Eventos vistos: <code>{self.seen_count}</code>"
        )
        markup = {
            "inline_keyboard": [
                [{"text": "🔄 Refrescar", "callback_data": "menu:status"},
                 {"text": "⬅ Volver", "callback_data": "menu:main"}],
            ]
        }
        return text, markup

    def _last_view(self) -> tuple[str, dict]:
        latest = self.history.latest(10) if self.history else []
        if not latest:
            text = "🕒 <b>Últimos matches</b>\n\n<i>Aún no hay matches registrados.</i>"
            markup = {"inline_keyboard": [[{"text": "⬅ Volver", "callback_data": "menu:main"}]]}
            return text, markup
        text = "🕒 <b>Últimos matches</b>\n\n"
        rows = []
        for entry in latest:
            label = entry["title"]
            if len(label) > 50:
                label = label[:47] + "…"
            when = _relative_time(entry.get("matched_at", ""))
            text += f"• <b>{_escape_html(label)}</b> — <i>{when}</i>\n"
            rows.append([{"text": f"🎯 {label}", "url": entry["url"]}])
        rows.append([{"text": "⬅ Volver", "callback_data": "menu:main"}])
        return text, {"inline_keyboard": rows}

    def _help_view(self) -> tuple[str, dict]:
        text = (
            "❓ <b>Ayuda</b>\n\n"
            "Este bot vigila Polymarket (categoría Crypto) y te avisa cuando "
            "aparece un mercado cuyo título, descripción o sub-mercados "
            "contienen alguna de tus keywords.\n\n"
            "<b>Menú</b>\n"
            "• <b>Keywords</b> — añade o quita palabras clave\n"
            "• <b>Status</b> — uptime, último poll, contadores\n"
            "• <b>Últimos matches</b> — los 10 mercados más recientes\n\n"
            "Cualquier mensaje que envíes abre este menú."
        )
        markup = {"inline_keyboard": [[{"text": "⬅ Volver", "callback_data": "menu:main"}]]}
        return text, markup

    # ── Update polling + dispatch ────────────────────────────────────────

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

    def _is_authorized(self, chat_id: int | str) -> bool:
        return str(chat_id) == self.chat_id

    def _handle_update(self, update: dict):
        if "callback_query" in update:
            self._handle_callback(update["callback_query"])
        elif "message" in update:
            self._handle_message(update["message"])

    def _handle_message(self, msg: dict):
        chat = msg.get("chat", {})
        chat_id = chat.get("id")
        if not self._is_authorized(chat_id):
            log.warning("Ignoring message from unauthorized chat %s", chat_id)
            return

        text = (msg.get("text") or "").strip()
        pending = self.pending.get(str(chat_id))

        # If we were waiting for a keyword input, consume this message
        if pending and pending.get("awaiting") == "add_keyword":
            self.pending.pop(str(chat_id), None)
            if not text:
                self.send_message("⚠ Texto vacío, cancelado.")
            elif self.keywords and self.keywords.add(text):
                kw = text.strip().lower()
                self.send_message(
                    f"✅ Keyword añadida: <code>{_escape_html(kw)}</code>\n\n"
                    f"🔍 Escaneando mercados existentes…"
                )
                if self.on_keyword_added_dry:
                    try:
                        n = self.on_keyword_added_dry(kw)
                        if n == 0:
                            self.send_message(
                                f"ℹ️ Ningún mercado activo existente coincide con <code>{_escape_html(kw)}</code>.\n"
                                f"El bot avisará cuando aparezca uno nuevo.",
                                self._main_menu_markup(),
                            )
                        elif n <= 10:
                            # Pocos matches — notificar directamente
                            if self.on_keyword_added:
                                self.on_keyword_added(kw)
                            self.send_message(
                                f"✅ <b>{n}</b> mercado(s) encontrado(s) y notificado(s).",
                                self._main_menu_markup(),
                            )
                        else:
                            # Demasiados — pedir confirmación
                            self.pending[str(chat_id)] = {"awaiting": "confirm_rescan", "keyword": kw, "count": n}
                            self.send_message(
                                f"⚠️ Se encontraron <b>{n} mercados</b> existentes con "
                                f"<code>{_escape_html(kw)}</code>.\n\n"
                                f"¿Quieres recibir notificación de todos?",
                                {"inline_keyboard": [
                                    [{"text": f"✅ Sí, notificar los {n}", "callback_data": f"rescan:confirm:{kw}"},
                                     {"text": "❌ No, omitir", "callback_data": f"rescan:skip:{kw}"}],
                                ]},
                            )
                    except Exception as exc:
                        log.error("Rescan dry failed: %s", exc, exc_info=True)
                        self.send_message(f"⚠ Error en el escaneo: {_escape_html(str(exc))}", self._main_menu_markup())
                else:
                    self.send_message("Listo.", self._main_menu_markup())
            else:
                self.send_message(
                    f"⚠ <code>{_escape_html(text.lower())}</code> ya existe o es inválida.",
                    self._main_menu_markup(),
                )
            return

        # Default: any message opens the main menu
        self.send_message(self._main_menu_text(), self._main_menu_markup())

    def _handle_callback(self, cb: dict):
        chat_id = cb.get("message", {}).get("chat", {}).get("id")
        if not self._is_authorized(chat_id):
            self.answer_callback(cb["id"], "No autorizado")
            return

        data = cb.get("data", "")
        message_id = cb.get("message", {}).get("message_id")
        self.answer_callback(cb["id"])

        if data == "menu:main":
            self.edit_message(message_id, self._main_menu_text(), self._main_menu_markup())
        elif data == "menu:keywords":
            text, markup = self._keywords_view()
            self.edit_message(message_id, text, markup)
        elif data == "menu:status":
            text, markup = self._status_view()
            self.edit_message(message_id, text, markup)
        elif data == "menu:last":
            text, markup = self._last_view()
            self.edit_message(message_id, text, markup)
        elif data == "menu:help":
            text, markup = self._help_view()
            self.edit_message(message_id, text, markup)
        elif data == "kw:add":
            self.pending[str(chat_id)] = {"awaiting": "add_keyword"}
            self.edit_message(
                message_id,
                "✏️ Envíame ahora la palabra (o frase) a añadir como keyword.",
                {"inline_keyboard": [[{"text": "⬅ Cancelar", "callback_data": "kw:cancel"}]]},
            )
        elif data == "kw:cancel":
            self.pending.pop(str(chat_id), None)
            text, markup = self._keywords_view()
            self.edit_message(message_id, text, markup)
        elif data == "kw:remove":
            text, markup = self._remove_view()
            self.edit_message(message_id, text, markup)
        elif data.startswith("kw:del:"):
            kw = data[len("kw:del:"):]
            if self.keywords and self.keywords.remove(kw):
                self.answer_callback(cb["id"], f"❌ {kw} eliminada")
            text, markup = self._remove_view()
            self.edit_message(message_id, text, markup)
        elif data.startswith("rescan:confirm:"):
            kw = data[len("rescan:confirm:"):]
            self.edit_message(message_id, f"⏳ Enviando notificaciones para <code>{_escape_html(kw)}</code>…")
            if self.on_keyword_added:
                try:
                    n = self.on_keyword_added(kw)
                    self.edit_message(message_id, f"✅ <b>{n}</b> mercado(s) notificado(s).", self._main_menu_markup())
                except Exception as exc:
                    self.edit_message(message_id, f"⚠ Error: {_escape_html(str(exc))}", self._main_menu_markup())
        elif data.startswith("rescan:skip:"):
            kw = data[len("rescan:skip:"):]
            self.edit_message(
                message_id,
                f"ℹ️ Mercados existentes omitidos. El bot avisará de nuevos mercados con <code>{_escape_html(kw)}</code>.",
                self._main_menu_markup(),
            )
        else:
            log.warning("Unknown callback data: %s", data)


# ─── Keyword Matcher ─────────────────────────────────────────────────────────


def matches_keywords(event: dict, keywords: list[str]) -> bool:
    if not keywords:
        return False
    parts: list[str] = [
        event.get("title", "").lower(),
        event.get("description", "").lower(),
        event.get("slug", "").lower(),
    ]
    for market in event.get("markets", []):
        parts.append(market.get("question", "").lower())
        parts.append(market.get("description", "").lower())
        parts.append(market.get("slug", "").lower())
    combined = " ".join(parts)
    return any(kw in combined for kw in keywords)


# ─── Main Monitor ────────────────────────────────────────────────────────────


class PolymarketMonitor:
    def __init__(self, dry_run: bool = False):
        self.api = GammaAPIClient()
        self.state = StateManager(STATE_FILE)
        self.keywords = KeywordsManager(KEYWORDS_FILE, DEFAULT_KEYWORDS)
        self.history = MatchHistory(HISTORY_FILE)
        self.dry_run = dry_run
        self.bot: TelegramBot | None = None

        if not dry_run:
            if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
                log.error("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in .env")
                sys.exit(1)
            self.bot = TelegramBot(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)
            self.bot.keywords = self.keywords
            self.bot.history = self.history
            self.bot.match_count = self.history.total()
            self.bot.seen_count = len(self.state.seen)
            self.bot.on_keyword_added = self.rescan_for_keyword
            self.bot.on_keyword_added_dry = self.rescan_for_keyword_dry

    def rescan_for_keyword_dry(self, keyword: str) -> int:
        """Counts matching unseen events for keyword WITHOUT notifying. Returns count."""
        kw = keyword.strip().lower()
        log.info("🔍 Dry rescan for keyword: %r", kw)
        try:
            events = self.api.fetch_all_crypto_events()
        except requests.RequestException as exc:
            log.error("Dry rescan fetch failed: %s", exc)
            raise
        count = sum(
            1 for e in events
            if matches_keywords(e, [kw]) and self.state.is_new(e["id"])
        )
        log.info("Dry rescan: %d unseen matches for %r", count, kw)
        return count

    def rescan_for_keyword(self, keyword: str) -> int:
        """Full rescan of all active Crypto events looking for a single new keyword.
        Notifies (and marks seen) any matches not yet in state. Returns count."""
        kw = keyword.strip().lower()
        log.info("🔁 Rescan triggered for new keyword: %r", kw)
        try:
            events = self.api.fetch_all_crypto_events()
        except requests.RequestException as exc:
            log.error("Rescan fetch failed: %s", exc)
            raise
        log.info("Rescan: scanning %d events for %r", len(events), kw)
        count = 0
        for event in events:
            if not matches_keywords(event, [kw]):
                continue
            if not self.state.is_new(event["id"]):
                continue
            self._handle_match(event)
            count += 1
        log.info("Rescan complete: %d new matches", count)
        return count

    def initial_scan(self):
        log.info("🔍 Running initial scan of all active Crypto markets…")
        try:
            events = self.api.fetch_all_crypto_events()
        except requests.RequestException as exc:
            log.error("Initial scan failed: %s", exc)
            return

        log.info("Fetched %d active Crypto events", len(events))
        kws = self.keywords.list()
        matches = [e for e in events if matches_keywords(e, kws)]
        new_matches = [e for e in matches if self.state.is_new(e["id"])]

        log.info("Keyword matches: %d total, %d new", len(matches), len(new_matches))
        for event in new_matches:
            self._handle_match(event)

        if not new_matches:
            log.info("No new matching markets found in initial scan")

    def poll_once(self):
        try:
            events = self.api.fetch_crypto_events(limit=50)
        except requests.RequestException as exc:
            log.warning("API request failed: %s", exc)
            return

        kws = self.keywords.list()
        for event in events:
            if matches_keywords(event, kws) and self.state.is_new(event["id"]):
                self._handle_match(event)

        if self.bot:
            self.bot.last_poll_at = datetime.now(timezone.utc)
            self.bot.seen_count = len(self.state.seen)

    def _handle_match(self, event: dict):
        title = event.get("title", "Unknown")
        event_id = str(event["id"])
        log.info("🎯 MATCH: [%s] %s", event_id, title)

        if self.dry_run:
            log.info("  (dry-run — skipping notification)")
        else:
            success = self.bot.send_market_alert(event) if self.bot else False
            if not success:
                log.warning("  Notification failed for %s, will retry next poll", event_id)
                return  # don't mark as seen

        self.state.mark_seen(event_id, title)
        self.history.add(event)
        if self.bot:
            self.bot.match_count = self.history.total()

    def run(self):
        log.info("=" * 60)
        log.info("  Polymarket Crypto Public Sales Monitor v2")
        log.info("  Keywords: %s", ", ".join(self.keywords.list()))
        log.info("  Poll interval: %ds", POLL_INTERVAL)
        log.info("  Dry-run: %s", self.dry_run)
        log.info("=" * 60)

        if self.bot:
            self.bot.send_startup_message()

        self.initial_scan()
        self.state.cleanup(max_age_days=30)

        log.info("Starting continuous monitoring (Ctrl+C to stop)…")
        last_market_poll = 0.0
        while True:
            try:
                # Telegram updates: every loop tick (every ~2s)
                if self.bot:
                    self.bot.poll_updates()

                # Market poll: every POLL_INTERVAL
                now = time.monotonic()
                if now - last_market_poll >= POLL_INTERVAL:
                    self.poll_once()
                    last_market_poll = now

                time.sleep(2)
            except KeyboardInterrupt:
                log.info("Shutting down gracefully…")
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
    bot.history = MatchHistory(HISTORY_FILE)

    api = GammaAPIClient()
    log.info("Fetching a sample Crypto event for testing…")
    try:
        events = api.fetch_crypto_events(limit=10)
        kws = bot.keywords.list()
        test_event = next((e for e in events if matches_keywords(e, kws)), None)
        if not test_event and events:
            test_event = events[0]
        if test_event:
            log.info("Using event: %s", test_event.get("title"))
            success = bot.send_market_alert(test_event)
            log.info("✅ Test sent" if success else "❌ Test failed")
        else:
            log.warning("No events found")
    except requests.RequestException as exc:
        log.error("API error: %s", exc)
        sys.exit(1)


# ─── Entry Point ──────────────────────────────────────────────────────────────


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Polymarket Crypto Public Sales Monitor → Telegram"
    )
    parser.add_argument("--test", action="store_true", help="Send a test notification and exit")
    parser.add_argument("--dry-run", action="store_true", help="Scan without sending notifications")
    args = parser.parse_args()

    if args.test:
        run_test()
    else:
        PolymarketMonitor(dry_run=args.dry_run).run()
