"""manager 自身の再起動（restart-manager / restart-worker）。session-manager と review-manager で共有する。

manager が自分の /exit の後に監視を張る者がいなくなるので、manager から切り離した worker が watch の停止と
manager の idle を待ってから /exit を送り、シェルに戻ったら --resume で同じセッションを立ち上げ直す。
manager ごとに違うもの（blockers、復帰時のコマンド）は呼び出し側が渡す。
"""
import json
import os
import shlex
import subprocess
import sys
import time
import uuid

from . import herdr, launch, screen, supervisor, util
from .util import ago, emit, iso, local_hm, one_line

ARG = "restart"
# /exit を送り終えるまで watch を止めておく段階。止めずにいると、manager が読む前に終わるイベントを既出にして失う
HOLD_PHASES = ("pending", "exiting")
WATCH_STOP_SEC = 180
IDLE_SEC = 600
IDLE_POLL_SEC = 5
# /exit が作業中に届くと、ターンが終わるまで待ってから終わる
EXIT_SEC = 300
RESUME_SEC = 180


def plugin_name():
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".claude-plugin", "plugin.json"),
                  encoding="utf-8") as f:
            return json.load(f)["name"]
    except (OSError, ValueError, KeyError):
        return "herdr-dispatch"


def restart_command(script):
    """MANAGER_OUTDATED の restart= に載せる、manager が自分で実行する再起動のコマンド。"""
    return f"python3 {shlex.quote(os.path.abspath(script))} restart-manager"


def resume_command(manager_cli, skill, cwd, sid, mode):
    args = launch.claude_args(resume=sid, permission_mode=mode) + [f"/{plugin_name()}:{skill} {ARG}"]
    # launch.template は manager が起こすセッションの形で、ラッパー向けの細工を含みうるので使わない
    return launch.build_command({"template": "cd {cwd} && {cli} {args}", "cli": manager_cli}, cwd, args)


def is_active(st):
    r = st.get("restart") or {}
    return (r.get("phase") in HOLD_PHASES and time.time() < r.get("hold_until", 0)
            and supervisor.pid_alive(r.get("worker_pid")))


def common_blockers(st, pane, sid):
    """(理由, --force で越えられるか) の一覧のうち、どの manager にも共通するもの。"""
    out = []
    if not pane or not sid:
        out.append(("manager のペインかセッション ID を Herdr から引けない", False))
    if is_active(st):
        out.append((f"再起動が進行中（{st['restart']['phase']}）", False))
    return out


def status_line(r):
    detail = f"・{r['detail']}" if r.get("detail") else ""
    return (f"manager の再起動: {r.get('phase')}（{local_hm(r.get('at'))}・{ago(r.get('at'))}{detail}）"
            f"  ログ {r.get('log')}")


def manager_pane(live):
    pane = os.environ.get("HERDR_PANE_ID")
    sid = next((s for s, v in live.items() if v.get("pane_id") == pane), None) if pane else None
    return pane, sid


def request(s, state_dir, script, repo_root, blockers, build_command, force, dry_run):
    """restart-manager の本体。blockers(st, live, pane, sid) は common_blockers に manager 固有の理由を足して返し、
    build_command(pane, sid) は復帰時に打つコマンドを返す。"""
    live = herdr.live_sessions()
    pane, sid = manager_pane(live)
    command = build_command(pane, sid)
    log_path = os.path.join(state_dir, "restart.log")
    with s.txn() as st:
        found = blockers(st, live, pane, sid)
        blocking = [w for w, forcible in found if not (forcible and force)]
        if dry_run:
            json.dump({"pane": pane, "session": sid, "command": command, "blockers": [w for w, _ in found],
                       "blocking": blocking}, sys.stdout, ensure_ascii=False, indent=1)
            print()
            return
        if blocking:
            emit("RESTART_BLOCKED", reasons=json.dumps(blocking, ensure_ascii=False))
            return
        rid = uuid.uuid4().hex[:8]
        st["restart"] = {
            "id": rid, "phase": "pending", "pane": pane, "session": sid, "name": (herdr.agent_get(pane) or {}).get("name"),
            "command": command, "at": iso(), "log": log_path, "worker_pid": None,
            "hold_until": time.time() + WATCH_STOP_SEC + IDLE_SEC + EXIT_SEC + 60,
        }
    with open(log_path, "a", encoding="utf-8") as log_file:
        # manager が /exit したときに止められないよう、このプロセスの子のままにせずセッションごと切り離す。
        # このプロセスがすぐ終わるので、worker の親は launchd になる。macOS には setsid コマンドが無い
        p = subprocess.Popen([sys.executable, os.path.abspath(script), "--repo-dir", repo_root,
                              "--state-dir", state_dir, "restart-worker", rid],
                             cwd=repo_root, start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=log_file, stderr=subprocess.STDOUT)
    with s.txn() as st:
        if (st.get("restart") or {}).get("id") == rid:
            st["restart"]["worker_pid"] = p.pid
    emit("RESTARTING", pane=pane, session=sid, worker=p.pid, log=log_path)


