"""세션이 띄운 서버의 포트: 그 세션 아래(보드 터미널 창, 아니면 Claude Code 프로세스)에서 도는 프로세스가 열어 둔 TCP 포트.

10초마다 한 번 프로세스 목록(ps)·여는 포트(lsof)·보드 터미널 창의 첫 프로세스(tmux)를 한꺼번에 읽어 두고, 보드 상태를
그릴 때는 그 값을 세션마다 나눠 쓴다(요청마다 하위 프로세스를 띄우지 않게). 세션 프로세스(claude·codex·셸) 자신이 연 포트는
빼고 그 아래 프로세스(개발 서버 등)만 본다. 부모를 떠나 따로 도는 서버(nohup·disown 으로 띄워 launchd 밑으로 간 것)는
세션 것으로 알 수 없어 나오지 않는다.
"""
import subprocess
import threading
import time

from csl.terminals import web as web_term
from csl.terminals.tmux import _tmux

EVERY = 10
_snap = {"children": {}, "listen": {}, "comm": {}, "panes": {}, "at": 0}
_lock = threading.Lock()


def _run(args):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _read():
    children, comm = {}, {}
    for line in _run(["ps", "-axo", "pid=,ppid=,comm="]).splitlines():
        parts = line.split(None, 2)
        if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        pid, ppid = int(parts[0]), int(parts[1])
        children.setdefault(ppid, []).append(pid)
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
    return {"children": children, "listen": listen, "comm": comm, "panes": panes, "at": time.time()}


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


def of_session(pane=None, pid=None):
    """[{"port", "host", "cmd", "pid"}] 포트 순. pane: 보드 터미널 창 id(%N) — 있으면 그 창의 첫 프로세스 아래를,
    없으면 pid(세션 프로세스) 아래를 본다. 모르면 []."""
    with _lock:
        root = _snap["panes"].get(pane) if pane else None
        # 세션 프로세스 자신(IDE 연결 등)이 연 포트는 서버가 아니다 — 그 아래만. 보드 터미널 창은 셸 → claude·codex 순이라 두 단계를 뺀다
        skip = 1 if root else 0
        root = root or pid
        if not root:
            return []
        children, listen, comm = _snap["children"], _snap["listen"], _snap["comm"]
        out, seen, stack = {}, {root}, [(c, 1) for c in children.get(root, [])]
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
