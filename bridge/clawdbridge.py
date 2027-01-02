#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "bleak", "zeroconf",
#     "pystray; sys_platform != 'linux'", "pillow; sys_platform != 'linux'",
#     "dbus-fast; sys_platform == 'linux'",
# ]
# ///
"""Clawdmeter bridge: Claude Code usage, activity and alerts for the Clawdmeter phone app.

One process, two links (the phone picks one in its settings):
  Wi-Fi      HTTP on :8787 (GET /state, POST /dismiss), announced over mDNS as _clawdmeter._tcp
  Bluetooth  connects to the phone's GATT service and writes the same JSON
Payload fields follow upstream Clawdmeter docs/protocol.md, plus `dev` (this computer),
`id` (this install), `pj` (projects being worked on), `wk` (sessions working), `dt` (when a turn
last finished), `ai` (alert id) and `stale`.

Usage: GET https://api.anthropic.com/api/oauth/usage with Claude Code's own token, read and never
refreshed (an expired token is renewed by `claude -p /usage`, like upstream).
Activity and alerts: files the `hook` command writes in the state dir (upstream's format).

    clawdbridge.py serve [--port 8787] [--no-ble] [--no-tray]
    clawdbridge.py hook alert|clear|event [event]    Claude Code hook (JSON on stdin)
    clawdbridge.py install                           hooks + start at login, for this user
    clawdbridge.py uninstall                         undo that, and delete the bridge and its logs
    clawdbridge.py selftest
Optional: bleak (Bluetooth), zeroconf (auto-discovery), and for the tray icon pystray + pillow (Windows,
macOS) or dbus-fast (Linux). Without them, those parts are off.
"""

import functools
import json
import operator
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import zlib
from collections import deque
from pathlib import Path

WINDOWS, MAC = os.name == "nt", sys.platform == "darwin"
HOME = Path.home()
ENV_FILE = Path(__file__).with_name(
    "clawdbridge-env.json"
)  # written by `install`: the service gets the same dirs
try:
    for _k, _v in json.loads(ENV_FILE.read_text(encoding="utf-8")).items():
        os.environ.setdefault(_k, _v)
except (OSError, ValueError, AttributeError):
    pass
STATE_DIR = Path(
    os.environ.get("CLAWDMETER_STATE")
    or (
        Path(os.environ.get("LOCALAPPDATA", HOME)) / "Clawdmeter"
        if WINDOWS
        else HOME / ".config/clawdmeter"
    )
).expanduser()
CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude").expanduser()
ASSETS = (
    Path(__file__).resolve().parent.parent / "android/app/src/main/assets"
)  # UI preview (repo only)
HOST = os.environ.get("CLAWDBRIDGE_NAME") or socket.gethostname().split(".")[0]
PORT = 8787
# Keep this on one line: release CI replaces it with the git tag, so it matches the APK's versionName
VERSION = "dev"
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
ALERT_TEXT = {
    "question": "Question for you",
    "idle": "Waiting for you!",
    "elicitation": "MCP request!",
}
ALERT_TTL, ATTENTION_MAX_AGE = 120, 60
MIN_POLL_GAP = 120  # never ask the rate-limited endpoint twice within 2 min
CWD_RE = re.compile(rb'"cwd":"((?:[^"\\]|\\.)*)"')
SVC = "4c41555a-4465-7669-6365-000000000001"  # the phone app's GATT service (upstream's UUIDs)
MARKER = (
    0xFFFF,
    b"clwd",
)  # in the phone's advertisement; BlueZ may report a paired phone's stale service list
RX, TX, REQ = (SVC[:-1] + c for c in "234")

lock = threading.Lock()


def log(*a):
    line = time.strftime("%H:%M:%S ") + " ".join(map(str, a))
    if sys.stderr:
        print(line, file=sys.stderr, flush=True)
    else:  # pythonw (Windows autostart) has no stderr
        with open(STATE_DIR / "bridge.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")


# ---- usage ----------------------------------------------------------------------------


def keychain_secret():
    """macOS: Claude Code keeps its sign-in in the login Keychain (upstream oauth.rs)."""
    import hashlib
    import unicodedata

    svc = "Claude Code-credentials"
    if CLAUDE_DIR != HOME / ".claude":
        svc += (
            "-"
            + hashlib.sha256(
                unicodedata.normalize("NFC", str(CLAUDE_DIR)).encode()
            ).hexdigest()[:8]
        )
    try:
        out = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-a",
                os.environ.get("USER", ""),
                "-w",
                "-s",
                svc,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if (
        out and len(out) % 2 == 0 and re.fullmatch(r"[0-9a-fA-F]+", out)
    ):  # `security -w` hex-dumps some secrets
        try:
            return bytes.fromhex(out).decode()
        except ValueError:
            pass
    return out or None


def read_token():
    raw = (keychain_secret() if MAC else None) or (
        CLAUDE_DIR / ".credentials.json"
    ).read_text(encoding="utf-8")
    o = json.loads(raw)
    o = o.get("claudeAiOauth", o)
    return o.get("accessToken"), o.get("expiresAt")


def find_claude():
    """Services start with a bare PATH; look where Claude Code's installers put it too."""
    extra = [
        HOME / ".local/bin",
        HOME / ".claude/local",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
        Path(os.environ.get("APPDATA", HOME)) / "npm",
    ]
    return shutil.which(
        "claude",
        path=os.pathsep.join([os.environ.get("PATH", "")] + [str(p) for p in extra]),
    )


RENEW_RETRY = (
    6 * 3600
)  # a renewal that left the token unchanged: don't run claude again for that token this long
_renew_failed = {}  # access token -> time.monotonic() of the renewal that didn't change it


def renew_token(old):
    """Claude Code owns refresh; any CLI call that needs the token renews it. True if the token changed."""
    if time.monotonic() - _renew_failed.get(old, -1e9) < RENEW_RETRY:
        return False  # signed out: rerunning claude every poll only flashes windows and earns 429s
    claude = find_claude()
    if not claude:
        log("token expired and the claude CLI wasn't found to renew it")
        return False
    log("token expired or refused; running `claude -p /usage` to renew it")
    # pythonw has no console, so Windows would give claude.exe its own (flashing) window
    kw = {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}
    try:
        subprocess.run(
            [claude, "-p", "/usage", "--output-format", "json"],
            check=False,
            cwd=HOME,
            capture_output=True,
            timeout=120,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "CLAWDBRIDGE_NOHOOK": "1"},
            **kw,
        )
    except (OSError, subprocess.SubprocessError) as e:
        log("renew failed:", e)
    if read_token()[0] != old:
        return True
    _renew_failed[old] = time.monotonic()
    log(
        f"the token didn't change: sign in again (run `claude`, then /login); next try in {RENEW_RETRY // 3600} h"
    )
    return False