def log(msg):
    print(f"{iso()} {msg}", flush=True)


def set_phase(s, rid, **kw):
    with s.txn() as st:
        r = st.get("restart")
        if r and r.get("id") == rid:
            r.update(**kw)


def wait_manager_idle(pane, sid):
    """manager のターンが終わり、idle が続くのを待つ。watch の STOPPED の通知で一度起きるので、1 回の idle では送らない。
    None か中止の理由を返す。"""
    deadline = time.time() + IDLE_SEC
    last = None
    while time.time() < deadline:
        a = herdr.agent_get(pane) or {}
        if herdr.session_of(a) != sid:
            return f"ペインのセッションが替わった（{herdr.session_of(a)}）"
        cur = (a.get("agent_status"), a.get("state_change_seq"))
        if cur[0] in ("idle", "done") and cur == last:
            return None
        last = cur
        time.sleep(IDLE_POLL_SEC)
    return f"{IDLE_SEC} 秒待っても idle にならない（{last and last[0]}）"


def input_box_busy(pane):
    text, sugg = screen.input_box(pane)
    return bool(text) and not sugg


def abort(s, rec, reason, status_command):
    """/exit を送る前の中止。止めた watch を manager に張り直させる。"""
    log(f"中止: {reason}")
    set_phase(s, rec["id"], phase="aborted", detail=reason)
    if input_box_busy(rec["pane"]):
        log("入力欄に文字があるので manager へ知らせない")
        return
    ok, res = herdr.call("agent", "prompt", rec["pane"],
                         f"（restart-manager）再起動を中止した: {reason}。{status_command} で状況を見て、監視を張り直す。")
    log(f"manager へ知らせた: ok={ok}" + ("" if ok else f" {res}"))


def run_worker(s, rid, shell_prompt_regex, status_command):
    rec = s.load().get("restart") or {}
    if rec.get("id") != rid:
        log(f"再起動の記録が {rec.get('id')} に替わっている。{rid} は進めない")
        return
    pane, sid = rec["pane"], rec["session"]
    log(f"開始: pane={pane} session={sid}")
    try:
        sup_pid = (s.load().get("supervisor") or {}).get("pid")
        if not util.wait_until(lambda: not supervisor.pid_alive(sup_pid), WATCH_STOP_SEC):
            log(f"watch（pid {sup_pid}）が {WATCH_STOP_SEC} 秒で止まらない。そのまま進む")
        reason = wait_manager_idle(pane, sid)
        if reason:
            return abort(s, rec, reason, status_command)
        if input_box_busy(pane):
            return abort(s, rec, "manager の入力欄に文字がある（ユーザーの打ちかけを消さない）", status_command)
        set_phase(s, rid, phase="exiting")
        ok, res = herdr.call("agent", "prompt", pane, "/exit")
        if not ok:
            return abort(s, rec, f"/exit を送れない: {res}", status_command)
        if not util.wait_until(lambda: not (herdr.pane_get(pane) or {}).get("agent")
                               and screen.at_prompt(pane, shell_prompt_regex)[0], EXIT_SEC):
            log("シェルに戻らない")
            set_phase(s, rid, phase="failed", detail=f"/exit の後 {EXIT_SEC} 秒でシェルに戻らない")
            return
        set_phase(s, rid, phase="resuming")
        log(f"再開: {rec['command']}")
        outcome, detail = launch.run_until_agent(pane, rec["command"], RESUME_SEC, shell_prompt_regex)
        if outcome != "agent":
            log(f"再開に失敗: {outcome} {detail}")
            set_phase(s, rid, phase="failed", detail=f"再開に失敗（{outcome}）: {one_line(str(detail))[-120:]}")
            return
        got, _ = launch.wait_session(pane, detail)
        if got != sid:
            log(f"セッション ID が違う: {got}")
            set_phase(s, rid, phase="failed", detail=f"再開したセッションが {got}（期待 {sid}）")
            return
        if rec.get("name"):
            launch.name_agent(pane, rec["name"], alternatives=False)
        set_phase(s, rid, phase="done", ended_at=iso())
        log("完了")
    # 切り離したプロセスの例外は誰も見ないので、status に出る記録へ残してから落とす
    except Exception as e:  # noqa: BLE001
        log(f"例外: {e!r}")
        set_phase(s, rid, phase="failed", detail=f"例外: {one_line(repr(e))[:120]}")
        raise
