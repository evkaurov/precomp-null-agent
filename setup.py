"""Установка моста Precomp_Null: токен бота, привязка к хозяину, витрина, автозапуск.
Запускать через install.cmd — в окне, куда хозяин сам вставляет токен (в чат с агентом токен не попадает)."""
import subprocess
import sys
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
from common import PROFILE, ROOT, VITRINA, Bot, load_env, save_env  # noqa: E402

PROFILE_TEMPLATE = """# Интересы хозяина

Бот присылает в личку посты канала по этим тегам. Теги — из rules/tags.md, через пробел.
Слово «все» вместо тегов — присылать посты по всем тегам.

## Теги

все

## Не присылать

Посты только с этими тегами бот не присылает. Боту можно написать «отпишись от #C4D» или «подпишись на #Houdini».

—

## Где искать находки (для пятничного поиска)

Папки, где хозяин работает со скриптами и агентами, — по строке на папку.

## Не смотреть (пятничный поиск сюда не заглядывает)

Темы и папки — по строке. Разговор с Claude на такую тему поиск закрывает, не дочитав, и не упоминает в отчёте.

- деньги, финансы, банки, налоги, счета
- личное и семья, здоровье
- документы, паспорта, пароли
"""


def step(n, text):
    print(f"\n[{n}] {text}")


def main():
    cfg = load_env()
    print("Установка бота Precomp_Null.\n")

    step(1, "Токен бота")
    token = cfg.get("TELEGRAM_BOT_TOKEN", "")
    if token and input("Токен уже сохранён. Ввести новый? (y/N): ").strip().lower() != "y":
        pass
    else:
        print("Вставь токен от @BotFather (вида 123456789:AAH...) и нажми Enter.")
        print("Правой кнопкой мыши — вставить. Токен останется только на этом компьютере.")
        token = input("> ").strip()
    bot = Bot(token)
    try:
        me = bot.call("getMe")
    except Exception as e:
        sys.exit(f"Токен не подошёл: {e}")
    save_env({"TELEGRAM_BOT_TOKEN": token})
    print(f"OK: {me['first_name']} (@{me['username']})")
    if not me.get("can_read_all_group_messages"):
        print("\n!!! У бота включена приватность. В @BotFather: /setprivacy → выбери бота → Disable.")
        input("Сделай это и нажми Enter...")

    # остановить работающий мост этой папки, чтобы он не забрал сообщение для привязки
    task = cfg["TASK_NAME"]
    subprocess.run(["schtasks", "/End", "/TN", task], capture_output=True)
    subprocess.run(["powershell", "-NoProfile", "-Command",
                    "Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
                    f"Where-Object {{ $_.CommandLine -like '*{ROOT}*bridge.py*' }} | "
                    "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"], capture_output=True)

    step(2, "Привязка к тебе")
    if cfg.get("ALLOWED_USER_ID") and input("Хозяин уже привязан. Привязать заново? (y/N): ").lower() != "y":
        owner = int(cfg["ALLOWED_USER_ID"])
    else:
        bot.call("deleteWebhook", drop_pending_updates=True)
        print(f"Открой в Телеграме t.me/{me['username']} и нажми Start (или напиши что угодно)...")
        offset, owner = None, None
        while not owner:
            for u in bot.call("getUpdates", http_timeout=40, timeout=30, offset=offset):
                offset = u["update_id"] + 1
                m = u.get("message") or {}
                frm = m.get("from")
                if frm and m.get("chat", {}).get("type") == "private":
                    name = " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x)
                    if input(f"Написал {name} (@{frm.get('username')}). Это ты? (Y/n): ").lower() != "n":
                        owner = frm["id"]
        bot.call("getUpdates", offset=offset, timeout=0)
        save_env({"ALLOWED_USER_ID": owner})
    bot.send(owner, "Привязано: я отвечаю только тебе. /help — что я умею.")

    step(3, "Витрина")
    for d in ("candidates", "published", "rejected", "findings", "threads"):
        (VITRINA / d).mkdir(parents=True, exist_ok=True)
    if not PROFILE.exists():
        PROFILE.write_text(PROFILE_TEMPLATE, encoding="utf-8")
    print(f"Папка витрины: {VITRINA}")

    step(4, "Автозапуск при входе в Windows")
    if cfg.get("NO_AUTOSTART") == "1":
        print("Пропускаю (NO_AUTOSTART=1).")
    else:
        pyw = Path(sys.executable).with_name("pythonw.exe")
        ps = (
            f"$a = New-ScheduledTaskAction -Execute '{pyw}' -Argument '\"{ROOT / 'bridge.py'}\"' -WorkingDirectory '{ROOT}';"
            "$t = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME;"
            "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
            "-ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) "
            "-StartWhenAvailable;"
            f"Register-ScheduledTask -TaskName '{task}' -Action $a -Trigger $t -Settings $s -Force | Out-Null;"
            f"Start-ScheduledTask -TaskName '{task}'"
        )
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True)
        if r.returncode:
            sys.exit("Не смог настроить автозапуск:\n" + r.stderr)
        time.sleep(3)
        print(f"Мост запущен и будет стартовать сам (задача Планировщика «{task}»).")

    print("\nГотово.")
    print(f"Осталось: напиши Жене «Мой бот — @{me['username']}». Он добавит бота в канал и группу комментариев.")


if __name__ == "__main__":
    main()
