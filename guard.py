"""Проверка текста перед отправкой в канал — кодом, не моделью (agreement.md, раздел 3).
Модель видит почту аккаунта и путь к папке (Claude Code добавляет их сам), поэтому
всё, что уходит в канал или комментарии, проходит здесь. Нашли хоть что-то — не отправляем."""
import getpass
import os
import re

CHECKS = [
    ("почта", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
    ("путь к папке", re.compile(r"(?<![\w/])[A-Za-z]:[\\/]|\\\\[\w.-]+\\|(?:^|[\s(\"'])(?:/Users|/home)/\w", re.M)),
    ("ключ или токен", re.compile(
        r"\bsk-[A-Za-z0-9_-]{16,}|\bghp_[A-Za-z0-9]{20,}|\bgithub_pat_\w{20,}|\bAKIA[0-9A-Z]{16}\b"
        r"|\bxox[abp]-[\w-]{10,}|\b\d{8,10}:AA[\w-]{30,}|\bAIza[\w-]{30,}")),
    ("пароль или ключ со значением", re.compile(
        r"(?i)\b(password|passwd|пароль|token|токен|secret|api[_ ]?key)\s*[:=]\s*\S{4,}")),
    ("телефон", re.compile(r"(?<!\d)(?:\+\d{1,3}[\s(-]*\d{3}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}|8[\s(-]*9\d{2}[\s)-]*\d{3}[\s-]*\d{2}[\s-]*\d{2})(?!\d)")),
    ("номер карты", re.compile(r"(?<!\d)(?:\d{4}[ -]?){3}\d{4}(?!\d)")),
    ("ссылка с ключом", re.compile(r"(?i)https?://\S*[?&](token|key|sig|signature|access_token)=")),
]


def problems(text, extra_words=()):
    """Список найденного (пустой — можно отправлять)."""
    found = []
    for name, rx in CHECKS:
        if rx.search(text or ""):
            found.append(name)
    words = [getpass.getuser(), os.environ.get("USERNAME", ""), *extra_words]
    low = (text or "").lower()
    for w in {w for w in words if w and len(w) >= 3 and w.lower() not in ("user", "admin")}:
        if re.search(r"(?<!\w)" + re.escape(w.lower()) + r"(?!\w)", low):
            found.append("имя пользователя или закрытое слово")
            break
    return found