def http_usage(token):
    import urllib.request

    req = urllib.request.Request(
        USAGE_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "clawdmeter-bridge/1.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def fetch_usage():
    import urllib.error

    token, exp = read_token()
    if exp and exp / 1000 <= time.time() + 60:
        if not renew_token(token):
            raise RuntimeError("Claude Code is signed out; run `claude`, then /login")
        token, _ = read_token()
    try:
        return http_usage(token)
    except urllib.error.HTTPError as e:
        if e.code != 401 or not renew_token(token):
            raise
    return http_usage(read_token()[0])


def ts(s):
    from datetime import datetime

    return datetime.fromisoformat(s).timestamp() if s else None


def parse_usage(v, now):
    """Endpoint JSON -> {pct, reset epoch} per window, like upstream oauth.rs."""

    def window(k):
        w = v.get(k)
        if not isinstance(w, dict) or w.get("utilization") is None:
            return None
        return max(0, round(w["utilization"])), ts(w.get("resets_at"))

    session, week = window("five_hour"), window("seven_day")
    if session and not (session[1] and session[1] > now):
        session = (0, None)  # window not started
    if session is None and week is None:
        raise ValueError("no usage windows in response")
    # ponytail: spend-capped (`ent`) accounts not mapped; add tp/pd/rd from `limits` if needed.
    return {
        "acct": "pro" if v.get("five_hour") is not None else "week",
        "session": session or (0, None),
        "week": week or (0, None),
    }


def minutes_until(epoch, now):
    return -1 if epoch is None else max(0, round((epoch - now) / 60))


# ---- hooks: events.log + attention files (upstream's format) ----------------------------


def clean(s):
    return re.sub(r"[^A-Za-z0-9_.-]", "", "" if s is None else str(s))


def run_hook(args, text, now=None):
    """`hook alert|clear|event [event]`: record what Claude Code is doing. Never the prompt or tool call."""
    v = json.loads(text or "null")
    if not isinstance(v, dict):
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    mode, sid = (args or [""])[0], clean(v.get("session_id"))
    if mode == "event" or "event" in args[1:]:
        tp = Path(str(v.get("transcript_path") or ""))
        acct = next((str(a.parent) for a in tp.parents if a.name == "projects"), "")
        line = f"{int(now or time.time())} {clean(v.get('hook_event_name')) or 'unknown'} {sid or '-'}"
        f = STATE_DIR / "events.log"
        if f.exists() and f.stat().st_size > 262144:
            os.replace(f, STATE_DIR / "events.log.1")
        with open(
            f, "a", encoding="utf-8"
        ) as fh:  # one write: concurrent hooks append whole lines
            fh.write(line + (f" {acct}" if acct else "") + "\n")
    if mode == "alert":
        nt = v.get("notification_type")
        kind = (
            "question"
            if v.get("hook_event_name") == "PreToolUse"
            else {
                None: "permission",
                "permission_prompt": "permission",
                "idle_prompt": "idle",
                "elicitation_dialog": "elicitation",
            }.get(nt, "other")
        )
        questions = (
            (v.get("tool_input") or {}).get("questions")
            if isinstance(v.get("tool_input"), dict)
            else None
        )
        msg = v.get("message") or (
            questions[0].get("question")
            if questions and isinstance(questions[0], dict)
            else ""
        )
        tmp = STATE_DIR / f"attention.{os.getpid()}"
        tmp.write_text(
            json.dumps(
                {"k": kind, "m": msg or "", "s": v.get("session_id")},
                separators=(",", ":"),
            )
            + "\n"
        )
        os.replace(tmp, STATE_DIR / "attention")
    elif mode == "clear" and sid and ".." not in sid:
        (STATE_DIR / f"clear-{sid}").touch()


def hook(args):
    if os.environ.get("CLAWDBRIDGE_NOHOOK"):  # the bridge's own `claude -p /usage`
        return
    try:  # hook output can reach the model: print nothing, always exit 0
        run_hook(args, sys.stdin.buffer.read().decode("utf-8", "replace"))
    except Exception:
        pass


class Activity:
    """events.log lines `<ts> <HookEvent> <session> [<config dir>]` -> a, n, e, es."""

    def __init__(self):
        self.tools, self.sessions, self.accounts = deque(), {}, {}
        self.last_kind = {}  # sid -> (latest hook event, ts): is Claude working there?
        self.last_event = self.last_prompt = self.last_stop = None
        self.latest, self.seq = None, 0

    def ingest(self, line, live=True):
        parts = line.split(None, 3)  # ts, event, session, config dir (may hold spaces)
        if len(parts) < 2:
            return None
        try:
            t = int(float(parts[0]))
        except ValueError:
            return None
        kind, sid = parts[1], parts[2] if len(parts) > 2 and parts[2] != "-" else ""
        gap = None if self.last_event is None else t - self.last_event
        if (
            kind != "SessionStart"
        ):  # opening Claude isn't activity: the first prompt after a break is still "back"
            self.last_event = t if self.last_event is None else max(self.last_event, t)
        if sid:
            self.sessions[sid] = max(self.sessions.get(sid, t), t)
            if len(parts) > 3:
                self.accounts[sid] = parts[3].strip()
            self.last_kind[sid] = (kind, t)
        code = None
        if kind == "PostToolUse":
            self.tools.append(t)
        elif kind == "UserPromptSubmit":
            self.last_prompt = t
            code = "b" if gap is not None and gap >= 600 else "p"
        elif kind == "Stop":
            self.last_stop = t
            code = "s"
        if live and code:
            self.latest, self.seq = code, self.seq + 1
        return code

    def prune(self, now, keep=86400):
        """Forget sessions quiet for a day (a long-running bridge would otherwise grow forever)."""
        for sid in [s for s, t in self.sessions.items() if now - t > keep]:
            for d in (self.sessions, self.accounts, self.last_kind):
                d.pop(sid, None)

    def level(self, now):
        while self.tools and now - self.tools[0] >= 60:
            self.tools.popleft()
        n = len(self.tools)
        return 0 if n == 0 else 1 if n <= 3 else 2 if n <= 9 else 3

    def live(self, sid, now):
        """An event in the last 5 min, and Claude Code hasn't exited (SessionEnd)."""
        return now - self.sessions[sid] < 300 and self.last_kind[sid][0] != "SessionEnd"

    def active_sessions(self, now):
        return sum(1 for sid in self.sessions if self.live(sid, now))

    def working_sessions(self, now):
        """Sessions whose latest event is a prompt or a tool run (not Stop, not a wait for the user).
        No Stop arrives when a turn is interrupted, so 15 quiet minutes also count as done."""
        return sum(
            1
            for k, t in self.last_kind.values()
            if k in ("UserPromptSubmit", "PostToolUse", "PostToolUseFailure")
            and now - t < 900
        )

    def working(self, now):
        open_prompt = self.last_prompt and (
            not self.last_stop or self.last_prompt > self.last_stop
        )
        return bool(open_prompt and self.last_event and now - self.last_event < 600)


class Tail:
    def __init__(self, path):
        self.path, self.off, self.ino = path, 0, None

    def read(self):
        try:
            st = self.path.stat()
        except OSError:
            return []
        if st.st_ino != self.ino or st.st_size < self.off:  # rolled over
            self.off, self.ino = 0, st.st_ino
        if st.st_size == self.off:
            return []
        with self.path.open("rb") as f:
            f.seek(self.off)
            data = f.read()
        end = data.rfind(b"\n") + 1  # keep a half-written line for next time
        self.off += end
        return data[:end].decode("utf-8", "replace").splitlines()


def project_of(sid, config_dir):
    """Basename of the dir a session was started in: the first `cwd` in its transcript."""
    try:
        for t in Path(config_dir or CLAUDE_DIR).glob(f"projects/*/{sid}.jsonl"):
            with t.open("rb") as f:
                found = CWD_RE.search(f.read(65536))
            if found:
                return Path(
                    json.loads(b'"' + found.group(1) + b'"').replace("\\", "/")
                ).name[:40]
    except (OSError, ValueError):  # unreadable, deleted mid-read, odd bytes
        pass
    return None


def take_alert(now):
    flag, taking = STATE_DIR / "attention", STATE_DIR / "attention.taking"
    try:
        os.replace(flag, taking)
    except OSError:
        return None
    try:
        mtime, raw = taking.stat().st_mtime, taking.read_text(encoding="utf-8")
    finally:
        taking.unlink(missing_ok=True)
    if now - mtime >= ATTENTION_MAX_AGE:
        return None
    try:
        v = json.loads(raw)
    except ValueError:
        v = {}
    k = v.get("k") or "permission"
    if k == "idle":  # like upstream's default alert_on: everything but idle
        return None
    return {
        "m": ALERT_TEXT.get(k, "Permission needed!"),
        "s": str(v.get("s") or ""),
        "at": mtime,
        "id": int(mtime * 1000),
    }


def take_clears():
    out = {}
    for p in STATE_DIR.glob("clear-*"):
        try:
            m = p.stat().st_mtime
            p.unlink()
            out[p.name[6:]] = m
        except OSError:
            pass
    return out


# ---- engine ---------------------------------------------------------------------------


class Engine:
    def __init__(self):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.act = Activity()
        self.tail = Tail(STATE_DIR / "events.log")
        for line in self.tail.read():  # history without replaying old events
            self.act.ingest(line, live=False)
        self.usage, self.good_at, self.err = (
            None,
            0.0,
            "",
        )  # good_at, *_poll: time.monotonic() (clock jumps)
        self.alert, self.last_poll, self.next_poll, self.misses = None, -1e9, 0.0, 0
        self.proj = {}  # sid -> (project name or None, checked at)
        self.http_seen = 0  # last Wi-Fi poll from a phone
        self.polling, self.pruned = False, 0
        idf = STATE_DIR / "bridge-id"  # tells apart computers with the same hostname
        try:
            self.id = idf.read_text().strip()
        except OSError:
            self.id = ""
        if not re.fullmatch(r"[0-9a-f]{12}", self.id):
            self.id = os.urandom(6).hex()
            idf.write_text(self.id)
        (STATE_DIR / "attention").unlink(missing_ok=True)
        take_clears()

    def tick(self):
        now, mono = time.time(), time.monotonic()
        with lock:
            for line in self.tail.read():
                code = self.act.ingest(line)
                if code in ("p", "b"):
                    self.next_poll = min(self.next_poll, mono)
                elif code == "s":
                    self.next_poll = min(self.next_poll, mono + 10)
            clears = (
                take_clears()
            )  # before the alert: a clear and a new prompt can land in one tick

            def cleared(al):
                return al is not None and clears.get(al["s"], 0) > al["at"]

            if cleared(self.alert):
                self.alert = None
            a = take_alert(now)
            if (
                a and not cleared(a) and not (self.alert and self.alert["s"] == a["s"])
            ):  # AskUserQuestion notifies twice
                self.alert = a
            if self.alert and now - self.alert["at"] >= ALERT_TTL:
                self.alert = None
            if now - self.pruned > 3600:
                self.pruned = now
                self.act.prune(now)
                self.proj = {
                    sid: v for sid, v in self.proj.items() if sid in self.act.sessions
                }
            due = (
                not self.polling
                and mono >= self.next_poll
                and mono - self.last_poll >= MIN_POLL_GAP
            )
            if due:
                self.polling, self.last_poll = True, mono
        if due:  # its own thread: a token renewal (`claude -p /usage`) can take minutes; alerts can't wait
            threading.Thread(target=self.poll, args=(now, mono), daemon=True).start()

    def poll(self, now, mono):
        import urllib.error

        try:
            u = parse_usage(fetch_usage(), now)
            with lock:
                self.usage, self.good_at, self.err, self.misses = u, mono, "", 0
                quiet = now - (self.act.last_event or 0)
                self.next_poll = mono + (
                    180 if self.act.working(now) else 300 if quiet < 600 else 900
                )
            log(f"usage: session {u['session'][0]}% week {u['week'][0]}% ({u['acct']})")
        except (
            Exception
        ) as e:  # network, 429, 5xx, bad token: keep last values, back off
            wait = 600 * min(3, self.misses + 1)
            if isinstance(e, urllib.error.HTTPError) and e.code == 429:
                wait = max(wait, retry_after(e.headers.get("retry-after")))
            with lock:
                self.misses += 1
                self.err, self.next_poll = f"{type(e).__name__}: {e}", mono + wait
            log(f"usage poll failed ({self.err}); retrying in {wait}s")
        finally:
            self.polling = False

    def projects(self, now):
        """Projects of the live sessions, newest first; else the latest one."""
        recent = sorted(self.act.sessions, key=self.act.sessions.get, reverse=True)
        live = [sid for sid in recent if self.act.live(sid, now)]
        names = []
        for sid in (live or recent)[:20]:
            if names and not live:
                break
            name, at = self.proj.get(sid, (None, 0))
            if (
                name is None and now - at > 30
            ):  # transcript may not exist yet: retry every 30 s
                name = project_of(sid, self.act.accounts.get(sid))
                self.proj[sid] = (name, now)
            if name and name not in names:
                names.append(name)
        return names[:3]

    def payload(self, now=None):
        now = now or time.time()
        with lock:
            p = {
                "a": self.act.level(now),
                "n": self.act.active_sessions(now),
                "c": 1,
                "pm": 1,
                "dev": HOST,
                "id": self.id,
                "pj": self.projects(now),
                "wk": self.act.working_sessions(now),
            }
            if self.act.last_stop:
                p["dt"] = self.act.last_stop
            if self.act.latest:
                p.update(e=self.act.latest, es=self.act.seq)
            if self.alert:
                p.update(m=self.alert["m"], b=1, ai=self.alert["id"])
            else:
                p["x"] = 1
            if not self.usage:
                p["ok"] = False
                if self.err:
                    p["err"] = self.err[:120]
                return p
            (s, sr), (w, wr) = self.usage["session"], self.usage["week"]
            if (
                sr and sr <= now
            ):  # the 5-hour window ended: 0 % until a poll says otherwise
                s, sr = 0, None
            if wr and wr <= now:
                w, wr = 0, None
            p.update(
                s=s,
                sr=minutes_until(sr, now),
                w=w,
                wr=minutes_until(wr, now),
                acct=self.usage["acct"],
                st="limited" if max(s, w) >= 100 else "allowed",
                ok=True,
            )
            if time.monotonic() - self.good_at > 20 * 60 or self.misses >= 3:
                p["stale"] = 1
            return p

    def dismiss(self):
        with lock:
            self.alert = None


def wait_state(engine, have="", wait=0):
    """The payload plus `lp`, its fingerprint. A phone that sends back the fingerprint it `have`s gets its answer when
    something changes, or after `wait` seconds: its Wi-Fi sleeps meanwhile, where asking every second keeps it up."""
    until = time.monotonic() + min(wait, 25)
    while True:
        p = engine.payload()
        p["lp"] = f"{zlib.crc32(json.dumps(p).encode()):08x}"
        if p["lp"] != have or time.monotonic() >= until:
            return p
        time.sleep(0.5)


# ---- links: Bluetooth (bleak) and network announcement (zeroconf) ------------------------


def ble_link(engine):
    """Find the phone app's GATT service, then write the payload on change (and every 30 s)."""
    try:
        import asyncio

        from bleak import BleakClient, BleakScanner
    except ImportError:
        return log("bleak not installed: Bluetooth link off")

    async def session(dev):
        gone, want = asyncio.Event(), asyncio.Event()

        def on_tx(_ch, data):  # the phone ended an alert
            if b'"dismiss":true' in bytes(data).replace(b" ", b""):
                engine.dismiss()

        async with BleakClient(
            dev, timeout=20, disconnected_callback=lambda _c: gone.set()
        ) as c:
            log(f"bluetooth: connected to {dev.name or dev.address}")
            await c.start_notify(TX, on_tx)
            await c.start_notify(REQ, lambda _ch, _d: want.set())
            last, at = b"", 0.0
            while not gone.is_set():
                body = ble_body(engine.payload())
                if body != last or want.is_set() or time.time() - at > 30:
                    want.clear()
                    await c.write_gatt_char(RX, body, response=True)
                    last, at = body, time.time()
                await asyncio.sleep(0.5)
        log("bluetooth: disconnected")

    async def main():
        waiting_since = 0.0  # a paired phone we're letting BlueZ link up
        while True:
            if time.time() - engine.http_seen < 60:  # the phone is on Wi-Fi: don't scan
                await asyncio.sleep(10)
                continue
            dev = None
            try:
                dev = await BleakScanner.find_device_by_filter(
                    lambda d, ad: is_phone(ad), timeout=6
                )
                props = (
                    dev.details.get("props", {})
                    if dev and isinstance(dev.details, dict)
                    else {}
                )
                if dev and props.get("Paired") and not props.get("Connected"):
                    # A phone paired with this computer (e.g. for upstream's app) advertises from a private
                    # address: BlueZ links it up by itself, and a Connect of ours would hold the controller
                    # and starve that. Give BlueZ a minute, then try ourselves.
                    if not waiting_since:
                        waiting_since = time.time()
                        log(
                            "bluetooth: this phone is paired with this computer. The bridge doesn't need that, and"
                            " paired Android phones often can't be reached from Linux: if it doesn't connect, forget"
                            " the pairing on both the phone and this computer."
                        )
                    if time.time() - waiting_since < 60:
                        await asyncio.sleep(5)
                        continue
                if dev:
                    waiting_since = 0.0
                    await session(dev)  # bleak reuses a link BlueZ already has
            except Exception as e:  # adapter off, link lost, permission denied...
                log("bluetooth:", type(e).__name__, e)
            await asyncio.sleep(3 if dev else 20)

    asyncio.run(main())


def ble_body(p):
    """The payload as one GATT write: UTF-8 (not 6-byte \\u escapes) and within the 512-byte attribute limit."""
    p = {k: v for k, v in p.items() if k != "err"}
    while True:
        body = json.dumps(p, separators=(",", ":"), ensure_ascii=False).encode()
        if len(body) <= 500 or not p.get("pj"):
            return body
        p["pj"] = p["pj"][:-1]


def retry_after(v):
    try:
        return max(0, int(float(v or 0)))
    except ValueError:  # an HTTP date: fall back to our own backoff
        return 0


def is_phone(ad):
    """The Clawdmeter app's advertisement: its service, or its marker (which survives BlueZ's cache)."""
    return (
        SVC in (u.lower() for u in ad.service_uuids)
        or bytes(ad.manufacturer_data.get(MARKER[0], b""))[:4] == MARKER[1]
    )


def default_ip():
    """This computer's address on its default route (no packet is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return None


def lan_ips():
    """IPv4 addresses, the default route's first: Android 13 uses only the first (not a VPN's or Docker's)."""
    import ifaddr

    ips = sorted(
        {
            a.ip
            for ad in ifaddr.get_adapters()
            for a in ad.ips
            if isinstance(a.ip, str) and not a.ip.startswith(("127.", "169.254."))
        }
    )
    d = default_ip()
    return ([d] if d in ips else []) + [ip for ip in ips if ip != d]


def advertise(port, bridge_id):
    """Announce `_clawdmeter._tcp` so the phone finds this computer by itself."""
    try:
        from zeroconf import IPVersion, ServiceInfo, Zeroconf
    except ImportError:
        return log(
            "zeroconf not installed: the phone can't find this computer by itself (enter its address)"
        )
    zc, ips = None, None
    while (
        True
    ):  # at login the network may not be up yet; later DHCP, VPNs and docking change it
        now_ips = lan_ips()
        if zc is None or set(now_ips) != set(
            ips
        ):  # the order (default route first) may flap between NICs
            if zc:  # start over: zeroconf only listens on the interfaces it was created with
                try:
                    zc.close()
                except Exception:
                    pass
            try:
                info = ServiceInfo(
                    "_clawdmeter._tcp.local.",
                    f"Clawdmeter on {HOST}._clawdmeter._tcp.local.",
                    port=port,
                    parsed_addresses=now_ips,
                    properties={"dev": HOST},
                    server=f"clawdbridge-{bridge_id}.local.",
                )  # unique, and not the host's own name
                zc = Zeroconf(ip_version=IPVersion.V4Only)
                zc.register_service(
                    info, allow_name_change=True
                )  # two computers with one hostname: "(2)"
                ips = now_ips
                log(
                    f"announced as '{info.name.split('._')[0]}' on :{port} ({', '.join(ips)})"
                )
            except Exception as e:
                zc = None
                log("mDNS announce failed, retrying in 30 s:", type(e).__name__, e)
                time.sleep(30)
                continue
        time.sleep(60)


# ---- updates: a newer GitHub release is offered with its notes; only a yes installs it ------

RELEASE_FEED = (
    os.environ.get("CLAWDBRIDGE_UPDATE_FEED")  # for trying an update without a release
    or "https://api.github.com/repos/protik09/clawdmeter-android/releases/latest"
)
INSTALLER = "clawdbridge-install-" + (
    "windows.cmd" if WINDOWS else "macos.command" if MAC else "linux.sh"
)
SEMVER = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(-)?")
HOUR, DAY = 3600, 86400


def is_newer(latest, current):
    """Is release `latest` newer than `current`? Never for a dev build; 1.2.3 is newer than 1.2.3-rc.1."""
    a, b = SEMVER.match(latest), SEMVER.match(current)
    if not a or not b:
        return False
    return [*map(int, a.groups()[:3]), not a[4]] > [*map(int, b.groups()[:3]), not b[4]]


def plain_notes(md, limit=1500):
    """Release notes (Markdown) as plain text that fits a dialog."""
    out = []
    for line in (md or "").splitlines():
        s = re.sub(r"\*\*|`", "", line).strip()
        if not s or s.lower().startswith("full changelog"):
            continue
        s = re.sub(r"^[-*] ", "- ", re.sub(r"^#+ *", "", s))
        if sum(len(x) + 1 for x in out) + len(s) > limit:
            out.append("...")
            break
        out.append(s)
    return "\n".join(out) or "This release has no notes."


def http_get(url):
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": "clawdmeter-bridge"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


class Updater:
    """Checks at start and daily, and says so in a system notification. Installs only on a yes. An answer is "yes",
    "skip" (never mention this version again) or None (not now: remind me tomorrow)."""

    def __init__(self):
        self.release = None  # a newer one: {version, notes, page, url, digest}
        # Set by the tray. They raise if this system can't show notifications; then we show a window of our own.
        self.notify = None  # notify(rel) -> answer. None without a click: that opens offer() by itself
        self.say = None  # say(text)
        self.ask = self.dialog  # ask(rel) -> answer, for someone who is at the menu
        self.asking, self.installing = threading.Lock(), threading.Lock()
        self.skip_file = STATE_DIR / "update-skipped"  # holds the version to skip
        self.quiet_file = STATE_DIR / "update-quiet"  # there: no notifications
        self.dev = not SEMVER.match(VERSION)

    def start(self):
        if not self.dev:  # a dev build only checks when asked to
            threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        check_at = self.ask_at = 0
        while True:
            time.sleep(10)  # first, let the network and the tray come up
            now = time.time()
            if now >= check_at:
                try:
                    self.check()
                    check_at = now + DAY
                except Exception as e:
                    check_at = now + HOUR
                    log("update check failed:", type(e).__name__, e)
            if now >= self.ask_at and self.wanted():
                self.ask_at = now + DAY  # no answer: remind tomorrow
                self.start_thread(self.announce)  # an answer can take days

    def wanted(self):
        """There is something to notify about, a way to do it, and the user hasn't said no."""
        return bool(
            self.release and self.notify and not self.skipped() and not self.quiet()
        )

    def start_thread(self, f):
        threading.Thread(target=f, daemon=True).start()

    def check(self):
        """The newer release, or None. For a dev build, which can't be compared: the latest one."""
        r = json.loads(http_get(RELEASE_FEED))
        version = r["tag_name"].removeprefix("v")
        if not self.dev and not is_newer(version, VERSION):
            self.release = None
            return None
        asset = next(a for a in r["assets"] if a["name"] == INSTALLER)
        rel = {
            "version": version,
            "notes": plain_notes(r.get("body")),
            "page": r["html_url"],
            "url": asset["browser_download_url"],
            "digest": asset.get("digest") or "",
        }
        if not self.dev:
            if not self.release or self.release["version"] != version:
                log(f"version {version} is available: {rel['page']}")
            self.release = rel
        return rel

    # ---- the user's choices, kept in files ----

    def skipped(self):
        try:
            return self.skip_file.read_text().strip() == self.release["version"]
        except (OSError, TypeError):  # no file, no release
            return False

    def skip(self, rel, on=True):
        if on:
            self.skip_file.write_text(rel["version"])
        else:
            self.skip_file.unlink(missing_ok=True)

    def toggle_skip(self):
        if self.release:
            self.skip(self.release, not self.skipped())

    def quiet(self):
        return self.quiet_file.exists()

    def toggle_quiet(self):
        if self.quiet():
            self.quiet_file.unlink(missing_ok=True)
        else:
            self.quiet_file.touch()

    def menu_state(self):
        """What the tray's menu shows: (newer version or None, it is skipped, notifications are off)."""
        rel = self.release
        return rel and rel["version"], self.skipped(), self.quiet()

    # ---- telling and asking ----

    def question(self, rel):
        if self.dev:
            return (
                f"This is a development build, which doesn't update itself. The latest release is {rel['version']};"
                f" it may be older than this build.\n\n{rel['notes']}\n\nReplace this build with it?"
            )
        return (
            f"Version {rel['version']} is available. This computer has {VERSION}.\n\n"
            f"{rel['notes']}\n\nUpdate the bridge now?"
        )

    def dialog(self, rel):
        """Our own window. One at a time."""
        if not self.asking.acquire(blocking=False):
            return None
        try:
            return ask_dialog(
                self.question(rel), "Update", None if self.dev else "Skip this version"
            )
        finally:
            self.asking.release()

    def put(self, ask, rel):
        """Ask, and do what the answer says."""
        try:
            try:
                answer = ask(rel)
            except Exception as e:
                if ask == self.dialog:
                    raise
                log("no system notification:", type(e).__name__, e)
                answer = self.dialog(rel)
        except Exception as e:  # no display either
            self.ask_at = time.time() + HOUR
            log("couldn't ask about the update:", type(e).__name__, e)
            return
        if answer == "skip":
            self.skip(rel)
        elif answer == "yes" and self.installing.acquire(blocking=False):
            try:
                self.install(rel)
            except Exception as e:
                log("update failed:", type(e).__name__, e)
                self.tell(
                    f"The update to {rel['version']} failed. You can install it yourself from {rel['page']}\n\n{e}"
                )
            finally:
                self.installing.release()

    def announce(self):
        """By itself: a notification."""
        if self.wanted():
            self.put(self.notify, self.release)

    def offer(self):
        """From the menu, or a click on the notification."""
        if self.release:
            self.put(self.ask, self.release)

    def look(self):
        """From the menu: check now, and always say what came of it."""
        try:
            rel = self.check()
        except Exception as e:
            log("update check failed:", type(e).__name__, e)
            self.tell(f"Couldn't check for updates: {e}")
            return
        if rel:
            self.put(self.ask, rel)
        else:
            self.tell(f"No update: {VERSION} is the latest version.")

    def tell(self, text):
        try:
            (self.say or (lambda t: ask_dialog(t, None)))(text)
        except Exception as e:
            log("no system notification:", type(e).__name__, e)
            try:
                ask_dialog(text, None)
            except Exception:  # no display either; whatever it's about is in the log
                pass

    def install(self, rel):
        """Run the release's own installer. It replaces this process with the new version."""
        import hashlib

        log(f"updating to {rel['version']}")
        data = http_get(rel["url"])
        if rel["digest"].startswith("sha256:"):
            if hashlib.sha256(data).hexdigest() != rel["digest"][7:]:
                raise ValueError("the download is damaged")
        folder = STATE_DIR / "update"
        folder.mkdir(parents=True, exist_ok=True)
        file = folder / INSTALLER
        file.write_bytes(data)
        env = {k: v for k, v in os.environ.items() if k != "__PYVENV_LAUNCHER__"}
        if WINDOWS:  # in its own window, which shows the progress and the result
            shell = os.environ.get("COMSPEC", "cmd.exe")
            subprocess.Popen(
                [shell, "/c", str(file)],
                env=env,
                cwd=HOME,
                creationflags=subprocess.CREATE_NEW_CONSOLE,
            ).wait()
            return
        extra = {"CLAWDBRIDGE_AS_ROOT": "1"} if os.getuid() == 0 else {}
        here = Path(__file__).resolve().parent
        if not MAC and here.name == "clawdbridge":  # install over this copy
            extra["XDG_DATA_HOME"] = str(here.parent)
        cmd = ["sh", str(file)]
        if os.environ.get("INVOCATION_ID") and shutil.which("systemd-run"):
            # a unit of its own: systemd kills this one, with its children, when the installer restarts it
            keep = ("PATH", "CLAUDE_CONFIG_DIR", "CLAWDMETER_STATE", "CLAWDBRIDGE_NAME")
            extra.update({k: env[k] for k in keep if env.get(k)})
            cmd = [
                *("systemd-run", "--user", "--collect", "--quiet", "--wait", "--pipe"),
                *(f"--setenv={k}={v}" for k, v in extra.items()),
                *cmd,
            ]
        out = folder / "update.log"
        with open(out, "wb") as f:
            code = subprocess.run(
                cmd,
                check=False,
                env={**env, **extra},
                cwd=HOME,
                stdin=subprocess.DEVNULL,
                stdout=f,
                stderr=f,
                start_new_session=True,
            ).returncode
        if code:
            raise RuntimeError(f"the installer stopped (see {out})")


def ask_dialog(text, yes, skip=None):
    """A window of our own: "yes", "skip" or None. No default button, or the safe one: it can pop up while you type."""
    title = "Clawdmeter bridge"
    if WINDOWS:
        import ctypes

        # a message box has fixed buttons: MB_YESNOCANCEL | MB_DEFBUTTON3, MB_YESNO | MB_DEFBUTTON2, or MB_OK;
        # with MB_ICONINFORMATION | MB_TOPMOST
        kind = (0x3 | 0x200 if skip else 0x4 | 0x100 if yes else 0) | 0x40 | 0x40000
        if skip:
            text += f"\n\nYes: {yes.lower()}\nNo: {skip.lower()}\nCancel: not now"
        pressed = ctypes.windll.user32.MessageBoxW(None, text, title, kind)
        return {6: "yes", 7: "skip" if skip else None}.get(pressed)  # IDYES, IDNO
    if not MAC:
        return ask_window(text, yes, skip)
    labels = ", ".join(f'"{b}"' for b in (skip, "Not now", yes) if b)
    buttons = (
        f'buttons {{{labels}}} cancel button "Not now"' if yes else 'buttons {"OK"}'
    )
    r = subprocess.run(
        [
            *("osascript", "-e", "on run argv", "-e", "activate", "-e"),
            f"display dialog (item 1 of argv) with title (item 2 of argv) {buttons}",
            *("-e", "end run", text, title),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if r.returncode and "-128" not in r.stderr:  # -128: the cancel button
        raise RuntimeError(r.stderr.strip())
    pressed = r.stdout.strip().removeprefix("button returned:")
    return {yes: "yes", skip: "skip"}.get(pressed) if yes else None


def ask_window(text, yes, skip):
    """Linux has no dialog that is always there: draw one with Tk, in a process of its own."""
    env = dict(os.environ)
    if not env.get("DISPLAY") and shutil.which("systemctl"):
        # a user service started before the desktop did: systemd has been told the display since
        r = subprocess.run(
            ["systemctl", "--user", "show-environment"],
            check=False,
            capture_output=True,
            text=True,
        )
        for line in r.stdout.splitlines():
            k, _, v = line.partition("=")
            if k in ("DISPLAY", "XAUTHORITY"):
                env[k] = v
    if not env.get("DISPLAY"):
        raise RuntimeError("no display")
    r = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "window"],
        input=json.dumps([text, yes, skip]),
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    if r.returncode:
        raise RuntimeError((r.stderr.strip().splitlines() or ["no window"])[-1])
    return r.stdout.strip() or None


def window(text, yes, skip):
    """The process behind ask_window(): prints the answer."""
    import tkinter as tk

    root = tk.Tk()
    root.title("Clawdmeter bridge")
    root.attributes("-topmost", True)
    tk.Label(root, text=text, justify="left", wraplength=480, padx=16, pady=16).pack()
    row = tk.Frame(root, padx=16, pady=12)
    row.pack(anchor="e")

    def press(answer):
        print(answer)
        root.destroy()

    for label, answer in (
        (skip, "skip"),
        ("Not now" if yes else "OK", ""),
        (yes, "yes"),
    ):
        if label:
            tk.Button(row, text=label, command=lambda a=answer: press(a)).pack(
                side="left", padx=4
            )
    root.mainloop()


# ---- tray icon: shown while the bridge runs, with Restart and Exit -------------------------

CLAWD = """
............
............
..########..
..#@####@#..
############
############
..########..
..########..
..#.#..#.#..
..#.#..#.#..
............
............
""".split()
ORANGE, GREY = (217, 119, 87), (140, 140, 140)
TRAY_REFRESH = 5  # seconds
before_exit = []  # Windows leaves a dead icon in the tray unless it's taken out first


def clawd_rgba(ok, scale):
    """Clawd as (side, RGBA bytes): orange, or grey while there is no current usage."""
    px = {
        ".": bytes(4),
        "#": bytes((ORANGE if ok else GREY) + (255,)),
        "@": bytes((0, 0, 0, 255)),
    }
    rows = (b"".join(px[c] * scale for c in row) * scale for row in CLAWD)
    return len(CLAWD) * scale, b"".join(rows)


def tray_status(p):
    """A /state payload -> (usage is current, one line about it)."""
    if not p["ok"]:
        err = p.get("err")
        return not err, f"No usage yet: {err}" if err else "Checking usage..."
    line = f"Session {p['s']}%, week {p['w']}%"
    return (False, line + " (out of date)") if p.get("stale") else (True, line)


def leave(restart=False):
    """End this process; with `restart`, a new one takes its place."""
    if restart and WINDOWS:
        spawn([sys.executable, *sys.orig_argv[1:]])
    for f in before_exit:
        try:
            f()
        except Exception:
            pass
    if restart and not WINDOWS:  # same pid, so systemd and launchd keep track of it
        os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])
    # a clean exit: systemd and launchd leave it stopped until the next login
    os._exit(0)


