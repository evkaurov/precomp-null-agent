"""Запуск Claude Code без окна.

ask()    — бот канала: без инструментов, без MCP, без настроек хозяина, в пустой папке.
           Модель не может открыть ни один файл; всё нужное мост кладёт ей в запрос.
search() — рабочий агент хозяина для пятничного поиска: читает файлы, пишет только кандидатов.
"""
import json
import os
import shutil
import subprocess

from common import CANDIDATES, ROOT, RULES, VITRINA, log

NO_WINDOW = 0x08000000 if os.name == "nt" else 0
EMPTY = ROOT / "run"  # пустая рабочая папка для бота канала


def claude_bin():
    for cand in ("claude.cmd", "claude.exe", "claude"):
        p = shutil.which(cand)
        if p:
            return p
    return "claude"


def _env():
    env = dict(os.environ)
    for k in list(env):  # не наследовать переменные чужой сессии Claude Code
        if k.startswith("CLAUDE_CODE_") or k == "CLAUDECODE":
            env.pop(k)
    env["PRECOMP_NULL_CHILD"] = "1"
    return env


def _run(cmd, cwd, prompt, timeout):
    p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         env=_env(), creationflags=NO_WINDOW, encoding="utf-8", errors="replace")
    try:
        out, err = p.communicate(prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True, creationflags=NO_WINDOW)
        out, err = p.communicate()
        err = (err or "") + " (таймаут)"
    try:
        j = json.loads((out or "").strip().splitlines()[-1])
        if j.get("is_error"):
            raise ValueError(j.get("result"))
        return j.get("result") or ""
    except (ValueError, IndexError) as e:
        raise RuntimeError(f"Claude не ответил (код {p.returncode}): {str(e)[:200]} {(err or '')[-300:]}")


def ask(system, prompt, model="sonnet", timeout=300):
    EMPTY.mkdir(exist_ok=True)
    cmd = [claude_bin(), "-p", "--output-format", "json", "--model", model,
           "--tools", "", "--strict-mcp-config", "--setting-sources", "",
           "--no-session-persistence", "--system-prompt", system]
    log("CLAUDE ask", len(prompt), "знаков")
    return _run(cmd, str(EMPTY), prompt, timeout).strip()


def search(prompt, work_dir, model="sonnet", timeout=1800):
    """Рабочий агент: читать можно всё, писать — только Write/Edit (кандидаты в витрину), из команд — ffmpeg."""
    CANDIDATES.mkdir(parents=True, exist_ok=True)
    cmd = [claude_bin(), "-p", "--output-format", "json", "--model", model,
           "--allowedTools", "Read,Glob,Grep,Write,Edit,Bash(ffmpeg:*),Bash(ffprobe:*)",
           "--add-dir", str(VITRINA), "--add-dir", str(RULES),
           "--no-session-persistence"]
    log("CLAUDE search в", work_dir)
    return _run(cmd, work_dir, prompt, timeout).strip()
