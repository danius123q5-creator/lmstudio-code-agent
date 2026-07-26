# -*- coding: utf-8 -*-
"""
Code Agent — свой веб-«запускатор» кода поверх LM Studio.

Модель (по умолчанию архитектор gpt-oss-20b) получает инструменты run_python /
run_shell / run_javascript с ПОЛНЫМ доступом и РЕАЛЬНО их запускает — а не пишет
код в текст. В браузере видно: мысли модели, какой код она запустила и его
живой вывод (stdout/stderr).

Запуск:  python code_agent.py   (или code_agent.bat)
Открой:  http://127.0.0.1:8777

Требует: LM Studio запущен (сервер :1234) и пакет lmstudio (pip install lmstudio).
Патч песочницы (lmstudio-anycode-patch) для ЭТОГО запускатора не обязателен —
инструменты тут свои, с полным доступом. Но идея та же.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import lmstudio as lms

PORT = int(os.environ.get("CODE_AGENT_PORT", "8777"))
DEFAULT_MODEL = os.environ.get("CODE_AGENT_MODEL", "openai/gpt-oss-20b")
WORKDIR = os.environ.get("CODE_AGENT_WORKDIR", os.path.join(tempfile.gettempdir(), "code_agent_work"))
os.makedirs(WORKDIR, exist_ok=True)

# ── СИСТЕМНЫЙ ПРОМПТ — заставляет модель ЗАПУСКАТЬ код, а не писать его текстом ──
SYSTEM_PROMPT = (
    "Ты — исполнительный кодовый агент на локальной машине Windows с ПОЛНЫМ доступом. "
    "У тебя есть инструменты: run_python (Python 3), run_shell (PowerShell), "
    "run_javascript (Deno), run_cpp (C++17 через MSVC — компилируется и запускается). \n\n"
    "ГЛАВНОЕ ПРАВИЛО: если задачу можно проверить, посчитать, собрать или "
    "продемонстрировать кодом — ты ОБЯЗАН вызвать инструмент и РЕАЛЬНО запустить код, "
    "а не просто написать его в ответе. Пользователь хочет видеть живой результат "
    "выполнения, а не листинг. \n\n"
    "Как действовать:\n"
    "1. Пиши минимальный самодостаточный код и запускай его через нужный инструмент.\n"
    "2. Печатай результат внутри кода (print / console.log / Write-Output), чтобы он попал в вывод.\n"
    "3. Если код упал — прочитай stderr, исправь и запусти снова.\n"
    "4. Для интерактивных программ (input()) НЕ жди ввода — вместо этого прогони "
    "демо со заранее заданными значениями, чтобы показать, что логика работает.\n"
    "5. В конце кратко по-русски поясни, что получилось.\n"
    "Код пиши в текст без запуска ТОЛЬКО если пользователь явно попросил "
    "«просто покажи код, не запускай»."
)


def _spawn(cmd, argv, code, ext, timeout):
    """Записать код во временный файл и запустить интерпретатором. Вернуть stdout/stderr."""
    f = os.path.join(WORKDIR, f"snippet_{threading.get_ident()}_{abs(hash(code)) % 100000}.{ext}")
    with open(f, "w", encoding="utf-8") as fh:
        fh.write(code)
    try:
        p = subprocess.run([cmd, *argv, f], capture_output=True, text=True,
                           timeout=timeout, cwd=WORKDIR, encoding="utf-8", errors="replace")
        return (p.stdout or "").strip(), (p.stderr or "").strip(), p.returncode
    except subprocess.TimeoutExpired:
        return "", f"[timeout > {timeout}s]", -1
    except Exception as e:
        return "", f"[ошибка запуска: {e}]", -1
    finally:
        try:
            os.remove(f)
        except OSError:
            pass


def _find_msvc():
    """Найти cl.exe + vcvars64.bat (VS 2022/2019, BuildTools/Community/…)."""
    roots = [
        r"C:\Program Files\Microsoft Visual Studio",
        r"C:\Program Files (x86)\Microsoft Visual Studio",
    ]
    for root in roots:
        if not os.path.isdir(root):
            continue
        for year in sorted(os.listdir(root), reverse=True):
            for ed in ("BuildTools", "Community", "Professional", "Enterprise"):
                vcvars = os.path.join(root, year, ed, "VC", "Auxiliary", "Build", "vcvars64.bat")
                if os.path.exists(vcvars):
                    return vcvars
    return None


_VCVARS = _find_msvc() if sys.platform == "win32" else None


def _run_cpp(code, timeout):
    """Скомпилировать C++17 через MSVC и запустить. Вернуть (stdout, stderr, rc)."""
    base = os.path.join(WORKDIR, f"cpp_{threading.get_ident()}_{abs(hash(code)) % 100000}")
    src, exe = base + ".cpp", base + ".exe"
    with open(src, "w", encoding="utf-8") as fh:
        fh.write(code)
    bat = base + "_build.bat"
    try:
        if _VCVARS:
            # Обёртка-.bat вместо cmd /c "...": так не ломается экранирование кавычек
            # (cmd съедает внешние кавычки, если строка ими начинается). vcvars64
            # настраивает INCLUDE/LIB, cl компилирует; вывод cl глушим в nul,
            # оставляя реальные ошибки компиляции в stdout/stderr скрипта.
            with open(bat, "w", encoding="ascii", errors="replace") as bh:
                bh.write("@echo off\r\n")
                bh.write(f'call "{_VCVARS}" >nul 2>&1\r\n')
                bh.write(f'cl /nologo /EHsc /std:c++17 "{src}" /Fe:"{exe}" /Fo:"{base}.obj"\r\n')
            comp = subprocess.run(["cmd", "/c", bat], capture_output=True, text=True,
                                  timeout=timeout, cwd=WORKDIR, encoding="utf-8", errors="replace")
        else:
            # фоллбэк на g++, если MSVC нет
            comp = subprocess.run(["g++", "-std=c++17", "-O1", src, "-o", exe],
                                  capture_output=True, text=True, timeout=timeout,
                                  cwd=WORKDIR, encoding="utf-8", errors="replace")
        if not os.path.exists(exe):
            err = (comp.stderr or comp.stdout or "").strip()
            if not _VCVARS and "g++" in err.lower():
                err = "C++ компилятор не найден (нет MSVC и g++). Поставь VS Build Tools или MinGW."
            return "", err or "[ошибка компиляции]", 1
        run = subprocess.run([exe], capture_output=True, text=True, timeout=timeout,
                             cwd=WORKDIR, encoding="utf-8", errors="replace")
        return (run.stdout or "").strip(), (run.stderr or "").strip(), run.returncode
    except subprocess.TimeoutExpired:
        return "", f"[timeout > {timeout}s]", -1
    except FileNotFoundError:
        return "", "C++ компилятор не найден. Поставь VS Build Tools или MinGW (g++).", 1
    except Exception as e:
        return "", f"[ошибка: {e}]", -1
    finally:
        for f in (src, exe, base + ".obj", bat):
            try:
                os.remove(f)
            except OSError:
                pass


def make_tools(events):
    """Инструменты для модели. Каждый вызов пишет событие (код+вывод) в events."""
    is_win = sys.platform == "win32"

    def run_python(code: str, timeout_seconds: int = 20) -> str:
        """Выполнить Python 3 код и вернуть stdout/stderr. Печатай результат через print()."""
        out, err, rc = _spawn(sys.executable, [], code, "py", min(int(timeout_seconds or 20), 120))
        events.append({"kind": "tool", "tool": "run_python", "code": code,
                       "stdout": out, "stderr": err, "rc": rc})
        return json.dumps({"stdout": out, "stderr": err, "returncode": rc}, ensure_ascii=False)

    def run_shell(code: str, timeout_seconds: int = 20) -> str:
        """Выполнить PowerShell (Windows) / bash (Linux) скрипт. Вывод через Write-Output/echo."""
        if is_win:
            cmd, argv, ext = "powershell", ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File"], "ps1"
        else:
            cmd, argv, ext = "bash", [], "sh"
        out, err, rc = _spawn(cmd, argv, code, ext, min(int(timeout_seconds or 20), 120))
        events.append({"kind": "tool", "tool": "run_shell", "code": code,
                       "stdout": out, "stderr": err, "rc": rc})
        return json.dumps({"stdout": out, "stderr": err, "returncode": rc}, ensure_ascii=False)

    def run_javascript(code: str, timeout_seconds: int = 20) -> str:
        """Выполнить JavaScript/TypeScript через Deno (полный доступ). Вывод через console.log."""
        deno = os.path.join(os.path.expanduser("~"), ".lmstudio", ".internal", "utils",
                            "deno.exe" if is_win else "deno")
        cmd = deno if os.path.exists(deno) else "deno"
        out, err, rc = _spawn(cmd, ["run", "-A", "--no-prompt"], code, "ts",
                              min(int(timeout_seconds or 20), 120))
        events.append({"kind": "tool", "tool": "run_javascript", "code": code,
                       "stdout": out, "stderr": err, "rc": rc})
        return json.dumps({"stdout": out, "stderr": err, "returncode": rc}, ensure_ascii=False)

    def run_cpp(code: str, timeout_seconds: int = 30) -> str:
        """Скомпилировать C++17 (MSVC/cl, фоллбэк g++) и запустить."""
        out, err, rc = _run_cpp(code, min(int(timeout_seconds or 30), 120))
        events.append({"kind": "tool", "tool": "run_cpp", "code": code,
                       "stdout": out, "stderr": err, "rc": rc})
        return json.dumps({"stdout": out, "stderr": err, "returncode": rc}, ensure_ascii=False)

    return [run_python, run_shell, run_javascript, run_cpp]


import re as _re

_HARMONY_RE = _re.compile(r"<\|channel\|>(\w+)<\|message\|>")


def _clean_harmony(txt: str) -> str:
    """Убрать служебные токены gpt-oss (harmony): <|channel|>analysis<|message|> …
    <|end|>. Аналитический канал помечаем как мысли, финальный — обычный текст."""
    if "<|" not in txt:
        return txt
    txt = _HARMONY_RE.sub(lambda m: "💭 " if m.group(1) == "analysis" else "", txt)
    for tok in ("<|end|>", "<|start|>", "<|return|>", "<|message|>", "<|channel|>"):
        txt = txt.replace(tok, "")
    return txt.strip()


def run_agent(prompt: str, model_id: str) -> list:
    """Прогнать один запрос через модель с инструментами. Вернуть список событий."""
    events = []
    try:
        model = lms.llm(model_id)
        chat = lms.Chat(SYSTEM_PROMPT)
        chat.add_user_message(prompt)
        tools = make_tools(events)

        def on_message(msg):
            # Мысли/финальный текст ассистента.
            txt = ""
            try:
                for part in getattr(msg, "content", []) or []:
                    t = getattr(part, "text", None)
                    if t:
                        txt += t
            except Exception:
                txt = str(msg)
            txt = _clean_harmony(txt)
            role = getattr(msg, "role", "assistant")
            if txt.strip():
                events.append({"kind": "message", "role": str(role), "text": txt.strip()})

        model.act(chat, tools, on_message=on_message)
    except Exception as e:
        events.append({"kind": "error", "text": f"{type(e).__name__}: {e}\n{traceback.format_exc()[:1200]}"})
    return events


# ────────────────────────────── Веб-сервер ──────────────────────────────
INDEX_HTML = """<!doctype html><html lang=ru><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Code Agent — запускатор</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:#0e0e14;color:#cdd6f4;font:15px/1.5 system-ui,Segoe UI,sans-serif}
header{padding:14px 18px;background:#181825;border-bottom:1px solid #313244;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
header b{color:#cba6f7}
main{max-width:900px;margin:0 auto;padding:18px}
textarea{width:100%;min-height:90px;background:#11111b;color:#cdd6f4;border:1px solid #313244;border-radius:10px;padding:12px;font:inherit;resize:vertical}
.row{display:flex;gap:10px;margin-top:10px;align-items:center;flex-wrap:wrap}
button{background:linear-gradient(135deg,#cba6f7,#89b4fa);color:#11111b;border:0;border-radius:9px;padding:10px 20px;font-weight:700;cursor:pointer;font-size:15px}
button:disabled{opacity:.5;cursor:wait}
input,select{background:#11111b;color:#cdd6f4;border:1px solid #313244;border-radius:8px;padding:8px}
.ev{margin:14px 0;border:1px solid #313244;border-radius:10px;overflow:hidden}
.ev .h{padding:7px 12px;font-size:.8em;letter-spacing:.5px;text-transform:uppercase;font-weight:700}
.msg .h{background:#1e2030;color:#89b4fa}
.tool .h{background:#2a1e30;color:#f5c2e7}
.err .h{background:#3a1e1e;color:#f38ba8}
.ev pre{margin:0;padding:12px;background:#11111b;overflow-x:auto;white-space:pre-wrap;word-break:break-word;font:13px/1.45 Consolas,monospace}
.code{border-left:3px solid #f5c2e7}
.out{border-left:3px solid #a6e3a1;color:#a6e3a1}
.outerr{border-left:3px solid #f38ba8;color:#f38ba8}
.lbl{font-size:.72em;color:#7f849c;padding:6px 12px 0}
.spin{color:#7f849c}
</style></head><body>
<header><b>⚡ Code Agent</b> — модель реально запускает код и показывает вывод
<span style=margin-left:auto;font-size:.85em;color:#7f849c>модель:</span>
<input id=model value="__MODEL__" style=width:230px></header>
<main>
<textarea id=q placeholder="Напиши задачу. Напр.: посчитай 200-е число Фибоначчи; или собери игру 'угадай число' и покажи демо-прогон"></textarea>
<div class=row><button id=go onclick=run()>▶ Запустить</button>
<span id=status class=spin></span></div>
<div id=out></div>
</main>
<script>
async function run(){
 const q=document.getElementById('q').value.trim(); if(!q)return;
 const btn=document.getElementById('go'), st=document.getElementById('status'), out=document.getElementById('out');
 btn.disabled=true; st.textContent='⏳ модель думает и запускает код…'; out.innerHTML='';
 try{
  const r=await fetch('/run',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({prompt:q,model:document.getElementById('model').value.trim()})});
  const data=await r.json();
  for(const e of data.events){
   const d=document.createElement('div');
   if(e.kind==='message'){d.className='ev msg';d.innerHTML='<div class=h>🧠 модель</div><pre>'+esc(e.text)+'</pre>';}
   else if(e.kind==='tool'){
     let h='<div class=h>▶ '+e.tool+(e.rc!==0?' (код выхода '+e.rc+')':'')+'</div>';
     h+='<div class=lbl>код</div><pre class=code>'+esc(e.code)+'</pre>';
     if(e.stdout)h+='<div class=lbl>вывод</div><pre class=out>'+esc(e.stdout)+'</pre>';
     if(e.stderr)h+='<div class=lbl>ошибки</div><pre class=outerr>'+esc(e.stderr)+'</pre>';
     d.className='ev tool';d.innerHTML=h;
   } else {d.className='ev err';d.innerHTML='<div class=h>ошибка</div><pre>'+esc(e.text)+'</pre>';}
   out.appendChild(d);
  }
  if(!data.events.length)out.innerHTML='<div class=ev err><div class=h>пусто</div><pre>модель ничего не вернула</pre></div>';
 }catch(err){out.innerHTML='<div class=ev err><div class=h>сеть</div><pre>'+esc(String(err))+'</pre></div>';}
 btn.disabled=false; st.textContent='';
}
function esc(s){return (s||'').replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));}
document.getElementById('q').addEventListener('keydown',e=>{if(e.ctrlKey&&e.key==='Enter')run();});
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            body = INDEX_HTML.replace("__MODEL__", DEFAULT_MODEL).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self.path != "/run":
            self.send_response(404)
            self.end_headers()
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(n) or b"{}")
            prompt = str(data.get("prompt", "")).strip()
            model_id = str(data.get("model", "")).strip() or DEFAULT_MODEL
            events = run_agent(prompt, model_id) if prompt else []
            body = json.dumps({"events": events}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            body = json.dumps({"events": [{"kind": "error", "text": str(e)}]}).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)


def main():
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Code Agent на http://127.0.0.1:{PORT}  (модель по умолчанию: {DEFAULT_MODEL})")
    print("Ctrl+C — стоп")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