def leave_soon(restart=False):
    """leave(), once the request that asked for it has been answered."""
    threading.Timer(0.2, leave, [restart]).start()


def tray_pystray(engine, title, updater):
    """Windows' notification area and the macOS menu bar. Blocks; needs the main thread."""
    import ctypes

    import pystray
    from PIL import Image

    def ui(f, *a):
        f(*a)

    if MAC:
        import AppKit
        from PyObjCTools.AppHelper import callAfter as ui  # AppKit: main thread only

        # an accessory: no Dock icon
        AppKit.NSApplication.sharedApplication().setActivationPolicy_(1)

    def image(ok):
        side, data = clawd_rgba(ok, 8)
        return Image.frombytes("RGBA", (side, side), data)

    shown = [True, updater.menu_state()]

    def newer():
        return updater.menu_state()[0]

    def show(ok, text):
        if updater.menu_state() != shown[1]:
            shown[1] = updater.menu_state()
            icon.update_menu()
        if ok != shown[0]:
            icon.icon = image(ok)
            shown[0] = ok
        icon.title = f"{title}\n{text}"[:120]  # Windows' limit is 127
        icon.visible = True

    def refresh(_icon):
        while True:
            try:
                ui(show, *tray_status(engine.payload()))
            except Exception:  # no taskbar yet (signing in), or Explorer is restarting
                pass
            time.sleep(TRAY_REFRESH)

    menu = pystray.Menu(
        pystray.MenuItem(title, None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            lambda _i: f"Update to {newer()}...",
            lambda: updater.start_thread(updater.offer),
            visible=lambda _i: bool(newer()),
        ),
        pystray.MenuItem(
            lambda _i: f"Skip {newer()}",
            lambda: updater.toggle_skip(),
            checked=lambda _i: updater.skipped(),
            visible=lambda _i: bool(newer()),
        ),
        pystray.MenuItem(
            "Check for updates", lambda: updater.start_thread(updater.look)
        ),
        pystray.MenuItem(
            "Update notifications",
            lambda: updater.toggle_quiet(),
            checked=lambda _i: not updater.quiet(),
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Restart", lambda: leave(restart=True)),
        pystray.MenuItem("Exit", lambda: leave()),
    )

    class Icon(pystray.Icon):
        asks = False  # the notification on screen is about an update

        def _on_notify(self, wparam, lparam):  # Windows only
            if lparam == 0x405 and self.asks:  # NIN_BALLOONUSERCLICK
                updater.start_thread(updater.offer)
            return super()._on_notify(wparam, lparam)

    icon = Icon("clawdbridge", image(True), title, menu)

    def say(text, asks=False):
        if WINDOWS:  # shown as a toast; 255 characters fit
            from pystray._util import win32

            icon.asks = asks
            data = win32.NOTIFYICONDATAW(
                cbSize=ctypes.sizeof(win32.NOTIFYICONDATAW),
                hWnd=icon._hwnd,
                hID=id(icon),
                uFlags=win32.NIF_INFO,
                szInfo=text[:255],
                szInfoTitle="Clawdmeter bridge",
            )
            # icon.notify() does the same, but doesn't tell when Windows refuses
            if not win32.Shell_NotifyIcon(win32.NIM_MODIFY, data):
                raise RuntimeError("Windows didn't take it")
            return
        subprocess.run(  # a click on it can't come back to us
            [
                *("osascript", "-e", "on run argv", "-e"),
                "display notification (item 1 of argv) with title (item 2 of argv)",
                *("-e", "end run", text, "Clawdmeter bridge"),
            ],
            check=True,
            capture_output=True,
        )

    def notify(rel):
        how = (
            "Click here to see what's new, update or skip it."
            if WINDOWS
            else "To update or skip it, click Clawd in the menu bar."
        )
        say(
            f"Version {rel['version']} is available. This computer has {VERSION}.\n{how}",
            asks=True,
        )

    if WINDOWS:
        before_exit.append(lambda: setattr(icon, "visible", False))
    updater.notify, updater.say = notify, say
    icon.run(refresh)


def tray_linux(engine, title, updater):
    """A StatusNotifierItem + com.canonical.dbusmenu on the session bus (KDE, Xfce, Cinnamon, GNOME with
    the AppIndicator extension). No display needed: a systemd service starts before there is one."""
    import asyncio
    import html

    from dbus_fast import Message, MessageType, Variant
    from dbus_fast.aio import MessageBus
    from dbus_fast.constants import PropertyAccess
    from dbus_fast.service import (
        ServiceInterface,
        dbus_method,
        dbus_property,
        dbus_signal,
    )

    watcher = "org.kde.StatusNotifierWatcher"
    notes = "org.freedesktop.Notifications"
    # usage is current, text, Updater.menu_state()
    status = [True, "Starting...", updater.menu_state()]

    def prop():
        return dbus_property(access=PropertyAccess.READ)

    def pixmaps():
        out = []
        for scale in (2, 4):
            side, rgba = clawd_rgba(status[0], scale)
            argb = b"".join(
                rgba[i + 3 : i + 4] + rgba[i : i + 3] for i in range(0, len(rgba), 4)
            )
            out.append([side, side, argb])
        return out

    # D-Bus signatures are written as annotations, which linters take for names
    class Item(ServiceInterface):
        @prop()
        def Category(self) -> "s":  # noqa: F821
            return "ApplicationStatus"

        @prop()
        def Id(self) -> "s":  # noqa: F821
            return "clawdbridge"

        @prop()
        def Title(self) -> "s":  # noqa: F821
            return title

        @prop()
        def Status(self) -> "s":  # noqa: F821
            return "Active"

        @prop()
        def IconName(self) -> "s":  # noqa: F821
            return ""

        @prop()
        def IconPixmap(self) -> "a(iiay)":  # noqa: F821
            return pixmaps()

        @prop()
        def ToolTip(self) -> "(sa(iiay)ss)":  # noqa: F722
            return ["", [], title, status[1]]

        @prop()
        def ItemIsMenu(self) -> "b":  # noqa: F821
            return True

        @prop()
        def Menu(self) -> "o":  # noqa: F821
            return "/MenuBar"

        @dbus_signal()
        def NewIcon(self):
            pass

        @dbus_signal()
        def NewToolTip(self):
            pass

    def items():
        version, skipped, quiet = status[2]

        def tick(label, on):
            return {
                "label": Variant("s", label),
                "toggle-type": Variant("s", "checkmark"),
                "toggle-state": Variant("i", int(on)),
            }

        return {
            0: {"children-display": Variant("s", "submenu")},
            1: {"label": Variant("s", title), "enabled": Variant("b", False)},
            2: {
                # an underscore would mark a keyboard shortcut
                "label": Variant("s", status[1].replace("_", "__")),
                "enabled": Variant("b", False),
            },
            3: {"type": Variant("s", "separator")},
            **(
                {
                    6: {"label": Variant("s", f"Update to {version}...")},
                    7: tick(f"Skip {version}", skipped),
                }
                if version
                else {}
            ),
            8: {"label": Variant("s", "Check for updates")},
            9: tick("Update notifications", not quiet),
            10: {"type": Variant("s", "separator")},
            4: {"label": Variant("s", "Restart")},
            5: {"label": Variant("s", "Exit")},
        }

    def clicked(menu, item, event):
        if event != "clicked":
            return
        if item in (4, 5):
            leave_soon(restart=item == 4)
        elif item == 6:
            updater.start_thread(updater.offer)
        elif item == 8:
            updater.start_thread(updater.look)
        elif item in (7, 9):
            updater.toggle_skip() if item == 7 else updater.toggle_quiet()
            status[2] = updater.menu_state()
            menu.revision += 1
            menu.LayoutUpdated()

    class Menu(ServiceInterface):
        revision = 1

        @prop()
        def Version(self) -> "u":  # noqa: F821
            return 3

        @prop()
        def TextDirection(self) -> "s":  # noqa: F821
            return "ltr"

        @prop()
        def Status(self) -> "s":  # noqa: F821
            return "normal"

        @prop()
        def IconThemePath(self) -> "as":  # noqa: F722
            return []

        @dbus_method()
        def GetLayout(self, parent: "i", depth: "i", names: "as") -> "u(ia{sv}av)":  # noqa: F722, F821
            every = items()
            kids = [
                Variant("(ia{sv}av)", [i, every[i], []])
                for i in every
                if i and parent == 0 and depth != 0
            ]
            return self.revision, [parent, every.get(parent, {}), kids]

        @dbus_method()
        def GetGroupProperties(self, ids: "ai", names: "as") -> "a(ia{sv})":  # noqa: F722, F821
            return [[i, v] for i, v in items().items() if not ids or i in ids]

        @dbus_method()
        def GetProperty(self, item: "i", name: "s") -> "v":  # noqa: F821
            return items().get(item, {}).get(name, Variant("s", ""))

        @dbus_method()
        def Event(self, item: "i", event: "s", data: "v", when: "u"):  # noqa: F821
            clicked(self, item, event)

        @dbus_method()
        def EventGroup(self, events: "a(isvu)") -> "ai":  # noqa: F821
            for item, event, _data, _when in events:
                clicked(self, item, event)
            return []

        @dbus_method()
        def AboutToShow(self, item: "i") -> "b":  # noqa: F821
            return False

        @dbus_method()
        def AboutToShowGroup(self, ids: "ai") -> "aiai":  # noqa: F821
            return [], []

        @dbus_signal()
        def LayoutUpdated(self) -> "ui":  # noqa: F821
            return self.revision, 0

    async def session(address):
        bus = await MessageBus(bus_address=address).connect()
        item, menu = Item("org.kde.StatusNotifierItem"), Menu("com.canonical.dbusmenu")
        name, host = f"org.kde.StatusNotifierItem-{os.getpid()}-1", None

        async def call(dest, path, member, signature="", *body):
            msg = Message(
                destination=dest,
                path=path,
                interface=dest,
                member=member,
                signature=signature,
                body=list(body),
            )
            return await asyncio.wait_for(bus.call(msg), 10)

        # questions are notifications with buttons: unlike a dialog, they need no display
        answers, loop = {}, asyncio.get_running_loop()
        last = [0]  # the question on screen: a new one takes its place

        def on_signal(m):
            if m.message_type != MessageType.SIGNAL or m.interface != notes:
                return
            if m.member == "ActionInvoked" and m.body[0] in answers:
                answers.pop(m.body[0]).set_result(
                    m.body[1] if m.body[1] in ("yes", "skip") else None
                )
            elif m.member == "NotificationClosed" and m.body[0] in answers:
                answers.pop(m.body[0]).set_result(None)  # no answer

        async def notify(text, buttons=()):
            path = "/org/freedesktop/Notifications"
            r = await call(notes, path, "GetCapabilities")
            if r.message_type != MessageType.METHOD_RETURN:
                raise RuntimeError(r.body[0] if r.body else r.error_name)
            if buttons and "actions" not in r.body[0]:
                raise RuntimeError("notifications have no buttons here")
            if "body-markup" in r.body[0]:
                text = html.escape(text, quote=False)
            r = await call(
                notes,
                path,
                "Notify",
                "susssasa{sv}i",
                "Clawdmeter bridge",
                last[0] if buttons else 0,
                *("", "Clawdmeter bridge", text),
                list(buttons),
                {},
                0 if buttons else -1,  # a question stays until it's answered
            )
            if r.message_type != MessageType.METHOD_RETURN:
                raise RuntimeError(r.body[0] if r.body else r.error_name)
            if not buttons:
                return None
            if last[0] in answers:  # replaced
                answers.pop(last[0]).set_result(None)
            last[0] = r.body[0]
            answers[last[0]] = answer = loop.create_future()
            return await answer

        def question(rel):
            skip = [] if updater.dev else ["skip", "Skip this version"]
            return run(notify(updater.question(rel), ["yes", "Update", *skip]))

        def run(coro):  # from the updater's threads
            return asyncio.run_coroutine_threadsafe(coro, loop).result()

        try:
            bus.export("/StatusNotifierItem", item)
            bus.export("/MenuBar", menu)
            await bus.request_name(name)
            bus.add_message_handler(on_signal)
            await call(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "AddMatch",
                "s",
                f"type='signal',interface='{notes}'",
            )
            updater.notify = updater.ask = question
            updater.say = lambda text: run(notify(text))
            while bus.connected:
                new = [*tray_status(engine.payload()), updater.menu_state()]
                if new != status:
                    status[:] = new
                    menu.revision += 1
                    item.NewIcon()
                    item.NewToolTip()
                    menu.LayoutUpdated()
                # the desktop's tray comes and goes with logins and shell restarts
                r = await call(
                    "org.freedesktop.DBus",
                    "/org/freedesktop/DBus",
                    "GetNameOwner",
                    "s",
                    watcher,
                )
                owner = (
                    r.body[0] if r.message_type == MessageType.METHOD_RETURN else None
                )
                if owner and owner != host:
                    r = await call(
                        watcher,
                        "/StatusNotifierWatcher",
                        "RegisterStatusNotifierItem",
                        "s",
                        name,
                    )
                    if r.message_type != MessageType.METHOD_RETURN:
                        owner = None  # not ready: try again
                host = owner
                await asyncio.sleep(TRAY_REFRESH)
        finally:
            updater.notify = updater.say = None
            updater.ask = updater.dialog
            for a in answers.values():
                a.set_result(None)
            bus.disconnect()

    async def main():
        address = (
            os.environ.get("DBUS_SESSION_BUS_ADDRESS")
            or f"unix:path=/run/user/{os.getuid()}/bus"  # cron sets no environment
        )
        last = None
        while True:
            try:
                await session(address)
            except Exception as e:  # headless, or logged out: wait for a session bus
                why = f"{type(e).__name__}: {e}"
                if why != last:
                    log(f"tray icon: no session bus ({why}); will keep trying")
                last = why
            await asyncio.sleep(30)

    asyncio.run(main())


def tray(engine, port, updater):
    title = f"Clawdmeter bridge {VERSION} (port {port})"
    try:
        (tray_pystray if WINDOWS or MAC else tray_linux)(engine, title, updater)
    except ImportError as e:
        log(f"{e.name or e} not installed: no tray icon")
    except Exception as e:  # the bridge works without it
        log("tray icon:", type(e).__name__, e)
    updater.notify = updater.dialog  # no icon to notify from: our own window


def quit_running(port=PORT):
    """Ask a bridge already on this port to exit (reinstall / second start); leave other servers alone."""
    import urllib.request

    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/state", timeout=2) as r:
            if "dev" not in json.load(r):
                return
        urllib.request.urlopen(
            urllib.request.Request(
                f"http://127.0.0.1:{port}/quit",
                data=b"",
                headers={"X-Clawdbridge": "quit"},
            ),
            timeout=2,
        )
    except (OSError, ValueError, AttributeError, TypeError):
        return
    for _ in range(20):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)):
                return
        time.sleep(0.25)


