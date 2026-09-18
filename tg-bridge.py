#!/usr/bin/env python3
"""Telegram bridge to Claude Code on a Windows laptop.

A Windows port of Heimdall (claudeops on Saxa1). Long-polls a dedicated Telegram bot,
runs Claude Code as the logged-in user in a chosen project folder, and answers in the
chat - so the laptop can be driven from a phone without logging in to it.

Shape (same as Heimdall):
  - the poll loop never blocks: fast commands answer inline, anything that runs the
    model or a confirmed command is queued to one worker thread
  - every queued message is acknowledged immediately and shows a typing indicator,
    because a silent two-minute run looks identical to a dead bot
  - one worker, so runs never overlap on the same resumed conversation

Safety model:
  - only messages from CHAT_ID are acted on; everything else is logged and dropped
  - messages older than 30 min (e.g. sent while the laptop slept) are not executed
  - CONFIRM mode (default): read/search anywhere, read-only git, and edits inside the
    current project folder. Anything else is emitted as `PROPOSE: <command>` and runs
    in PowerShell only after the owner replies CONFIRM.
  - AUTONOMY mode: bypassPermissions, time-boxed, auto-reverts
  - the prompt goes to Claude Code on stdin and never through cmd.exe, so nothing typed
    on a phone can be reinterpreted by a shell on the way in
"""
import base64
import ctypes
import glob
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid

HOME = os.path.dirname(os.path.abspath(__file__))
ENVF = os.path.join(HOME, 'bridge.env')
CHARTER = os.path.join(HOME, 'charter.md')
S = os.path.join(HOME, 'state')
LOG = os.path.join(S, 'bridge.log')
TRANSCRIPT = os.path.join(S, 'transcript.log')
STATE = os.path.join(S, 'state.json')
LOCKF = os.path.join(S, 'bridge.lock')

RUN_TIMEOUT = 900
CMD_TIMEOUT = 300
CONFIRM_TTL = 900
STALE_AFTER = 1800
AUTONOMY_DEFAULT_MIN = 60
AUTONOMY_MAX_MIN = 480
MAX_RUNS_PER_HOUR = 30
CHUNK = 3500
LOG_MAX = 5 * 1024 * 1024
NOWIN = getattr(subprocess, 'CREATE_NO_WINDOW', 0)   # no console windows popping up on the desktop

RED = re.compile(r'sk-ant-[A-Za-z0-9_-]{4}[A-Za-z0-9_-]+|[0-9]{8,10}:[A-Za-z0-9_-]{30,}|[A-Za-z0-9_+=-]{40,}')

READ_TOOLS = [
    'Read', 'Glob', 'Grep',
    'Bash(git status*)', 'Bash(git log*)', 'Bash(git diff*)', 'Bash(git show*)', 'Bash(git branch*)',
]
EDIT_TOOLS = ['Edit(./**)', 'Write(./**)']          # relative to the current project folder
DENY_ALWAYS = [
    'Read(~/AppData/Local/claude-tg-bridge/**)', 'Edit(~/AppData/Local/claude-tg-bridge/**)',
    'Write(~/AppData/Local/claude-tg-bridge/**)',
    'Read(~/.claude/.credentials.json)', 'Read(~/.ssh/**)', 'Read(~/.aws/**)',
]
DENY_CONFIRM = ['WebFetch', 'WebSearch']            # no way to send data out while confirm-gated

HELP = ('{name} - Claude Code on {host}\n'
        'Ask anything; a real task takes 1-3 min.\n\n'
        '/status - laptop, folder, mode, queue (instant, no model)\n'
        '/cd <folder> - switch project; each folder keeps its own conversation\n'
        '/pwd - current folder\n'
        '/new - fresh conversation in this folder\n'
        '/autonomy on [minutes] - act without CONFIRM (default 60, max 480, auto-reverts)\n'
        '/autonomy off - back to confirm-gated\n'
        '/cancel - drop anything queued\n'
        'CONFIRM - run the command I last proposed')

