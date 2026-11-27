#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# language: Python 3.10+ | file: tempmail.py | target: Windows / Linux / macOS
# temp-mail.org session manager with an interactive menu.
#
# API (recorded from the site's HAR):
#   POST   https://web2.temp-mail.org/mailbox                  -> {token, mailbox}
#   GET    https://web2.temp-mail.org/mailbox                  (Bearer token)
#   GET    https://web2.temp-mail.org/messages                 -> {mailbox, messages[]}
#   GET    https://web2.temp-mail.org/messages/{id}            -> full message
#   GET    https://web2.temp-mail.org/messages/{id}/attachment/{aid}
#
# Run without arguments for the menu. CLI subcommands still work for scripts.

from __future__ import annotations

import argparse
import html as html_mod
import json
import os
import re
import shutil
import sys
import textwrap
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

API_BASE = "https://web2.temp-mail.org"
SITE = "https://temp-mail.org/"

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
MAIL_DIR = DATA_DIR / "mail"
SESSIONS_FILE = DATA_DIR / "sessions.json"
CONFIG_FILE = BASE_DIR / "config.json"
STATE_FILE = DATA_DIR / "state.json"

DEFAULT_CONFIG = {
    "blacklist": [],
    "whitelist": [],
    "poll_interval": 15.0,
    "request_timeout": 30,
    "max_create_attempts": 10,
    "delay_between_creates": 10.0,
    "max_rate_wait": 15.0,
}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36")

BASE_HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Origin": "https://temp-mail.org",
    "Referer": SITE,
    "Content-Type": "application/json",
    "DNT": "1",
}


# --------------------------------------------------------------------------- #
# errors
# --------------------------------------------------------------------------- #

class ApiError(RuntimeError):
    pass


class AuthError(ApiError):
    pass


class RateLimited(ApiError):
    def __init__(self, seconds: float):
        self.seconds = max(0.0, float(seconds))
        super().__init__(f"rate limited for {self.seconds:.0f}s")


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def eprint(*args: object) -> None:
    print(*args, file=sys.stderr, flush=True)


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def fmt_ts(ts: int | float | None) -> str:
    if not ts:
        return "-"
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return str(ts)


def fmt_dur(seconds: float) -> str:
    seconds = int(max(0, seconds))
    if seconds >= 3600:
        return f"{seconds // 3600} ч {seconds % 3600 // 60} мин"
    if seconds >= 60:
        return f"{seconds // 60} мин {seconds % 60} с"
    return f"{seconds} с"


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    MAIL_DIR.mkdir(parents=True, exist_ok=True)


