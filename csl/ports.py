"""세션이 띄운 서버의 포트: 그 세션 아래(보드 터미널 창, 아니면 Claude Code 프로세스)에서 도는 프로세스가 열어 둔 TCP 포트.

10초마다 한 번 프로세스 목록(ps)·여는 포트(lsof)·보드 터미널 창의 첫 프로세스(tmux)를 한꺼번에 읽어 두고, 보드 상태를
그릴 때는 그 값을 세션마다 나눠 쓴다(요청마다 하위 프로세스를 띄우지 않게). 세션 프로세스(claude·codex·셸) 자신이 연 포트는
빼고 그 아래 프로세스(개발 서버 등)만 본다.

부모를 떠나 따로 도는 서버(tmux new-session -d·nohup·disown 으로 띄워 launchd 밑으로 간 것)와 Codex 공용 백그라운드
서버(app-server 데몬)가 실행한 명령은 세션 아래에 없다. 그런 포트는 그 프로세스(없으면 부모들)의 환경 변수에 에이전트가 명령마다
넣어 주는 세션 ID(Codex CODEX_THREAD_ID · Claude Code CLAUDE_CODE_SESSION_ID)로 세션을 찾는다. 환경 변수는 그 두 값만 읽고
나머지(토큰 등)는 남기지 않는다.
"""
import os
import re
import subprocess
import threading
import time

from csl.terminals import web as web_term
from csl.terminals.tmux import _tmux

EVERY = 10
_snap = {"children": {}, "listen": {}, "comm": {}, "panes": {}, "owner": {}, "at": 0}
OWNER_KEYS = ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID")   # 앞의 것이 먼저(Codex 를 Claude 세션의 셸에서 띄운 경우 등)
_OWNER_RE = re.compile(r"(?:^|\s)(%s)=([\w-]{8,64})(?=\s|$)" % "|".join(OWNER_KEYS))
_AGENT_COMM = re.compile(r"^(claude|codex|\d+\.\d+\.\d+)$")   # 세션 프로세스 자신(Claude Code 는 버전 이름으로 보인다)
ANCESTORS = 6
_lock = threading.Lock()


def _run(args):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _owners(listen, parent, comm):
    """{세션 id: [포트를 연 pid …]} — 포트를 연 프로세스나 그 부모(ANCESTORS 단계까지)의 환경 변수에 적힌 세션 ID로.
    ps 한 번에 필요한 pid 만 읽는다. 보드 서버 자신·세션 프로세스(claude·codex)는 뺀다."""
    me, chains, want = os.getpid(), {}, set()
    for pid in listen:
        if pid == me or _AGENT_COMM.match(comm.get(pid) or ""):
            continue
        chain, p = [], pid
        while p and p > 1 and len(chain) < ANCESTORS:
            chain.append(p)
            p = parent.get(p)
        chains[pid] = chain
        want.update(chain)
    if not want:
        return {}
    env = {}
    for line in _run(["ps", "eww", "-o", "pid=,command=", "-p", ",".join(map(str, sorted(want)))]).splitlines():
        head, _, rest = line.strip().partition(" ")
        if head.isdigit():
            found = dict(m.groups() for m in _OWNER_RE.finditer(rest))
            sid = next((found[k] for k in OWNER_KEYS if found.get(k)), None)
            if sid:
                env[int(head)] = sid
    out = {}
    for pid, chain in chains.items():
        sid = next((env[p] for p in chain if p in env), None)
        if sid:
            out.setdefault(sid, []).append(pid)
    return out


def _read():
    children, comm, parent = {}, {}, {}
    for line in _run(["ps", "-axo", "pid=,ppid=,comm="]).splitlines():
        parts = line.split(None, 2)
        if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        pid, ppid = int(parts[0]), int(parts[1])
        children.setdefault(ppid, []).append(pid)
        parent[pid] = ppid
        comm[pid] = (parts[2] if len(parts) > 2 else "").rsplit("/", 1)[-1]
    listen, pid = {}, None
    for line in _run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpn"]).splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            host, _, port = line[1:].rpartition(":")
            if port.isdigit():
                listen.setdefault(pid, {}).setdefault(int(port), host.strip("[]"))
    panes = {}
    r = _tmux("list-panes", "-a", "-F", "#{pane_id} #{pane_pid}", server=web_term.SERVER)
    for line in (r.stdout.splitlines() if r else []):
        a, _, b = line.partition(" ")
        if b.isdigit():
            panes[a] = int(b)
    return {"children": children, "listen": listen, "comm": comm, "panes": panes, "owner": _owners(listen, parent, comm),
            "at": time.time()}


def refresh():
    snap = _read()
    with _lock:
        _snap.update(snap)


def _loop():
    while True:
        try:
            refresh()
        except Exception:  # noqa: BLE001 - 포트 보기가 서버를 죽이면 안 된다
            pass
        time.sleep(EVERY)


def start():
    threading.Thread(target=_loop, daemon=True).start()


def of_session(pane=None, pid=None, sid=None):
    """[{"port", "host", "cmd", "pid"}] 포트 순. pane: 보드 터미널 창 id(%N) — 있으면 그 창의 첫 프로세스 아래를,
    없으면 pid(세션 프로세스) 아래를 본다. sid: 그 세션 ID를 환경 변수에 가진 따로 도는 서버도 더한다. 모르면 []."""
    with _lock:
        children, listen, comm = _snap["children"], _snap["listen"], _snap["comm"]
        out = {}
        for p in (_snap["owner"].get(sid) or []) if sid else []:
            for port, host in (listen.get(p) or {}).items():
                out.setdefault(port, {"port": port, "host": host, "cmd": comm.get(p) or "", "pid": p})
        root = _snap["panes"].get(pane) if pane else None
        # 세션 프로세스 자신(IDE 연결 등)이 연 포트는 서버가 아니다 — 그 아래만. 보드 터미널 창은 셸 → claude·codex 순이라 두 단계를 뺀다
        skip = 1 if root else 0
        root = root or pid
        if not root:
            return [out[k] for k in sorted(out)]
        seen, stack = {root}, [(c, 1) for c in children.get(root, [])]
        while stack:
            p, depth = stack.pop()
            if p in seen:
                continue
            seen.add(p)
            stack.extend((c, depth + 1) for c in children.get(p, []))
            if depth <= skip:
                continue
            for port, host in (listen.get(p) or {}).items():
                out.setdefault(port, {"port": port, "host": host, "cmd": comm.get(p) or "", "pid": p})
    return [out[k] for k in sorted(out)]