def quit_all(port=PORT):
    """Also a bridge on a fallback port; at once, as Windows takes 2 s to refuse each connection."""
    asks = [
        threading.Thread(target=quit_running, args=(p,)) for p in range(port, port + 10)
    ]
    for t in asks:
        t.start()
    for t in asks:
        t.join()


def serve(port, ble=True, icon=True):
    import signal
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    quit_all(port)
    engine = Engine()

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(ASSETS), **kw)

        def end_headers(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def json(self, obj):
            body = json.dumps(obj, separators=(",", ":")).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if path == "/state":
                engine.http_seen = time.time()
                q = dict(urllib.parse.parse_qsl(query))
                try:
                    wait = int(q.get("wait", 0))
                except ValueError:
                    wait = 0
                try:
                    return self.json(wait_state(engine, q.get("have", ""), wait))
                except ConnectionError:  # the phone stopped waiting
                    return
            super().do_GET()  # the UI itself, for previewing in a browser

        def do_POST(self):
            if self.path == "/dismiss":
                engine.dismiss()
                return self.json({"ok": True})
            # a custom header: a web page can't send it to 127.0.0.1 without a CORS preflight, which we never grant
            if (
                self.path == "/quit"
                and self.client_address[0] == "127.0.0.1"
                and self.headers.get("X-Clawdbridge") == "quit"
            ):
                self.json({"ok": True})
                leave_soon()
                return
            self.send_error(404)

        def log_message(self, *a):
            pass

    def loop():
        while True:
            try:
                engine.tick()
            except Exception as e:  # never let the loop die
                log("tick error:", e)
            time.sleep(0.5)

    server = None
    for p in range(
        port, port + 10
    ):  # 8787 is also wrangler's and RStudio's default: take the next free one
        try:
            server = ThreadingHTTPServer(("0.0.0.0", p), Handler)
            break
        except OSError:
            log(f"port {p} is in use")
    if not server:
        raise SystemExit(f"no free port in {port}-{port + 9}")
    port = server.server_address[1]
    threading.Thread(target=loop, daemon=True).start()
    threading.Thread(target=advertise, args=(port, engine.id), daemon=True).start()
    if ble:
        threading.Thread(target=ble_link, args=(engine,), daemon=True).start()
    log(
        f"Clawdmeter bridge '{HOST}' on :{port} (state {STATE_DIR}, claude {CLAUDE_DIR})"
    )
    updater = Updater()
    updater.start()
    if not icon:
        return server.serve_forever()
    signal.signal(signal.SIGINT, signal.SIG_DFL)  # Ctrl+C, whatever the icon waits on
    threading.Thread(target=server.serve_forever, daemon=True).start()
    tray(engine, port, updater)
    threading.Event().wait()  # no icon: keep serving


# ---- install: Claude Code hooks + start at login ------------------------------------------

HOOKS = [
    ("UserPromptSubmit", None, "clear event"),
    ("PostToolUse", None, "clear event"),
    ("PostToolUseFailure", None, "clear event"),
    ("Stop", None, "clear event"),  # denied / Esc / failed: alert over
    (
        "SessionStart",
        "startup|resume|clear",
        "event",
    ),  # opened: active before the first prompt (not compact)
    ("SessionEnd", None, "clear event"),  # exited: not active any more
    ("Notification", None, "alert event"),
    ("PreToolUse", "AskUserQuestion", "alert event"),
]
OURS = re.compile(
    r'(clawdbridge\.py|clawdmeter(\.exe)?)"? hook (alert|clear|event)'
)  # also upstream's entries


def our_hooks(prefix):
    """settings.json "hooks" entries for the bridge run as `prefix` (quoted python + script)."""
    out = {}
    for ev, matcher, args in HOOKS:
        g = {"hooks": [{"type": "command", "command": f"{prefix} hook {args}"}]}
        out.setdefault(ev, []).append({"matcher": matcher, **g} if matcher else g)
    return out


def set_hooks(path, prefix):
    """Replace Clawdmeter hook entries (ours or upstream's) in a settings.json; prefix None = remove only."""
    path = Path(os.path.realpath(path))  # a symlinked settings.json stays a symlink
    try:
        text = path.read_text(encoding="utf-8-sig") if path.exists() else ""
        d = json.loads(text or "{}")
    except ValueError as e:
        raise SystemExit(
            f"{path} isn't valid JSON ({e}). Fix it and run this again; nothing was changed."
        )
    if not isinstance(d, dict) or not isinstance(d.get("hooks") or {}, dict):
        raise SystemExit(
            f'{path} has an unexpected shape ("hooks" should be an object); nothing was changed.'
        )
    hooks = d.get("hooks") or {}
    for ev in list(hooks):
        if not isinstance(hooks[ev], list):
            continue
        groups = []
        for g in hooks[ev]:
            if not isinstance(g, dict) or not isinstance(g.get("hooks", []), list):
                groups.append(g)
                continue
            kept = [
                h
                for h in g["hooks"]
                if not (isinstance(h, dict) and OURS.search(str(h.get("command", ""))))
            ]
            if kept or not g.get("hooks"):
                groups.append({**g, "hooks": kept} if g.get("hooks") else g)
        if groups:
            hooks[ev] = groups
        else:
            del hooks[ev]
    for ev, groups in (our_hooks(prefix) if prefix else {}).items():
        hooks.setdefault(ev, []).extend(groups)
    if hooks:
        d["hooks"] = hooks
    else:
        d.pop("hooks", None)
    if d == json.loads(
        text or "{}"
    ):  # already right: a read-only (e.g. home-manager) file the user filled in
        return
    bak = path.with_name(path.name + ".bak-clawdbridge")
    if path.exists() and not bak.exists():
        shutil.copy2(path, bak)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except OSError:  # a read-only leftover would block the next try on Windows
        if tmp.exists():
            tmp.chmod(0o600)
            tmp.unlink()
        raise


def spawn(cmd):
    with open(STATE_DIR / "bridge.log", "ab") as logf:
        kw = (
            {"creationflags": 0x00000008 | 0x00000200}
            if WINDOWS
            else {"start_new_session": True}
        )
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=logf,
            stderr=logf,
            close_fds=True,
            **kw,
        )


