"""Jarvis — local, hands-free voice assistant with full control of this laptop.

Pipeline: mic -> faster-whisper -> (fast system commands | local LLM agent with
tools) -> Kokoro speech.

Say "Jarvis <request>". After a reply you can keep talking for ~20 seconds
without repeating the wake word. Say "Jarvis, stop listening" to exit.

Run:
    uv run python jarvis_voice.py            # hands-free
    uv run python jarvis_voice.py --say "open notepad"   # test without mic
    uv run python jarvis_voice.py --no-tts   # text only

Everything is local. The model runs in-process and executes tools through
OpenJarvis with auto-approval (the same path as `jarvis ask -y`).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

WAKE_DEFAULT = "jarvis"
WAKE_ALIASES = ("jarvis", "jervis", "jarvis's", "jarves")
DEFAULT_MODEL = "qwen3.5:4b"
FOLLOW_UP_SECONDS = 20.0

# Whisper invents these on silence/music; ignore them.
_HALLUCINATIONS = {
    "",
    "you",
    "thank you",
    "thanks for watching",
    "thank you for watching",
    "bye",
    "bye bye",
    "please subscribe",
    "subtitles by the amara org community",
    "okay",
}

APP_ALIASES = {
    "notepad": "notepad",
    "calculator": "calc",
    "calc": "calc",
    "chrome": "chrome",
    "google chrome": "chrome",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "firefox": "firefox",
    "explorer": "explorer",
    "file explorer": "explorer",
    "files": "explorer",
    "vscode": "code",
    "vs code": "code",
    "visual studio code": "code",
    "paint": "mspaint",
    "word": "winword",
    "excel": "excel",
    "powerpoint": "powerpnt",
    "terminal": "wt",
    "windows terminal": "wt",
    "powershell": "powershell",
    "cmd": "cmd",
    "command prompt": "cmd",
    "task manager": "taskmgr",
    "settings": "ms-settings:",
    "spotify": "spotify:",
    "camera": "microsoft.windows.camera:",
    "clock": "ms-clock:",
    "store": "ms-windows-store:",
}

BROWSER_ALIASES = {
    "edge": "msedge",
    "microsoft edge": "msedge",
    "chrome": "chrome",
    "google chrome": "chrome",
    "firefox": "firefox",
    "brave": "brave",
}

WEB_ALIASES = {
    "whatsapp": "https://web.whatsapp.com",
    "youtube": "https://www.youtube.com",
    "gmail": "https://mail.google.com",
    "google": "https://www.google.com",
    "github": "https://github.com",
    "chatgpt": "https://chatgpt.com",
    "netflix": "https://www.netflix.com",
    "spotify": "https://open.spotify.com",
    "instagram": "https://www.instagram.com",
    "twitter": "https://x.com",
    "x": "https://x.com",
    "linkedin": "https://www.linkedin.com",
    "reddit": "https://www.reddit.com",
    "amazon": "https://www.amazon.com",
    "maps": "https://maps.google.com",
    "calendar": "https://calendar.google.com",
    "drive": "https://drive.google.com",
    "docs": "https://docs.google.com",
    "sheets": "https://sheets.google.com",
    "outlook": "https://outlook.live.com",
    "discord": "https://discord.com/app",
    "telegram": "https://web.telegram.org",
}

FOLDER_ALIASES = {
    "downloads": Path.home() / "Downloads",
    "documents": Path.home() / "Documents",
    "desktop": Path.home() / "Desktop",
    "pictures": Path.home() / "Pictures",
    "music": Path.home() / "Music",
    "videos": Path.home() / "Videos",
    "home": Path.home(),
}

# Process names for the close path (app alias -> process image name).
PROC_ALIASES = {
    "notepad": "notepad",
    "calculator": "calculatorapp",
    "calc": "calculatorapp",
    "chrome": "chrome",
    "google chrome": "chrome",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "firefox": "firefox",
    "vscode": "code",
    "vs code": "code",
    "visual studio code": "code",
    "paint": "mspaint",
    "word": "winword",
    "excel": "excel",
    "powerpoint": "powerpnt",
    "spotify": "spotify",
    "task manager": "taskmgr",
}


# --------------------------------------------------------------------------- #
# Shell helper
# --------------------------------------------------------------------------- #
def ps(command: str, timeout: int = 30) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        return proc.returncode == 0, out or err
    except Exception as exc:
        return False, str(exc)


def _resolve_url(target: str) -> str | None:
    key = target.strip().lower()
    if key in WEB_ALIASES:
        return WEB_ALIASES[key]
    if re.match(r"^https?://\S+$", target.strip(), re.I):
        return target.strip()
    if re.match(r"^[a-z0-9.-]+\.(com|org|net|io|edu|gov|ai|dev|co)(/\S*)?$", key):
        return f"https://{key}"
    return None


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def launch_app(alias: str) -> tuple[bool, str] | None:
    raw = alias.strip().strip("'\"")
    key = raw.lower()

    # 1. "<site/query> in <browser>" (e.g. "WhatsApp in Microsoft Edge")
    in_browser = re.match(r"^(.+?)\s+(?:in|on|with|using)\s+(.+)$", key)
    if in_browser:
        site_part = in_browser.group(1).strip()
        browser_part = in_browser.group(2).strip()
        browser_exe = BROWSER_ALIASES.get(browser_part)
        if browser_exe:
            url = _resolve_url(site_part)
            if url is None:
                url = "https://www.google.com/search?q=" + urllib.parse.quote_plus(site_part)
            ok, out = ps(f"Start-Process {_ps_quote(browser_exe)} -ArgumentList {_ps_quote(url)}", timeout=20)
            return ok, out or f"{site_part} in {browser_part}"

    # 2. Common user folders
    if key in FOLDER_ALIASES:
        folder = FOLDER_ALIASES[key]
        ok, out = ps(f"Start-Process explorer.exe -ArgumentList {_ps_quote(str(folder))}", timeout=15)
        return ok, out or str(folder)

    # 3. Built-in app aliases & URI schemes
    if key in APP_ALIASES:
        target = APP_ALIASES[key]
        if target.startswith(("ms-", "spotify:", "microsoft.")):
            try:
                os.startfile(target)  # type: ignore[attr-defined]
                return True, target
            except Exception as exc:
                return False, str(exc)
        ok, out = ps(f"Start-Process {_ps_quote(target)}", timeout=20)
        return ok, out or target

    # 4. Direct URL or known web app
    url = _resolve_url(raw)
    if url is not None:
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            return True, url
        except Exception as exc:
            return False, str(exc)

    # 5. Any installed Windows / Store app via Start Apps
    ok, app_id = ps(
        f"$a = Get-StartApps | Where-Object {{ $_.Name -like '*{raw.replace(chr(39), chr(39)*2)}*' }} "
        "| Select-Object -First 1 -ExpandProperty AppID; if ($a) { $a }",
        timeout=15,
    )
    if ok and app_id:
        apps_uri = f"shell:AppsFolder\\{app_id}"
        ok2, out2 = ps(f"Start-Process explorer.exe -ArgumentList {_ps_quote(apps_uri)}", timeout=15)
        if ok2:
            return True, app_id

    # 6. Direct executable on PATH
    ok3, _ = ps(f"Get-Command {_ps_quote(raw)} -ErrorAction Stop | Out-Null; Start-Process {_ps_quote(raw)}", timeout=15)
    if ok3:
        return True, raw

    # Let Brain handle complex / multi-step open requests
    return None


def close_app(alias: str) -> tuple[bool, str]:
    key = alias.strip().lower().replace(".exe", "")
    name = PROC_ALIASES.get(key, key)
    safe_name = name.replace("'", "''")
    safe_key = key.replace("'", "''")
    ok, out = ps(
        f"$p = Get-Process -Name '{safe_name}' -ErrorAction SilentlyContinue; "
        f"if (-not $p) {{ $p = Get-Process | Where-Object {{ $_.ProcessName -like '*{safe_key}*' -or $_.MainWindowTitle -like '*{safe_key}*' }} }}; "
        f"if ($p) {{ $p | Stop-Process -Force; 'closed ' + @($p).Count }} "
        f"else {{ 'not running' }}",
        timeout=20,
    )
    return ok, out


# --------------------------------------------------------------------------- #
# Speech -> text
# --------------------------------------------------------------------------- #
def make_transcriber(model_size: str = "base"):
    from faster_whisper import WhisperModel

    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    print(f"[stt] faster-whisper '{model_size}' ready", flush=True)
    return model


def transcribe(model, wav_bytes: bytes) -> str:
    import io

    segments, _info = model.transcribe(
        io.BytesIO(wav_bytes),
        language="en",
        beam_size=1,
        vad_filter=True,
        no_speech_threshold=0.6,
        condition_on_previous_text=False,
    )
    text = " ".join(s.text.strip() for s in segments).strip()
    cleaned = re.sub(r"[^\w\s'.,!?-]", "", text).strip().lower()
    if cleaned in _HALLUCINATIONS:
        return ""
    return text


# --------------------------------------------------------------------------- #
# Text -> speech
# --------------------------------------------------------------------------- #
_MD = re.compile(r"(\*\*|__|\*|_|`|#+|>|\[|\]\([^)]*\))")


def speakable(text: str) -> str:
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = _MD.sub("", text)
    text = re.sub(r"https?://\S+", "link", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


class Speaker:
    def __init__(self, enabled: bool = True, voice: str = "bm_george", speed: float = 1.0):
        self.enabled = enabled
        self.voice = voice
        self.speed = speed
        self._backend = None
        if enabled:
            try:
                from openjarvis.speech._tts_discovery import get_tts_backend

                self._backend = get_tts_backend("kokoro")
            except Exception as exc:
                print(f"[tts] unavailable: {exc}", flush=True)
                self._backend = None
            if self._backend is None:
                print("[tts] no backend; text only", flush=True)
                self.enabled = False
            else:
                print("[tts] kokoro ready", flush=True)

    def say(self, text: str) -> None:
        text = speakable(text)
        if not text:
            return
        print(f"Jarvis: {text}", flush=True)
        if not self.enabled:
            return
        from openjarvis.speech.voice_io import play_wav

        chunks, buf = [], ""
        for part in re.split(r"(?<=[.!?])\s+", text):
            buf = f"{buf} {part}".strip()
            if len(buf) >= 140:
                chunks.append(buf)
                buf = ""
        if buf:
            chunks.append(buf)

        for chunk in chunks[:5]:
            try:
                result = self._backend.synthesize(
                    chunk, voice_id=self.voice, speed=self.speed, output_format="wav"
                )
                play_wav(result.audio, result.sample_rate)
            except Exception as exc:
                print(f"[tts] failed: {exc}", flush=True)
                return


# --------------------------------------------------------------------------- #
# Warm in-process agent (tools auto-approved)
# --------------------------------------------------------------------------- #
class Brain:
    _SHELL_SCHEMA = {
        "type": "function",
        "function": {
            "name": "shell_exec",
            "description": "Run a PowerShell command on this Windows PC (or ssh/Invoke-Command for remote PCs).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "PowerShell command to execute."},
                },
                "required": ["command"],
            },
        },
    }

    def __init__(self, model: str = ""):
        self.model = model or DEFAULT_MODEL
        self.engine = None
        self.shell_tool = None
        self.error = ""
        try:
            self._build()
        except Exception as exc:
            self.error = str(exc)
            print(f"[brain] warm engine unavailable ({exc}); using CLI fallback", flush=True)

    def _build(self) -> None:
        import openjarvis.tools  # noqa: F401  (register tools)

        from openjarvis.core.config import load_config
        from openjarvis.core.registry import ToolRegistry
        from openjarvis.core.types import Message, Role
        from openjarvis.engine._discovery import get_engine

        cfg = load_config()
        model = self.model or cfg.intelligence.default_model or DEFAULT_MODEL
        resolved = get_engine(cfg, None, model=model)
        if resolved is None:
            raise RuntimeError("no inference engine available (is Ollama running?)")
        _engine_key, engine = resolved
        self.engine = engine
        self.shell_tool = ToolRegistry.get("shell_exec")()
        self.model = model
        # Pre-warm model in RAM with compact num_ctx=2048 so first voice turn is instant.
        try:
            engine.generate(
                [Message(role=Role.USER, content="hi")],
                model=model,
                max_tokens=4,
                num_ctx=2048,
                temperature=0.0,
            )
        except Exception:
            pass
        print(f"[brain] fast mode warm ({model}, num_ctx=2048)", flush=True)

    def ask(self, prompt: str) -> str:
        if self.engine is not None and self.shell_tool is not None:
            try:
                from openjarvis.core.types import Message, Role, ToolCall

                computers = load_computers()
                comp_hint = (
                    f" Remote PCs (ssh/Invoke-Command): {', '.join(computers.keys())}."
                    if computers
                    else ""
                )
                messages: list[Message] = [
                    Message(
                        role=Role.SYSTEM,
                        content=(
                            "You are Jarvis on Windows with full access via shell_exec."
                            f"{comp_hint} Reply in 1-2 short spoken sentences, no markdown."
                        ),
                    ),
                    Message(role=Role.USER, content=prompt),
                ]
                for _ in range(3):
                    resp = self.engine.generate(
                        messages,
                        model=self.model,
                        max_tokens=192,
                        num_ctx=2048,
                        temperature=0.3,
                        tools=[self._SHELL_SCHEMA],
                    )
                    raw_calls = resp.get("tool_calls") or []
                    content = (resp.get("content") or "").strip()
                    if not raw_calls:
                        if content:
                            return content
                        break
                    parsed_calls: list[ToolCall] = []
                    for i, tc in enumerate(raw_calls):
                        if isinstance(tc, ToolCall):
                            parsed_calls.append(tc)
                        else:
                            args = tc.get("arguments") or {}
                            if isinstance(args, str):
                                try:
                                    args = json.loads(args)
                                except Exception:
                                    args = {"command": args}
                            parsed_calls.append(
                                ToolCall(
                                    id=str(tc.get("id") or f"call_{i}"),
                                    name=str(tc.get("name") or "shell_exec"),
                                    arguments=args if isinstance(args, dict) else {"command": str(args)},
                                )
                            )
                    messages.append(
                        Message(role=Role.ASSISTANT, content=content, tool_calls=parsed_calls)
                    )
                    for tc in parsed_calls:
                        cmd = tc.arguments.get("command", "") if isinstance(tc.arguments, dict) else ""
                        res = self.shell_tool.execute(command=cmd)
                        messages.append(
                            Message(
                                role=Role.TOOL,
                                content=(res.content or "")[:1500],
                                tool_call_id=tc.id,
                                name=tc.name,
                            )
                        )
                # Final answer without tools if loop ended after tool outputs
                resp = self.engine.generate(
                    messages,
                    model=self.model,
                    max_tokens=160,
                    num_ctx=2048,
                    temperature=0.3,
                )
                content = (resp.get("content") or "").strip()
                if content:
                    return content
            except Exception as exc:
                print(f"[brain] fast engine error: {exc}", flush=True)
        return self._ask_cli(prompt)

    def _ask_cli(self, prompt: str) -> str:
        exe = Path(sys.executable).with_name("jarvis.exe")
        cmd = [str(exe) if exe.exists() else "jarvis", "ask", "--json", "-y"]
        if self.model:
            cmd += ["--model", self.model]
        cmd.append(prompt)
        env = dict(os.environ)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
                env=env,
                cwd=str(Path(__file__).resolve().parent),
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("that took too long; cancelled") from exc
        out = proc.stdout or ""
        start, end = out.find("{"), out.rfind("}")
        if start == -1 or end == -1:
            lines = (proc.stderr or out).strip().splitlines()
            raise RuntimeError(lines[-1] if lines else "no answer from jarvis")
        body = json.loads(out[start : end + 1])
        return (body.get("content") or "").strip()


# --------------------------------------------------------------------------- #
# Deterministic system commands (instant + cannot hallucinate)
# --------------------------------------------------------------------------- #
def _count_processes() -> str:
    ok, out = ps("(Get-Process).Count")
    return f"There are {out.strip()} processes running." if ok else "I couldn't read the process list."


def _top_memory() -> str:
    ok, out = ps(
        "Get-Process | Sort-Object WS -Descending | Select-Object -First 3 "
        "| ForEach-Object { '{0}: {1} megabytes' -f $_.Name, [math]::Round($_.WS/1MB) }"
    )
    if not ok:
        return "I couldn't read memory usage."
    return "The biggest memory users are " + "; ".join(out.splitlines()) + "."


def _top_cpu() -> str:
    ok, out = ps(
        "Get-Process | Sort-Object CPU -Descending | Select-Object -First 3 "
        "| ForEach-Object { '{0}: {1} seconds of CPU time' -f $_.Name, [math]::Round($_.CPU,0) }"
    )
    if not ok:
        return "I couldn't read CPU usage."
    return "The busiest programs by CPU time are " + "; ".join(out.splitlines()) + "."


def _screenshot() -> str:
    folder = Path.home() / "Pictures" / "Jarvis"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"screenshot-{_dt.datetime.now():%Y%m%d-%H%M%S}.png"
    script = (
        "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
        "$b=[System.Windows.Forms.Screen]::PrimaryScreen.Bounds; "
        "$bmp=New-Object System.Drawing.Bitmap $b.Width,$b.Height; "
        "$g=[System.Drawing.Graphics]::FromImage($bmp); "
        "$g.CopyFromScreen($b.Location,[System.Drawing.Point]::Empty,$b.Size); "
        f"$bmp.Save('{target}'); 'saved'"
    )
    ok, _ = ps(script, timeout=30)
    return "Screenshot saved to your Pictures folder." if ok else "I couldn't take the screenshot."


def _send_vk(vk_code: int, repeat: int = 1) -> bool:
    script = (
        "Add-Type -TypeDefinition '"
        "using System.Runtime.InteropServices; "
        "public class K { [DllImport(\"user32.dll\")] public static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, int dwExtraInfo); }'; "
        f"1..{repeat} | ForEach-Object {{ [K]::keybd_event({vk_code}, 0, 0, 0); [K]::keybd_event({vk_code}, 0, 2, 0) }}"
    )
    ok, _ = ps(script, timeout=10)
    return ok


def _battery_status() -> str:
    ok, out = ps(
        "$b = Get-CimInstance Win32_Battery -ErrorAction SilentlyContinue | Select-Object -First 1; "
        "if ($b) { \"$($b.EstimatedChargeRemaining)%|$($b.BatteryStatus)\" } else { 'none' }",
        timeout=10,
    )
    if not ok or not out or out == "none":
        return "This computer doesn't report a battery."
    pct, _, status = out.partition("|")
    charging = " and charging" if status.strip() in {"2", "6", "7", "8", "9"} else ""
    return f"Battery is at {pct.strip().rstrip('%')} percent{charging}."


def _disk_status() -> str:
    ok, out = ps(
        "Get-PSDrive -PSProvider FileSystem | Where-Object { $_.Used -ne $null } | "
        "ForEach-Object { '{0} drive: {1} gigabytes free of {2}' -f $_.Name, [math]::Round($_.Free/1GB), [math]::Round(($_.Used+$_.Free)/1GB) }",
        timeout=10,
    )
    return "; ".join(out.splitlines()) + "." if ok and out else "I couldn't read disk space."


def _ip_status() -> str:
    ok, out = ps(
        "(Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -ne '127.0.0.1' -and $_.PrefixOrigin -ne 'WellKnown' } | "
        "Select-Object -First 2 -ExpandProperty IPAddress) -join ', '",
        timeout=10,
    )
    return f"Local IP address is {out}." if ok and out else "I couldn't read the IP address."


def load_computers() -> dict[str, dict]:
    """Load remote computers from computers.json and ~/.ssh/config."""
    computers: dict[str, dict] = {}
    cfg_file = Path(__file__).with_name("computers.json")
    if cfg_file.exists():
        try:
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for name, info in data.items():
                    if isinstance(info, dict):
                        computers[name.lower()] = {"name": name, **info}
                    elif isinstance(info, str):
                        computers[name.lower()] = {"name": name, "host": info, "type": "ssh"}
        except Exception:
            pass
    ssh_cfg = Path.home() / ".ssh" / "config"
    if ssh_cfg.exists():
        try:
            for line in ssh_cfg.read_text(encoding="utf-8", errors="replace").splitlines():
                m = re.match(r"^\s*Host\s+(.+)$", line, re.I)
                if m:
                    for host in m.group(1).split():
                        if "*" not in host and "?" not in host and host.lower() not in computers:
                            computers[host.lower()] = {"name": host, "host": host, "type": "ssh"}
        except Exception:
            pass
    return computers


def run_remote(computer: str, command: str) -> str:
    computers = load_computers()
    entry = computers.get(computer.lower(), {"name": computer, "host": computer, "type": "ssh"})
    host = entry.get("host", computer)
    user = entry.get("user")
    target = f"{user}@{host}" if user else host
    ctype = (entry.get("type") or "ssh").lower()
    if ctype == "winrm":
        ok, out = ps(f"Invoke-Command -ComputerName {_ps_quote(host)} -ScriptBlock {{ {command} }}", timeout=30)
    else:
        try:
            proc = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", target, command],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            ok = proc.returncode == 0
            out = (proc.stdout or proc.stderr or "").strip()
        except Exception as exc:
            return f"Couldn't reach {computer}: {exc}"
    if not ok:
        return f"Command failed on {computer}: {out[:160]}"
    return out[:300] if out else f"Done on {computer}."


DESTRUCTIVE = re.compile(r"\b(delete|erase|format|wipe|shutdown|shut down|restart|reboot|uninstall|remove)\b", re.I)


def fast_command(text: str) -> str | None:
    """Handle common machine commands deterministically. Returns reply or None."""
    t = text.lower().strip(" .!?")

    if re.search(r"\b(stop listening|go to sleep|goodbye|that's all)\b", t):
        return "__EXIT__"

    if re.search(r"\b(what time is it|current time|tell me the time)\b", t):
        return f"It's {_dt.datetime.now():%I:%M %p}."
    if re.search(r"\b(what(?:'s| is) the date|what day is it|today(?:'s)? date)\b", t):
        return f"Today is {_dt.datetime.now():%A, %B %d, %Y}."

    if re.search(r"how many (processes|programs)", t):
        return _count_processes()
    if re.search(r"(most|top|biggest).*(memory|ram)", t):
        return _top_memory()
    if re.search(r"(most|top|busiest).*(cpu|processor)", t):
        return _top_cpu()
    if re.search(r"\b(battery|charge level|power status)\b", t):
        return _battery_status()
    if re.search(r"\b(disk space|storage|free space)\b", t):
        return _disk_status()
    if re.search(r"\b(ip address|my ip)\b", t):
        return _ip_status()
    if re.search(r"\b(screenshot|screen shot|skin short|screen short|capture (?:the )?screen)\b", t):
        return _screenshot()
    if re.search(r"\block\b.*\b(screen|computer|laptop)\b", t):
        ok, _ = ps("rundll32.exe user32.dll,LockWorkStation", timeout=10)
        return "Locking the computer." if ok else "I couldn't lock the screen."

    # Volume & media controls
    if re.search(r"\b(mute|unmute)\b", t):
        return "Toggled mute." if _send_vk(0xAD) else "Couldn't toggle mute."
    if re.search(r"\b(volume up|louder|turn up(?: the)? volume)\b", t):
        return "Turned volume up." if _send_vk(0xAF, 5) else "Couldn't change volume."
    if re.search(r"\b(volume down|quieter|turn down(?: the)? volume)\b", t):
        return "Turned volume down." if _send_vk(0xAE, 5) else "Couldn't change volume."
    if re.search(r"\b(play|pause|resume)(?: the)?(?: music| media| video)?\b", t):
        return "Toggled playback." if _send_vk(0xB3) else "Couldn't toggle playback."
    if re.search(r"\bnext (track|song)\b", t):
        return "Skipped to next track." if _send_vk(0xB0) else "Couldn't skip track."
    if re.search(r"\bprevious (track|song)\b", t):
        return "Went to previous track." if _send_vk(0xB1) else "Couldn't go back."

    # Brightness
    m_bright = re.search(r"\b(?:set )?brightness(?: to)? (\d{1,3})\b", t)
    if m_bright:
        lvl = max(0, min(100, int(m_bright.group(1))))
        ok, _ = ps(f"(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightnessMethods).WmiSetBrightness(1,{lvl})", timeout=10)
        return f"Brightness set to {lvl} percent." if ok else "Couldn't change brightness."

    # Multi-computer commands
    if re.search(r"\b(list|show|my) computers\b", t):
        comps = load_computers()
        if not comps:
            return "No remote computers configured yet. Add them to computers.json or SSH config."
        return "Configured computers: " + ", ".join(v["name"] for v in comps.values()) + "."

    m_ping = re.match(r"^ping\s+([a-z0-9._-]+)$", t)
    if m_ping:
        host = m_ping.group(1)
        comps = load_computers()
        target = comps.get(host, {}).get("host", host)
        ok, _ = ps(f"Test-Connection -ComputerName {_ps_quote(target)} -Count 1 -Quiet", timeout=10)
        return f"{host} is online." if ok else f"{host} is not reachable."

    m_remote = re.match(r"^(?:run|execute)\s+(.+?)\s+on\s+([a-z0-9._-]+)$", t)
    if m_remote:
        return run_remote(m_remote.group(2), m_remote.group(1))

    # Web search
    m_search = re.match(r"^(?:google|search(?: the web)?(?: for)?)\s+(.+)$", t)
    if m_search:
        q = urllib.parse.quote_plus(m_search.group(1).strip())
        os.startfile(f"https://www.google.com/search?q={q}")  # type: ignore[attr-defined]
        return f"Searching for {m_search.group(1).strip()}."

    m = re.match(r"^(?:please\s+)?(?:open|launch|start|run)\s+(.+)$", t)
    if m:
        alias = m.group(1).strip()
        res = launch_app(alias)
        if res is not None:
            ok, out = res
            if ok:
                return f"Opening {alias}."
            return f"I couldn't open {alias}. {out[:80]}"

    m = re.match(r"^(?:please\s+)?(?:close|quit|kill|stop)\s+(.+)$", t)
    if m:
        alias = m.group(1).strip()
        if alias in {"everything", "all", "all programs"}:
            return None  # too dangerous for the fast path; let the agent handle it
        ok, out = close_app(alias)
        if not ok:
            return f"I couldn't close {alias}."
        if "closed" in out.lower():
            return f"Closed {alias}."
        return f"{alias} doesn't appear to be running."

    return None


# --------------------------------------------------------------------------- #
# Microphone
# --------------------------------------------------------------------------- #
def listen_once(stt, *, startup_silence: float = 10.0, max_seconds: float = 12.0) -> str:
    from openjarvis.speech.voice_io import record_until_silence

    wav = record_until_silence(
        silence_seconds=0.8,
        startup_silence_seconds=startup_silence,
        max_seconds=max_seconds,
    )
    return transcribe(stt, wav)


def confirm(speaker: Speaker, stt, question: str) -> bool:
    speaker.say(question + " Say yes to confirm.")
    answer = listen_once(stt, startup_silence=6.0, max_seconds=6.0).lower()
    return answer.strip(" .!?") in {"yes", "yeah", "yep", "do it", "confirm", "please do"}


def handle(speaker: Speaker, brain: Brain, stt, text: str) -> str | None:
    """Execute one request. Returns '__EXIT__' to stop, else None."""
    quick = fast_command(text)
    if quick == "__EXIT__":
        speaker.say("Going to sleep.")
        return "__EXIT__"
    if quick is not None:
        speaker.say(quick)
        return None

    if DESTRUCTIVE.search(text):
        if not confirm(speaker, stt, "That could be destructive."):
            speaker.say("Okay, I won't do it.")
            return None

    print("[thinking] ...", flush=True)
    try:
        answer = brain.ask(text)
    except Exception as exc:
        speaker.say(f"Sorry, something went wrong: {exc}")
        return None
    speaker.say(answer)
    return None


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def run(args) -> int:
    speaker = Speaker(not args.no_tts)

    if args.say:
        quick = fast_command(args.say)
        if quick == "__EXIT__":
            return 0
        if quick is not None:
            speaker.say(quick)
            return 0
        brain = Brain(args.model)
        speaker.say(brain.ask(args.say))
        return 0

    stt = make_transcriber(args.stt_model)
    brain = Brain(args.model)
    wake = args.wake.lower().strip()
    wake_aliases = WAKE_ALIASES if wake == WAKE_DEFAULT else (wake,)
    follow_until = 0.0

    print(f"Listening for '{wake}'... (Ctrl+C to stop)", flush=True)
    while True:
        try:
            in_follow_up = time.time() < follow_until
            heard = listen_once(stt, startup_silence=6.0 if in_follow_up else 30.0)
            if not heard:
                continue

            low = heard.lower()
            matched_wake = next((w for w in wake_aliases if w in low), None)
            if matched_wake:
                command = low.split(matched_wake, 1)[1].strip(" ,.:;!-")
                if not command:
                    speaker.say("Yes?")
                    command = listen_once(stt, startup_silence=6.0, max_seconds=10.0)
                    command = command.strip(" ,.:;!-")
                if not command:
                    continue
            elif in_follow_up:
                command = heard.strip(" ,.:;!-")
            else:
                print(f"[heard, no wake word] {heard}", flush=True)
                continue

            print(f"You: {command}", flush=True)
            if handle(speaker, brain, stt, command) == "__EXIT__":
                return 0
            follow_until = time.time() + FOLLOW_UP_SECONDS
            print(f"Listening (follow-up for {int(FOLLOW_UP_SECONDS)}s)...", flush=True)
        except KeyboardInterrupt:
            print("\nStopping.", flush=True)
            return 0
        except Exception as exc:
            print(f"[error] {exc}", flush=True)


def _start_logging() -> None:
    """Mirror everything we print into .jarvis-voice.log (next to this file)."""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    try:
        handle = open(
            Path(__file__).with_name(".jarvis-voice.log"),
            "a",
            encoding="utf-8",
            errors="replace",
            buffering=1,
        )
    except Exception:
        return

    class _Tee:
        def __init__(self, stream, file):
            self._stream = stream
            self._file = file

        def write(self, data):
            for target in (self._stream, self._file):
                try:
                    if target is not None:
                        target.write(data)
                        target.flush()
                except Exception:
                    pass
            return len(data)

        def flush(self):
            for target in (self._stream, self._file):
                try:
                    if target is not None:
                        target.flush()
                except Exception:
                    pass

        def isatty(self):
            try:
                return self._stream.isatty()
            except Exception:
                return False

        def fileno(self):
            return self._stream.fileno()

        @property
        def encoding(self):
            return getattr(self._stream, "encoding", "utf-8")

    sys.stdout = _Tee(sys.stdout, handle)
    if sys.stderr is not None:
        sys.stderr = _Tee(sys.stderr, handle)


def main(argv=None) -> int:
    _start_logging()
    p = argparse.ArgumentParser(description="Hands-free Jarvis voice assistant")
    p.add_argument("--wake", default=WAKE_DEFAULT, help="wake word/phrase")
    p.add_argument("--model", default=DEFAULT_MODEL, help="model name")
    p.add_argument("--stt-model", default="base", help="whisper size: tiny/base/small")
    p.add_argument("--no-tts", action="store_true", help="disable spoken replies")
    p.add_argument("--say", default="", help="text mode: run one prompt and speak it")
    return run(p.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