AUTH_HELP = (
    'Claude Code on this laptop is not authenticated.\n\n'
    'At the laptop, in PowerShell:\n'
    '  claude setup-token\n'
    'then either set it for your user:\n'
    '  [Environment]::SetEnvironmentVariable("CLAUDE_CODE_OAUTH_TOKEN", (Read-Host "token"), "User")\n'
    'or put CLAUDE_CODE_OAUTH_TOKEN=... in bridge.env, then restart the bridge:\n'
    '  Stop-ScheduledTask "Claude Telegram Bridge"; Start-ScheduledTask "Claude Telegram Bridge"')

WORK = queue.Queue()
LOCK = threading.RLock()
ST = {}
CFG = {}
CLAUDE = None
_lock_fh = None


# ---------------------------------------------------------------- plumbing

def now_utc():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def log(msg):
    with open(LOG, 'a', encoding='utf-8') as fh:
        fh.write(f'{now_utc()} {msg}\n')


def transcript(direction, text):
    with open(TRANSCRIPT, 'a', encoding='utf-8') as fh:
        fh.write(f'\n===== {direction} {now_utc()} =====\n{text}\n')


def trim(path):
    try:
        if os.path.getsize(path) > LOG_MAX:
            with open(path, 'rb') as fh:
                fh.seek(-LOG_MAX // 2, os.SEEK_END)
                tail = fh.read()
            with open(path, 'wb') as fh:
                fh.write(tail)
    except OSError:
        pass


def redact(text):
    return RED.sub('<REDACTED>', text or '')


def load_env():
    out = {}
    try:
        with open(ENVF, encoding='utf-8-sig') as fh:        # -sig: Notepad may add a BOM
            for line in fh:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    k, _, v = line.partition('=')
                    out[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return out


def save():
    with LOCK:
        tmp = STATE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as fh:
            json.dump(ST, fh)
        os.replace(tmp, STATE)


def single_instance():
    """Two pollers on one bot token steal each other's updates. Refuse to be the second."""
    global _lock_fh
    import msvcrt
    _lock_fh = open(LOCKF, 'a+')
    _lock_fh.seek(0)
    try:
        msvcrt.locking(_lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        log('another bridge instance is already running - exiting')
        raise SystemExit(0)


def api(method, params=None, timeout=60):
    url = f'https://api.telegram.org/bot{CFG["BOT_TOKEN"]}/{method}'
    data = urllib.parse.urlencode(params or {}).encode()
    try:
        with urllib.request.urlopen(url, data=data, timeout=timeout) as resp:
            return json.load(resp)
    except Exception as exc:                        # noqa: BLE001 - network is best effort
        log(f'api {method} failed: {type(exc).__name__} {redact(str(exc))}')
        return {}


def send(text):
    transcript('BRIDGE', text)
    text = redact(text) or '(empty reply)'
    for i in range(0, len(text), CHUNK):
        api('sendMessage', {'chat_id': CFG['CHAT_ID'], 'text': text[i:i + CHUNK],
                            'disable_web_page_preview': 'true'}, timeout=30)


def typing(stop):
    """Telegram drops a chat action after ~5s, so refresh it until the run ends."""
    while True:
        api('sendChatAction', {'chat_id': CFG['CHAT_ID'], 'action': 'typing'}, timeout=15)
        if stop.wait(4):
            return


def keep_awake(on):
    """Stop the laptop sleeping in the middle of a run; release it afterwards."""
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | (0x1 if on else 0))
    except Exception:                               # noqa: BLE001
        pass


def kill_tree(pid):
    subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'], capture_output=True,
                   creationflags=NOWIN)


def run(cmd, stdin_bytes=None, cwd=None, env=None, timeout=CMD_TIMEOUT):
    """Run without a shell and without a console window. Returns (exit, stdout, stderr)."""
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         cwd=cwd, env=env, creationflags=NOWIN)
    try:
        out, err = p.communicate(stdin_bytes, timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(p.pid)
        p.communicate()
        return None, '', f'(timed out after {timeout // 60} min)'
    return p.returncode, out.decode('utf-8', 'replace'), err.decode('utf-8', 'replace')


def powershell(command, cwd, timeout=CMD_TIMEOUT):
    """Run a confirmed command. -EncodedCommand means no quoting layer can mangle it."""
    script = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; $ProgressPreference='SilentlyContinue'\n"
              + command)
    enc = base64.b64encode(script.encode('utf-16-le')).decode()
    rc, out, err = run(['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                        '-EncodedCommand', enc], cwd=cwd, timeout=timeout)
    text = ((out or '') + (('\n' + err) if err.strip() else '')).strip()
    return text or f'(no output, exit {rc})'


# ---------------------------------------------------------------- claude

def resolve_claude():
    """Find Claude Code as something we can execute directly - never via a .cmd shim.

    A .cmd shim runs through cmd.exe, which re-parses its arguments; the system prompt and
    tool rules are arguments, so they must not go through that. For an npm install we run
    node on the package entry point instead.
    """
    exe = CFG.get('CLAUDE_EXE') or shutil.which('claude')
    if not exe:
        for cand in (os.path.expandvars(r'%USERPROFILE%\.local\bin\claude.exe'),
                     os.path.expandvars(r'%APPDATA%\npm\claude.cmd')):
            if os.path.exists(cand):
                exe = cand
                break
    if not exe:
        return None
    if exe.lower().endswith('.exe'):
        return [exe]
    pkg = os.path.join(os.path.dirname(exe), 'node_modules', '@anthropic-ai', 'claude-code')
    native = glob.glob(os.path.join(pkg, '**', 'claude.exe'), recursive=True)
    if native:
        return [native[0]]
    cli = os.path.join(pkg, 'cli.js')
    node = shutil.which('node')
    if os.path.exists(cli) and node:
        return [node, cli]
    return None


def name():
    return CFG.get('BOT_NAME') or socket.gethostname()


def owner():
    return CFG.get('OWNER_NAME') or 'the owner'


def edits_allowed():
    return CFG.get('CONFIRM_ALLOWS_EDITS', 'true').lower() != 'false'


def cwd():
    d = ST.get('cwd') or CFG.get('WORKDIR') or os.path.expanduser('~')
    return d if os.path.isdir(d) else os.path.expanduser('~')


def autonomy_on():
    with LOCK:
        return time.time() < ST.get('autonomy_until', 0)


def charter():
    try:
        text = open(CHARTER, encoding='utf-8').read()
    except OSError:
        text = 'You are {NAME}, Claude Code on {HOST}, reached by {OWNER} over Telegram. Keep replies short.'
    edits = ('You may also edit and create files inside the current project folder - git keeps that '
             'reversible. Always say which files you changed.' if edits_allowed() else
             'You may not edit files in this mode - propose the change instead.')
    return (text.replace('{NAME}', name()).replace('{HOST}', socket.gethostname())
                .replace('{OWNER}', owner()).replace('{EDITS_LINE}', edits))


def auth_failed(text):
    t = (text or '').lower()
    return any(s in t for s in ('failed to authenticate', 'oauth session expired', 'invalid bearer token',
                                'invalid api key', 'authentication_error', 'please run /login',
                                'not logged in'))


def run_claude(prompt, persist=True, _retry=True):
    folder = cwd()
    cmd = CLAUDE + ['-p', '--output-format', 'json', '--append-system-prompt', charter()]
    if CFG.get('MODEL'):
        cmd += ['--model', CFG['MODEL']]

    fresh = False
    if persist:
        with LOCK:
            sessions = ST.setdefault('sessions', {})
            sid = sessions.get(folder)
            if not sid:
                sid = sessions[folder] = str(uuid.uuid4())
                fresh = True
        cmd += ['--session-id', sid] if fresh else ['--resume', sid]
    else:
        cmd += ['--no-session-persistence']

    if autonomy_on():
        cmd += ['--permission-mode', 'bypassPermissions', '--disallowedTools', *DENY_ALWAYS]
    else:
        allowed = READ_TOOLS + (EDIT_TOOLS if edits_allowed() else [])
        cmd += ['--permission-mode', 'dontAsk', '--allowedTools', *allowed,
                '--disallowedTools', *DENY_ALWAYS, *DENY_CONFIRM]

    runenv = dict(os.environ)
    tok = CFG.get('CLAUDE_CODE_OAUTH_TOKEN', '')
    if tok and tok != 'REPLACE_ME':
        runenv['CLAUDE_CODE_OAUTH_TOKEN'] = tok

    rc, raw, err = run(cmd, stdin_bytes=prompt.encode('utf-8'), cwd=folder, env=runenv,
                       timeout=RUN_TIMEOUT)
    if rc is None:
        return f'(timed out after {RUN_TIMEOUT // 60} min - ask for something narrower)', 0.0

    if persist and _retry and 'no conversation found' in (raw + err).lower():
        with LOCK:
            ST.get('sessions', {}).pop(folder, None)      # the saved session is gone - start over
        save()
        return run_claude(prompt, persist, _retry=False)

    try:
        d = json.loads(raw[raw.find('{'):])
        result = d.get('result') or ''
        if auth_failed(result) or (d.get('is_error') and auth_failed(err)):
            return AUTH_HELP, 0.0
        return result or '(no result)', float(d.get('total_cost_usd') or 0)
    except Exception:                               # noqa: BLE001 - surface what we got
        blob = (err or raw)[:800]
        return (AUTH_HELP if auth_failed(blob) else f'(unparseable output, exit {rc})\n{blob}'), 0.0


# ---------------------------------------------------------------- commands

def power():
    class SPS(ctypes.Structure):
        _fields_ = [('ac', ctypes.c_ubyte), ('flag', ctypes.c_ubyte), ('pct', ctypes.c_ubyte),
                    ('saver', ctypes.c_ubyte), ('life', ctypes.c_ulong), ('full', ctypes.c_ulong)]
    s = SPS()
    try:
        if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(s)):
            return 'unknown'
    except Exception:                               # noqa: BLE001
        return 'unknown'
    src = {0: 'on battery', 1: 'on AC'}.get(s.ac, 'power unknown')
    return src + ('' if s.pct == 255 else f', {s.pct}%')


def uptime():
    try:
        k = ctypes.windll.kernel32
        k.GetTickCount64.restype = ctypes.c_ulonglong
        secs = k.GetTickCount64() // 1000
        return f'{secs // 86400}d {secs % 86400 // 3600}h {secs % 3600 // 60}m'
    except Exception:                               # noqa: BLE001
        return 'unknown'


def status_text():
    mode = 'CONFIRM' if not autonomy_on() else (
        f'AUTONOMY until {time.strftime("%H:%M", time.localtime(ST["autonomy_until"]))}')
    folder = cwd()
    conv = 'yes' if folder in ST.get('sessions', {}) else 'no (next message starts one)'
    pend = ST.get('pending')
    pend_s = (f'\npending CONFIRM: {pend["cmd"][:120]}'
              if pend and time.time() - pend.get('ts', 0) < CONFIRM_TTL else '')
    return (f'{name()} on {socket.gethostname()}\n'
            f'up {uptime()} | {power()}\n'
            f'folder: {folder}\nconversation here: {conv}\n'
            f'mode: {mode} | edits in CONFIRM: {"on" if edits_allowed() else "off"}\n'
            f'queued: {WORK.qsize()} | claude: {ST.get("claude_version", "?")}{pend_s}')


def fast_command(text):
    """Commands answered inline by the poll loop. Returns None if not a fast command."""
    raw = text.strip()
    low = raw.lower()
    if low in ('/help', 'help', '/start'):
        return HELP.format(name=name(), host=socket.gethostname())
    if low == '/status':
        return status_text()
    if low == '/pwd':
        return cwd()
    if low == '/cd' or low.startswith('/cd '):
        arg = raw[3:].strip().strip('"')
        if not arg:
            return f'folder: {cwd()}\nUsage: /cd C:\\path\\to\\project'
        path = os.path.abspath(os.path.expandvars(os.path.expanduser(arg)))
        if not os.path.isdir(path):
            return f'No such folder: {path}'
        with LOCK:
            ST['cwd'] = path
            had = path in ST.get('sessions', {})
        save()
        return f'Now in {path}\n' + ('Resuming the conversation for this folder.' if had
                                     else 'New conversation for this folder.')
    if low == '/new':
        with LOCK:
            ST.setdefault('sessions', {}).pop(cwd(), None)
        save()
        return f'Fresh conversation in {cwd()}.'
    if low == '/cancel':
        n = 0
        while True:
            try:
                WORK.get_nowait()
                n += 1
            except queue.Empty:
                break
        return f'Dropped {n} queued message(s). A run already in flight still finishes.'
    if low.startswith('/autonomy'):
        parts = low.split()
        if len(parts) > 1 and parts[1] == 'off':
            with LOCK:
                ST['autonomy_until'] = 0
            save()
            return 'AUTONOMY off - back to confirm-gated.'
        mins = AUTONOMY_DEFAULT_MIN
        if len(parts) > 2 and parts[2].isdigit():
            mins = max(1, min(int(parts[2]), AUTONOMY_MAX_MIN))
        with LOCK:
            ST['autonomy_until'] = time.time() + mins * 60
            until = ST['autonomy_until']
        save()
        return (f'AUTONOMY on for {mins} min - I act without asking and report after. '
                f'Reverts at {time.strftime("%H:%M", time.localtime(until))} laptop time.')
    return None


def slow_work(text):
    """Runs on the worker thread: CONFIRM execution or a model turn."""
    low = text.strip().lower()

    if low == 'confirm':
        with LOCK:
            pend = ST.pop('pending', None) or {}
        save()
        if not pend or time.time() - pend.get('ts', 0) > CONFIRM_TTL:
            return 'Nothing pending to confirm (proposals expire after 15 min).'
        log(f'CONFIRM executing in {pend["cwd"]}: {pend["cmd"]}')
        out = powershell(pend['cmd'], pend['cwd'])
        return f'Ran: {pend["cmd"]}\n\n{out[:3000]}'

    with LOCK:
        runs = [t for t in ST.get('runs', []) if time.time() - t < 3600]
        if len(runs) >= MAX_RUNS_PER_HOUR:
            return f'Rate limit: {MAX_RUNS_PER_HOUR} runs/hour reached. Try again shortly.'
        runs.append(time.time())
        ST['runs'] = runs
    save()

    mode = 'AUTONOMY' if autonomy_on() else 'CONFIRM'
    reply, cost = run_claude(f'[Telegram from {owner()} | mode: {mode} | folder: {cwd()}]\n{text}')

    if not autonomy_on():
        m = re.search(r'^PROPOSE:\s*(.+)$', reply, re.M)
        if m:
            with LOCK:
                ST['pending'] = {'cmd': m.group(1).strip(), 'ts': time.time(), 'cwd': cwd()}
            save()
            reply += '\n\nReply CONFIRM to run that in PowerShell, or ignore it.'
    reply += f'\n[{mode}' + (f' | ${cost:.3f}]' if cost else ']')
    return reply


def worker():
    while True:
        text = WORK.get()
        stop = threading.Event()
        threading.Thread(target=typing, args=(stop,), daemon=True).start()
        keep_awake(True)
        started = time.time()
        try:
            reply = slow_work(text)
        except Exception as exc:                    # noqa: BLE001 - never kill the worker
            reply = f'Bridge error: {type(exc).__name__}: {exc}'
            log(reply)
        finally:
            stop.set()
            keep_awake(False)
        log(f'< ({time.time() - started:.0f}s) {reply[:160]}')
        send(reply)
        save()


# ---------------------------------------------------------------- main

def main():
    global CFG, ST, CLAUDE
    os.makedirs(S, exist_ok=True)
    single_instance()
    for f in (LOG, TRANSCRIPT):
        trim(f)

    CFG = load_env()
    if CFG.get('BOT_TOKEN', 'REPLACE_ME') == 'REPLACE_ME' or CFG.get('CHAT_ID', 'REPLACE_ME') == 'REPLACE_ME':
        log('not configured (BOT_TOKEN / CHAT_ID in bridge.env) - exiting')
        raise SystemExit(0)

    try:
        ST = json.load(open(STATE, encoding='utf-8'))
    except Exception:                               # noqa: BLE001 - fresh state is fine
        ST = {}

    CLAUDE = resolve_claude()
    if not CLAUDE:
        log('claude not found')
        send(f'{name()}: bridge is up but cannot find Claude Code on {socket.gethostname()}. '
             'Install it, or set CLAUDE_EXE in bridge.env to claude.exe.')
        raise SystemExit(1)
    rc, out, _ = run(CLAUDE + ['--version'], timeout=60)
    ST['claude_version'] = (out or '').strip().split()[0] if out.strip() else '?'
    log(f'started, claude={CLAUDE} version={ST["claude_version"]}')

    threading.Thread(target=worker, daemon=True).start()

    probe, _ = run_claude('Reply with exactly: ready', persist=False)
    if probe == AUTH_HELP:
        log('startup auth check FAILED')
        send(f'{name()} is up but NOT authenticated.\n\n' + AUTH_HELP)
    else:
        send(f'{name()} is up on {socket.gethostname()} ({power()}).\nFolder: {cwd()}\n/help for commands.')

    while True:
        res = api('getUpdates', {'offset': ST.get('offset', 0), 'timeout': 50,
                                 'allowed_updates': '["message"]'}, timeout=75)
        for upd in res.get('result') or []:
            with LOCK:
                ST['offset'] = upd['update_id'] + 1
            msg = upd.get('message') or {}
            text = (msg.get('text') or '').strip()
            frm = str((msg.get('from') or {}).get('id'))
            if not text:
                continue
            if frm != str(CFG['CHAT_ID']):
                log(f'ignored message from unauthorised id {frm}')
                continue
            log(f'> {text[:160]}')
            transcript(owner().upper(), text)

            age = time.time() - msg.get('date', time.time())
            if age > STALE_AFTER:
                # Telegram holds messages for 24h, so a sleeping laptop wakes up to a backlog.
                # Don't act on an instruction that may no longer be wanted.
                send(f'Skipped a message from {int(age // 60)} min ago (the laptop was probably asleep):\n'
                     f'"{text[:200]}"\nResend it if you still want it.')
                continue

            try:
                fast = fast_command(text)
            except Exception as exc:                # noqa: BLE001
                fast = f'Bridge error: {type(exc).__name__}: {exc}'
            if fast is not None:
                send(fast)
            else:
                WORK.put(text)
                ahead = WORK.qsize() - 1
                note = f' ({ahead} ahead of it)' if ahead > 0 else ''
                send(f'On it{note} - usually 1-3 min. /cancel drops the queue.')
            save()
        save()
        if not res:
            time.sleep(10)                          # offline or just woke up - back off


if __name__ == '__main__':
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:                        # noqa: BLE001 - exit non-zero so the task restarts us
        try:
            log(f'fatal: {type(exc).__name__}: {exc}')
        finally:
            sys.exit(1)