CRON_TAG = "# clawdbridge"


def set_cron(line):
    """Put `@reboot <line>` in this user's crontab, or with None take it out. True if that worked."""
    if not shutil.which("crontab"):
        return False
    r = subprocess.run(["crontab", "-l"], check=False, capture_output=True, text=True)
    if r.returncode and not re.search(
        r"no f?crontab|no such file", r.stderr, re.IGNORECASE
    ):
        return False  # couldn't read it: writing would wipe whatever is there
    old = r.stdout.splitlines()
    new = [x for x in old if not x.endswith(CRON_TAG)] + (
        [f"@reboot {line} {CRON_TAG}"] if line else []
    )
    return (
        new == old
        or subprocess.run(
            ["crontab", "-"],
            check=False,
            input="\n".join(new) + "\n",
            text=True,
            capture_output=True,
        ).returncode
        == 0
    )


def cron_running():
    for p in Path("/proc").glob("[0-9]*/comm"):  # crond, cron, cronie, fcron...
        try:
            if "cron" in p.read_text():
                return True
        except OSError:  # exited meanwhile
            pass
    return False


def autostart_linux(on, cmd):
    """A systemd user service; without one, an @reboot crontab line; else a desktop autostart entry."""
    import pwd

    unit = HOME / ".config/systemd/user/clawdbridge.service"
    desktop = HOME / ".config/autostart/clawdbridge.desktop"
    sysd = (
        shutil.which("systemctl")
        and subprocess.run(
            ["systemctl", "--user", "show-environment"],
            check=False,
            capture_output=True,
        ).returncode
        == 0
    )
    gui = os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    quoted = " ".join(f'"{c}"' for c in cmd)
    if sysd and on:
        set_cron(None)  # left from an install without systemd
        desktop.unlink(missing_ok=True)
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text(f"""[Unit]
Description=Clawdmeter bridge (Claude Code usage for the Clawdmeter phone app)
After=network-online.target bluetooth.target
# upstream's daemon would also drive the phone and consume the same hook files
Conflicts=clawdmeter.service

[Service]
ExecStart={quoted}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
""")
        for a in (["daemon-reload"], ["enable", unit.name], ["restart", unit.name]):
            subprocess.run(["systemctl", "--user", *a], check=False)
        how = "starts at login as a systemd user service (clawdbridge), and is running now"
        if (
            not gui
            and not Path(
                "/var/lib/systemd/linger", pwd.getpwuid(os.getuid()).pw_name
            ).exists()
        ):
            how += (
                "\n  - it stops when you log out, until your next login. To keep it running (headless), run once:"
                "\n      loginctl enable-linger"
            )
        return how
    if sysd:
        subprocess.run(
            ["systemctl", "--user", "disable", "--now", unit.name],
            check=False,
            capture_output=True,
        )
        unit.unlink(missing_ok=True)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    elif not on:  # installed with systemd, but unreachable here (su, a container...)
        (unit.parent / "default.target.wants" / unit.name).unlink(missing_ok=True)
        unit.unlink(missing_ok=True)
    # no systemd user session (OpenRC, runit, sysvinit, containers...): cron works headless too
    cron = (
        on
        and cron_running()
        and set_cron(f'{quoted} >>"{STATE_DIR / "bridge.log"}" 2>&1')
    )
    if not cron:
        set_cron(None)
    if on and not cron:
        desktop.parent.mkdir(parents=True, exist_ok=True)
        desktop.write_text(
            f"[Desktop Entry]\nType=Application\nName=Clawdmeter bridge\n"
            "Comment=Claude Code usage for the Clawdmeter phone app\n"
            f"Exec={quoted}\nTerminal=false\nX-GNOME-Autostart-enabled=true\n"
        )
    else:
        desktop.unlink(missing_ok=True)
    if not on:
        return
    spawn(cmd)
    if cron:
        return "starts at boot from your crontab (@reboot), and is running now"
    if gui:
        return (
            "starts at login from a desktop autostart entry, and is running now"
            "\n    (GNOME, KDE, Xfce... run it; a bare window manager needs the command below in its own startup)"
            f"\n    {quoted}"
        )
    return (
        "is running now, but nothing will start it after a reboot (no systemd user session, no cron daemon)."
        f"\n    To fix that, have your init system or login script run: {quoted}"
    )


