"""보드 터미널: 보드가 직접 가진 tmux 서버(-L argus-web)에 띄우고, 브라우저의 xterm.js 로 칸 안에서 보여 준다.

- 사용자의 tmux(기본 서버)와 섞이지 않게 따로 띄운 서버다. 세션 하나 = tmux 세션 하나(창 하나).
- 서버 전체 환경 변수 ARGUS_WEB=1 을 두어, 그 안에서 뜬 Claude Code 를 훅이 이 터미널로 기록한다(tmux 와 같은
  TMUX_PANE 변수를 쓰므로 claims 로 가른다).
- 화면 읽기·입력은 tmux 구현을 그대로 쓴다(서버만 다르다). 브라우저 연결은 server.py 의 /api/term/… 웹소켓이
  `tmux attach` 를 PTY 로 띄워 이어 준다 — 서버를 다시 띄워도 tmux 안의 세션은 살아 있다.
"""
import os
import re
import time

from csl import terminals
from csl.terminals.tmux import Tmux, _bin, _pane, _tmux

SERVER = ["-L", "argus-web"]
SHELL_NAME = re.compile(r"shell-\d+")
BOARD_SHELL = re.compile(r"bterm-\d+")   # 보드의 터미널 칸(csl/boards.py) — 드로어 셸 탭과 따로
# 브라우저 화면에 맞춘 tmux 설정: 상태 줄 없음, 마우스(휠 스크롤), 넉넉한 기록, 마지막으로 쓴 화면 크기에 맞춤
OPTIONS = [("status", "off"), ("mouse", "on"), ("history-limit", "50000"), ("window-size", "latest"),
           ("escape-time", "10"), ("default-terminal", "xterm-256color"), ("focus-events", "on")]


