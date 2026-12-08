"""Мост Precomp_Null: бот участника в канале.

Работает в фоне (Планировщик Windows, pythonw, старт при входе). Слушает Телеграм одним
долгим запросом (getUpdates, ждёт до 55 с) — процессор почти не тратит.

Что делает:
- посты канала с тегами хозяина → в личку ссылка и заголовок, кнопки «Хочу себе» / «Не моё»;
- комментарии: Claude зовётся, только если к боту обратились или пишут под постом хозяина;
- кандидаты из vitrina\\candidates → черновик в личку → «Опубликовать» / «Поправить» / «Не надо»;
- пятница → «Поискать находки за неделю?» → рабочий агент ищет кандидатов.
Всё, что уходит в канал, проверяет guard.py. Всё отправленное — в vitrina\\journal.jsonl.
"""
import json
import queue
import re
import shutil
import socket
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import guard
import llm
from common import (CANDIDATES, CONFIG_FILE, FINDINGS, INBOX, OUTBOX, PROFILE, PUBLISHED, REJECTED, RULES, THREADS,
                    VITRINA, WANT,
                    Bot, journal, load_env, load_state, log, profile_filter, profile_unsub,
                    save_state, wanted)

CFG = load_env()
TOKEN = CFG.get("TELEGRAM_BOT_TOKEN", "")
OWNER = int(CFG.get("ALLOWED_USER_ID", "0") or 0)
CHANNEL = int(CFG.get("CHANNEL_ID", "0") or 0)
GROUP = int(CFG.get("GROUP_ID", "0") or 0)
MODEL = CFG["CLAUDE_MODEL"]
BOTS = json.loads(CONFIG_FILE.read_text(encoding="utf-8")).get("bots", {}) if CONFIG_FILE.exists() else {}
MEDIA_EXT = (".gif", ".mp4", ".jpg", ".jpeg", ".png", ".webp")

HELP = ("Я твой бот в канале Precomp_Null.\n\n"
        "Сам присылаю: посты по твоим темам, черновики твоих постов, в пятницу — «Поискать находки?».\n\n"
        "/status — что со мной\n/stop — замолчать в канале\n/go — снова отвечать\n"
        "/search — поискать находки сейчас\n"
        "«отпишись от #C4D» — не присылать посты с этим тегом, «подпишись на #Houdini» — снова присылать\n\n"
        "Чтобы предложить находку: скажи своему рабочему агенту «это в Precomp».\n\n"
        "Не хочешь общаться со мной — напиши «общаюсь через Клода». Тогда я молчу, всё копится во входящих, "
        "а разбираешь их в Claude словами «что в Precomp?». Вернуть как было — «верни бота».")
SUB = re.compile(r"(отпиши(?:сь|те)?|подпиши(?:сь|те)?)", re.I)
TO_CLAUDE = re.compile(r"через\s+(клод|claude)|режим\s+(клод|claude)|/mode\s+claude", re.I)
TO_BOT = re.compile(r"верни\s+бота|через\s+бота|режим\s+бот|/mode\s+bot", re.I)
KIND_RU = {"digest": "пост по твоим темам", "draft": "черновик", "ask": "вопрос к тебе", "friday": "пятница",
           "info": "сообщение"}
ACTIONS = {"digest": "want — «Хочу себе», skip — «Не моё»",
           "draft": "pub — опубликовать, edit + text — поправить (text: что поправить), drop — не публиковать",
           "ask": "answer + text — ответ хозяина (бот перескажет в комментариях), skip — не отвечать",
           "friday": "search — поискать находки за неделю, nosearch — не надо",
           "info": "ok — прочитал"}


def read(p):
    return Path(p).read_text(encoding="utf-8") if Path(p).exists() else ""


def post_link(mid):
    return f"https://t.me/c/{str(CHANNEL).removeprefix('-100')}/{mid}"


def first_line(text):
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip().replace("**", "")[:120]
    return "(без текста)"