def autostart_mac(on, cmd):
    from xml.sax.saxutils import escape

    plist = HOME / "Library/LaunchAgents/com.clawdmeter.bridge.plist"
    dom = f"gui/{os.getuid()}"
    subprocess.run(
        ["launchctl", "bootout", dom, str(plist)], check=False, capture_output=True
    )
    if not on:
        plist.unlink(missing_ok=True)
        return
    plist.parent.mkdir(parents=True, exist_ok=True)
    args = "".join(f"<string>{escape(c)}</string>" for c in cmd)
    plist.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.clawdmeter.bridge</string>
  <key>ProgramArguments</key><array>{args}</array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>StandardErrorPath</key><string>{escape(str(STATE_DIR / "bridge.log"))}</string>
</dict></plist>
""")
    subprocess.run(["launchctl", "bootstrap", dom, str(plist)], check=False)
    return (
        "starts at login as a LaunchAgent (com.clawdmeter.bridge), and is running now"
    )


def named_exe(py):
    """A copy of the venv's pythonw.exe called Clawdbridge.exe: Task Manager lists startup apps by file name."""
    exe = py.with_name("Clawdbridge.exe")
    try:
        shutil.copy2(py, exe)
    except OSError:  # still in use by the bridge that was just told to exit: same file
        pass
    try:
        ok = subprocess.run([str(exe), "-c", "pass"], check=False, timeout=30)
        return exe if ok.returncode == 0 else py
    except (OSError, subprocess.SubprocessError):
        return py


WIN_KEY = r"Software\Microsoft\Windows\CurrentVersion"  # in HKEY_CURRENT_USER
RUN_KEY = WIN_KEY + r"\Run"
STARTUP_KEY = WIN_KEY + r"\Explorer\StartupApproved\Run"
UNINSTALL_KEY = WIN_KEY + r"\Uninstall\Clawdbridge"
NOTICE_KEY = WIN_KEY + r"\RunNotification"
TRAY_KEY = r"Control Panel\NotifyIconSettings"
FIREWALL_KEY = (  # in HKEY_LOCAL_MACHINE
    r"SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy\FirewallRules"
)


def startup_disabled():
    """Turned off in Task Manager or Settings (Startup apps)? Windows keeps that next to the Run key."""
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_KEY) as k:
            v = winreg.QueryValueEx(k, "Clawdbridge")[0]
            return bool(v and v[0] & 1)
    except (OSError, TypeError):
        return False


def list_in_settings(cmd):
    """An entry in Windows' Installed apps, whose Uninstall button runs `cmd`."""
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as k:
        for name, v in {
            "DisplayName": "Clawdmeter bridge",
            "DisplayVersion": VERSION,
            "Publisher": "protik09",
            "InstallLocation": str(Path(__file__).resolve().parent),
            "UninstallString": subprocess.list2cmdline(cmd),
        }.items():
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, v)
        for name in ("NoModify", "NoRepair"):
            winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, 1)


def forget_in_registry(here):
    """What's left there once autostart is off: our Installed apps entry, and what Windows noted about us."""
    import winreg

    hkcu = winreg.HKEY_CURRENT_USER
    for key, value in (
        (STARTUP_KEY, "Clawdbridge"),  # the Startup apps switch
        (NOTICE_KEY, "StartupTNotiClawdbridge"),  # "a startup app was added" was shown
    ):
        try:
            with winreg.OpenKey(hkcu, key, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, value)
        except OSError:  # not there
            pass
    gone = [UNINSTALL_KEY]
    try:
        with winreg.OpenKey(hkcu, TRAY_KEY) as k:  # a subkey per program with an icon
            for i in range(winreg.QueryInfoKey(k)[0]):
                sub = winreg.EnumKey(k, i)
                try:
                    with winreg.OpenKey(k, sub) as icon:
                        exe = winreg.QueryValueEx(icon, "ExecutablePath")[0]
                except OSError:
                    continue
                if Path(str(exe)).is_relative_to(here):
                    gone.append(rf"{TRAY_KEY}\{sub}")
    except OSError:  # Windows 10
        pass
    for key in gone:
        try:
            winreg.DeleteKey(hkcu, key)
        except OSError:
            pass


def autostart_windows(on, cmd):
    import winreg

    if on and Path(cmd[0]).name.lower() == "pythonw.exe":
        cmd = [str(named_exe(Path(cmd[0]))), *cmd[1:]]
    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
    ) as k:
        if on:
            winreg.SetValueEx(
                k, "Clawdbridge", 0, winreg.REG_SZ, subprocess.list2cmdline(cmd)
            )
        else:
            try:
                winreg.DeleteValue(k, "Clawdbridge")
            except FileNotFoundError:
                pass
    if on:
        spawn(cmd)
        if startup_disabled():
            return (
                "is running now, but you turned off its start at sign-in: to turn it on again, enable"
                "\n    Clawdbridge in Task Manager, Startup apps"
            )
        return (
            "starts at sign-in, and is running now"
            "\n    (to turn that off or on: Task Manager, Startup apps, Clawdbridge)"
        )


def nat_note():
    """Linux that sits behind NAT with no Bluetooth: the phone can't reach the bridge there as is."""
    try:
        wsl = "microsoft" in Path("/proc/sys/kernel/osrelease").read_text().lower()
    except OSError:
        wsl = False
    if wsl:
        return """
Note: this is WSL. The phone usually can't reach it: WSL 2 is behind NAT (no mDNS from outside) and has no
Bluetooth. Mirrored networking may let the phone reach it by address: https://learn.microsoft.com/windows/wsl/networking
The Windows installer doesn't help here: it reads Windows' .claude folder, not this one."""
    if Path("/opt/google/cros-containers").exists():
        return """
Note: this is ChromeOS's Linux. The phone can't reach it as is: it's behind NAT and has no Bluetooth.
Forward TCP 8787 (ChromeOS settings, Linux development environment, Port forwarding), then add the
Chromebook's own address on the phone."""
    return ""


def install():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    py, script = Path(sys.executable), Path(__file__).resolve()
    bg = (
        py.with_name("pythonw.exe")
        if WINDOWS and py.with_name("pythonw.exe").exists()
        else py
    )
    settings = CLAUDE_DIR / "settings.json"
    prefix = f'"{py.as_posix()}" "{script.as_posix()}"'
    try:
        set_hooks(settings, prefix)
        hooks = f"Claude Code hooks added to {settings} (backup: settings.json.bak-clawdbridge)"
    except (
        OSError
    ) as e:  # e.g. home-manager's settings.json: a link into the read-only /nix/store
        hooks = (
            f"{settings} can't be written ({e.strerror or e}): "
            "add these to whatever manages it (home-manager...), then run this again:\n"
            + json.dumps({"hooks": our_hooks(prefix)}, indent=2)
        )
    keep = {
        k: os.environ[k]
        for k in ("CLAUDE_CONFIG_DIR", "CLAWDMETER_STATE", "CLAWDBRIDGE_NAME")
        if os.environ.get(k)
    }
    if keep:  # a custom Claude dir etc. must reach the service and the hooks, not just this shell
        ENV_FILE.write_text(json.dumps(keep, indent=1), encoding="utf-8")
    else:
        ENV_FILE.unlink(missing_ok=True)
    quit_running()
    how = (autostart_windows if WINDOWS else autostart_mac if MAC else autostart_linux)(
        True, [str(bg), str(script), "serve"]
    )
    remove = f'"{py}" "{script}" uninstall'
    if WINDOWS:
        try:
            list_in_settings([str(bg), str(script), "uninstall", "--ask"])
            remove = "Windows Settings, Apps, Installed apps, Clawdmeter bridge"
        except OSError as e:
            log("couldn't add the bridge to Installed apps:", e)
    try:
        ips = ", ".join(lan_ips())
    except ImportError:
        ips = "(see your network settings)"
    print(f"""
Clawdmeter bridge installed for '{HOST}'.
  - {hooks}
  - {how}
On the phone, open Clawdmeter and long-press the clock:
  Wi-Fi      this computer shows up by itself; or add one of: {ips} (port {PORT})
  Bluetooth  choose Bluetooth; this computer connects when it sees the phone
Its icon in the {"menu bar" if MAC else "system tray"} shows that it's running, with Restart and Exit in its menu.
Restart any open Claude Code sessions so they pick up the hooks.{nat_note()}
Uninstall: {remove}""")


# ---- uninstall ------------------------------------------------------------------------

# Only what the installer and the bridge put there is deleted: the state dir can be shared with upstream's app
OUR_DIRS = ("bin", "cache", "python", "venv")
OUR_FILES = ("clawdbridge.py", ENV_FILE.name, "firewall", "__pycache__")
OUR_STATE = (
    *("bridge-id", "bridge.log", "events.log", "events.log.1"),
    *("attention", "attention.*", "clear-*", "update", "update-skipped"),
    "update-quiet",
)


def delete(folder, patterns):
    """Delete these from `folder`, then `folder` itself if that leaves it empty."""
    for p in [p for pattern in patterns for p in folder.glob(pattern)]:
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)
        else:
            try:
                p.unlink(missing_ok=True)
            except OSError:  # in use: reported as left over
                pass
    try:
        folder.rmdir()
    except OSError:  # not empty, or not there
        pass


