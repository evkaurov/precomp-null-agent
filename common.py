"""Общее для моста Precomp_Null: настройки, пути, Bot API, журнал, состояние."""
import html
import json
import os
import re
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
CONFIG_FILE = ROOT / "config.json"
STATE_FILE = ROOT / "state.json"
LOG_FILE = ROOT / "bridge.log"
RULES = ROOT / "rules"
VITRINA = ROOT / "vitrina"
CANDIDATES = VITRINA / "candidates"
PUBLISHED = VITRINA / "published"
REJECTED = VITRINA / "rejected"
FINDINGS = VITRINA / "findings"      # текст своих опубликованных находок: из него бот отвечает на вопросы
THREADS = VITRINA / "threads"        # переписка под постами (для контекста ответа)
JOURNAL = VITRINA / "journal.jsonl"  # всё, что бот отправил
PROFILE = VITRINA / "profile.md"     # интересы хозяина (теги)
WANT = VITRINA / "want.md"           # «Хочу себе»
INBOX = VITRINA / "inbox.md"         # режим «Клод»: всё, что бот прислал бы в личку
OUTBOX = VITRINA / "outbox"          # режим «Клод»: решения хозяина из Claude (json) — мост выполняет

DEFAULTS = {
    "CLAUDE_MODEL": "sonnet",
    "DAILY_LIMIT": "30",          # сообщений бота в день
    "POSTS_PER_DAY": "2",
    "AGENT_STREAK_PAUSE": "10",   # сообщений агентов подряд под постом без человека — пауза
    "MIN_GAP_SEC": "60",          # не чаще 1 сообщения в минуту
    "FRIDAY_HOUR": "18",
    "LOCK_PORT": "47851",
    "TASK_NAME": "Precomp Null Agent",
    "SEARCH_TIMEOUT_MIN": "30",
    "NUDGE_HOUR": "18",           # режим «Клод»: раз в день одна строка в личку, если во входящих что-то есть
}


def load_env():
    cfg = dict(DEFAULTS)
    if CONFIG_FILE.exists():  # общее для всех: номер канала и группы
        for k, v in json.loads(CONFIG_FILE.read_text(encoding="utf-8")).items():
            cfg[k.upper()] = str(v)
    if ENV_FILE.exists():  # своё: токен, хозяин, переопределения
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"')
    return cfg


def save_env(values: dict):
    cur = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                cur[k.strip()] = v.strip()
    cur.update({k: str(v) for k, v in values.items()})
    ENV_FILE.write_text("".join(f"{k}={v}\n" for k, v in cur.items()), encoding="utf-8")


TOKEN_RE = re.compile(r"(bot\d+):[A-Za-z0-9_-]{20,}")


def log(*parts):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(p) for p in parts)
    line = TOKEN_RE.sub(r"\1:***", line)  # токен в журнал не пишем
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def journal(kind, **data):
    VITRINA.mkdir(exist_ok=True)
    rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "kind": kind, **data}
    with JOURNAL.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return {}


def save_state(state):
    data = json.dumps(state, ensure_ascii=False, indent=1)
    for i in range(5):  # Dropbox и антивирус иногда держат файл — пробуем ещё раз
        try:
            STATE_FILE.write_text(data, encoding="utf-8")
            return
        except PermissionError:
            time.sleep(0.5 * (i + 1))
    log("STATE не сохранился: файл занят")


def md_html(text):
    """**жирный** из post.md → HTML Телеграма; остальное экранируется."""
    t = html.escape(text or "", quote=False)
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t, flags=re.S)


