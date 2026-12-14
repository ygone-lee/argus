"""확인 창 통로: Claude Code 의 PermissionRequest 훅 ↔ 보드.

권한 확인(Bash 실행 허용 등)·질문 창(AskUserQuestion)·계획 승인(ExitPlanMode)이 뜰 때 Claude Code 는 PermissionRequest 훅을
부른다. 보드의 훅(`hook.py --gate`, 동기)은 그 요청을 여기에 올리고 답을 기다린다. 보드에서 답하면 그 답을 구조화된 결정
(allow · updatedInput.answers · updatedPermissions · deny)으로 돌려줘 화면을 읽거나 키를 누르지 않고 답한다 — 화면 글자를
긁어 읽던 예전 방식은 Claude Code 가 창 모양을 바꿀 때마다 깨졌다(2.1.334·339·346).

실측(Claude Code 2.1.346):
- 훅이 기다리는 동안에도 터미널에는 같은 창이 뜬다. 터미널에서 먼저 답하면 그 답이 들어가고 훅은 끝난다(죽는다).
- 훅이 늦게 답해도 화면의 창이 닫히고 훅의 답이 들어간다.
그래서 훅은 짧게(POLL 초) 거듭 물어 오고, 한동안 물어 오지 않으면 그 요청은 끝난 것(터미널에서 답함)으로 본다.
보드 서버가 다시 떠서 요청을 잊었으면 훅이 같은 내용으로 다시 올린다. 훅이 없거나 끊긴 창은 예전처럼 화면으로 답한다.
"""
import threading
import time
import uuid

POLL = 6        # 훅이 한 번 기다리는 길이(초) — 서버가 답이 오면 바로 돌려준다
LIVE = POLL + 4  # 이 안에 물어 왔으면 훅이 살아 있다
KEEP = 3600     # 끝난 요청을 기억하는 시간

_cv = threading.Condition()
_reqs = {}


class Req:
    __slots__ = ("id", "sid", "tool", "input", "suggestions", "mode", "at", "polled", "inflight", "decision", "taken", "gone", "opts")

    def __init__(self, sid, tool, tool_input, suggestions, mode):
        self.id = uuid.uuid4().hex[:16]
        self.sid, self.tool, self.input = sid, tool, tool_input or {}
        self.suggestions, self.mode = suggestions or [], mode
        self.at = self.polled = time.time()
        self.inflight, self.decision, self.taken, self.gone = 0, None, None, False
        self.opts = None   # 보드에 보인 선택지 [(이름, 결정)] — 고른 번호를 같은 목록으로 푼다

    def alive(self, now=None):
        now = now or time.time()
        return not self.gone and self.taken is None and (self.inflight > 0 or now - self.polled < LIVE)


def open_req(sid, tool, tool_input, suggestions=None, mode=None):
    """훅이 올린 요청을 적는다. 같은 세션의 앞 요청은 끝난 것으로(창은 한 번에 하나). 요청 id."""
    with _cv:
        now = time.time()
        for k in [k for k, r in _reqs.items() if now - r.at > KEEP]:
            del _reqs[k]
        for r in _reqs.values():
            if r.sid == sid and not r.gone and r.taken is None:
                r.gone = True
        r = Req(sid, tool, tool_input, suggestions, mode)
        _reqs[r.id] = r
        _cv.notify_all()
        return r.id


def wait(rid, timeout=POLL):
    """훅이 답을 기다린다. {"decision": …} · {"gone": True}(끝난 요청 — 훅은 그만) · {"unknown": True}(서버가 잊음 — 다시 올린다)
    · {}(아직 — 다시 물어 온다)."""
    with _cv:
        r = _reqs.get(rid)
        if r is None:
            return {"unknown": True}
        r.inflight += 1
        r.polled = time.time()
        try:
            _cv.wait_for(lambda: r.decision is not None or r.gone, timeout)
        finally:
            r.inflight -= 1
            r.polled = time.time()
        if r.gone:
            return {"gone": True}
        if r.decision is not None:
            r.taken = time.time()
            _cv.notify_all()
            return {"decision": r.decision}
        return {}


def live(sid, tools=None):
    """그 세션에서 지금 답을 기다리는 요청(가장 최근 것) 또는 None. tools: 이 도구들만(None 이면 모두)."""
    with _cv:
        now = time.time()
        rs = [r for r in _reqs.values() if r.sid == sid and r.alive(now) and (tools is None or r.tool in tools)]
        return max(rs, key=lambda r: r.at) if rs else None


def seen(sid, tools=None, since=0):
    """그 세션에 since 뒤로 올라온 요청이 있었는지(살아 있든 끝났든) — 훅이 깔려 있어 화면 대신 이 통로를 믿어도 되는지."""
    with _cv:
        return any(r.sid == sid and r.at >= since and (tools is None or r.tool in tools) for r in _reqs.values())


def decide(rid, decision, timeout=5.0):
    """답을 넘긴다. 훅이 받아 갔으면 True — 못 받아 갔으면(그새 터미널에서 답해 훅이 끝남 등) 거둬들이고 False."""
    with _cv:
        r = _reqs.get(rid)
        if r is None or not r.alive():
            return False
        r.decision = decision
        _cv.notify_all()
        got = _cv.wait_for(lambda: r.taken is not None or r.gone, timeout)
        if not got or r.taken is None:
            r.decision = None
            return False
        return True