def delete_after_exit(here):
    """Windows can't delete the Python that runs this: leave that to a cmd that outlives it."""
    dirs = [rf"{here.name}\{d}" for d in OUR_DIRS]
    # It stops once they're gone, so that it can't delete a fresh install. rd, unlike rmtree, copes with
    # read-only files. Relative paths: nothing to quote.
    gone = " ".join(f"if not exist {d}" for d in dirs)
    script = (
        "for /l %i in (1,1,30) do @(ping -n 2 127.0.0.1 >nul"
        f" & rd /s /q {' '.join(dirs)} & rd {here.name} & {gone} exit)"
    )
    subprocess.Popen(
        f'"{os.environ.get("COMSPEC", "cmd.exe")}" /d /c "{script}"',
        cwd=here.parent,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


def windows_rules(here):
    """Names of the firewall rules for programs in `here`: Windows adds them when you allow the bridge."""
    import winreg

    names = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, FIREWALL_KEY) as k:
            for i in range(winreg.QueryInfoKey(k)[1]):
                name, rule, _ = winreg.EnumValue(k, i)
                app = re.search(r"\|App=([^|]+)", str(rule))
                if app and Path(app[1]).is_relative_to(here):
                    names.append(name)
    except OSError:
        pass
    return names


def close_firewall_windows(here):
    """Remove those rules; Windows asks for permission. Returns what to tell the user."""
    import ctypes

    names = windows_rules(here)
    if not names:
        return ""
    # PowerShell also ends a '...' string at a curly quote
    quoted = ",".join(
        "'" + re.sub("(['\u2018-\u201b])", r"\1\1", n) + "'" for n in names
    )
    root = os.environ.get("SYSTEMROOT", r"C:\Windows")
    started = ctypes.windll.shell32.ShellExecuteW(
        None,
        "runas",
        rf"{root}\System32\WindowsPowerShell\v1.0\powershell.exe",
        f'-NoProfile -Command "Remove-NetFirewallRule -Name {quoted}"',
        None,
        0,  # no window
    )
    if started > 32:  # it returns once permission is given, not when the rules are gone
        for _ in range(60):
            if not windows_rules(here):
                return "\nIts Windows Firewall rules are gone too."
            time.sleep(0.5)
    return (
        "\nIts Windows Firewall rules are still there, as removing them needs administrator permission."
        " You can delete them in Windows Defender Firewall, Inbound Rules (pythonw.exe)."
    )


def firewall_undo(notes):
    """The installer's notes of the rules it added on Linux -> commands that remove them."""
    cmds = []
    for line in notes.splitlines():
        if m := re.fullmatch(r"ufw (\d+/(?:tcp|udp))", line):
            cmds.append(["ufw", "delete", "allow", m[1]])
        elif m := re.fullmatch(r"firewalld (port=\d+/tcp|service=mdns)", line):
            cmds.append(["firewall-cmd", "--permanent", f"--remove-{m[1]}"])
    if any(c[0] == "firewall-cmd" for c in cmds):
        cmds.append(["firewall-cmd", "--reload"])
    return (
        cmds
        if os.name == "posix" and os.getuid() == 0
        else [["sudo", *c] for c in cmds]
    )


def close_firewall_linux(here):
    """Remove the rules the installer added; sudo asks for the password. Returns what to tell the user."""
    try:
        cmds = firewall_undo((here / "firewall").read_text())
    except OSError:  # it added none
        return ""
    if not cmds:
        return ""
    failed = cmds
    if sys.stdin and sys.stdin.isatty():
        print("Removing the firewall rules that the installer added:", flush=True)
        failed = []
        for c in cmds:
            try:
                if subprocess.run(c, check=False).returncode:
                    failed.append(c)
            except OSError:
                failed.append(c)
    if not failed:
        return "\nIts firewall rules are gone too."
    return "\nIts firewall rules are still there. To remove them, run:" + "".join(
        "\n  " + " ".join(c) for c in failed
    )


def remove_bridge():
    """Undo `install` and delete the bridge. Returns (all done, what to tell the user)."""
    here = Path(__file__).resolve().parent
    settings = CLAUDE_DIR / "settings.json"
    stuck = None
    try:
        set_hooks(settings, None)
    except OSError as e:
        stuck = e.strerror or e
    quit_all()
    (autostart_windows if WINDOWS else autostart_mac if MAC else autostart_linux)(
        False, []
    )
    if stuck:  # without its script, a hook that is still there fails on every prompt
        return False, (
            f"The Clawdmeter bridge is stopped and no longer starts at login, but {settings} can't be written"
            f" ({stuck}).\nTake the clawdbridge.py hooks out of it (or whatever manages it), then uninstall again"
            " to delete the files."
        )
    if WINDOWS:
        forget_in_registry(here)
    firewall = ""
    if WINDOWS:
        firewall = close_firewall_windows(here)
    elif not MAC:
        firewall = close_firewall_linux(here)
    installed = here.name == "clawdbridge"  # the installer's folder, not a git checkout
    if installed:
        delete(here, OUR_FILES if WINDOWS else OUR_FILES + OUR_DIRS)
    else:
        ENV_FILE.unlink(missing_ok=True)
    delete(STATE_DIR, OUR_STATE)
    text = f"Clawdmeter bridge removed. Its hooks are out of {settings}.{firewall}"
    backup = settings.with_name(settings.name + ".bak-clawdbridge")
    if backup.exists():
        text += f"\nThe backup from before the install is still there: {backup}"
    for folder in (here, STATE_DIR) if installed else (STATE_DIR,):
        left = [p.name for p in folder.glob("*")]
        if WINDOWS and folder == here:
            left = [x for x in left if x not in OUR_DIRS]
        if left:
            text += f"\nNot deleted in {folder}: {', '.join(sorted(left))}"
    if not installed:
        text += f"\nThe bridge's own files are still in {here}."
    return True, text + "\nRestart any open Claude Code sessions."


def uninstall(ask=False):
    """`ask`: with dialogs, for Windows' Installed apps (pythonw has no console)."""
    if ask and not ask_dialog(
        "Remove the Clawdmeter bridge from this computer?\n\n"
        "This also takes its hooks out of Claude Code's settings and deletes its logs. If Windows then asks"
        " for permission, that is to remove its firewall rules.",
        "Remove",
    ):
        return
    try:
        done, text = remove_bridge()
    except (Exception, SystemExit) as e:
        if ask:
            ask_dialog(f"The bridge couldn't be removed: {e}", None)
        raise
    print(text)
    if ask:
        ask_dialog(text, None)
    here = Path(__file__).resolve().parent
    if done and WINDOWS and here.name == "clawdbridge":
        delete_after_exit(here)
    sys.exit(not done)


# ---- checks ---------------------------------------------------------------------------