class Web(Tmux):
    name = "web"
    label = "보드 터미널"
    env_keys = {"web_pane": "TMUX_PANE", "web": "ARGUS_WEB"}
    inner = True
    auto_default = False   # 새 세션의 기본 터미널로 저절로 고르지 않는다(새 세션 창에서 고른다)

    def _t(self, *args, handle=None, timeout=6, stdin=None):
        return _tmux(*args, timeout=timeout, stdin=stdin, server=SERVER)

    def claims(self, environ):
        return environ.get("ARGUS_WEB") == "1"

    def handle_of(self, term):
        h = (term or {}).get("web_pane")
        return h if self.valid(h) else None

    def remember(self, term, handle):
        return dict(term, backend=self.name, web_pane=handle)

    def switch(self, handle):
        return False   # 바깥 앱이 없다 — 보드가 칸 안의 터미널을 연다

    def activate(self):
        return False

    def _setup(self):
        for k, v in OPTIONS:
            self._t("set-option", "-g", k, v)
        self._t("set-environment", "-g", "ARGUS_WEB", "1")
        # 에이전트 팀은 팀장 창 오른쪽에 팀원 창을 세로로 쌓는다. 창 크기는 마지막에 붙은 화면(window-size latest — 칸 안의
        # 좁은 터미널 등)을 따르는데, 좁아질 때 팀원 쪽 폭은 그대로 두고 팀장 창만 줄여 9칸까지 찌그러졌다 — 입력칸 경계선이
        # 잘려 보드가 입력칸을 못 찾고 팀원 목록을 「선택 창」으로 읽어 보내지 않았다(11-24). 크기가 바뀔 때마다 팀장 창이
        # 절반을 갖는 배치로 다시 맞춘다(창이 하나면 그대로)
        self._t("set-option", "-gw", "main-pane-width", "50%")
        self._t("set-hook", "-g", "window-resized",
                "if-shell -F '#{>:#{window_panes},1}' 'select-layout main-vertical'")
        # 서버를 처음 띄운 쪽(예전엔 Claude 세션 안의 보드 서버)의 세션 변수가 전역 환경에 남아 있으면 지운다 — 새 세션이 물려받지 않게
        r = self._t("show-environment", "-g")
        for line in (r.stdout.splitlines() if r else []):
            name = line.split("=", 1)[0].lstrip("-")
            if name != "ARGUS_WEB" and terminals.session_env(name):
                self._t("set-environment", "-g", "-u", name)

    def create(self, cwd, title, command):
        name = "%s-%d" % ((re.sub(r"[^\w\-]+", "-", title or "").strip("-")[:40] or "claude"), int(time.time() * 1000) % 10**7)
        # 서버가 없으면 첫 세션이 서버를 띄운다 — 설정·환경 변수는 그 셸이 뜨기 전에 넣어야 해서 -e 로도 준다
        r = self._t("new-session", "-d", "-P", "-F", "#{pane_id}", "-c", cwd, "-s", name, "-x", "160", "-y", "48",
                    "-e", "ARGUS_WEB=1", timeout=15)
        handle = r.stdout.strip() if r else ""
        if not self.valid(handle):
            return None, "보드 터미널(tmux)을 열지 못했습니다"
        self._setup()
        if not (self.write(handle, command) and self.write(handle, "\r")):
            return None, "보드 터미널에 명령을 입력하지 못했습니다"
        return handle, None

    def attach_argv(self, handle):
        """보드가 가진 서버라 그 세션에 바로 붙는다(다른 터미널이 보고 있지 않다)."""
        b, name = _bin(), self.session_of(handle)
        if not b:
            return None, "tmux 가 없습니다"
        if not name:
            return None, "보드 터미널이 닫혔습니다"
        self._setup()   # 설정을 넣기 전에 띄운 서버에도(배치 고정 훅 등)
        return [b, "-u"] + SERVER + ["attach-session", "-t", "=" + name], None

    def release(self, argv):
        pass   # 보드 터미널 세션 자체에 붙었다 — 떼기만 하고 세션은 둔다

    def grow(self, handle, rows):
        """창을 잠깐 rows 줄로 늘린다 — 칸 안의 작은 터미널에 맞춰 줄어든 창에서 Claude Code 화면이 높이를 넘으면 입력칸이
        화면 밑으로 잘려 보드가 보낸 글을 확인할 수 없다. 이미 그만큼 높으면 그대로. 늘렸으면 True(되돌리기는 ungrow)."""
        if not self.valid(handle):
            return False
        r = self._t("display-message", "-p", "-t", _pane(handle), "#{window_height}")
        h = r.stdout.strip() if r else ""
        if not h.isdigit() or int(h) >= rows:
            return False
        return bool(self._t("resize-window", "-t", _pane(handle), "-y", str(rows)))

    def ungrow(self, handle):
        """grow 를 되돌린다 — 다시 마지막에 붙은 화면 크기를 따른다(window-size latest)."""
        if self.valid(handle):
            self._t("resize-window", "-A", "-t", _pane(handle))   # resize-window 은 window-size 를 manual 로 바꾼다 — 그 뒤에 푼다
            self._t("set-option", "-wu", "-t", _pane(handle), "window-size")

    def session_of(self, handle):
        """그 창이 든 tmux 세션 이름(브라우저가 붙을 대상). 없으면 None."""
        r = self.valid(handle) and self._t("display-message", "-p", "-t", _pane(handle), "#{session_name}")
        return r.stdout.strip() if r else None

    # ---------------------------------------------------------- 셸 탭(오른쪽 터미널 드로어)
    # Claude 세션과 같은 서버에 「shell-」 이름으로 그냥 로그인 셸을 띄운다. 보드를 새로고침하거나 서버를 다시 띄워도 남는다
    def shells(self):
        """[{name, created, path, command}] 만든 순서. 서버가 없으면 []."""
        r = self._t("list-sessions", "-F", "#{session_name}\t#{session_created}\t#{pane_current_path}\t#{pane_current_command}")
        out = []
        for line in (r.stdout.splitlines() if r else []):
            x = line.split("\t")
            if len(x) == 4 and SHELL_NAME.fullmatch(x[0]):
                out.append({"name": x[0], "created": int(x[1]) if x[1].isdigit() else 0, "path": x[2], "command": x[3]})
        return sorted(out, key=lambda x: (x["created"], x["name"]))

    def has_shell(self, name):
        return bool(SHELL_NAME.fullmatch(name or "")) and any(x["name"] == name for x in self.shells())

    def new_shell(self, cwd=None):
        cwd = cwd if cwd and os.path.isdir(cwd) else os.path.expanduser("~")
        name = "shell-%d" % (int(time.time() * 1000) % 10**9)
        if not self._t("new-session", "-d", "-c", cwd, "-s", name, "-x", "120", "-y", "36", "-e", "ARGUS_WEB=1", timeout=15):
            return None
        self._setup()
        return name

    # ---------------------------------------------------------- 보드의 터미널 칸(csl/boards.py)
    def board_shells(self):
        r = self._t("list-sessions", "-F", "#{session_name}")
        return [n for n in (r.stdout.split() if r else []) if BOARD_SHELL.fullmatch(n)]

    def has_board_shell(self, name):
        return bool(BOARD_SHELL.fullmatch(name or "")) and name in self.board_shells()

    def new_board_shell(self, cwd=None):
        cwd = cwd if cwd and os.path.isdir(cwd) else os.path.expanduser("~")
        name = "bterm-%d" % (int(time.time() * 1000) % 10**9)
        if not self._t("new-session", "-d", "-c", cwd, "-s", name, "-x", "120", "-y", "36", "-e", "ARGUS_WEB=1", timeout=15):
            return None
        self._setup()
        return name

    def kill_board_shell(self, name):
        return self.has_board_shell(name) and bool(self._t("kill-session", "-t", "=" + name))

    def kill_shell(self, name):
        return self.has_shell(name) and bool(self._t("kill-session", "-t", "=" + name))

    def close(self, handle):
        name = self.session_of(handle)
        if not name:
            return True
        return bool(self._t("kill-session", "-t", name))

    # ---------------------------------------------------------- 에이전트 팀 팀원 창 떼어 내기
    # 에이전트 팀(teammateMode tmux)은 팀원을 팀장 창을 쪼갠 칸에 띄운다. 칸 안의 좁은 보드 터미널에서는 팀장 쪽이 30칸 안팎으로
    # 찌그러져 질문 창·선택지·입력칸이 접히고 잘려, 보내기·답하기가 자꾸 막혔다(12-10 Dream: 팀장 29칸). 팀원은 보드가 팀장 칸 위
    # 탭으로 따로 보여 주므로 터미널에서 나란히 둘 필요가 없다 — 팀원 칸을 제 tmux 세션으로 옮겨 팀장이 창 전체를 쓰게 한다.
    # 칸 ID(%N)는 옮겨도 그대로라 팀장 Claude 가 팀원에게 보내기·종료(kill-pane)하는 것도, 보드의 팀원 탭도 그대로 된다(2.1.341 실측).
    # 팀원은 `… --agent-name <이름> …` 으로 시작한다(pane_start_command).
    _TEAMMATE_CMD = re.compile(r"\s--agent-name[= ]['\"]?([\w.\-]+)")

    def unsplit_teammates(self):
        """팀장 창을 함께 쓰는 팀원 칸을 저마다의 tmux 세션(team-<이름>-N)으로 옮긴다. 옮긴 수."""
        r = self._t("list-panes", "-a", "-F", "#{pane_id}\t#{window_panes}\t#{pane_start_command}")
        moved = 0
        for line in (r.stdout.splitlines() if r else []):
            pane, panes, cmd = (line.split("\t", 2) + ["", ""])[:3]
            m = self._TEAMMATE_CMD.search(cmd)
            if not m or not panes.isdigit() or int(panes) < 2 or not self.valid(pane):
                continue
            name = "team-%s-%d" % (re.sub(r"[^\w\-]+", "-", m.group(1))[:30].strip("-") or "mate", int(time.time() * 1000) % 10**7)
            w = self._t("new-session", "-d", "-P", "-F", "#{window_id}", "-s", name, "-x", "160", "-y", "48", "-e", "ARGUS_WEB=1")
            placeholder = w.stdout.strip() if w else ""
            if not placeholder.startswith("@"):
                continue
            if self._t("break-pane", "-d", "-s", pane, "-t", "=%s:" % name):
                moved += 1
            self._t("kill-window", "-t", placeholder)   # 자리 잡으려고 만든 빈 창 — 옮기지 못했으면 세션째 사라진다
        return moved


TERMINAL = Web