def drop(sid):
    """세션이 창에서 벗어났다(도구가 돌았다·새 요청·끝남) — 기다리던 요청을 끝낸다."""
    with _cv:
        for r in _reqs.values():
            if r.sid == sid and not r.gone and r.taken is None:
                r.gone = True
        _cv.notify_all()


# ---------------------------------------------------------------- 보드의 답 → 훅의 결정
def allow(updated_input=None, permissions=None):
    d = {"behavior": "allow"}
    if updated_input is not None:
        d["updatedInput"] = updated_input
    if permissions:
        d["updatedPermissions"] = permissions
    return d


def deny(message, interrupt=True):
    return {"behavior": "deny", "message": message, "interrupt": interrupt}


def ask_answers(questions, answers):
    """보드의 답([{choices:[1-기반], other}]) → AskUserQuestion 의 answers({질문 글: 답}). 여러 개는 「, 」로 잇는다."""
    out = {}
    for q, a in zip(questions, answers):
        opts = q.get("options") or []
        labels = [opts[c - 1]["label"] for c in sorted({int(c) for c in a.get("choices") or []}) if 1 <= c <= len(opts)]
        other = " ".join((a.get("other") or "").split())
        out[q["question"]] = ", ".join(labels + ([other] if other else []))
    return out


DECLINE = ("The user chose not to answer these questions in the dialog and wants to talk about them first. "
           "Stop here and wait for their next message.")
REFUSE = "The user declined this from the Argus board."

# 계획 승인(ExitPlanMode) — 고르면 그 권한 모드로 바꾸고 계획대로 진행한다. 터미널 창의 선택지는 설정마다 다르다(auto mode
# 를 쓸 수 있는지 등 — 훅 입력에는 없다). 그래서 화면에서 「이름」만 읽어 뜻(모드)으로 풀고, 결정은 훅으로 넘긴다. 화면을 못
# 읽으면 아래 목록. 「No / Tell Claude what to change」는 거절 — 하고 싶은 말은 보드 입력창에 쓴다
PLAN_OPTIONS = [
    ("Yes, and auto-accept edits", "acceptEdits"),
    ("Yes, manually approve edits", "default"),
    ("No, keep planning", "deny"),
]
KEEP_PLANNING = "The user wants to keep planning. Stop and wait for their feedback on the plan."


def plan_choice(label):
    """계획 승인 창의 선택지 이름 → 권한 모드 · "deny" · None(모르는 줄)."""
    s = (label or "").lower()
    if s.startswith("no") or "tell claude" in s or "keep planning" in s:
        return "deny"
    if not s.startswith("yes"):
        return None
    if "auto mode" in s:
        return "auto"
    if "bypass" in s:
        return "bypassPermissions"
    if "accept edits" in s or "auto-accept" in s:
        return "acceptEdits"
    if "manual" in s or "ask each time" in s or "default" in s:
        return "default"
    return None


def _rule_text(s):
    """permission_suggestions 한 항목 → 사람이 읽을 글."""
    if s.get("type") == "setMode":
        return "%s 모드로 바꾸기" % s.get("mode")
    if s.get("type") == "addDirectories":
        return "폴더 허용: " + ", ".join(s.get("directories") or [])
    rules = s.get("rules") or []
    return ", ".join("%s(%s)" % (r.get("toolName"), r.get("ruleContent")) if r.get("ruleContent") else str(r.get("toolName"))
                     for r in rules)


def _head(r):
    """창 머리에 보일 줄들 — 도구와 그 도구가 하려는 일."""
    inp = r.input if isinstance(r.input, dict) else {}
    head = [r.tool]
    for k in ("description", "command", "file_path", "path", "url", "pattern", "query", "prompt"):
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            head += [ln for ln in v.strip().splitlines()[:12]]
    if len(head) == 1 and inp:
        import json
        head.append(json.dumps(inp, ensure_ascii=False)[:400])
    return head


def view(r, screen_labels=None):
    """보드 🔐 카드에 보일 창 — 화면에서 읽던 것과 같은 모양 {"head", "options": [{n, label, hint, on}], "gate": id}.
    screen_labels: 계획 승인 창에서 화면으로 읽은 선택지 이름(뜻을 알 수 있는 것만 쓴다)."""
    if r.tool == "ExitPlanMode":
        plan = (r.input or {}).get("plan") or ""
        opts = [(label, plan_choice(label)) for label in screen_labels or []]
        opts = [(label, c) for label, c in opts if c]
        if not any(c != "deny" for _, c in opts):
            opts = PLAN_OPTIONS
        r.opts = [(label, deny(KEEP_PLANNING) if c == "deny" else allow(permissions=[{"type": "setMode", "mode": c, "destination": "session"}]))
                  for label, c in opts]
        head = ["계획 승인"] + plan.strip().splitlines()[:40]
    else:
        r.opts = [("Yes", allow())]
        if r.suggestions:
            r.opts.append(("Yes, and don't ask again — " + " · ".join(_rule_text(s) for s in r.suggestions), allow(permissions=r.suggestions)))
        r.opts.append(("No", deny(REFUSE)))
        head = _head(r)
    return {"head": head, "options": [{"n": i + 1, "label": label, "hint": "", "on": i == 0} for i, (label, _) in enumerate(r.opts)],
            "gate": r.id}


def pick(r, n, label=None):
    """🔐 카드에서 고른 번호 → 결정. 보드에 보인 목록(view)과 이름이 다르거나 모르는 번호면 None."""
    opts = r.opts or []
    if not 1 <= n <= len(opts) or (label and opts[n - 1][0] != label):
        return None
    return opts[n - 1][1]