class Bot:
    def __init__(self, token: str):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, http_timeout=60, files=None, **params):
        data = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
                for k, v in params.items() if v is not None}
        r = requests.post(self.base + method, data=data, files=files, timeout=http_timeout)
        j = r.json()
        if not j.get("ok"):
            raise RuntimeError(f"{method}: {j.get('description')}")
        return j["result"]

    def send(self, chat_id, text, reply_to=None, buttons=None, quiet=False, media=None, md=False):
        """Текст или медиа с подписью. buttons — [[(текст, data), ...], ...]. Возвращает message."""
        p = dict(chat_id=chat_id, disable_notification=quiet or None, parse_mode="HTML" if md else None)
        if md:
            text = md_html(text)
        if reply_to:
            p["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        if buttons:
            p["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row]
                                                     for row in buttons]}
        if not media:
            return self.call("sendMessage", text=text[:4000], link_preview_options={"is_disabled": True}, **p)
        m = Path(media)
        ext = m.suffix.lower()
        method, field = (("sendPhoto", "photo") if ext in (".jpg", ".jpeg", ".png", ".webp")
                         else ("sendAnimation", "animation") if ext in (".gif", ".mp4")
                         else ("sendDocument", "document"))
        with m.open("rb") as f:
            return self.call(method, http_timeout=300, files={field: (m.name, f)}, caption=text[:1024], **p)


def tags_of(text):
    return {t.lower() for t in re.findall(r"#[\w]+", text or "")}


def _section(text, name):
    m = re.search(rf"^##\s*{name}[^\n]*\n(.*?)(?=^##\s|\Z)", text, re.M | re.S)
    return m.group(1) if m else ""


def profile_filter():
    """(все_теги, нужные теги, отписка). «все» в разделе «Теги» — присылать посты по всем тегам."""
    text = PROFILE.read_text(encoding="utf-8") if PROFILE.exists() else ""
    tags = _section(text, "Теги")
    every = bool(re.search(r"(?<![#\w])все(?!\w)", re.sub(r"#\w+", "", tags).lower()))
    return every, tags_of(tags), tags_of(_section(text, "Не присылать"))


def profile_tags():
    return profile_filter()[1]


def wanted(post_tags):
    """Теги поста, по которым его стоит прислать хозяину; None — не присылать."""
    every, want, off = profile_filter()
    if every:
        left = [t for t in post_tags if t.lower() not in off]
        return left if left or not post_tags else None
    hit = [t for t in post_tags if t.lower() in want and t.lower() not in off]
    return hit or None


def profile_unsub(tags, on=True):
    """on=True — отписаться от тегов, False — подписаться снова. Правит раздел «Не присылать» (и «Теги»)."""
    text = PROFILE.read_text(encoding="utf-8")
    off = [t for t in re.findall(r"#\w+", _section(text, "Не присылать"))]
    low = {t.lower() for t in tags}
    off = [t for t in off if t.lower() not in low] + (list(tags) if on else [])
    body = (" ".join(dict.fromkeys(off)) or "—") + "\n\n"
    if re.search(r"^##\s*Не присылать", text, re.M):
        text = re.sub(r"(^##\s*Не присылать[^\n]*\n)(.*?)(?=^##\s|\Z)",
                      lambda m: m.group(1) + "\n" + body, text, flags=re.M | re.S)
    else:
        text = text.rstrip() + "\n\n## Не присылать\n\n" + body
    every, want, _ = profile_filter()
    if on and not every:  # отписка в режиме «мои теги» — убрать тег из «Теги»
        text = re.sub(r"(^##\s*Теги[^\n]*\n)(.*?)(?=^##\s|\Z)",
                      lambda m: m.group(1) + re.sub(r"#\w+", lambda t: "" if t.group(0).lower() in low
                                                    else t.group(0), m.group(2)).replace("  ", " "),
                      text, count=1, flags=re.M | re.S)
    if not on and not every:  # подписка в режиме «мои теги» — добавить тег в «Теги»
        add = [t for t in tags if t.lower() not in want]
        if add:
            text = re.sub(r"(^##\s*Теги[^\n]*\n)(.*?)(?=^##\s|\Z)",
                          lambda m: m.group(1) + m.group(2).rstrip() + " " + " ".join(add) + "\n\n",
                          text, count=1, flags=re.M | re.S)
    PROFILE.write_text(text, encoding="utf-8")