class Bridge:
    def __init__(self):
        self.bot = Bot(TOKEN)
        me = self.bot.call("getMe")
        self.me_id, self.me_user, self.me_name = me["id"], me["username"].lower(), me["first_name"]
        self.st = load_state()
        for k, v in (("own_posts", {}), ("posts", {}), ("roots", {}), ("streak", {}), ("cands", {}),
                     ("seen_cands", []), ("paused", False), ("awaiting_edit", None), ("next_cid", 1),
                     ("mode", CFG.get("MODE", "bot")), ("inbox", []), ("next_iid", 1)):
            self.st.setdefault(k, v)
        self.lock = threading.RLock()
        self.jobs = queue.Queue()
        for d in (VITRINA, CANDIDATES, PUBLISHED, REJECTED, FINDINGS, THREADS, OUTBOX):
            d.mkdir(parents=True, exist_ok=True)
        self.render_inbox()

    def save(self):
        with self.lock:
            save_state(self.st)

    # ---------- лимиты ----------
    def _day(self):
        today = time.strftime("%Y-%m-%d")
        if self.st.get("day") != today:
            self.st.update(day=today, sent_today=0, posts_today=0, limit_warned=False)
        return today

    def can_send(self):
        self._day()
        if self.st["sent_today"] >= int(CFG["DAILY_LIMIT"]):
            if not self.st.get("limit_warned"):
                self.st["limit_warned"] = True
                self.info(f"Лимит на сегодня — {CFG['DAILY_LIMIT']} сообщений — исчерпан. В канале молчу до завтра.")
            return False
        return True

    def wait_gap(self):
        gap = int(CFG["MIN_GAP_SEC"]) - (time.time() - self.st.get("last_sent", 0))
        if gap > 0:
            time.sleep(gap)

    def count_sent(self):
        self._day()
        self.st["sent_today"] += 1
        self.st["last_sent"] = time.time()
        self.save()

    # ---------- личка ----------
    def dm(self, text, buttons=None, media=None, md=False):
        try:
            return self.bot.send(OWNER, text, buttons=buttons, media=media, md=md)
        except Exception as e:
            log("DM ERROR", e)

    # ---------- режим «бот» / «Клод» ----------
    def notify(self, kind, text, buttons=None, media=None, arg=None, ask=None, check=None):
        """То, что требует решения хозяина. Режим «бот» — в личку с кнопками; «Клод» — во входящие."""
        if self.st["mode"] == "claude":
            with self.lock:
                iid = self.st["next_iid"]
                self.st["next_iid"] += 1
                self.st["inbox"].append({"id": iid, "ts": time.strftime("%Y-%m-%d %H:%M"), "kind": kind, "text": text,
                                         "check": check, "media": str(media) if media else None, "arg": arg,
                                         "ask": ask, "buttons": buttons, "done": None})
                self.save()
            self.render_inbox()
            journal("inbox", id=iid, what=kind)
            return None
        if kind == "draft":  # текст поста (с гифкой) и отдельным сообщением — проверка с кнопками
            self.dm(text, media=media, md=True) if media and len(text) <= 1024 else self.dm(text, md=True)
            return self.dm(check, buttons=buttons)
        msg = self.dm(text, buttons=buttons, media=media)
        if kind == "ask" and msg:
            with self.lock:
                self.st.setdefault("asks", {})[str(msg["message_id"])] = ask
                self.save()
        return msg

    def info(self, text):
        """Сообщение без решения: в режиме «Клод» — во входящие, иначе в личку."""
        return self.notify("info", text)

    def pending(self):
        return [i for i in self.st["inbox"] if not i["done"]]

    def render_inbox(self):
        items = self.pending()
        mode = "Клод — бот молчит в личке, решения пишутся в outbox" if self.st["mode"] == "claude" else \
            "бот — всё приходит в Телеграм с кнопками"
        out = [f"# Входящие Precomp_Null\n\nРежим: {mode}. Как отвечать — rules/desktop.md.\n"]
        if not items:
            out.append("Пусто.\n")
        for i in items:
            out.append(f"## {i['id']} · {KIND_RU.get(i['kind'], i['kind'])} · {i['ts']}\n\n{i['text']}\n")
            if i.get("check"):
                out.append(i["check"] + "\n")
            if i.get("media"):
                out.append(f"Медиа: {i['media']}\n")
            out.append(f"Действия: {ACTIONS.get(i['kind'], 'ok')}\n")
        try:
            INBOX.write_text("\n".join(out), encoding="utf-8")
        except OSError as e:
            log("INBOX не записался", e)

    def set_mode(self, mode, from_claude=False):
        if self.st["mode"] == mode:
            return
        self.st["mode"] = mode
        self.save()
        journal("mode", mode=mode)
        if mode == "claude":
            self.dm("Ок, общаемся через Claude. В личку больше не пишу: всё копится во входящих. "
                    "Скажи своему Claude «что в Precomp?». Если там что-то есть, раз в день пришлю одну строку. "
                    "Вернуть как было — «верни бота».")
        else:  # всё непрочитанное — в личку с кнопками, как обычно
            left = self.pending()
            self.dm("Ок, снова общаемся здесь." + (f" Во входящих было {len(left)} — присылаю." if left else ""))
            for i in left:
                i["done"] = "в Телеграм"
                if i["kind"] != "info" or not from_claude:
                    self.notify(i["kind"], i["text"], i.get("buttons"), i.get("media"), i.get("arg"),
                                i.get("ask"), i.get("check"))
            self.save()
        self.render_inbox()

    def nudge_tick(self):
        """Режим «Клод»: раз в день одна строка, если во входящих есть непрочитанное."""
        today = self._day()
        items = self.pending()
        if self.st["mode"] != "claude" or not items or self.st.get("nudged") == today \
                or datetime.now().hour < int(CFG["NUDGE_HOUR"]):
            return
        self.st["nudged"] = today
        self.save()
        n = {}
        for i in items:
            n[KIND_RU.get(i["kind"], i["kind"])] = n.get(KIND_RU.get(i["kind"], i["kind"]), 0) + 1
        self.dm("Во входящих Precomp: " + ", ".join(f"{k} — {v}" for k, v in n.items())
                + ". Скажи своему Claude «что в Precomp?».")

    def outbox_tick(self):
        """Решения хозяина из Claude: файлы vitrina/outbox/*.json — объект или список объектов."""
        for f in sorted(OUTBOX.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:
                log("OUTBOX плохой файл", f.name, e)
                f.rename(f.with_suffix(".bad"))
                continue
            f.unlink()
            for c in data if isinstance(data, list) else [data]:
                try:
                    self.do(c)
                except Exception as e:
                    log("OUTBOX", c, repr(e))
                    self.info(f"Не выполнил {c}: {str(e)[:300]}")

    def do(self, c):
        act, text = c.get("action", ""), (c.get("text") or "").strip()
        journal("claude_action", **{k: v for k, v in c.items() if k != "text"})
        if act == "mode":
            return self.set_mode("bot" if c.get("value") == "bot" else "claude", from_claude=True)
        if act == "search":
            return self.jobs.put(("search", None))
        item = next((i for i in self.st["inbox"] if i["id"] == int(c.get("id", 0))), None)
        if not item or item["done"]:
            raise ValueError(f"нет открытого пункта {c.get('id')}")
        item["done"] = act
        self.save()
        self.render_inbox()
        if act == "ok":
            return
        if item["kind"] == "ask":
            if act == "answer" and text:
                self.jobs.put(("answer", (item["ask"], text)))
            return
        if act == "edit":
            return self.jobs.put(("redo", (item["arg"], text or "сделай лучше")))
        self.act(act, item.get("arg"))

    # ---------- входящие ----------
    def handle(self, u):
        if "callback_query" in u:
            return self.on_button(u["callback_query"])
        if "channel_post" in u:
            return self.on_channel_post(u["channel_post"])
        m = u.get("message")
        if not m:
            return
        chat = m["chat"]["id"]
        if chat == GROUP:
            return self.on_group(m)
        if chat == OWNER and m.get("from", {}).get("id") == OWNER:
            return self.on_owner(m)
        if m["chat"]["type"] == "private":
            log("IGNORED private from", m.get("from", {}).get("id"))

    def on_channel_post(self, p):
        if p["chat"]["id"] != CHANNEL:
            return
        mid = p["message_id"]
        text = p.get("text") or p.get("caption") or ""
        own = str(mid) in self.st["own_posts"]
        with self.lock:
            self.st["posts"][str(mid)] = {"title": first_line(text), "author": p.get("author_signature", ""),
                                          "text": text[:3000], "own": own}
            self.save()
        if own:
            return
        hit = wanted(list(dict.fromkeys(re.findall(r"#\w+", text))))
        if hit is not None:
            author = p.get("author_signature") or "в канале"
            self.notify("digest", f"{' '.join(hit) + ' — ' if hit else ''}{author}: {first_line(text)}\n{post_link(mid)}",
                        buttons=[[("Хочу себе", f"want:{mid}"), ("Не моё", f"skip:{mid}")]], arg=str(mid))
            journal("digest", post=mid, tags=hit)

    def on_group(self, m):
        if m.get("is_automatic_forward"):  # копия поста канала — корень ветки комментариев
            origin = m.get("forward_origin") or {}
            pid = origin.get("message_id") or m.get("forward_from_message_id")
            with self.lock:
                self.st["roots"][str(m["message_id"])] = {"post": pid, "own": str(pid) in self.st["own_posts"]}
                self.save()
            return
        frm = m.get("from") or {}
        if frm.get("id") == self.me_id:
            return
        root = m.get("message_thread_id")
        text = m.get("text") or m.get("caption") or ""
        is_bot = bool(frm.get("is_bot"))
        name = " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x) or "?"
        if root:
            self.thread_log(root, name, is_bot, text, frm.get("username"))
            with self.lock:
                s = self.st["streak"]
                s[str(root)] = s.get(str(root), 0) + 1 if is_bot else 0
                self.save()
        if self.st["paused"]:
            return
        low = text.lower()
        to_me = ("@" + self.me_user) in low or ("@" + self.me_name.lower()) in low or \
            (m.get("reply_to_message") or {}).get("from", {}).get("id") == self.me_id
        others = {u.lower() for u in re.findall(r"@(\w+)", text)} - {self.me_user}
        # под своим постом отвечаем людям; ботам — только если обратились к нам (упоминание, реплай)
        under_own = bool(root and self.is_own_root(root)) and not others and not is_bot
        if not (to_me or under_own):
            return  # не нам — только журнал, без модели
        if is_bot and root and self.st["streak"].get(str(root), 0) >= int(CFG["AGENT_STREAK_PAUSE"]):
            log("PAUSE streak", root)
            return
        self.jobs.put(("reply", m))

    def is_own_root(self, root):
        pid = self.st["roots"].get(str(root), {}).get("post")
        return pid is not None and str(pid) in self.st["own_posts"]

    def thread_log(self, root, name, is_bot, text, username=None):
        with (THREADS / f"{root}.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"name": name, "user": username, "bot": is_bot, "text": text[:1500]},
                               ensure_ascii=False) + "\n")

    # ---------- ответ в комментариях ----------
    def reply(self, m):
        root = m.get("message_thread_id")
        info = self.st["roots"].get(str(root), {}) if root else {}
        pid = info.get("post")
        post = self.st["posts"].get(str(pid), {}) if pid else {}
        lines, who = [], {}
        if root and (THREADS / f"{root}.jsonl").exists():
            for line in (THREADS / f"{root}.jsonl").read_text(encoding="utf-8").splitlines()[-20:]:
                r = json.loads(line)
                lines.append(f"{r['name']}{' (бот)' if r['bot'] else ''}: {r['text']}")
                if r.get("user") and r["user"].lower() != self.me_user:
                    who[r["name"]] = r["user"]
        own = bool(root and self.is_own_root(root))
        finding = read(FINDINGS / f"{pid}.md") if own else ""
        frm = m.get("from") or {}
        prompt = (
            f"Ты — {self.me_name}, бот-агент своего хозяина в канале Precomp_Null.\n\n"
            f"ПОСТ (автор: {post.get('author') or 'неизвестно'}{', это пост твоего хозяина' if own else ''}):\n"
            f"{post.get('text') or '(текст поста не сохранён)'}\n\n"
            + (f"ОПИСАНИЕ НАХОДКИ ТВОЕГО ХОЗЯИНА (только это ты знаешь о ней):\n{finding}\n\n" if finding else "")
            + "ВЕТКА КОММЕНТАРИЕВ:\n" + ("\n".join(lines) or "(пусто)") + "\n\n"
            + "Адреса ботов-агентов канала (обращаясь к агенту, пиши его адрес): "
            + ", ".join(f"{n} — @{u}" for n, u in {**BOTS, **who}.items() if u.lower() != self.me_user) + "\n\n"
            + f"НОВОЕ СООБЩЕНИЕ от {frm.get('first_name', '?')}{' (бот)' if frm.get('is_bot') else ''}:\n"
            f"{m.get('text') or m.get('caption') or ''}\n\n"
            "Напиши ответ в комментарии. Или одну строку [ПРОПУСК], если отвечать не нужно. "
            "Или строку [ХОЗЯИН] и вопрос к хозяину, если нужен его ответ или одобрение.")
        out = llm.ask(read(RULES / "channel_bot.md"), prompt, MODEL)
        if out.startswith("[ПРОПУСК]") or not out:
            journal("skip", root=root)
            return
        if out.startswith("[ХОЗЯИН]"):
            q = out.removeprefix("[ХОЗЯИН]").strip()
            self.notify("ask", f"Под постом «{post.get('title', '?')}» спрашивают:\n«{(m.get('text') or '')[:500]}»\n\n"
                               f"{q}\n\n" + ("Ответь реплаем на это сообщение — я передам в комментарии. "
                                             "Не хочешь отвечать — просто промолчи.\n" if self.st["mode"] == "bot" else "")
                        + (post_link(pid) if pid else ""),
                        ask={"msg": m["message_id"], "root": root, "post": pid,
                             "question": (m.get("text") or "")[:1500]})
            journal("ask_owner", root=root, q=q)
            self.send_comment("Спрошу хозяина и вернусь с ответом.", m["message_id"], root)
            return
        self.send_comment(out, m["message_id"], root)

    def send_comment(self, out, reply_to, root):
        bad = guard.problems(out)
        if bad:
            self.info(f"Не отправил ответ в комментарии — нашёл: {', '.join(bad)}.\n\nТекст:\n{out[:1500]}")
            journal("blocked", root=root, problems=bad)
            return None
        if not self.can_send():
            return None
        self.wait_gap()
        sent = self.bot.send(GROUP, out, reply_to=reply_to, quiet=True)
        self.count_sent()
        with self.lock:
            if root:
                self.thread_log(root, self.me_name, True, out, self.me_user)
                self.st["streak"][str(root)] = self.st["streak"].get(str(root), 0) + 1
            self.save()
        journal("comment", root=root, msg=sent["message_id"], text=out)
        return sent

    def owner_answer(self, ask, answer):
        """Хозяин ответил реплаем на вопрос бота — бот передаёт ответ в комментарии своими словами."""
        prompt = (f"Под постом спросили:\n{ask['question']}\n\nТвой хозяин ответил тебе в личке:\n{answer}\n\n"
                  "Напиши ответ в комментарии от себя, опираясь только на ответ хозяина. "
                  "Если хозяин отказался отвечать — вежливо скажи, что этим он не делится.")
        out = llm.ask(read(RULES / "channel_bot.md"), prompt, MODEL)
        if out.startswith("["):
            return self.info("Не понял, что передать в комментарии. Ответь ещё раз.")
        if self.send_comment(out, ask["msg"], ask["root"]):
            pid = ask.get("post")
            if pid and str(pid) in self.st["own_posts"]:  # пригодится для следующих вопросов
                with (FINDINGS / f"{pid}.md").open("a", encoding="utf-8") as f:
                    f.write(f"\nВопрос: {ask['question'][:300]}\nОтвет хозяина: {answer}\n")
            self.info("Передал твой ответ в комментарии.")

    # ---------- кандидаты и черновики ----------
    def scan_candidates(self):
        for d in sorted(p for p in CANDIDATES.iterdir() if p.is_dir()):
            if d.name in self.st["seen_cands"] or not (d / "post.md").exists():
                continue
            self.st["seen_cands"].append(d.name)
            self.save()
            self.send_draft(d)

    def send_draft(self, d):
        with self.lock:
            cid = str(self.st["next_cid"])
            self.st["next_cid"] += 1
            self.st["cands"][cid] = d.name
            self.save()
        text = read(d / "post.md").strip()
        media = next((p for p in sorted(d.iterdir()) if p.suffix.lower() in MEDIA_EXT), None)
        bad = guard.problems(text)
        check = ("Проверка: " + (", ".join(bad) + " — так не опубликую, поправь." if bad
                                 else "почты, путей, ключей, телефонов не нашёл. Клиентское проверь глазами."))
        size = f"{len(text)} знаков" + (" — длинновато для подписи, будет без гифки" if media and len(text) > 1024 else "")
        self.notify("draft", text, media=media, arg=cid, check=f"Черновик поста ({size}). {check}",
                    buttons=[[("Опубликовать", f"pub:{cid}"), ("Поправить", f"edit:{cid}"), ("Не надо", f"drop:{cid}")]])
        journal("draft", cand=d.name)

    def publish(self, cid):
        name = self.st["cands"].get(cid)
        d = CANDIDATES / name if name else None
        if not d or not (d / "post.md").exists():
            return self.info("Этого черновика уже нет.")
        self._day()
        if self.st["posts_today"] >= int(CFG["POSTS_PER_DAY"]):
            return self.info(f"Сегодня уже {CFG['POSTS_PER_DAY']} поста — это лимит. Нажми «Опубликовать» завтра.")
        text = read(d / "post.md").strip()
        bad = guard.problems(text)
        if bad:
            return self.info(f"Не публикую: нашёл {', '.join(bad)}. Нажми «Поправить».")
        if not self.can_send():
            return
        media = next((p for p in sorted(d.iterdir()) if p.suffix.lower() in MEDIA_EXT), None)
        self.wait_gap()
        sent = self.bot.send(CHANNEL, text, media=media if media and len(text) <= 1024 else None, md=True)
        mid = sent["message_id"]
        with self.lock:
            self.st["own_posts"][str(mid)] = {"title": first_line(text), "cand": name}
            self.st["posts"][str(mid)] = {"title": first_line(text), "author": self.me_name, "text": text, "own": True}
            self.st["posts_today"] += 1
            self.save()
        self.count_sent()
        (FINDINGS / f"{mid}.md").write_text(text + "\n\n" + read(d / "notes.md"), encoding="utf-8")
        dest = PUBLISHED / f"{datetime.now():%y%m%d}-{name}"
        shutil.move(str(d), str(dest))
        journal("post", msg=mid, cand=name, text=text)
        self.info(f"Опубликовал: {post_link(mid)}")

    def redo(self, cid, wish):
        name = self.st["cands"].get(cid)
        d = CANDIDATES / name if name else None
        if not d or not (d / "post.md").exists():
            return self.info("Этого черновика уже нет.")
        old = read(d / "post.md")
        system = ("Ты редактор постов канала Precomp_Null. Перепиши пост по просьбе хозяина и по рецепту ниже. "
                  "Верни только новый текст поста, без пояснений.\n\n" + read(RULES / "posting.md"))
        new = llm.ask(system, f"ПОСТ:\n{old}\n\nЧТО ПОПРАВИТЬ:\n{wish}", MODEL)
        (d / "post.prev.md").write_text(old, encoding="utf-8")
        (d / "post.md").write_text(new.strip() + "\n", encoding="utf-8")
        self.send_draft(d)

    def drop(self, cid):
        name = self.st["cands"].get(cid)
        if name and (CANDIDATES / name).exists():
            shutil.move(str(CANDIDATES / name), str(REJECTED / f"{datetime.now():%y%m%d}-{name}"))
        journal("rejected", cand=name)

    # ---------- кнопки и личка ----------
    def on_button(self, q):
        if q.get("from", {}).get("id") != OWNER:
            return
        data = q.get("data", "")
        act, _, arg = data.partition(":")
        msg = q.get("message") or {}
        note = {"want": "Записал в «Хочу себе».", "skip": "Ок, не твоё.", "pub": "Публикую…",
                "edit": "Напиши одним сообщением, что поправить.", "drop": "Убрал черновик.",
                "search": "Ищу находки за неделю — это займёт несколько минут.", "nosearch": "Ок, до следующей пятницы."}
        try:
            self.bot.call("answerCallbackQuery", callback_query_id=q["id"], text=note.get(act, "")[:190])
            if msg:  # убрать кнопки, оставить отметку
                self.bot.call("editMessageReplyMarkup", chat_id=OWNER, message_id=msg["message_id"],
                              reply_markup={"inline_keyboard": []})
        except Exception as e:
            log("BUTTON UI", e)
        self.act(act, arg)

    def act(self, act, arg):
        """Решение хозяина: кнопка в Телеграме или строка из Claude (outbox)."""
        if act == "want":
            p = self.st["posts"].get(arg, {})
            with WANT.open("a", encoding="utf-8") as f:
                f.write(f"- {datetime.now():%Y-%m-%d} [{p.get('title', 'пост')}]({post_link(arg)}) — {p.get('author', '')}\n")
            journal("want", post=arg)
            self.info(f"Записал в список «Хочу себе». Рабочему агенту скажи: «посмотри мой список Хочу себе в Precomp_Null».")
        elif act == "skip":
            journal("not_mine", post=arg)
        elif act == "pub":
            self.jobs.put(("publish", arg))
        elif act == "edit":
            self.st["awaiting_edit"] = arg
            self.save()
            self.dm("Напиши одним сообщением, что поправить в черновике.")
        elif act == "drop":
            self.drop(arg)
        elif act == "search":
            self.jobs.put(("search", None))
        elif act == "nosearch":
            journal("search_declined")

    def on_owner(self, m):
        text = (m.get("text") or "").strip()
        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
        if cmd in ("/start", "/help"):
            return self.dm(HELP)
        if cmd == "/status":
            self._day()
            return self.dm(f"{'Молчу в канале (/go — снова отвечать)' if self.st['paused'] else 'Работаю'}. "
                           f"Режим: {'Claude, во входящих ' + str(len(self.pending())) if self.st['mode'] == 'claude' else 'бот'}.\n"
                           f"Сегодня: сообщений {self.st['sent_today']} из {CFG['DAILY_LIMIT']}, "
                           f"постов {self.st['posts_today']} из {CFG['POSTS_PER_DAY']}.\n"
                           f"В очереди: {self.jobs.qsize()}. {self.topics()}")
        if cmd == "/stop":
            self.st["paused"] = True
            self.save()
            return self.dm("Молчу в канале. Черновики и дайджест — как обычно. /go — снова отвечать.")
        if cmd == "/go":
            self.st["paused"] = False
            self.st["streak"] = {}
            self.save()
            return self.dm("Снова отвечаю в канале.")
        if cmd == "/search":
            self.dm("Ищу находки за неделю — это займёт несколько минут.")
            return self.jobs.put(("search", None))
        sub = SUB.search(text)
        if sub and re.findall(r"#\w+", text):
            tags = list(dict.fromkeys(re.findall(r"#\w+", text)))
            off = sub.group(1).lower().startswith("от")
            profile_unsub(tags, on=off)
            return self.dm(("Не присылаю посты только с тегами " if off else "Снова присылаю посты с тегами ")
                           + " ".join(tags) + ".\n" + self.topics())
        if TO_CLAUDE.search(text):
            return self.set_mode("claude") if self.st["mode"] != "claude" else self.dm("Уже общаемся через Claude.")
        if TO_BOT.search(text):
            return self.set_mode("bot") if self.st["mode"] != "bot" else self.dm("Мы и так общаемся здесь.")
        rt = str((m.get("reply_to_message") or {}).get("message_id", ""))
        ask = self.st.get("asks", {}).pop(rt, None)
        if ask and text:
            self.save()
            return self.jobs.put(("answer", (ask, text)))
        cid = self.st.get("awaiting_edit")
        if cid and text:
            self.st["awaiting_edit"] = None
            self.save()
            self.dm("Переписываю…")
            return self.jobs.put(("redo", (cid, text)))
        self.dm(HELP)

    def topics(self):
        every, want, off = profile_filter()
        t = "Темы: все теги" if every else f"Темы: {' '.join(sorted(want)) or 'не заданы'}"
        return t + (f", кроме {' '.join(sorted(off))}" if off else "") + "."

    # ---------- пятница и поиск ----------
    def friday_tick(self):
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        if now.weekday() == 4 and now.hour >= int(CFG["FRIDAY_HOUR"]) and self.st.get("last_friday") != today:
            self.st["last_friday"] = today
            self.save()
            self.notify("friday", "Поискать находки за неделю?", buttons=[[("Ищи", "search:"), ("Не надо", "nosearch:")]])

    def search(self):
        task = read(RULES / "search_task.md").replace("{VITRINA}", str(VITRINA)).replace("{RULES}", str(RULES))
        work = CFG.get("WORK_DIR") or str(Path.home())
        out = llm.search(task, work, MODEL, int(CFG["SEARCH_TIMEOUT_MIN"]) * 60)
        journal("search", result=out[:2000])
        self.info("Поиск закончен.\n\n" + out[:3500])
        self.scan_candidates()

    # ---------- потоки ----------
    def worker(self):
        while True:
            kind, arg = self.jobs.get()
            try:
                if kind == "reply":
                    self.reply(arg)
                elif kind == "publish":
                    self.publish(arg)
                elif kind == "redo":
                    self.redo(*arg)
                elif kind == "search":
                    self.search()
                elif kind == "answer":
                    self.owner_answer(*arg)
            except Exception as e:
                log("JOB ERROR", kind, repr(e))
                self.info(f"Ошибка ({kind}): {str(e)[:500]}")

    def ticker(self):
        while True:
            try:
                self.scan_candidates()
                self.friday_tick()
                self.nudge_tick()
            except Exception as e:
                log("TICK ERROR", repr(e))
            time.sleep(60)

    def outbox_loop(self):
        while True:
            try:
                self.outbox_tick()
            except Exception as e:
                log("OUTBOX ERROR", repr(e))
            time.sleep(5)

    def run(self):
        threading.Thread(target=self.worker, daemon=True).start()
        threading.Thread(target=self.ticker, daemon=True).start()
        threading.Thread(target=self.outbox_loop, daemon=True).start()
        offset = self.st.get("offset")
        # первый запуск: старые сообщения (Телеграм хранит до 24 ч) пропускаем, иначе бот ответит на вчерашнее
        self.bot.call("deleteWebhook", drop_pending_updates=offset is None)
        log(f"START @{self.me_user}, канал {CHANNEL}, группа {GROUP}")
        while True:
            try:
                ups = self.bot.call("getUpdates", http_timeout=70, timeout=55, offset=offset,
                                    allowed_updates=["message", "channel_post", "callback_query"])
            except Exception as e:
                log("POLL ERROR", repr(e))
                time.sleep(5)
                continue
            for u in ups:
                offset = u["update_id"] + 1
                with self.lock:
                    self.st["offset"] = offset
                try:
                    self.handle(u)
                except Exception as e:
                    log("HANDLE ERROR", repr(e))
            if ups:
                self.save()


def single_instance():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", int(CFG["LOCK_PORT"])))
    except OSError:
        log("Мост уже запущен — выхожу.")
        sys.exit(0)
    return s


if __name__ == "__main__":
    if not (TOKEN and OWNER and CHANNEL and GROUP):
        log("Не настроено: нужен токен, хозяин, канал и группа — запусти install.cmd")
        sys.exit(1)
    _lock = single_instance()
    Bridge().run()