def save_json_atomic(path: Path, obj: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def load_json(path: Path, fallback: object) -> object:
    if not path.exists():
        return fallback
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        eprint(f"[!] {path.name} повреждён ({exc}), беру значения по умолчанию")
        return fallback


# --------------------------------------------------------------------------- #
# config / domains
# --------------------------------------------------------------------------- #

def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    raw = load_json(CONFIG_FILE, {})
    if isinstance(raw, dict):
        cfg.update(raw)
    for key in ("blacklist", "whitelist"):
        items = []
        for value in cfg.get(key, []):
            try:
                d = normalize_domain(str(value))
            except ValueError:
                continue
            if d and d not in items:
                items.append(d)
        cfg[key] = items
    return cfg


def save_config(cfg: dict) -> None:
    save_json_atomic(CONFIG_FILE, cfg)


def normalize_domain(value: str) -> str:
    d = value.strip().lower().lstrip("@").rstrip(".")
    if not d:
        return ""
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.[a-z0-9-]{2,}", d):
        raise ValueError(f"плохой домен: {value!r}")
    return d


def domain_of(email: str) -> str:
    return email.rsplit("@", 1)[-1].strip().lower()


def domain_in(domain: str, entries: list[str]) -> bool:
    domain = domain.lower()
    return any(domain == e or domain.endswith("." + e) for e in entries)


def split_domains(text: str | None) -> list[str]:
    if not text:
        return []
    out: list[str] = []
    for chunk in re.split(r"[,\s]+", text.strip()):
        if not chunk:
            continue
        d = normalize_domain(chunk)
        if d and d not in out:
            out.append(d)
    return out


# --------------------------------------------------------------------------- #
# cooldown state (temp-mail throttles mailbox creation)
# --------------------------------------------------------------------------- #

def load_state() -> dict:
    raw = load_json(STATE_FILE, {})
    return raw if isinstance(raw, dict) else {}


def save_state(state: dict) -> None:
    save_json_atomic(STATE_FILE, state)


def set_cooldown(seconds: float) -> None:
    state = load_state()
    state["rate_limit_until"] = time.time() + max(0.0, seconds)
    save_state(state)


def clear_cooldown() -> None:
    state = load_state()
    if "rate_limit_until" in state:
        state.pop("rate_limit_until", None)
        save_state(state)


def cooldown_left() -> float:
    until = load_state().get("rate_limit_until")
    try:
        return max(0.0, float(until) - time.time())
    except (TypeError, ValueError):
        return 0.0


# --------------------------------------------------------------------------- #
# storage
# --------------------------------------------------------------------------- #

def load_sessions() -> list[dict]:
    raw = load_json(SESSIONS_FILE, {"sessions": []})
    sessions = raw if isinstance(raw, list) else (raw.get("sessions", []) if isinstance(raw, dict) else [])
    if not isinstance(sessions, list):
        sessions = []
    clean: list[dict] = []
    for s in sessions:
        if isinstance(s, dict) and s.get("email") and s.get("token"):
            s.setdefault("domain", domain_of(s["email"]))
            s.setdefault("created_at", "")
            s.setdefault("last_checked", None)
            s.setdefault("message_count", 0)
            s.setdefault("seen_ids", [])
            s.setdefault("dead", False)
            s.setdefault("note", "")
            clean.append(s)
    return clean


def save_sessions(sessions: list[dict]) -> None:
    save_json_atomic(SESSIONS_FILE, {"sessions": sessions})


def ordered_sessions(sessions: list[dict]) -> list[dict]:
    return sorted(sessions, key=lambda s: s.get("created_at", ""), reverse=True)


def resolve_session(sessions: list[dict], query: str) -> dict:
    view = ordered_sessions(sessions)
    q = query.strip()
    if q.isdigit():
        idx = int(q) - 1
        if 0 <= idx < len(view):
            return view[idx]
        raise SystemExit(f"[!] нет сессии #{q} (всего {len(view)})")
    ql = q.lower()
    for match in (
        [s for s in sessions if s["email"].lower() == ql],
        [s for s in sessions if s["email"].split("@")[0].lower() == ql],
        [s for s in sessions if ql in s["email"].lower()],
    ):
        if len(match) == 1:
            return match[0]
        if len(match) > 1:
            listing = "\n".join(f"  {i + 1}. {s['email']}" for i, s in enumerate(match))
            raise SystemExit(f"[!] неоднозначно {q!r}:\n{listing}")
    raise SystemExit(f"[!] нет сохранённой сессии по запросу {q!r}")


# --------------------------------------------------------------------------- #
# HTTP + API
# --------------------------------------------------------------------------- #

def _retry_after(exc: urllib.error.HTTPError) -> float:
    raw = exc.headers.get("Retry-After") if exc.headers else None
    try:
        value = float(raw)
        if value > 0:
            return value
    except (TypeError, ValueError):
        pass
    return 60.0


def _http(method: str, path: str, *, token: str | None = None,
          payload: object | None = None, raw: bool = False,
          timeout: float | None = None, retries: int = 3):
    cfg = load_config()
    if timeout is None:
        timeout = float(cfg["request_timeout"])
    max_wait = float(cfg["max_rate_wait"])

    url = API_BASE + path
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    elif method in ("POST", "PUT", "PATCH"):
        data = b"{}"
    headers = dict(BASE_HEADERS)
    if token:
        headers["Authorization"] = "Bearer " + token

    delay = 2.0
    last_err = ""
    rate_waits = 0
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                if raw:
                    return body
                if not body:
                    return {}
                return json.loads(body.decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            code = exc.code
            if code == 401:
                raise AuthError("401: токен мёртв") from None
            if code == 429:
                wait = _retry_after(exc)
                set_cooldown(wait)
                # короткие паузы переживаем сами, длинные — отдаём наверх
                if wait <= max_wait and rate_waits < 1:
                    rate_waits += 1
                    eprint(f"[~] лимит temp-mail, жду {fmt_dur(wait)}...")
                    time.sleep(wait + 1)
                    continue
                raise RateLimited(wait) from None
            if code in (500, 502, 503, 504):
                last_err = f"{code} на стороне сервера"
                eprint(f"[~] {last_err}, повтор {attempt + 1}/{retries}")
                time.sleep(delay)
                delay = min(delay * 2, 30.0)
                continue
            raise ApiError(f"HTTP {code}: {body[:300]}") from None
        except urllib.error.URLError as exc:
            last_err = f"сеть: {exc.reason}"
            eprint(f"[~] {last_err}, повтор {attempt + 1}/{retries}")
            time.sleep(delay)
            delay = min(delay * 2, 30.0)
        except TimeoutError:
            last_err = "таймаут"
            eprint(f"[~] таймаут, повтор {attempt + 1}/{retries}")
            time.sleep(delay)
            delay = min(delay * 2, 30.0)
    raise ApiError(last_err or "запрос не прошёл")


def api_create_mailbox() -> dict:
    left = cooldown_left()
    if left > 0:
        raise RateLimited(left)
    data = _http("POST", "/mailbox", payload={})
    if not isinstance(data, dict) or not data.get("token") or not data.get("mailbox"):
        raise ApiError(f"неожиданный ответ: {data!r}")
    clear_cooldown()
    return data


def api_mailbox(token: str) -> dict:
    return _http("GET", "/mailbox", token=token)


def api_messages(token: str) -> dict:
    return _http("GET", "/messages", token=token)


def api_message(token: str, message_id: str) -> dict:
    mid = urllib.parse.quote(message_id, safe="")
    return _http("GET", f"/messages/{mid}", token=token)


def api_attachment(token: str, message_id: str, attachment_id: str,
                   timeout: float = 60.0) -> bytes:
    mid = urllib.parse.quote(message_id, safe="")
    aid = urllib.parse.quote(attachment_id, safe="")
    return _http("GET", f"/messages/{mid}/attachment/{aid}", token=token,
                 raw=True, timeout=timeout)


# --------------------------------------------------------------------------- #
# html -> text
# --------------------------------------------------------------------------- #

BLOCK_TAGS = {
    "p", "div", "br", "tr", "li", "ul", "ol", "table", "h1", "h2", "h3",
    "h4", "h5", "h6", "blockquote", "pre", "hr", "section", "article",
}
SKIP_TAGS = {"script", "style", "head", "title", "noscript"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in SKIP_TAGS:
            self._skip += 1
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in SKIP_TAGS:
            if self._skip:
                self._skip -= 1
        elif tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(source: str) -> str:
    if not source:
        return ""
    parser = _TextExtractor()
    try:
        parser.feed(source)
        parser.close()
    except Exception:
        return html_mod.unescape(re.sub(r"<[^>]+>", "", source))
    data = "".join(parser.parts)
    data = data.replace("\r\n", "\n").replace("\xa0", " ")
    data = re.sub(r"[ \t]+", " ", data)
    data = re.sub(r" *\n *", "\n", data)
    data = re.sub(r"\n{3,}", "\n\n", data)
    return data.strip()


class _LinkExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            url = html_mod.unescape(self._href.strip())
            if url and not url.lower().startswith(("mailto:", "tel:", "javascript:", "#")):
                label = " ".join("".join(self._text).split())
                self.links.append((url, label))
            self._href = None
            self._text = []


def extract_links(source: str) -> list[tuple[str, str]]:
    """All http(s) links from a message body, hrefs first, then bare URLs."""
    if not source:
        return []
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    if "<" in source and ">" in source:
        parser = _LinkExtractor()
        try:
            parser.feed(source)
            parser.close()
        except Exception:
            pass
        for url, label in parser.links:
            if url not in seen:
                seen.add(url)
                found.append((url, label))

    text = html_to_text(source) if "<" in source else source
    for url in re.findall(r"https?://[^\s<>\"']+", text):
        url = url.rstrip(".,;)")
        if url not in seen:
            seen.add(url)
            found.append((url, ""))
    return found


def safe_filename(name: str) -> str:
    name = (name or "file").replace("\\", "_").replace("/", "_")
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip(" .")
    return name[:150] or "file"


# --------------------------------------------------------------------------- #
# terminal primitives
# --------------------------------------------------------------------------- #

RESET = "\x1b[0m"
BOLD = "\x1b[1;36m"
DIM = "\x1b[2m"
REV = "\x1b[7m"
RED = "\x1b[31m"
GREEN = "\x1b[32m"
YELLOW = "\x1b[33m"


def enable_ansi() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def term_size() -> tuple[int, int]:
    size = shutil.get_terminal_size((100, 30))
    return max(40, size.columns), max(12, size.lines)


def clip(text: str, width: int) -> str:
    return text if len(text) <= width else text[: max(0, width - 1)] + "…"


class KeyReader:
    """Arrow/WASD friendly key reader, no third-party deps."""

    # legacy Windows console: 0xE0/0x00 + scan code
    MAP = {
        "H": "up", "P": "down", "K": "left", "M": "right",
        "I": "pgup", "Q": "pgdn", "G": "home", "O": "end",
        "S": "delete",
    }
    # VT input mode (Windows Terminal / conhost with ENABLE_VIRTUAL_TERMINAL_INPUT)
    VT = {
        "[A": "up", "[B": "down", "[C": "right", "[D": "left",
        "OA": "up", "OB": "down", "OC": "right", "OD": "left",
        "[H": "home", "[F": "end", "OH": "home", "OF": "end",
        "[1~": "home", "[4~": "end", "[2~": "insert",
        "[5~": "pgup", "[6~": "pgdn", "[3~": "delete",
    }

    def __init__(self) -> None:
        self.win = os.name == "nt"
        self._msvcrt = None
        self._fd = None
        self._old = None
        self._old_in = None

    def __enter__(self) -> "KeyReader":
        if self.win:
            import msvcrt
            self._msvcrt = msvcrt
            # force raw key input: no line buffering, no echo, no VT input,
            # so arrows always arrive as 0xE0 + scan code
            try:
                import ctypes
                kernel32 = ctypes.windll.kernel32
                handle = kernel32.GetStdHandle(-10)
                mode = ctypes.c_uint32()
                if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                    self._old_in = (handle, mode.value)
                    kernel32.SetConsoleMode(
                        handle, mode.value & ~0x0002 & ~0x0004 & ~0x0200)
            except Exception:
                self._old_in = None
        else:
            import termios
            import tty
            self._fd = sys.stdin.fileno()
            self._old = termios.tcgetattr(self._fd)
            tty.setraw(self._fd)
        sys.stdout.write("\x1b[?25l")
        sys.stdout.flush()
        return self

    def __exit__(self, *exc) -> None:
        sys.stdout.write("\x1b[?25h" + RESET)
        sys.stdout.flush()
        if self.win and self._old_in:
            try:
                import ctypes
                handle, mode = self._old_in
                ctypes.windll.kernel32.SetConsoleMode(handle, mode)
            except Exception:
                pass
        if not self.win and self._fd is not None and self._old is not None:
            import termios
            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old)

    @staticmethod
    def _normalize(ch: str) -> str:
        if ch == "\r" or ch == "\n":
            return "enter"
        if ch == "\x1b":
            return "esc"
        if ch in ("\x08", "\x7f"):
            return "backspace"
        if ch == "\t":
            return "tab"
        if ch == "\x03":
            raise KeyboardInterrupt
        return ch

    def _read_vt_win(self) -> str:
        seq = ""
        end = time.time() + 0.05
        while len(seq) < 8 and time.time() < end:
            if self._msvcrt.kbhit():
                seq += self._msvcrt.getwch()
                end = time.time() + 0.02
            elif not seq and time.time() < end:
                time.sleep(0.002)
            else:
                break
        if not seq:
            return "esc"
        return self.VT.get(seq, "")

    def read(self) -> str:
        if self.win:
            ch = self._msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                return self.MAP.get(self._msvcrt.getwch(), "")
            if ch == "\x1b":
                return self._read_vt_win()
            return self._normalize(ch)

        b = os.read(self._fd, 1)
        if b == b"\x1b":
            import select
            seq = b""
            while select.select([self._fd], [], [], 0.02)[0] and len(seq) < 4:
                seq += os.read(self._fd, 1)
            if not seq:
                return "esc"
            return self.VT.get(seq.decode("ascii", "ignore"), "")
        return self._normalize(b.decode("utf-8", "replace"))

    def wait(self, timeout: float) -> str | None:
        if timeout is None or timeout <= 0:
            return self.read()
        if self.win:
            end = time.time() + timeout
            while time.time() < end:
                if self._msvcrt.kbhit():
                    return self.read()
                time.sleep(0.04)
            return None
        import select
        ready, _, _ = select.select([self._fd], [], [], timeout)
        if ready:
            return self.read()
        return None


# --------------------------------------------------------------------------- #
# interactive app
# --------------------------------------------------------------------------- #

# same physical keys on a Russian keyboard layout (ЙЦУКЕН)
LAYOUT_KEYS = {
    "ц": "w", "Ц": "w", "ы": "s", "Ы": "s",
    "ф": "a", "Ф": "a", "в": "d", "В": "d",
    "й": "q", "Й": "q", "о": "j", "О": "j",
    "л": "k", "Л": "k",
}


def nav_alias(key: str) -> str:
    """RU keyboard layout + vim keys -> navigation keys."""
    key = LAYOUT_KEYS.get(key, key)
    return {"j": "down", "k": "up"}.get(key, key)


MAIN_ITEMS = [
    ("1", "Почты", "sessions"),
    ("2", "Создать новую почту", "create"),
    ("3", "Чёрный список", "blacklist"),
    ("4", "Белый список", "whitelist"),
    ("5", "Настройки", "settings"),
    ("6", "Проверить сессии", "check"),
    ("0", "Выход", "quit"),
]


class App:
    def __init__(self) -> None:
        ensure_dirs()
        self.cfg = load_config()
        self.sessions = load_sessions()
        self.screen = "main"
        self.sel = 0
        self.flash = ""
        self.flash_until = 0.0
        self.quit = False
        self.kr: KeyReader | None = None
        self.current: dict | None = None
        self.messages: list[dict] = []
        self.msg_sel = 0
        self.msg_scroll = 0
        self.message: dict | None = None
        self.links: list[tuple[str, str]] = []
        self.unread: set[str] = set()
        self.watch = False
        self.input_ctx: dict | None = None
        self.buffer = ""
        self.confirm_ctx: dict | None = None
        self.check_lines: list[str] = []
        self.draw_offset = 0

    # ---------------------------------------------------------------- plumbing

    def note(self, text: str, seconds: float = 4.0) -> None:
        self.flash = text
        self.flash_until = time.time() + seconds

    def show(self, title: str, body: list[str], footer: str,
             selected: int | None = None, body_top: int = 3) -> None:
        width, height = term_size()
        inner = width - 1
        lines: list[str] = [title, "─" * inner]
        # body occupies everything between header and footer
        avail = max(1, height - 4)
        visible = list(body[:avail])
        while len(visible) < avail:
            visible.append("")
        show_flash = self.flash and time.time() < self.flash_until and not self.input_ctx
        foot = self.flash if show_flash else footer
        # `selected` is the index inside `body` (body_top kept for readability)
        sel_row = selected if selected is not None else -1
        out = ["\x1b[H", "\x1b[2J"]
        out.append(BOLD + lines[0] + RESET + "\n")
        out.append(DIM + lines[1] + RESET + "\n")
        for index, line in enumerate(visible):
            text = clip(line, inner)
            if index == sel_row:
                text = REV + text.ljust(inner) + RESET
            out.append(text + "\n")
        out.append(DIM + "─" * inner + RESET + "\n")
        out.append(clip(foot, inner))
        sys.stdout.write("".join(out))
        sys.stdout.flush()

    # ---------------------------------------------------------------- screens

    def render(self) -> None:
        if self.input_ctx:
            self.render_input()
            return
        getattr(self, "render_" + self.screen)()

    def render_main(self) -> None:
        counts = {
            "sessions": len(self.sessions),
            "blacklist": len(self.cfg["blacklist"]),
            "whitelist": len(self.cfg["whitelist"]),
        }
        body = ["", "   TEMP-MAIL · MANAGER", ""]
        for i, (num, label, action) in enumerate(MAIN_ITEMS):
            suffix = f"  ({counts[action]})" if action in counts else ""
            body.append(f"   {num}   {label}{suffix}")
        cd = cooldown_left()
        if cd > 0:
            body += ["", f"   лимит temp-mail: ещё {fmt_dur(cd)}"]
        body += ["", f"   сессий: {len(self.sessions)}   файл: data/sessions.json"]
        footer = "↑↓ / W S — выбор    Enter — открыть    1-6 — быстро    Q — выход"
        self.show("TEMP-MAIL", body, footer, selected=3 + self.sel, body_top=3)

    def render_sessions(self) -> None:
        body = [""]
        view = ordered_sessions(self.sessions)
        self.sel = min(self.sel, max(0, len(view) - 1))
        if not view:
            body.append("   Сохранённых почт нет. Нажми N, чтобы создать.")
        for i, s in enumerate(view):
            mark = "›" if i == self.sel else " "
            state = " МЁРТВА" if s.get("dead") else ""
            msgs = s.get("message_count", 0)
            email = s["email"] if len(s["email"]) <= 38 else s["email"][:37] + "…"
            domain = s.get("domain", "")
            domain = domain if len(domain) <= 17 else domain[:16] + "…"
            body.append(f" {mark} {email:<38} {domain:<17} "
                        f"{msgs:>3} писем  {s.get('created_at', '')[:16]}{state}")
        footer = ("↑↓/WS · Enter открыть · N новая · C проверка · "
                  "D удалить · B в ЧС · Esc назад")
        self.show(f"ПОЧТЫ  ·  {len(view)}", body, footer,
                  selected=1 + self.sel, body_top=1)

    def render_mailbox(self) -> None:
        s = self.current
        if not s:
            self.screen = "sessions"
            return
        watch = "ВКЛ" if self.watch else "выкл"
        title = f"ПОЧТА  {s['email']}   ·  слежение {watch}"
        body = [f"   домен {s.get('domain')}   писем {len(self.messages)}", "─" * 20]
        if not self.messages:
            body.append("   Писем нет. R — обновить, Space — ждать новое.")
        for i, m in enumerate(self.messages):
            mark = "›" if i == self.msg_sel else " "
            dot = "●" if m.get("_id") in self.unread else " "
            sender = (m.get("from") or "?").split("<")[0].strip()[:26]
            subject = (m.get("subject") or "(без темы)").replace("\n", " ")[:60]
            body.append(f" {mark}{dot} {fmt_ts(m.get('receivedAt'))[5:16]}  "
                        f"{sender:<27} {subject}")
        footer = ("↑↓/WS · Enter читать · R обновить · Space слежение · "
                  "B в ЧС · D удалить · Esc назад")
        self.show(title, body, footer, selected=2 + self.msg_sel, body_top=2)

    def render_message(self) -> None:
        msg = self.message
        if not msg:
            self.screen = "mailbox"
            return
        width, height = term_size()
        header = [
            f"   От:    {msg.get('from', '?')}",
            f"   Кому:  {msg.get('mailbox', '')}",
            f"   Дата:  {fmt_ts(msg.get('receivedAt'))}",
            f"   Тема:  {msg.get('subject', '')}",
            "─" * (width - 2),
        ]
        lines = self.message_view_lines()
        footer = ("1-9 ссылка · O браузер · H сохранить · A вложения · Esc назад")
        avail = max(1, height - 4)
        text_rows = max(1, avail - len(header))
        visible = header + lines[self.msg_scroll:self.msg_scroll + text_rows]
        self.show("ПИСЬМО", visible, footer, body_top=0)

    def message_view_lines(self) -> list[str]:
        width, _ = term_size()
        lines = list(self.message_lines())
        if self.links:
            count = min(9, len(self.links))
            lines += ["", f"ССЫЛКИ ({len(self.links)}) — цифра 1-{count} открывает:"]
            for i, (url, _label) in enumerate(self.links[:count], 1):
                chunks = textwrap.wrap(url, width=max(20, width - 9)) or [""]
                lines.append(f"  [{i}] {chunks[0]}")
                for chunk in chunks[1:]:
                    lines.append("       " + chunk)
            if len(self.links) > count:
                lines.append(f"       ещё {len(self.links) - count} ссылок")
        return lines

    def open_link(self, number: int) -> None:
        if not (1 <= number <= len(self.links)):
            return
        url = self.links[number - 1][0]
        try:
            webbrowser.open(url)
            host = urllib.parse.urlparse(url).netloc
            self.note(f"открываю: {host}", 5)
        except Exception as exc:  # noqa: BLE001
            self.note(f"не открылось: {exc}", 6)

    def message_lines(self) -> list[str]:
        width, _ = term_size()
        text = html_to_text((self.message or {}).get("bodyHtml") or "")
        if not text:
            text = str((self.message or {}).get("bodyPreview") or "")
        lines: list[str] = []
        for raw in text.splitlines():
            if not raw.strip():
                lines.append("")
                continue
            lines.extend(textwrap.wrap(raw, width=max(20, width - 4)) or [""])
        return lines

    def render_blacklist(self) -> None:
        self._render_domains("ЧЁРНЫЙ СПИСОК", self.cfg["blacklist"], self.sel)

    def render_whitelist(self) -> None:
        self._render_domains("БЕЛЫЙ СПИСОК", self.cfg["whitelist"], self.sel)

    def _render_domains(self, title: str, items: list[str], sel: int) -> None:
        body = [""]
        if not items:
            body.append("   Список пуст. A — добавить домен.")
        for i, d in enumerate(items):
            usage = sum(1 for s in self.sessions if domain_in(s["domain"], [d]))
            body.append(f" {'›' if i == sel else ' '} {d:<32} сессий: {usage}")
        if title.startswith("ЧЁРНЫЙ"):
            footer = "A добавить · D удалить · P вычистить · Esc назад"
        else:
            footer = "A добавить · D удалить · Esc назад"
        self.show(f"{title}  ·  {len(items)}", body, footer,
                  selected=1 + sel, body_top=1)

    def render_settings(self) -> None:
        c = self.cfg
        body = [
            "",
            f" {'›' if self.sel == 0 else ' '} Интервал опроса:          {c['poll_interval']:.0f} c",
            f" {'›' if self.sel == 1 else ' '} Пауза между созданиями:   {c['delay_between_creates']:.0f} c",
            f" {'›' if self.sel == 2 else ' '} Макс. авто-ожидание 429: {c['max_rate_wait']:.0f} c",
            f" {'›' if self.sel == 3 else ' '} Таймаут запроса:          {c['request_timeout']:.0f} c",
            "",
            "   Enter — изменить значение, Esc — назад",
        ]
        self.show("НАСТРОЙКИ", body, "↑↓/WS выбор · Enter изменить · Esc назад",
                  selected=1 + self.sel, body_top=1)

    def render_check(self) -> None:
        body = [""] + ["   " + line for line in self.check_lines]
        self.show("ПРОВЕРКА СЕССИЙ", body, "Esc — назад", body_top=0)

    def render_confirm(self) -> None:
        ctx = self.confirm_ctx or {}
        body = ["", "   " + ctx.get("text", ""), "", "   Enter / Y — да      Esc / N — нет"]
        self.show("ПОДТВЕРЖДЕНИЕ", body, "Enter — да · Esc — нет")

    def render_input(self) -> None:
        ctx = self.input_ctx or {}
        self.show(
            ctx.get("title", "ВВОД"),
            ["", "   " + ctx.get("hint", "")],
            ctx.get("label", "") + self.buffer + "_   (Enter — ок, Esc — отмена)",
        )

    # ---------------------------------------------------------------- input

    def handle_input(self, key: str) -> None:
        ctx = self.input_ctx or {}
        if key == "esc":
            self.input_ctx = None
            self.buffer = ""
            return
        if key == "enter":
            value = self.buffer.strip()
            self.input_ctx = None
            self.buffer = ""
            try:
                ctx.get("on_submit", lambda v: None)(value)
            except Exception as exc:  # noqa: BLE001 - surfaced in the footer
                self.note(f"ошибка: {exc}", 6)
            return
        if key == "backspace":
            self.buffer = self.buffer[:-1]
            return
        if key in ("up", "down", "left", "right", "pgup", "pgdn", "home", "end"):
            return
        if len(key) == 1 and key.isprintable():
            if len(self.buffer) < 120:
                self.buffer += key

    def prompt(self, title: str, label: str, hint: str, on_submit) -> None:
        self.buffer = ""
        self.input_ctx = {"title": title, "label": label, "hint": hint,
                          "on_submit": on_submit}

    # ---------------------------------------------------------------- actions

    def create_mailbox(self) -> None:
        bad = self.cfg["blacklist"]
        want = self.cfg["whitelist"]
        attempts = 0
        self.note("создаю почту...", 30)
        self.render()
        try:
            while attempts < int(self.cfg["max_create_attempts"]):
                attempts += 1
                mb = api_create_mailbox()
                email = mb["mailbox"]
                domain = domain_of(email)
                if domain_in(domain, bad):
                    self.note(f"{email} — домен в ЧС, пропуск "
                              f"({attempts}/{self.cfg['max_create_attempts']})", 3)
                    time.sleep(2.0)
                    continue
                if want and not domain_in(domain, want):
                    self.note(f"{email} — домен не из БС, пропуск "
                              f"({attempts}/{self.cfg['max_create_attempts']})", 3)
                    time.sleep(2.0)
                    continue
                rec = {
                    "email": email, "domain": domain, "token": mb["token"],
                    "created_at": now_iso(), "last_checked": None,
                    "message_count": 0, "seen_ids": [], "dead": False, "note": "",
                }
                self.sessions.append(rec)
                save_sessions(self.sessions)
                self.current = rec
                self.messages = []
                self.msg_sel = 0
                self.unread = set()
                self.watch = False
                self.screen = "mailbox"
                self.note(f"создана: {email}", 5)
                return
            self.note("не удалось подобрать домен за отведённые попытки", 6)
        except RateLimited as exc:
            until = datetime.fromtimestamp(time.time() + exc.seconds).strftime("%H:%M:%S")
            self.note(f"лимит temp-mail: ждать {fmt_dur(exc.seconds)} (до {until})", 10)
        except ApiError as exc:
            self.note(f"ошибка: {exc}", 6)

    def refresh_mailbox(self, silent: bool = False) -> None:
        s = self.current
        if not s:
            return
        try:
            data = api_messages(s["token"])
        except AuthError:
            s["dead"] = True
            save_sessions(self.sessions)
            self.note("токен мёртв, создай новую почту", 6)
            return
        except RateLimited as exc:
            if not silent:
                self.note(f"лимит: ждать {fmt_dur(exc.seconds)}", 6)
            return
        except ApiError as exc:
            if not silent:
                self.note(f"ошибка: {exc}", 6)
            return
        fresh = data.get("messages") or []
        fresh.sort(key=lambda m: m.get("receivedAt") or 0, reverse=True)
        old_ids = {m.get("_id") for m in self.messages}
        new_ids = [m.get("_id") for m in fresh if m.get("_id") not in old_ids]
        if new_ids and not silent:
            self.note(f"новых писем: {len(new_ids)}", 4)
        self.messages = fresh
        self.unread = {m.get("_id") for m in fresh if m.get("_id") not in set(s.get("seen_ids") or [])}
        s["message_count"] = len(fresh)
        s["last_checked"] = now_iso()
        save_sessions(self.sessions)
        if self.msg_sel >= len(self.messages):
            self.msg_sel = max(0, len(self.messages) - 1)

    def open_message(self) -> None:
        s = self.current
        if not s or not self.messages:
            return
        m = self.messages[self.msg_sel]
        try:
            self.message = api_message(s["token"], m["_id"])
        except AuthError:
            s["dead"] = True
            save_sessions(self.sessions)
            self.note("токен мёртв", 6)
            return
        except ApiError as exc:
            self.note(f"ошибка: {exc}", 6)
            return
        self.links = extract_links(self.message.get("bodyHtml") or "")
        seen = set(s.get("seen_ids") or [])
        seen.add(m["_id"])
        s["seen_ids"] = list(seen)[-1000:]
        save_sessions(self.sessions)
        self.unread.discard(m["_id"])
        self.msg_scroll = 0
        self.screen = "message"

    def save_html(self) -> None:
        if not self.message or not self.current:
            return
        html = self.message.get("bodyHtml") or ""
        if not html:
            self.note("в письме нет HTML", 4)
            return
        folder = MAIL_DIR / safe_filename(self.current["email"])
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (safe_filename(self.message.get("_id", "message")) + ".html")
        path.write_text(html, encoding="utf-8")
        self.note(f"сохранено: {path}", 6)

    def open_html(self) -> None:
        if not self.message:
            return
        html = self.message.get("bodyHtml") or ""
        if not html:
            self.note("в письме нет HTML", 4)
            return
        folder = MAIL_DIR / safe_filename(self.current["email"]) if self.current else MAIL_DIR
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / (safe_filename(self.message.get("_id", "message")) + ".html")
        path.write_text(html, encoding="utf-8")
        webbrowser.open(path.as_uri())

    def save_attachments(self) -> None:
        if not self.message or not self.current:
            return
        atts = self.message.get("attachments") or []
        if not atts:
            self.note("вложений нет", 4)
            return
        folder = (MAIL_DIR / safe_filename(self.current["email"]) /
                  (safe_filename(self.message.get("_id", "msg")) + "_files"))
        folder.mkdir(parents=True, exist_ok=True)
        saved = 0
        for a in atts:
            aid = a.get("id") or a.get("_id")
            if not aid:
                continue
            try:
                blob = api_attachment(self.current["token"], self.message["_id"], aid)
            except ApiError as exc:
                self.note(f"вложение: {exc}", 5)
                continue
            (folder / safe_filename(a.get("filename") or a.get("name") or aid)).write_bytes(blob)
            saved += 1
        self.note(f"вложений сохранено: {saved} → {folder}", 6)

    def delete_current(self) -> None:
        s = self.current
        if not s:
            return
        self.sessions = [x for x in self.sessions if x["email"] != s["email"]]
        save_sessions(self.sessions)
        self.current = None
        self.screen = "sessions"
        self.sel = 0
        self.note("сессия удалена (на сервере осталась)", 5)

    def blacklist_current_domain(self) -> None:
        s = self.current
        if not s:
            return
        d = s.get("domain")
        if not d:
            return
        if d not in self.cfg["blacklist"]:
            self.cfg["blacklist"].append(d)
            save_config(self.cfg)
            self.note(f"{d} добавлен в чёрный список", 5)
        else:
            self.note(f"{d} уже в чёрном списке", 4)

    def check_all(self) -> None:
        self.check_lines = []
        for s in ordered_sessions(self.sessions):
            try:
                api_mailbox(s["token"])
                s["dead"] = False
                self.check_lines.append(f"OK    {s['email']}")
            except AuthError:
                s["dead"] = True
                self.check_lines.append(f"МЁРТВ {s['email']}")
            except RateLimited as exc:
                self.check_lines.append(f"ЛИМИТ {s['email']} ({fmt_dur(exc.seconds)})")
            except ApiError as exc:
                self.check_lines.append(f"ОШИБ  {s['email']}: {exc}")
        save_sessions(self.sessions)
        if not self.check_lines:
            self.check_lines = ["сессий нет"]
        self.screen = "check"

    # ---------------------------------------------------------------- keys

    def handle(self, key: str) -> None:
        key = nav_alias(key)
        if self.screen == "confirm":
            ctx = self.confirm_ctx or {}
            self.confirm_ctx = None
            self.screen = ctx.get("back", "sessions")
            if key in ("enter", "y", "Y", "д", "Д"):
                cb = ctx.get("on_yes")
                if cb:
                    cb()
            return

        handler = getattr(self, "handle_" + self.screen, None)
        if handler:
            handler(key)

    def handle_main(self, key: str) -> None:
        if key in ("up", "w", "W"):
            self.sel = (self.sel - 1) % len(MAIN_ITEMS)
        elif key in ("down", "s", "S"):
            self.sel = (self.sel + 1) % len(MAIN_ITEMS)
        elif key == "enter":
            self.open_main(self.sel)
        elif key in ("q", "Q"):
            self.quit = True
        elif key == "esc":
            self.quit = True
        elif len(key) == 1 and key.isdigit():
            for i, (num, _label, _action) in enumerate(MAIN_ITEMS):
                if key == num:
                    self.sel = i
                    self.open_main(i)
                    return

    def open_main(self, index: int) -> None:
        action = MAIN_ITEMS[index][2]
        if action == "quit":
            self.quit = True
        elif action == "sessions":
            self.sel = 0
            self.screen = "sessions"
        elif action == "create":
            self.create_mailbox()
        elif action == "blacklist":
            self.sel = 0
            self.screen = "blacklist"
        elif action == "whitelist":
            self.sel = 0
            self.screen = "whitelist"
        elif action == "settings":
            self.sel = 0
            self.screen = "settings"
        elif action == "check":
            self.check_all()

    def handle_sessions(self, key: str) -> None:
        view = ordered_sessions(self.sessions)
        if key in ("up", "w", "W"):
            self.sel = max(0, self.sel - 1)
        elif key in ("down", "s", "S"):
            self.sel = min(max(0, len(view) - 1), self.sel + 1)
        elif key == "esc":
            self.screen = "main"
        elif key in ("n", "N"):
            self.create_mailbox()
        elif key in ("c", "C"):
            self.check_selected(view)
        elif key in ("d", "D"):
            self.ask_delete(view)
        elif key in ("b", "B"):
            self.ask_blacklist(view)
        elif key == "enter" and view:
            self.current = view[self.sel]
            self.msg_sel = 0
            self.msg_scroll = 0
            self.messages = []
            self.watch = False
            self.screen = "mailbox"
            self.refresh_mailbox(silent=True)

    def check_selected(self, view: list[dict]) -> None:
        if not view:
            return
        s = view[self.sel]
        try:
            api_mailbox(s["token"])
            s["dead"] = False
            self.note(f"{s['email']} — жива", 5)
        except AuthError:
            s["dead"] = True
            self.note(f"{s['email']} — токен мёртв", 5)
        except ApiError as exc:
            self.note(f"ошибка: {exc}", 5)
        save_sessions(self.sessions)

    def ask_delete(self, view: list[dict]) -> None:
        if not view:
            return
        s = view[self.sel]
        self.confirm_ctx = {
            "text": f"Удалить сессию {s['email']} из списка?",
            "back": "sessions",
            "on_yes": lambda: self._do_delete(s["email"]),
        }
        self.screen = "confirm"

    def _do_delete(self, email: str) -> None:
        self.sessions = [x for x in self.sessions if x["email"] != email]
        save_sessions(self.sessions)
        self.screen = "sessions"
        self.sel = max(0, self.sel - 1)
        self.note("удалено", 4)

    def ask_blacklist(self, view: list[dict]) -> None:
        if not view:
            return
        s = view[self.sel]
        d = s.get("domain", "")
        if not d:
            return
        self.confirm_ctx = {
            "text": f"Добавить {d} в чёрный список?",
            "back": "sessions",
            "on_yes": lambda: self._do_blacklist(d),
        }
        self.screen = "confirm"

    def _do_blacklist(self, domain: str) -> None:
        if domain not in self.cfg["blacklist"]:
            self.cfg["blacklist"].append(domain)
            save_config(self.cfg)
            self.note(f"{domain} в чёрном списке", 5)
        self.screen = "sessions"

    def handle_mailbox(self, key: str) -> None:
        if key in ("up", "w", "W"):
            self.msg_sel = max(0, self.msg_sel - 1)
        elif key in ("down", "s", "S"):
            self.msg_sel = min(max(0, len(self.messages) - 1), self.msg_sel + 1)
        elif key == "esc":
            self.watch = False
            self.screen = "sessions"
        elif key == "enter":
            self.open_message()
        elif key in ("r", "R"):
            self.refresh_mailbox()
        elif key in ("b", "B"):
            self.blacklist_current_domain()
        elif key in ("d", "D"):
            self.confirm_ctx = {
                "text": f"Удалить сессию {self.current['email']} из списка?",
                "back": "mailbox",
                "on_yes": self.delete_current,
            }
            self.screen = "confirm"
        elif key == " ":
            self.watch = not self.watch
            self.note("слежение включено" if self.watch else "слежение выключено", 3)

    def handle_message(self, key: str) -> None:
        _, height = term_size()
        page = max(1, height - 11)
        lines = self.message_view_lines()
        max_scroll = max(0, len(lines) - page)
        if len(key) == 1 and key.isdigit():
            self.open_link(int(key))
            return
        if key in ("up", "w", "W"):
            self.msg_scroll = max(0, self.msg_scroll - 1)
        elif key in ("down", "s", "S"):
            self.msg_scroll = min(max_scroll, self.msg_scroll + 1)
        elif key == "pgup":
            self.msg_scroll = max(0, self.msg_scroll - page)
        elif key == "pgdn":
            self.msg_scroll = min(max_scroll, self.msg_scroll + page)
        elif key == "home":
            self.msg_scroll = 0
        elif key == "end":
            self.msg_scroll = max_scroll
        elif key == "esc":
            self.screen = "mailbox"
        elif key in ("o", "O"):
            self.open_html()
        elif key in ("h", "H"):
            self.save_html()
        elif key in ("a", "A"):
            self.save_attachments()

    def handle_blacklist(self, key: str) -> None:
        self._handle_domains(key, "blacklist")

    def handle_whitelist(self, key: str) -> None:
        self._handle_domains(key, "whitelist")

    def _handle_domains(self, key: str, which: str) -> None:
        items = self.cfg[which]
        if key in ("up", "w", "W"):
            self.sel = max(0, self.sel - 1)
        elif key in ("down", "s", "S"):
            self.sel = min(max(0, len(items) - 1), self.sel + 1)
        elif key == "esc":
            self.screen = "main"
            self.sel = 2 if which == "blacklist" else 3
        elif key in ("a", "A"):
            title = "ДОБАВИТЬ ДОМЕН" if which == "blacklist" else "ДОБАВИТЬ ДОМЕН"
            hint = "например anonmart.com — можно несколько через запятую"

            def submit(value: str) -> None:
                domains = split_domains(value)
                if not domains:
                    self.note("пусто", 3)
                    return
                added = 0
                for d in domains:
                    if d not in items:
                        items.append(d)
                        added += 1
                save_config(self.cfg)
                self.note(f"добавлено: {added}", 4)

            self.prompt(title, "домен: ", hint, submit)
        elif key in ("d", "D") and items:
            self._do_remove_domain(which, items[self.sel])
        elif key in ("p", "P") and items and which == "blacklist":
            dom = items[self.sel]
            removed = [s["email"] for s in self.sessions if domain_in(s["domain"], [dom])]
            self.sessions = [s for s in self.sessions if not domain_in(s["domain"], [dom])]
            save_sessions(self.sessions)
            self.note(f"вычищено сессий: {len(removed)}", 5)

    def _do_remove_domain(self, which: str, domain: str) -> None:
        items = self.cfg[which]
        if domain in items:
            items.remove(domain)
            save_config(self.cfg)
            self.note(f"{domain} удалён", 4)
        self.sel = max(0, self.sel - 1)

    def handle_settings(self, key: str) -> None:
        fields = [
            ("poll_interval", "интервал опроса, сек"),
            ("delay_between_creates", "пауза между созданиями, сек"),
            ("max_rate_wait", "макс. авто-ожидание 429, сек"),
            ("request_timeout", "таймаут запроса, сек"),
        ]
        if key in ("up", "w", "W"):
            self.sel = (self.sel - 1) % len(fields)
        elif key in ("down", "s", "S"):
            self.sel = (self.sel + 1) % len(fields)
        elif key == "esc":
            self.screen = "main"
        elif key == "enter":
            field, label = fields[self.sel]
            current = self.cfg.get(field, 0)

            def submit(value: str, field=field) -> None:
                try:
                    number = float(value.replace(",", "."))
                except ValueError:
                    self.note("нужно число", 4)
                    return
                if number <= 0:
                    self.note("нужно больше нуля", 4)
                    return
                self.cfg[field] = number
                save_config(self.cfg)
                self.note(f"{field} = {number:g}", 4)

            self.prompt("НАСТРОЙКА", label + ": ", "Enter — сохранить", submit)

    def handle_check(self, key: str) -> None:
        if key in ("esc", "enter", "q"):
            self.screen = "main"

    # ---------------------------------------------------------------- loop

    def run(self) -> None:
        enable_ansi()
        with KeyReader() as kr:
            self.kr = kr
            try:
                while not self.quit:
                    self.render()
                    timeout = None
                    if self.screen == "mailbox" and self.watch:
                        timeout = max(2.0, float(self.cfg["poll_interval"]))
                    if timeout:
                        key = kr.wait(timeout)
                        if key is None:
                            self.refresh_mailbox(silent=True)
                            continue
                    else:
                        key = kr.read()
                    if self.input_ctx:
                        self.handle_input(key)
                    else:
                        self.handle(key)
                    if self.flash and time.time() >= self.flash_until:
                        self.flash = ""
            finally:
                sys.stdout.write("\x1b[H\x1b[2J" + RESET)
                sys.stdout.flush()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def cmd_new(args: argparse.Namespace) -> None:
    cfg = load_config()
    sessions = load_sessions()
    existing = {s["email"].lower() for s in sessions}
    want = split_domains(args.domain) if args.domain else list(cfg["whitelist"])
    bad = [] if args.ignore_blacklist else list(cfg["blacklist"])
    created: list[dict] = []
    skipped = 0
    attempts = 0

    print(f"[*] создаю {args.count} почт(ы) | ЧС: {', '.join(bad) or '-'} | "
          f"БС: {', '.join(want) or '-'}")

    while len(created) < args.count and attempts < args.max_attempts * args.count:
        attempts += 1
        try:
            mb = api_create_mailbox()
        except RateLimited as exc:
            until = datetime.fromtimestamp(time.time() + exc.seconds).strftime("%H:%M:%S")
            print(f"[!] лимит temp-mail: ждать {fmt_dur(exc.seconds)} (до {until})")
            if args.wait:
                wait_for_cooldown(exc.seconds)
                continue
            break
        except ApiError as exc:
            print(f"[!] не удалось создать: {exc}")
            break

        email = mb["mailbox"]
        domain = domain_of(email)
        if email.lower() in existing:
            skipped += 1
            print(f"[-] {email} уже сохранена")
            continue
        if domain_in(domain, bad):
            skipped += 1
            print(f"[-] {email}: домен {domain} в ЧС")
            time.sleep(2.0)
            continue
        if want and not domain_in(domain, want):
            skipped += 1
            print(f"[-] {email}: домен {domain} не из БС")
            time.sleep(2.0)
            continue

        rec = {
            "email": email, "domain": domain, "token": mb["token"],
            "created_at": now_iso(), "last_checked": None, "message_count": 0,
            "seen_ids": [], "dead": False, "note": "",
        }
        sessions.append(rec)
        existing.add(email.lower())
        created.append(rec)
        save_sessions(sessions)
        print(f"[+] {email}")
        if len(created) < args.count:
            time.sleep(max(0.0, float(cfg["delay_between_creates"])))

    print(f"\n[=] создано: {len(created)} · пропущено: {skipped} · попыток: {attempts}")
    if created:
        print("[=] сохранено в " + str(SESSIONS_FILE))


def wait_for_cooldown(seconds: float) -> None:
    end = time.time() + seconds
    end += 2.0
    print(f"[~] жду {fmt_dur(seconds)}...")
    while True:
        left = end - time.time()
        if left <= 0:
            break
        print(f"\r    осталось {fmt_dur(left)}   ", end="", flush=True)
        time.sleep(min(5.0, left))
    print("\r    готово            ")


def cmd_list(args: argparse.Namespace) -> None:
    sessions = ordered_sessions(load_sessions())
    if not sessions:
        print("[ ] сохранённых сессий нет. Запусти: python tempmail.py new")
        return
    if args.json:
        print(json.dumps(sessions, ensure_ascii=False, indent=2))
        return
    for i, s in enumerate(sessions, 1):
        state = " МЁРТВА" if s.get("dead") else ""
        print(f"[{i}] {s['email']}  ({s.get('domain')})  "
              f"{s.get('message_count', 0)} писем  {s.get('created_at', '')[:16]}{state}")


def cmd_check(args: argparse.Namespace) -> None:
    sessions = load_sessions()
    targets = [resolve_session(sessions, args.query)] if args.query else ordered_sessions(sessions)
    if not targets:
        print("[ ] нечего проверять")
        return
    for s in targets:
        try:
            api_mailbox(s["token"])
            s["dead"] = False
            print(f"[ok]   {s['email']}")
        except AuthError:
            s["dead"] = True
            print(f"[dead] {s['email']} — токен мёртв")
        except RateLimited as exc:
            print(f"[rate] {s['email']} — лимит, {fmt_dur(exc.seconds)}")
        except ApiError as exc:
            print(f"[err]  {s['email']}: {exc}")
    save_sessions(sessions)


def cmd_inbox(args: argparse.Namespace) -> None:
    sessions = load_sessions()
    s = resolve_session(sessions, args.query)
    seen = set(s.get("seen_ids") or [])
    interval = args.interval if args.interval else float(load_config()["poll_interval"])
    first = True
    deadline = time.time() + args.timeout if args.timeout else None

    try:
        while True:
            try:
                data = api_messages(s["token"])
            except AuthError:
                s["dead"] = True
                save_sessions(sessions)
                raise SystemExit(f"[!] токен {s['email']} мёртв")
            except ApiError as exc:
                raise SystemExit(f"[!] ошибка: {exc}")

            messages = data.get("messages") or []
            messages.sort(key=lambda m: m.get("receivedAt") or 0, reverse=True)
            new = [m for m in messages if m.get("_id") not in seen]

            if first or not args.watch:
                print(f"[=] {s['email']} — {len(messages)} писем")
                for i, m in enumerate(messages, 1):
                    print(f"[{i}] {fmt_ts(m.get('receivedAt'))}  {m.get('from')}\n"
                          f"    {m.get('subject')}\n    id: {m.get('_id')}")
                if not messages:
                    print("    (пусто)")
            else:
                for m in new:
                    print(f"[new] {fmt_ts(m.get('receivedAt'))}  {m.get('from')} | "
                          f"{m.get('subject')}")
                    if args.fetch:
                        try:
                            full = api_message(s["token"], m["_id"])
                            print("-" * 70)
                            print(html_to_text(full.get("bodyHtml") or "") or
                                  str(full.get("bodyPreview") or ""))
                            print("-" * 70)
                        except ApiError as exc:
                            eprint(f"[!] {exc}")

            for m in messages:
                seen.add(m.get("_id"))
            s["seen_ids"] = list(seen)[-1000:]
            s["message_count"] = len(messages)
            s["last_checked"] = now_iso()
            save_sessions(sessions)
            first = False

            if not args.watch:
                break
            if deadline is not None and time.time() >= deadline:
                print("[=] время слежения вышло")
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n[=] остановлено")


def _pick_message(token: str, ref: str) -> dict:
    if not ref.isdigit():
        return api_message(token, ref)
    data = api_messages(token)
    messages = data.get("messages") or []
    messages.sort(key=lambda m: m.get("receivedAt") or 0, reverse=True)
    idx = int(ref) - 1
    if not (0 <= idx < len(messages)):
        raise SystemExit(f"[!] нет письма #{ref} (всего {len(messages)})")
    return api_message(token, messages[idx]["_id"])


def cmd_read(args: argparse.Namespace) -> None:
    ensure_dirs()
    sessions = load_sessions()
    s = resolve_session(sessions, args.query)
    try:
        msg = _pick_message(s["token"], args.message)
    except AuthError:
        raise SystemExit(f"[!] токен {s['email']} мёртв")
    except ApiError as exc:
        raise SystemExit(f"[!] ошибка: {exc}")

    mid = msg.get("_id") or args.message
    body = html_to_text(msg.get("bodyHtml") or "") or str(msg.get("bodyPreview") or "")
    atts = msg.get("attachments") or []

    print(f"Почта   : {s['email']}")
    print(f"Письмо  : {mid}")
    print(f"От      : {msg.get('from', '?')}")
    print(f"Кому    : {msg.get('mailbox', s['email'])}")
    print(f"Тема    : {msg.get('subject', '')}")
    print(f"Дата    : {fmt_ts(msg.get('receivedAt'))}")
    print(f"Вложений: {len(atts)}")
    for a in atts:
        print(f"          - {a.get('filename') or a.get('id')} ({a.get('size', '?')} байт)")
    print("-" * 72)
    print(body)
    print("-" * 72)

    links = extract_links(msg.get("bodyHtml") or "")
    if links:
        print(f"ССЫЛКИ ({len(links)}):")
        for i, (url, _label) in enumerate(links, 1):
            print(f"  [{i}] {url}")
        print("-" * 72)
        if args.open_link:
            if 1 <= args.open_link <= len(links):
                webbrowser.open(links[args.open_link - 1][0])
                print(f"[=] открыл ссылку {args.open_link}")
            else:
                print(f"[!] нет ссылки #{args.open_link} (всего {len(links)})")

    folder = MAIL_DIR / safe_filename(s["email"])
    html = msg.get("bodyHtml") or ""
    if args.save_html or args.open:
        if html:
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / (safe_filename(mid) + ".html")
            path.write_text(html, encoding="utf-8")
            print(f"[=] html: {path}")
            if args.open:
                webbrowser.open(path.as_uri())
        else:
            print("[!] html в письме нет")
    if args.save_attachments:
        target = Path(args.save_attachments)
        target.mkdir(parents=True, exist_ok=True)
        for a in atts:
            aid = a.get("id") or a.get("_id")
            if not aid:
                continue
            try:
                blob = api_attachment(s["token"], mid, aid)
            except ApiError as exc:
                eprint(f"[!] вложение {aid}: {exc}")
                continue
            path = target / safe_filename(a.get("filename") or a.get("id"))
            path.write_bytes(blob)
            print(f"[=] вложение: {path}")
    if args.text_out:
        Path(args.text_out).write_text(
            f"От: {msg.get('from')}\nТема: {msg.get('subject')}\n"
            f"Дата: {fmt_ts(msg.get('receivedAt'))}\n\n{body}\n", encoding="utf-8")
        print(f"[=] текст: {args.text_out}")

    seen = set(s.get("seen_ids") or [])
    seen.add(mid)
    s["seen_ids"] = list(seen)[-1000:]
    save_sessions(sessions)


def cmd_rm(args: argparse.Namespace) -> None:
    sessions = load_sessions()
    s = resolve_session(sessions, args.query)
    sessions = [x for x in sessions if x["email"] != s["email"]]
    save_sessions(sessions)
    print(f"[=] удалена локальная сессия {s['email']}")


def _domains_cmd(args: argparse.Namespace, key: str) -> None:
    cfg = load_config()
    items = cfg[key]
    if args.action == "list":
        print(f"[=] {key}: " + (", ".join(items) if items else "(пусто)"))
        return
    if not args.domains:
        raise SystemExit(f"[!] {args.action} требует домен(ы)")
    domains = split_domains(" ".join(args.domains))
    if args.action == "add":
        for d in domains:
            if d in items:
                print(f"[=] {d} уже есть")
            else:
                items.append(d)
                print(f"[+] {d} добавлен в {key}")
        cfg[key] = items
        save_config(cfg)
        if args.purge:
            sessions = load_sessions()
            keep = [s for s in sessions if not domain_in(s["domain"], domains)]
            dropped = len(sessions) - len(keep)
            if dropped:
                save_sessions(keep)
                print(f"[=] вычищено сессий: {dropped}")
    else:
        for d in domains:
            if d in items:
                items.remove(d)
                print(f"[-] {d} убран из {key}")
            else:
                print(f"[=] {d} там нет")
        cfg[key] = items
        save_config(cfg)


def cmd_blacklist(args: argparse.Namespace) -> None:
    _domains_cmd(args, "blacklist")


def cmd_whitelist(args: argparse.Namespace) -> None:
    _domains_cmd(args, "whitelist")


def cmd_menu(args: argparse.Namespace) -> None:
    App().run()


def cmd_keys(args: argparse.Namespace) -> None:
    """Print what the console actually sends for each key press."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("[!] нужен настоящий консольный запуск, не через пайп")
        return
    print("Нажимай клавиши, Esc или Q — выход. Код клавиши в кавычках:")
    with KeyReader() as kr:
        while True:
            key = kr.read()
            print("  ", repr(key), flush=True)
            if key in ("esc", "q", "Q"):
                break


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tempmail.py",
        description="temp-mail.org: меню, сессии, фильтры доменов, чтение писем.",
    )
    p.add_argument("--json", action="store_true", help="машинный вывод (list)")
    sub = p.add_subparsers(dest="command")

    n = sub.add_parser("new", help="создать почту")
    n.add_argument("--count", type=int, default=1)
    n.add_argument("--domain", default=None, help="белый список на этот запуск")
    n.add_argument("--max-attempts", type=int, default=0)
    n.add_argument("--ignore-blacklist", action="store_true")
    n.add_argument("--wait", action="store_true", help="дождаться конца лимита")
    n.set_defaults(func=cmd_new)

    l = sub.add_parser("list", help="список почт")
    l.set_defaults(func=cmd_list)

    c = sub.add_parser("check", help="проверить токены")
    c.add_argument("query", nargs="?")
    c.set_defaults(func=cmd_check)

    i = sub.add_parser("inbox", help="письма почты")
    i.add_argument("query")
    i.add_argument("--watch", action="store_true")
    i.add_argument("--interval", type=float, default=None)
    i.add_argument("--timeout", type=float, default=0)
    i.add_argument("--fetch", action="store_true")
    i.set_defaults(func=cmd_inbox)

    r = sub.add_parser("read", help="прочитать письмо")
    r.add_argument("query")
    r.add_argument("message")
    r.add_argument("--open", action="store_true")
    r.add_argument("--save-html", action="store_true")
    r.add_argument("--save-attachments", default=None)
    r.add_argument("--text-out", default=None)
    r.add_argument("--open-link", type=int, default=0,
                   help="открыть ссылку из письма по номеру")
    r.set_defaults(func=cmd_read)

    d = sub.add_parser("rm", help="удалить сессию локально")
    d.add_argument("query")
    d.set_defaults(func=cmd_rm)

    for name, func in (("blacklist", cmd_blacklist), ("whitelist", cmd_whitelist)):
        b = sub.add_parser(name, help=f"{name}: list/add/rm")
        b.add_argument("action", choices=["list", "add", "rm"])
        b.add_argument("domains", nargs="*")
        b.add_argument("--purge", action="store_true")
        b.set_defaults(func=func)

    m = sub.add_parser("menu", help="интерактивное меню")
    m.set_defaults(func=cmd_menu)

    k = sub.add_parser("keys", help="проверка клавиш консоли")
    k.set_defaults(func=cmd_keys)

    return p


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

    ensure_dirs()
    if not CONFIG_FILE.exists():
        save_config(dict(DEFAULT_CONFIG))

    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        if sys.stdin.isatty() and sys.stdout.isatty():
            return cmd_menu(args) or 0
        parser.print_help()
        return 0
    if getattr(args, "max_attempts", None) == 0:
        args.max_attempts = int(load_config()["max_create_attempts"])
    try:
        args.func(args)
    except KeyboardInterrupt:
        print("\n[=] прервано")
        return 130
    except RateLimited as exc:
        print(f"[!] лимит temp-mail: {fmt_dur(exc.seconds)}")
        return 1
    except (ApiError, ValueError) as exc:
        print(f"[!] {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