def selftest():
    import tempfile

    global STATE_DIR
    now = 1_800_000_000
    u = parse_usage(
        {
            "five_hour": {"utilization": 35.4, "resets_at": "2027-01-15T08:30:00Z"},
            "seven_day": {"utilization": 20.6, "resets_at": "2027-01-19T00:00:00Z"},
        },
        now,
    )
    assert u["acct"] == "pro" and u["session"][0] == 35 and u["week"][0] == 21, u
    assert minutes_until(u["session"][1], now) == round(
        (ts("2027-01-15T08:30:00Z") - now) / 60
    )
    idle = parse_usage(
        {
            "five_hour": {"utilization": 0.0, "resets_at": None},
            "seven_day": {
                "utilization": 40.0,
                "resets_at": "2027-01-14T15:00:00.006703+00:00",
            },
        },
        now,
    )
    assert idle["session"] == (0, None) and minutes_until(None, now) == -1
    assert (
        parse_usage(
            {"five_hour": None, "seven_day": {"utilization": 5, "resets_at": None}}, now
        )["acct"]
        == "week"
    )

    a = Activity()
    a.ingest(f"{now - 1000} Stop s1", live=False)  # history: no event replayed
    assert a.latest is None
    assert (
        a.ingest(f"{now} UserPromptSubmit s1 /home/u/.claude") == "b"
    )  # back after >10 min
    assert a.ingest(f"{now + 5} UserPromptSubmit s2") == "p" and a.seq == 2
    for i in range(5):
        a.ingest(f"{now + 10 + i} PostToolUse s2")
    assert (
        a.level(now + 20) == 2
        and a.active_sessions(now + 20) == 2
        and a.working(now + 20)
    )
    assert a.ingest(f"{now + 30} Stop s2") == "s" and not a.working(now + 31)
    assert a.level(now + 100) == 0 and a.ingest("garbage") is None
    assert a.accounts["s1"] == "/home/u/.claude" and "s2" not in a.accounts
    assert a.working_sessions(now + 31) == 1  # s2 stopped; s1 still on its prompt
    a.ingest(f"{now + 40} Notification s1")  # waiting for the user is not working
    assert a.working_sessions(now + 41) == 0 and a.last_stop == now + 30
    a.ingest(f"{now + 50} PostToolUse s1")  # permission granted, tools run again
    assert (
        a.working_sessions(now + 51) == 1 and a.working_sessions(now + 50 + 900) == 0
    )  # interrupted: no Stop
    a.ingest(
        f"{now + 60} SessionEnd s1"
    )  # exited mid-turn: neither working nor active (s2 still is)
    assert a.working_sessions(now + 61) == 0 and a.active_sessions(now + 61) == 1
    a.prune(now + 86400 + 45)
    assert (
        set(a.sessions) == {"s1"}
        and set(a.last_kind) == {"s1"}
        and "s2" not in a.accounts
    )
    a.ingest(f"{now + 90000} SessionStart s3")  # just opened: active, not working
    assert a.active_sessions(now + 90001) == 1 and a.working_sessions(now + 90001) == 0
    assert (
        a.ingest(f"{now + 90002} UserPromptSubmit s3") == "b"
    )  # still "back" after the break

    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        t = d / "projects" / "-x-my-proj"
        t.mkdir(parents=True)
        (t / "s9.jsonl").write_text(
            '{"type":"user","cwd":"/x/my_proj \\"q\\""}\n{"cwd":"/x/my_proj \\"q\\"/sub"}\n'
        )
        assert project_of("s9", d) == 'my_proj "q"' and project_of("nope", d) is None

        # hook -> the files the engine reads (upstream's format)
        STATE_DIR = d / "state"
        tp = str(d / "projects" / "-x" / "s9.jsonl")
        run_hook(
            ["clear", "event"],
            json.dumps(
                {
                    "hook_event_name": "UserPromptSubmit",
                    "session_id": "s9",
                    "transcript_path": tp,
                    "prompt": "secret",
                }
            ),
            now,
        )
        run_hook(
            ["alert", "event"],
            json.dumps(
                {
                    "hook_event_name": "Notification",
                    "session_id": "s9",
                    "notification_type": "idle_prompt",
                    "message": "hi",
                }
            ),
            now,
        )
        run_hook(
            ["clear"], json.dumps({"session_id": "../x"})
        )  # path tricks write nothing
        log_lines = (STATE_DIR / "events.log").read_text().splitlines()
        assert log_lines == [
            f"{now} UserPromptSubmit s9 {d}",
            f"{now} Notification s9",
        ], log_lines
        assert "secret" not in (STATE_DIR / "events.log").read_text()
        assert json.loads((STATE_DIR / "attention").read_text()) == {
            "k": "idle",
            "m": "hi",
            "s": "s9",
        }
        assert sorted(p.name for p in STATE_DIR.glob("clear-*")) == ["clear-s9"]
        run_hook(
            ["alert"],
            json.dumps(
                {
                    "hook_event_name": "PreToolUse",
                    "session_id": "s1",
                    "tool_input": {"questions": [{"question": "Which?"}]},
                }
            ),
        )
        assert json.loads((STATE_DIR / "attention").read_text())["k"] == "question"

        # install/uninstall rewrite only Clawdmeter's hook entries
        s = d / "settings.json"
        other = {"type": "command", "command": "prettier --write"}
        s.write_text(
            json.dumps(
                {
                    "model": "x",
                    "hooks": {
                        "PostToolUse": [
                            {"matcher": "Edit", "hooks": [other]},
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": "/opt/c/clawdmeter hook clear event",
                                    }
                                ]
                            },
                        ],
                        "Stop": [
                            {
                                "hooks": [
                                    other,
                                    {
                                        "type": "command",
                                        "command": '"C:/x/clawdmeter.exe" hook event',
                                    },
                                ]
                            }
                        ],
                    },
                }
            )
        )
        set_hooks(s, '"/v/python" "/b/clawdbridge.py"')
        ino = s.stat().st_ino
        set_hooks(
            s, '"/v/python" "/b/clawdbridge.py"'
        )  # idempotent, and not rewritten (read-only files filled in)
        assert s.stat().st_ino == ino
        h = json.loads(s.read_text())["hooks"]
        cmds = [
            x["command"]
            for g in functools.reduce(operator.iadd, h.values(), [])
            for x in g["hooks"]
        ]
        assert cmds.count("prettier --write") == 2 and not any(
            "clawdmeter" in c for c in cmds
        ), cmds
        assert sum('clawdbridge.py" hook' in c for c in cmds) == len(HOOKS), cmds
        assert h["PreToolUse"] == [
            {
                "matcher": "AskUserQuestion",
                "hooks": [
                    {
                        "type": "command",
                        "command": '"/v/python" "/b/clawdbridge.py" hook alert event',
                    }
                ],
            }
        ]
        assert (d / "settings.json.bak-clawdbridge").exists()
        weird = d / "weird.json"
        for bad in ("{not json", '{"hooks": [1]}', "[1, 2]"):
            weird.write_text(bad)
            try:
                set_hooks(weird, '"/v/python" "/b/clawdbridge.py"')
                raise AssertionError("accepted " + bad)
            except SystemExit:
                assert weird.read_text() == bad  # untouched
        weird.write_text('{"hooks": {"Stop": [1, {"hooks": "x"}], "Odd": {"a": 1}}}')
        set_hooks(
            weird, '"/v/python" "/b/clawdbridge.py"'
        )  # odd entries are kept as they were
        wh = json.loads(weird.read_text())["hooks"]
        assert (
            wh["Odd"] == {"a": 1}
            and wh["Stop"][:2] == [1, {"hooks": "x"}]
            and len(wh["Stop"]) == 3
        )

        try:  # a symlinked settings.json (stow, home-manager) stays a link; a UTF-8 BOM is fine
            real, link = d / "real.json", d / "link.json"
            real.write_text('\ufeff{"model": "y"}', encoding="utf-8")
            link.symlink_to(real)
            set_hooks(link, '"/v/python" "/b/clawdbridge.py"')
            assert link.is_symlink() and len(
                json.loads(real.read_text(encoding="utf-8-sig"))["hooks"]
            ) == len(HOOKS)
        except (
            OSError,
            NotImplementedError,
        ):  # no symlinks (Windows without the privilege)
            pass

        # alerts: a clear and the next prompt in one tick; a prompt already answered in the same tick
        eng = Engine()
        eng.next_poll = float("inf")  # no network in a selftest
        att = STATE_DIR / "attention"

        def alert_at(t):
            run_hook(
                ["alert"],
                json.dumps({"hook_event_name": "Notification", "session_id": "s7"}),
            )
            os.utime(att, (t, t))

        def clear_at(t):
            run_hook(["clear"], json.dumps({"session_id": "s7"}))
            os.utime(STATE_DIR / "clear-s7", (t, t))

        t0 = time.time()
        alert_at(t0)
        eng.tick()
        assert eng.alert and eng.alert["at"] == t0
        clear_at(t0 + 1)  # tool 1 approved and ran...
        alert_at(t0 + 2)  # ...and tool 2 asks, all within one tick
        eng.tick()
        assert eng.alert and eng.alert["at"] == t0 + 2, eng.alert
        alert_at(t0 + 3)
        clear_at(t0 + 4)  # asked and answered within one tick: nothing to show
        eng.tick()
        assert eng.alert is None, eng.alert

        # /state: at once without (or with an old) fingerprint, else when something changes or the wait is over
        p = wait_state(eng, "", 20)
        t0 = time.monotonic()
        assert wait_state(eng, "old", 20)["lp"] and time.monotonic() - t0 < 0.4
        assert wait_state(eng, p["lp"], 1)["lp"] == p["lp"]
        assert time.monotonic() - t0 >= 0.9
        threading.Timer(
            0.2, lambda: eng.act.ingest(f"{int(time.time())} Stop s8")
        ).start()
        t0 = time.monotonic()
        assert wait_state(eng, p["lp"], 20)["e"] == "s" and time.monotonic() - t0 < 5

        # a window that has reset reads 0 % until the next poll
        eng.usage = {
            "acct": "pro",
            "session": (80, time.time() - 5),
            "week": (50, time.time() + 3600),
        }
        eng.good_at = time.monotonic()
        p = eng.payload()
        assert (
            (p["s"], p["sr"], p["w"]) == (0, -1, 50)
            and p["wr"] > 0
            and "stale" not in p
        ), p

    # Bluetooth writes: UTF-8 and <= 500 bytes, dropping projects (and err) before anything else
    body = ble_body({"s": 5, "err": "x" * 120, "pj": ["\u6f22" * 60] * 3})
    assert len(body) <= 500 and b'"err"' not in body and "\u6f22".encode() in body
    assert len(json.loads(body)["pj"]) == 2
    assert [
        retry_after(v) for v in ("120", "1.5", None, "Wed, 21 Oct 2015 07:28:00 GMT")
    ] == [120, 1, 0, 0]

    with tempfile.TemporaryDirectory() as d:  # (the old checks continue below)
        d = Path(d)
        s = d / "settings.json"
        s.write_text(
            json.dumps(
                {
                    "model": "x",
                    "hooks": {
                        "PostToolUse": [
                            {
                                "matcher": "Edit",
                                "hooks": [
                                    {"type": "command", "command": "prettier --write"}
                                ],
                            }
                        ],
                        "Stop": [
                            {
                                "hooks": [
                                    {"type": "command", "command": "prettier --write"}
                                ]
                            }
                        ],
                    },
                }
            )
        )
        other = {"type": "command", "command": "prettier --write"}
        set_hooks(s, '"/v/python" "/b/clawdbridge.py"')
        set_hooks(s, None)
        after = json.loads(s.read_text())
        assert after["model"] == "x" and after["hooks"] == {
            "PostToolUse": [{"matcher": "Edit", "hooks": [other]}],
            "Stop": [{"hooks": [other]}],
        }, after
    with tempfile.TemporaryDirectory() as d:  # uninstall deletes only our files
        mine, shared = Path(d) / "clawdbridge", Path(d) / "state"
        (mine / "venv/lib").mkdir(parents=True)
        (mine / "clawdbridge.py").touch()
        (shared / "update").mkdir(parents=True)
        for name in ("bridge.log", "clear-s1", "config.toml"):
            (shared / name).touch()
        delete(mine, OUR_FILES + OUR_DIRS)
        delete(shared, OUR_STATE)
        assert not mine.exists()
        assert [p.name for p in shared.iterdir()] == ["config.toml"]
        delete(mine, OUR_FILES)  # already gone: fine
    undo = firewall_undo("ufw 8787/tcp\nfirewalld service=mdns\nufw x; reboot\n")
    assert [c[c[0] == "sudo" :] for c in undo] == [
        ["ufw", "delete", "allow", "8787/tcp"],
        ["firewall-cmd", "--permanent", "--remove-service=mdns"],
        ["firewall-cmd", "--reload"],
    ]
    if not WINDOWS:  # crontab: ours added once, replaced, removed; the user's lines kept; unreadable = untouched
        with tempfile.TemporaryDirectory() as d:
            (
                Path(d) / "crontab"
            ).write_text(  # a fake crontab, so the real one is never touched
                '#!/bin/sh\nf="$(dirname "$0")/tab"\n[ -n "$CRON_DENY" ] && { echo denied >&2; exit 1; }\n'
                'case "$1" in -l) [ -f "$f" ] && exec cat "$f"; echo "no crontab for x" >&2; exit 1 ;;'
                ' -) cat >"$f" ;; esac\n'
            )
            (Path(d) / "crontab").chmod(0o755)
            tab, env = Path(d) / "tab", dict(os.environ)
            os.environ["PATH"] = d + os.pathsep + env.get("PATH", "")
            try:
                assert set_cron("/b/run") and set_cron("/b/run")
                tab.write_text("0 * * * * mine\n" + tab.read_text())
                assert (
                    set_cron("/b/run2")
                    and tab.read_text()
                    == f"0 * * * * mine\n@reboot /b/run2 {CRON_TAG}\n"
                )
                os.environ["CRON_DENY"] = "1"
                assert not set_cron(None) and CRON_TAG in tab.read_text()
                del os.environ["CRON_DENY"]
                assert set_cron(None) and tab.read_text() == "0 * * * * mine\n"
            finally:
                os.environ.clear()
                os.environ.update(env)
    # updates: which versions are newer, and the notes as plain text
    order = ["0.6.1", "0.7.0-rc.1", "0.7.0", "0.10.0", "1.0.0"]
    for i, old in enumerate(order):
        for j, new in enumerate(order):
            assert is_newer("v" + new, old) == (j > i), (new, old)
    assert not is_newer("1.0.0", "dev") and not is_newer("nightly", "1.0.0")
    md = "## What's new\r\n* **Tray** `icon`\n- b\n\n**Full Changelog**: https://x"
    assert plain_notes(md) == "What's new\n- Tray icon\n- b"
    assert plain_notes("- a\n" * 999, 20).endswith("- a\n...") and plain_notes(None)

    # updates: when it notifies, and what the answers do
    global VERSION, ask_dialog, http_get
    real = STATE_DIR, VERSION, ask_dialog, http_get
    with tempfile.TemporaryDirectory() as d:
        try:
            STATE_DIR, VERSION = Path(d), "1.0.0"
            feed = {
                "tag_name": "v1.1.0",
                "html_url": "https://x",
                "body": "- new",
                "assets": [{"name": INSTALLER, "browser_download_url": "https://x/i"}],
            }
            http_get = lambda _url: json.dumps(feed).encode()
            said, asked, installed = [], [], []
            up = Updater()
            up.install, up.say = installed.append, said.append
            assert up.menu_state() == (None, False, False) and not up.wanted()
            rel = up.check()
            assert not up.wanted()  # nothing to notify with yet
            up.notify = lambda r: asked.append(r["version"])
            up.announce()  # no answer: still wanted
            assert asked == ["1.1.0"] and up.wanted() and not installed
            up.toggle_quiet()
            up.announce()
            assert len(asked) == 1 and up.menu_state() == ("1.1.0", False, True)
            up.toggle_quiet()
            up.notify = lambda _r: "skip"
            up.announce()
            assert up.skipped() and not up.wanted() and not installed
            up.toggle_skip()
            assert up.wanted()
            up.toggle_skip()
            feed["tag_name"] = "v1.2.0"  # a skip is for one version
            rel = up.check()
            assert up.wanted()

            def broken(_rel):
                raise RuntimeError("selftest: no notification service")

            up.notify = broken  # our own window instead
            ask_dialog = lambda text, yes, skip=None: asked.append(text) or "yes"
            up.announce()
            assert "1.2.0" in asked[-1] and installed == [rel]
            feed["tag_name"] = "v1.0.0"
            up.look()
            assert "latest" in said[-1] and up.release is None
            VERSION = "dev"  # only when asked, and never kept as an update
            dev = Updater()
            assert dev.check()["version"] == "1.0.0" and dev.release is None
        finally:
            STATE_DIR, VERSION, ask_dialog, http_get = real

    # tray icon: what it says, and its pixels
    assert tray_status({"ok": False}) == (True, "Checking usage...")
    assert tray_status({"ok": False, "err": "x"}) == (False, "No usage yet: x")
    used = {"ok": True, "s": 5, "w": 7}
    assert tray_status(used) == (True, "Session 5%, week 7%")
    assert tray_status({**used, "stale": 1}) == (
        False,
        "Session 5%, week 7% (out of date)",
    )
    for good, colour in ((True, ORANGE), (False, GREY)):
        side, rgba = clawd_rgba(good, 2)
        assert side == 24 and len(rgba) == 24 * 24 * 4 and rgba[:4] == bytes(4)
        assert rgba[8 * 24 * 4 :][:4] == bytes(colour + (255,))
    from types import SimpleNamespace as NS

    assert is_phone(NS(service_uuids=[SVC.upper()], manufacturer_data={}))
    assert is_phone(
        NS(
            service_uuids=["00001800-0000-1000-8000-00805f9b34fb"],
            manufacturer_data={0xFFFF: b"clwd"},
        )
    )
    assert not is_phone(
        NS(service_uuids=[], manufacturer_data={0xFFFF: b"nope", 0x75: b"clwd"})
    )
    print("selftest ok")


if __name__ == "__main__":
    cmd, rest = (sys.argv[1:2] or ["serve"])[0], sys.argv[2:]
    if cmd == "hook":
        hook(rest)
    elif cmd == "selftest":
        selftest()
    elif cmd == "window":
        window(*json.load(sys.stdin))
    elif cmd == "install":
        install()
    elif cmd == "uninstall":
        uninstall(ask=WINDOWS and "--ask" in rest)
    elif cmd == "serve" or cmd.startswith("--"):
        args = sys.argv[1:]
        serve(
            int(args[args.index("--port") + 1]) if "--port" in args else PORT,
            ble="--no-ble" not in args,
            icon="--no-tray" not in args,
        )
    else:
        sys.exit(__doc__)
