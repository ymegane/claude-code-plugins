import contextlib
import io
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
from hdlib import config, herdr  # noqa: E402
from hdlib import launch as hlaunch  # noqa: E402
import rm  # noqa: E402
import sm  # noqa: E402
from sources import gh_review_requests as src  # noqa: E402


def make_cfg(over=None):
    return config.Config(config.deep_merge(config.BUILTIN, over or {}), "/nonexistent/config.json", "/repo", "o/r", True)


class FeedbackTest(unittest.TestCase):
    def pr(self, reviews=(), comments=()):
        return {"reviews": {"nodes": list(reviews)}, "comments": {"nodes": list(comments)}}

    def review(self, who, state, body="", ncom=0, at="2026-01-01T00:00:00Z"):
        return {"id": f"{who}-{state}", "author": {"login": who}, "state": state, "submittedAt": at,
                "body": body, "comments": {"totalCount": ncom}}

    def test_kinds(self):
        pr = self.pr([
            self.review("alice", "APPROVED"),
            self.review("bob", "COMMENTED", ncom=2),
            self.review("bob", "COMMENTED"),
            self.review("me", "CHANGES_REQUESTED"),
            self.review("coderabbitai", "COMMENTED", body="**Actionable comments posted: 3**"),
            self.review("coderabbitai", "COMMENTED", body="スレッド内の返答"),
            self.review("github-actions", "COMMENTED", body="bot"),
        ], [{"id": "c1", "author": {"login": "carol"}, "createdAt": "2026-01-02T00:00:00Z", "body": "x"}])
        ev = sm.feedback_events(pr, "me", "coderabbitai", {"github-actions"})
        self.assertEqual(sorted(e["kind"] for e in ev), ["approved", "coderabbit", "comment", "review_comment"])

    def ci_comment(self, who, body, typename="Bot", edited=None):
        return {"id": f"c-{who}", "author": {"login": who, "__typename": typename},
                "createdAt": "2026-01-01T00:00:00Z", "lastEditedAt": edited, "body": body}

    def test_ci_review_marker(self):
        """bot が書いたマーカー付きのコメントだけを、ignored_authors でも ci_review として数える。"""
        marker = "<!-- ci-review -->"
        pr = self.pr(comments=[
            self.ci_comment("github-actions", f"{marker}\n## レビュー"),
            self.ci_comment("github-actions", "⏳ プレビュー環境の空き待ち"),
            self.ci_comment("mallory", f"{marker}\n偽のレビュー", typename="User"),
        ])
        ev = sm.feedback_events(pr, "me", "coderabbitai", {"github-actions"}, (marker,))
        self.assertEqual([(e["by"], e["kind"]) for e in ev], [("github-actions", "ci_review"), ("mallory", "comment")])
        # マーカーを設定しなければ従来どおり ignored_authors で外れる
        ev = sm.feedback_events(pr, "me", "coderabbitai", {"github-actions"})
        self.assertEqual([e["by"] for e in ev], ["mallory"])

    def test_ci_review_uses_last_edit(self):
        """push のたびに書き換わるので、編集日時を新しさにも既出判定のキーにも使う。"""
        marker = "<!-- ci-review -->"
        first = sm.feedback_events(self.pr(comments=[self.ci_comment("github-actions", marker)]),
                                   "me", None, set(), (marker,))[0]
        edited = sm.feedback_events(
            self.pr(comments=[self.ci_comment("github-actions", marker, edited="2026-01-03T00:00:00Z")]),
            "me", None, set(), (marker,))[0]
        self.assertEqual(first["at"], "2026-01-01T00:00:00Z")
        self.assertEqual(edited["at"], "2026-01-03T00:00:00Z")
        self.assertNotEqual(first["id"], edited["id"])

    def test_trust(self):
        fb = config.BUILTIN["session_manager"]["feedback"]
        self.assertTrue(sm.is_trusted({"kind": "comment", "by": "alice", "assoc": "MEMBER"}, fb))
        self.assertTrue(sm.is_trusted({"kind": "coderabbit", "by": "coderabbitai", "assoc": "NONE"}, fb))
        self.assertFalse(sm.is_trusted({"kind": "comment", "by": "stranger", "assoc": "NONE"}, fb))
        self.assertTrue(sm.is_trusted({"kind": "comment", "by": "stranger", "assoc": "NONE"},
                                      {**fb, "trusted_authors": ["stranger"]}))
        self.assertTrue(sm.is_trusted({"kind": "comment", "by": "github-actions", "assoc": "NONE", "bot": True}, fb))

    def test_count_untrusted_counts_all_nodes(self):
        """対応を要するイベントに絞らず数える。DISMISSED や本文の無い review、ignored_authors の人も読まれうる。"""
        fb = config.BUILTIN["session_manager"]["feedback"]

        def node(login, assoc, typename="User", **kw):
            return {"author": {"login": login, "__typename": typename}, "authorAssociation": assoc, **kw}
        pr = {"reviews": {"totalCount": 3, "nodes": [
                  node("stranger", "NONE", state="DISMISSED", body=""),
                  node("alice", "MEMBER", state="APPROVED"),
                  node("me", "OWNER", state="COMMENTED")]},
              "comments": {"totalCount": 3, "nodes": [
                  node("github-actions", "NONE", "Bot"),
                  node("vercel", "NONE"),
                  {"author": None, "authorAssociation": "NONE"}]}}
        # stranger・ignored_authors に名のある人（vercel を名乗る User）・削除されたアカウント
        self.assertEqual(sm.count_untrusted(pr, "me", fb), 3)
        self.assertEqual(sm.count_untrusted({**pr, "comments": {**pr["comments"], "totalCount": 99}}, "me", fb), "unknown")

    def test_poll_separates_untrusted(self):
        sm.CFG = make_cfg()
        pr = {"number": 7, "headRefName": "feat/x", "title": "t", "reviews": {"nodes": []}, "comments": {"nodes": [
            {"id": "c1", "author": {"login": "alice"}, "authorAssociation": "MEMBER", "createdAt": "2026-01-01T00:00:00Z"},
            {"id": "c2", "author": {"login": "stranger"}, "authorAssociation": "NONE", "createdAt": "2026-01-02T00:00:00Z"},
        ]}}
        def poll(pr):
            gh = types.SimpleNamespace(returncode=0, stdout=sm.json.dumps({"data": {"search": {"nodes": [pr]}}}), stderr="")
            with mock.patch.dict(os.environ, {"HERDR_ENV": "0"}), \
                    mock.patch.object(sm.subprocess, "run", lambda *a, **k: gh), mock.patch.object(sm, "load_index", lambda *a: {}):
                return dict(sm.poll(types.SimpleNamespace(state_dir="/nonexistent"), "me"))
        items = poll(pr)
        self.assertEqual(sorted(items), ["7@c1", "untrusted:7@c2"])
        self.assertIn("by=alice ", items["7@c1"])
        self.assertIn(" untrusted=1 ", items["7@c1"])
        self.assertTrue(items["untrusted:7@c2"].startswith("UNTRUSTED_FEEDBACK #7 events=1 by=stranger"))
        # 取得の上限を超えて古い書き込みが残っていれば数えきれない。restore は外部の書き込みがあるものとして扱う
        items = poll({**pr, "comments": {**pr["comments"], "totalCount": 80}})
        self.assertIn(" untrusted=unknown ", items["7@c1"])
        self.assertEqual(sm.restore_mode("auto", "review", "auto", items["7@c1"]), "default")

    def test_restore_mode(self):
        clean, dirty = "FEEDBACK #7 … untrusted=0 title=\"t\"", "FEEDBACK #7 … untrusted=2 title=\"t\""
        self.assertEqual(sm.restore_mode("bypassPermissions", "review", "auto", clean), "auto")
        self.assertEqual(sm.restore_mode("bypassPermissions", "review", "bypassPermissions", clean), "default")
        self.assertEqual(sm.restore_mode("auto", "review", "auto", clean), "auto")
        self.assertEqual(sm.restore_mode("auto", "review", "auto", dirty), "default")
        self.assertEqual(sm.restore_mode("plan", "review", "auto", dirty), "plan")
        # untrusted の無い行（手で書いた行など）は外部の書き込みがあるものとして扱う
        self.assertEqual(sm.restore_mode("auto", "review", "auto", "FEEDBACK #7"), "default")
        self.assertEqual(sm.restore_mode("bypassPermissions", "resume", "auto"), "bypassPermissions")


class TranscriptTest(unittest.TestCase):
    def test_fold_and_interruption(self):
        st = sm.empty_fold_state()
        lines = [
            {"type": "user", "entrypoint": "cli", "cwd": "/w", "gitBranch": "feat/x", "timestamp": "t1",
             "message": {"content": "やって"}},
            {"type": "pr-link", "prRepository": "o/r", "prNumber": 5},
            {"type": "pr-link", "prRepository": "other/r", "prNumber": 6},
            {"type": "assistant", "timestamp": "t2",
             "message": {"content": [{"type": "tool_use", "name": "Bash"}]}},
            {"type": "user", "isMeta": True, "message": {"content": "meta"}},
        ]
        for d in lines:
            sm.fold_line(st, d, "o/r")
        self.assertEqual((st["entrypoint"], st["branch"], st["prs"], st["messages"]), ("cli", "feat/x", [5], 2))
        self.assertEqual(sm.interruption(st), "mid_tool")

    def test_rank_prefers_branch_then_dedicated(self):
        rows = [
            {"session_id": "plan", "prs": [1, 2, 3, 4], "branch": "main", "last_activity": "3"},
            {"session_id": "dedicated", "prs": [4], "branch": "feat/a", "last_activity": "1"},
            {"session_id": "branch", "prs": [], "branch": "feat/b", "last_activity": "2"},
        ]
        self.assertEqual([r["session_id"] for r in sm.rank_for_pr(rows, 4, "feat/b")], ["branch", "dedicated", "plan"])


class SourceDecideTest(unittest.TestCase):
    def test_decide(self):
        d = {"isDraft": False, "author": {"login": "a"}, "headRefOid": "h2"}
        self.assertEqual(src.decide(d, [], "me")[0], "review")
        self.assertEqual(src.decide(d, [{"id": 1, "state": "PENDING", "commit_id": "h2"}], "me")[0], "skip")
        self.assertEqual(src.decide(d, [{"id": 1, "state": "PENDING", "commit_id": "h1"}], "me")[0], "re-review")
        self.assertEqual(src.decide(d, [{"state": "COMMENTED", "commit_id": "h1", "submitted_at": "x"}], "me")[0],
                         "re-review")
        self.assertEqual(src.decide(d, [{"state": "COMMENTED", "commit_id": "h2", "submitted_at": "x"}], "me")[0],
                         "skip")
        self.assertEqual(src.decide({**d, "isDraft": True}, [], "me")[0], "skip")
        self.assertEqual(src.decide({**d, "author": {"login": "me"}}, [], "me")[0], "skip")

    def test_untrusted_review_request(self):
        rm.CFG = make_cfg()
        member = {"number": 1, "action": "review", "head_sha": "a" * 40, "author": "alice", "author_association": "MEMBER"}
        fork = {"number": 2, "action": "review", "head_sha": "b" * 40, "author": "x", "author_association": "CONTRIBUTOR"}
        custom = {"number": 3, "action": "review", "head_sha": "c" * 40, "author": "y"}
        talk = {**member, "number": 4, "participants": [
            {"login": "coderabbitai[bot]", "association": "NONE", "bot": True},
            {"login": "bob", "association": "MEMBER", "bot": False},
            {"login": "stranger", "association": "NONE", "bot": False}]}
        self.assertEqual([rm.untrusted_reason(t) for t in (member, fork, custom, talk)],
                         [None, "作者 x（CONTRIBUTOR）", None, "会話の書き手 stranger"])
        with mock.patch.object(rm, "list_targets", lambda path: ({"targets": [member, fork, talk]}, None)):
            lines = [line for _, line in rm.poll_targets()]
        self.assertTrue(lines[0].startswith("REVIEW_REQUEST #1"))
        self.assertTrue(lines[1].startswith("UNTRUSTED_REVIEW_REQUEST #2"))
        self.assertTrue(lines[2].startswith("UNTRUSTED_REVIEW_REQUEST #4"))

    def test_participants(self):
        items = [{"user": {"login": "a", "type": "User"}, "author_association": "MEMBER"},
                 {"user": {"login": "coderabbitai[bot]", "type": "Bot"}, "author_association": "NONE"},
                 {"user": {"login": "a", "type": "User"}, "author_association": "MEMBER"}]
        self.assertEqual(src.participants(items), [
            {"login": "a", "association": "MEMBER", "bot": False},
            {"login": "coderabbitai[bot]", "association": "NONE", "bot": True}])


class PromptTest(unittest.TestCase):
    def test_build_prompt_with_template(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "t.md"), "w") as f:
                f.write("ロック {lock_started_at} は manager のもの。\nhead {head}")
            cfg = make_cfg({"review_manager": {"kinds": {"review": {"command": "/review-pr {n}", "template": "@t.md"}}}})
            cfg.dir = d
            rm.CFG = cfg
            p = rm.build_prompt(12, "review", lock_started_at="2026-01-01T00:00", head="abc1234", extra="追記")
            self.assertEqual(p, "/review-pr 12 （review-manager からの依頼。ロック 2026-01-01T00:00 は manager のもの。"
                                " head abc1234。追記）")

    def test_build_prompt_without_template(self):
        rm.CFG = make_cfg()
        self.assertEqual(rm.build_prompt(3, "re-review"), "/code-review 3")

    def test_launch_command(self):
        lc = {"cli": "claude-wrapper", "template": "cd {cwd} && {cli} {args}"}
        cmd = hlaunch.build_command(lc, "/a b", hlaunch.claude_args(resume="S", title="review session 1",
                                                                    permission_mode="auto"))
        self.assertEqual(cmd, "cd '/a b' && claude-wrapper --resume S -n 'review session 1' --permission-mode auto")


SID = "11111111-2222-3333-4444-555555555555"


class FakeHerdr:
    """sm.run_launch が使う herdr の呼び出しを、ペインの状態の列で置き換える。"""

    def __init__(self, pane_states, before_run="%"):
        self.pane_states = iter(pane_states)
        self.last = None
        self.prompts = []
        self.runs = []
        self.before_run = before_run

    def last_line(self, pane):
        """pane run の前はシェルの入力欄、後は claude の起動中の画面。"""
        return "starting" if self.runs else self.before_run

    def call(self, *args, timeout=60):
        if args[:2] == ("pane", "run"):
            self.runs.append(args[3])
            return True, {}
        if args[:2] == ("pane", "get"):
            self.last = next(self.pane_states, self.last)
            return True, {"pane": self.last}
        if args[:2] == ("agent", "rename"):
            return True, {}
        if args[:2] == ("agent", "wait"):
            return True, {"agent": {"agent_status": "idle", "state_change_seq": 5}}
        if args[:2] == ("agent", "prompt"):
            self.prompts.append(args[3])
            return True, {"agent": {"agent_status": "working", "state_change_seq": 6}}
        if args[:2] == ("agent", "get"):
            return True, {"agent": {"name": "x"}}
        return True, {}


class TrustDialogTest(unittest.TestCase):
    """信頼確認ダイアログで agent_session が未発行のとき、MISMATCH にせず watch へ引き継ぐ。"""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        sm.CFG = make_cfg()
        self.args = types.SimpleNamespace(state_dir=self.dir.name, pane="auto", start_timeout=60)
        self.meta = {"key": "start:t", "kind": "start", "pr": None, "title": "t", "mode": "auto"}
        self.patches = [
            mock.patch("time.sleep", lambda s: None),
            mock.patch.object(sm, "free_panes", lambda tab, strict=True: [{"pane_id": "w1:p1", "at_prompt": True}]),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def launch(self, states, before_run="%"):
        fake = FakeHerdr(states, before_run)
        out = io.StringIO()
        clock = iter(range(0, 10 ** 6, 5))
        # wait_until の締め切りを実時間で待たないよう、時計を 1 回ごとに 5 秒進める
        with mock.patch.object(herdr, "call", fake.call), mock.patch("hdlib.screen.last_line", fake.last_line), \
                mock.patch("time.time", lambda: next(clock)), contextlib.redirect_stdout(out):
            sm.run_launch(self.args, "cmd", SID, "abc-1", "依頼", self.meta)
        return out.getvalue().strip(), fake

    def test_pane_busy_does_not_type(self):
        """入力欄にユーザーの打ちかけが残っていたら、つながって実行されるので打ち込まない。"""
        out, fake = self.launch([{"agent": None}], before_run="% nodenv install 26.12.")
        self.assertTrue(out.startswith("PANE_BUSY"), out)
        self.assertEqual(fake.runs, [])
        st = sm.store(self.args).load()
        self.assertEqual([q["reason"] for q in st["queue"]], ["pane_busy"])
        self.assertNotIn(SID, st["assignments"])

    def watch(self, live):
        fake = FakeHerdr([{"agent": "claude"}])
        with mock.patch.object(herdr, "call", fake.call), sm.store(self.args).txn() as st:
            ev = sm.check_assignments(st, live)
        return ev, sm.store(self.args).load(), fake

    def test_normal(self):
        out, fake = self.launch([{"agent": "claude", "agent_status": "idle", "agent_session": {"value": SID}}])
        self.assertTrue(out.startswith("SENT"))
        self.assertEqual(fake.prompts, ["依頼"])

    def test_session_appears_late(self):
        idle = {"agent": "claude", "agent_status": "idle"}
        out, _ = self.launch([idle, idle, {**idle, "agent_session": {"value": SID}}])
        self.assertTrue(out.startswith("SENT"))

    def test_trust_then_adopted_by_watch(self):
        out, _ = self.launch([{"agent": "claude", "agent_status": "blocked"}])
        self.assertTrue(out.startswith("BLOCKED stage=trust"), out)
        self.assertEqual(sm.store(self.args).load()["assignments"][SID]["phase"], "trust")
        ev, st, fake = self.watch({})
        self.assertEqual((ev, st["assignments"][SID]["phase"]), ([], "trust"))
        ev, st, fake = self.watch({SID: {"pane_id": "w1:p1", "agent_status": "idle", "seq": 9}})
        a = st["assignments"][SID]
        self.assertEqual((ev, a["phase"], a["name"], SID in st["launched"]), ([], "sent", "abc-1", True))
        self.assertEqual(fake.prompts, ["依頼"])

    def test_trust_then_other_session(self):
        self.launch([{"agent": "claude", "agent_status": "blocked"}])
        ev, st, _ = self.watch({"other": {"pane_id": "w1:p1", "agent_status": "idle", "seq": 1}})
        self.assertTrue(ev[0].startswith("MISMATCH"))
        self.assertNotIn(SID, st["assignments"])

    def test_real_mismatch(self):
        out, _ = self.launch([{"agent": "claude", "agent_status": "idle", "agent_session": {"value": "other"}}])
        self.assertTrue(out.startswith("MISMATCH"))


class HerdrUnreachableTest(unittest.TestCase):
    """sandbox の中では herdr の socket が拒否される。「動いているセッションが無い」と取り違えない。"""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        sm.CFG = rm.CFG = make_cfg()
        self.args = types.SimpleNamespace(state_dir=self.dir.name)
        self.patches = [
            mock.patch.dict(os.environ, {"HERDR_ENV": "1"}),
            mock.patch.object(herdr, "call", lambda *a, **k: (False, "connect: Operation not permitted")),
            mock.patch("time.sleep", lambda s: None),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def run_cmd(self, f, args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            f(args)
        return out.getvalue()

    def test_listing_raises_only_inside_herdr(self):
        self.assertRaises(herdr.Unreachable, herdr.live_sessions)
        self.assertRaises(herdr.Unreachable, herdr.panes)
        with mock.patch.dict(os.environ, {"HERDR_ENV": "0"}):
            self.assertEqual((herdr.live_sessions(), herdr.panes()), ({}, []))

    def test_poll_does_not_report_live_dash(self):
        pr = {"number": 7, "headRefName": "feat/x", "title": "t",
              "reviews": {"nodes": [{"id": "r1", "author": {"login": "bob"}, "state": "CHANGES_REQUESTED",
                                     "submittedAt": "2026-01-01T00:00:00Z", "body": "", "comments": {"totalCount": 1}}]},
              "comments": {"nodes": []}}
        gh = types.SimpleNamespace(returncode=0, stdout=sm.json.dumps({"data": {"search": {"nodes": [pr]}}}), stderr="")
        with mock.patch.object(sm.subprocess, "run", lambda *a, **k: gh), mock.patch.object(sm, "load_index", lambda *a: {}):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                items = sm.poll(self.args, "me")
        self.assertIsNone(items)
        self.assertIn("WATCH_ERROR herdr_unreachable", out.getvalue())
        self.assertNotIn("FEEDBACK", out.getvalue())

    def test_watch_keeps_assignment_and_stops_after_errors(self):
        with sm.store(self.args).txn() as st:
            st["assignments"][SID] = {"phase": "sent", "pane": "w1:p1", "kind": "review", "misses": 0}
        args = types.SimpleNamespace(state_dir=self.dir.name, once=False, reset=False, interval=300, slot_interval=0,
                                     health_interval=60, exit_on_event=True, max_watch_errors=3)
        with mock.patch.object(sm.util, "run", lambda *a, **k: types.SimpleNamespace(stdout="me\n")), \
                mock.patch.object(sm, "poll", lambda *a: []), mock.patch.object(sm.supervisor, "install_sigterm"):
            out = self.run_cmd(sm.cmd_watch, args)
        self.assertEqual([line.split()[2] for line in out.splitlines()], ["count=1", "count=3"])
        a = sm.store(self.args).load()["assignments"][SID]
        self.assertEqual((a["phase"], a["misses"]), ("sent", 0))

    def test_status_says_unknown(self):
        with sm.store(self.args).txn() as st:
            st["assignments"][SID] = {"phase": "sent", "pane": "w1:p1", "kind": "review", "at": sm.iso()}
        out = self.run_cmd(sm.cmd_status, types.SimpleNamespace(state_dir=self.dir.name, json=False, stale_sec=600))
        self.assertIn("Herdr に届かない", out)
        self.assertIn("w1:p1 不明", out)
        rdir = os.path.join(self.dir.name, "rm")
        with rm.store(types.SimpleNamespace(state_dir=rdir)).txn() as st:
            st["assignments"]["1"] = {"pr": 7, "kind": "review", "sent_at": sm.iso(), "phase": "working"}
        out = self.run_cmd(rm.cmd_status, types.SimpleNamespace(state_dir=rdir, json=False))
        self.assertIn("枠: 不明", out)
        self.assertIn("#7 review", out)


class SessionOutdatedTest(unittest.TestCase):
    """起こしたセッションの古い版は、作業中には知らせず、版の組ごとに 1 回だけ知らせる。"""

    def setUp(self):
        sm.CFG = rm.CFG = make_cfg()

    def test_outdated_only_when_idle_and_once(self):
        sid = "sid-aaaaaaaa1"
        st = {"launched": {sid: {"pane": "p1", "name": "s1", "at": sm.iso()}},
              "degraded": {}, "outdated": {}, "assignments": {}}
        pmap = {"p1": {"version": "2.1.318"}}
        with mock.patch.object(herdr, "agent_get", lambda p: {"name": "s1"}), \
                mock.patch.object(sm.procs, "health_reasons", lambda *a, **k: []), \
                mock.patch.object(sm.procs, "installed_claude_version", lambda: "2.1.319"):
            self.assertEqual(sm.check_health(st, {sid: {"pane_id": "p1", "agent_status": "working"}}, pmap), [])
            idle = {sid: {"pane_id": "p1", "agent_status": "idle"}}
            self.assertEqual(sm.check_health(st, idle, pmap),
                             ["OUTDATED session=sid-aaaa pane=p1 name=s1 running=2.1.318 installed=2.1.319"])
            self.assertEqual(sm.check_health(st, idle, pmap), [])


class ManagerCliTest(unittest.TestCase):
    """manager 自身の再起動の手順は manager_cli を使い、子セッション用の launch.cli（ラッパー）を使わない。"""

    def test_resume_command_uses_manager_cli(self):
        rm.CFG = make_cfg({"launch": {"cli": "claude-dev"}})
        self.assertEqual(rm.manager_resume_command("/repo", "sid-1", "auto"),
                         "cd /repo && claude --resume sid-1 --permission-mode auto "
                         "'/herdr-dispatch:review-manager restart'")
        rm.CFG = make_cfg({"launch": {"cli": "claude-dev"}, "review_manager": {"manager_cli": "claude-x"}})
        self.assertTrue(rm.manager_resume_command("/repo", "sid-1", None).startswith("cd /repo && claude-x --resume sid-1"))

    def test_outdated_event_carries_restart_manager_command(self):
        rm.CFG = make_cfg()
        line = rm.manager_restart_command("sid-1")
        self.assertTrue(line.startswith("python3 ") and line.endswith("rm.py restart-manager"))


MANAGER_SID = "sid-manager-1"


class RestartManagerTest(unittest.TestCase):
    """manager 自身の再起動。manager は素の claude で立ち上げ直し、子セッションの launch / health は使わない。"""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        sm.CFG = rm.CFG = make_cfg({"launch": {"cli": "claude-dev", "template": "wrap {cwd} {cli} {args}"},
                                    "health": {"require_env": ["GOOGLE_APPLICATION_CREDENTIALS"]}})
        self.args = types.SimpleNamespace(state_dir=self.dir.name, force=False, dry_run=False)
        self.patches = [
            mock.patch.dict(os.environ, {"HERDR_ENV": "1", "HERDR_PANE_ID": "pM"}),
            mock.patch("time.sleep", lambda s: None),
            mock.patch.object(sm, "load_rows", lambda args, exclude_title=True: [
                {"session_id": MANAGER_SID, "launch_cwd": "/repo", "permission_mode": "auto"}]),
            mock.patch.object(herdr, "agent_get", lambda target: {"name": "session-manager"}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def run_cmd(self, f, args, live):
        out = io.StringIO()
        with mock.patch.object(herdr, "live_sessions", lambda: live), contextlib.redirect_stdout(out):
            f(args)
        return out.getvalue().strip()

    def test_commands_use_manager_cli(self):
        self.assertTrue(sm.restart_manager_command("sid-1").endswith("sm.py restart-manager"))
        self.assertEqual(sm.manager_resume_command("/repo", MANAGER_SID, "auto"),
                         f"cd /repo && claude --resume {MANAGER_SID} --permission-mode auto "
                         "'/herdr-dispatch:session-manager restart'")

    def test_blockers(self):
        st = {"assignments": {
            "s-start": {"phase": "starting", "pane": "p1", "kind": "review"},
            "s-work": {"phase": "sent", "pane": "p2", "kind": "review"},
            "s-idle": {"phase": "sent", "pane": "p3", "kind": "review"},
        }}
        live = {"s-work": {"agent_status": "working"}, "s-idle": {"agent_status": "idle"}}
        got = sm.restart_blockers(st, live, "pM", MANAGER_SID)
        self.assertEqual([(w.split(":")[0], forcible) for w, forcible in got],
                         [("restore / start が動いている", True), ("割り当て中のセッションが working", True)])
        self.assertEqual(sm.restart_blockers({"assignments": {}}, {}, "pM", None),
                         [("manager のペインかセッション ID を Herdr から引けない", False)])
        st = {"assignments": {}, "restart": {"phase": "exiting", "hold_until": sm.time.time() + 60, "worker_pid": 1}}
        with mock.patch.object(sm.supervisor, "pid_alive", lambda pid: True):
            self.assertEqual(sm.restart_blockers(st, {}, "pM", MANAGER_SID), [("再起動が進行中（exiting）", False)])

    def test_blocked_then_forced(self):
        with sm.store(self.args).txn() as st:
            st["assignments"]["s-work"] = {"phase": "sent", "pane": "p2", "kind": "review"}
        live = {MANAGER_SID: {"pane_id": "pM", "agent_status": "working"},
                "s-work": {"pane_id": "p2", "agent_status": "working"}}
        popen = mock.MagicMock(return_value=types.SimpleNamespace(pid=4242))
        with mock.patch.object(sm.subprocess, "Popen", popen):
            out = self.run_cmd(sm.cmd_restart_manager, self.args, live)
            self.assertTrue(out.startswith("RESTART_BLOCKED"), out)
            popen.assert_not_called()
            self.args.force = True
            out = self.run_cmd(sm.cmd_restart_manager, self.args, live)
        self.assertTrue(out.startswith("RESTARTING pane=pM"), out)
        argv, kw = popen.call_args
        self.assertEqual(argv[0][-2], "restart-worker")
        self.assertTrue(kw["start_new_session"])
        r = sm.store(self.args).load()["restart"]
        self.assertEqual((r["phase"], r["worker_pid"], r["session"], r["name"]),
                         ("pending", 4242, MANAGER_SID, "session-manager"))
        self.assertIn("claude --resume", r["command"])
        self.assertNotIn("claude-dev", r["command"])

    def test_watch_and_launch_stop_while_restarting(self):
        with sm.store(self.args).txn() as st:
            st["restart"] = {"id": "r1", "phase": "pending", "hold_until": sm.time.time() + 600,
                             "worker_pid": os.getpid()}
        args = types.SimpleNamespace(state_dir=self.dir.name, once=False, reset=False, interval=300, slot_interval=0,
                                     health_interval=60, exit_on_event=True, max_watch_errors=3)
        with mock.patch.object(sm.util, "run", lambda *a, **k: types.SimpleNamespace(stdout="me\n")), \
                mock.patch.object(sm.supervisor, "install_sigterm"), mock.patch.object(sm, "poll", lambda *a: []):
            self.assertEqual(self.run_cmd(sm.cmd_watch, args, {}), "STOPPED reason=restart")
        out = io.StringIO()
        meta = {"key": "start:t", "kind": "start", "pr": None, "title": "t", "mode": "auto"}
        with contextlib.redirect_stdout(out):
            self.assertIsNone(sm.reserve_pane(types.SimpleNamespace(state_dir=self.dir.name, pane="auto"),
                                              SID, meta, "依頼", 60))
        self.assertTrue(out.getvalue().startswith("RESTARTING queued="), out.getvalue())
        st = sm.store(self.args).load()
        self.assertEqual([q["reason"] for q in st["queue"]], ["restart"])
        self.assertNotIn(SID, st["assignments"])


class FakeManagerPane:
    """restart-worker が見る manager のペイン。/exit でシェルに戻り、pane run で同じセッションが起き直す。"""

    def __init__(self, typed=""):
        self.typed = typed
        self.state = "agent"
        self.prompts = []
        self.runs = []
        self.renamed = []

    def agent_get(self, target):
        return {"agent_session": {"value": MANAGER_SID}, "agent_status": "idle", "state_change_seq": 7}

    def call(self, *args, timeout=60):
        if args[:2] == ("agent", "prompt"):
            self.prompts.append(args[3])
            if args[3] == "/exit":
                self.state = "shell"
            return True, {}
        if args[:2] == ("pane", "run"):
            self.runs.append(args[3])
            self.state = "resumed"
            return True, {}
        if args[:2] == ("pane", "get"):
            if self.state == "resumed":
                return True, {"pane": {"agent": "claude", "agent_session": {"value": MANAGER_SID}}}
            return True, {"pane": {"agent": "claude" if self.state == "agent" else None}}
        if args[:2] == ("agent", "rename"):
            self.renamed.append(args[3])
            return True, {}
        return True, {}

    def at_prompt(self, pane, regex):
        return self.state == "shell", "%"

    def input_box(self, pane):
        return self.typed, False


class RestartWorkerTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        sm.CFG = make_cfg()
        self.args = types.SimpleNamespace(state_dir=self.dir.name, id="r1")
        with sm.store(self.args).txn() as st:
            st["restart"] = {"id": "r1", "phase": "pending", "pane": "pM", "session": MANAGER_SID,
                             "name": "session-manager", "command": "cd /repo && claude --resume x",
                             "hold_until": sm.time.time() + 600, "worker_pid": os.getpid()}

    def tearDown(self):
        self.dir.cleanup()

    def run_worker(self, pane):
        out = io.StringIO()
        with mock.patch.object(herdr, "call", pane.call), mock.patch.object(herdr, "agent_get", pane.agent_get), \
                mock.patch("hdlib.screen.at_prompt", pane.at_prompt), \
                mock.patch("hdlib.screen.input_box", pane.input_box), \
                mock.patch.object(sm.supervisor, "pid_alive", lambda pid: False), \
                mock.patch("time.sleep", lambda s: None), contextlib.redirect_stdout(out):
            sm.cmd_restart_worker(self.args)
        return sm.store(self.args).load()["restart"], out.getvalue()

    def test_exit_then_resume_same_session(self):
        pane = FakeManagerPane()
        r, log = self.run_worker(pane)
        self.assertEqual(r["phase"], "done", log)
        self.assertEqual(pane.prompts, ["/exit"])
        self.assertEqual(pane.runs, ["cd /repo && claude --resume x"])
        self.assertEqual(pane.renamed, ["session-manager"])

    def test_typed_input_aborts_without_exit(self):
        pane = FakeManagerPane(typed="打ちかけ")
        r, _ = self.run_worker(pane)
        self.assertEqual(r["phase"], "aborted")
        # /exit も中止の知らせも、ユーザーの打ちかけにつながるので送らない
        self.assertEqual((pane.prompts, pane.runs), ([], []))

    def test_other_record_is_left_alone(self):
        self.args.id = "r0"
        pane = FakeManagerPane()
        r, _ = self.run_worker(pane)
        self.assertEqual((r["phase"], pane.prompts), ("pending", []))


class ReviewManagerRestartTest(unittest.TestCase):
    """review-manager 自身の再起動。session-manager と worker を共有し、blockers と止める経路だけが違う。"""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        sm.CFG = rm.CFG = make_cfg()
        self.args = types.SimpleNamespace(state_dir=self.dir.name, force=False, dry_run=False)
        self.slots = [{"k": "1", "status": "idle"}, {"k": "2", "status": "working"}]
        self.patches = [
            mock.patch.dict(os.environ, {"HERDR_ENV": "1", "HERDR_PANE_ID": "pM"}),
            mock.patch("time.sleep", lambda s: None),
            mock.patch.object(rm, "discover_slots", lambda: self.slots),
            mock.patch.object(rm.screen, "read", lambda pane: ""),
            mock.patch.object(rm.screen, "footer_mode", lambda text: "auto"),
            mock.patch.object(herdr, "agent_get", lambda target: {"name": "review-manager"}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def run_cmd(self, f, args):
        out = io.StringIO()
        live = {MANAGER_SID: {"pane_id": "pM", "agent_status": "working"}}
        with mock.patch.object(herdr, "live_sessions", lambda: live), contextlib.redirect_stdout(out):
            f(args)
        return out.getvalue().strip()

    def assign(self, k, kept=False):
        with rm.store(self.args).txn() as st:
            st["assignments"][k] = {"pr": 10 + int(k), "kind": "review", "phase": "working"}
            if kept:
                st["kept"][k] = "ユーザーの指定"

    def start_restart(self, **kw):
        with rm.store(self.args).txn() as st:
            st["restart"] = {"id": "r1", "phase": "pending", "hold_until": rm.time.time() + 600,
                             "worker_pid": os.getpid(), **kw}

    def test_blockers(self):
        self.assign("1")
        self.assign("2")
        got = rm.restart_blockers(rm.store(self.args).load(), {}, "pM", MANAGER_SID)
        self.assertEqual([(w.split(":")[0], forcible) for w, forcible in got], [("割り当て中の枠が working", True)])
        self.assertEqual(rm.restart_blockers({"assignments": {}, "kept": {}}, {}, None, None),
                         [("manager のペインかセッション ID を Herdr から引けない", False)])

    def test_kept_slot_is_not_a_blocker(self):
        self.assign("2", kept=True)
        self.assertEqual(rm.restart_blockers(rm.store(self.args).load(), {}, "pM", MANAGER_SID), [])

    def test_running_handoff_is_forcible_blocker_and_dead_one_is_ignored(self):
        st = {"assignments": {}, "kept": {}, "handoff": {"slot": "1", "pr": 7, "pid": 99}}
        with mock.patch.object(rm.supervisor, "pid_alive", lambda pid: True):
            got = rm.restart_blockers(st, {}, "pM", MANAGER_SID)
        self.assertEqual([(w.split(":")[0], forcible) for w, forcible in got], [("handoff が動いている", True)])
        with mock.patch.object(rm.supervisor, "pid_alive", lambda pid: False):
            self.assertEqual(rm.restart_blockers(st, {}, "pM", MANAGER_SID), [])

    def test_restart_in_progress_cannot_be_forced(self):
        st = {"assignments": {}, "kept": {}, "restart": {"phase": "exiting", "hold_until": rm.time.time() + 60,
                                                         "worker_pid": 1}}
        with mock.patch.object(rm.supervisor, "pid_alive", lambda pid: True):
            self.assertEqual(rm.restart_blockers(st, {}, "pM", MANAGER_SID), [("再起動が進行中（exiting）", False)])

    def test_dry_run_reports_without_touching_state(self):
        self.assign("2")
        self.args.dry_run = True
        out = self.run_cmd(rm.cmd_restart_manager, self.args)
        self.assertIn("claude --resume sid-manager-1 --permission-mode auto", out)
        self.assertIn("review-manager restart", out)
        self.assertNotIn("restart", rm.store(self.args).load())

    def test_blocked_then_forced(self):
        self.assign("2")
        popen = mock.MagicMock(return_value=types.SimpleNamespace(pid=4242))
        with mock.patch.object(rm.manager_restart.subprocess, "Popen", popen):
            out = self.run_cmd(rm.cmd_restart_manager, self.args)
            self.assertTrue(out.startswith("RESTART_BLOCKED"), out)
            popen.assert_not_called()
            self.args.force = True
            out = self.run_cmd(rm.cmd_restart_manager, self.args)
        self.assertTrue(out.startswith("RESTARTING pane=pM"), out)
        self.assertEqual(popen.call_args[0][0][-2], "restart-worker")
        self.assertTrue(popen.call_args[1]["start_new_session"])
        r = rm.store(self.args).load()["restart"]
        self.assertEqual((r["phase"], r["worker_pid"], r["session"], r["name"]),
                         ("pending", 4242, MANAGER_SID, "review-manager"))
        self.assertTrue(r["command"].startswith("cd /repo && claude --resume"))

    def test_watch_stops_with_reason_restart_before_consuming_events(self):
        self.assign("1")
        self.start_restart()
        args = types.SimpleNamespace(state_dir=self.dir.name, reset=False, interval=300, slot_interval=0,
                                     health_interval=60, max_watch_errors=3)
        check_slots = mock.MagicMock(return_value=["SLOT_SETTLED k=1"])
        with mock.patch.object(rm.supervisor, "install_sigterm"), mock.patch.object(rm, "check_slots", check_slots):
            self.assertEqual(self.run_cmd(rm.cmd_watch, args), "STOPPED reason=restart")
        check_slots.assert_not_called()

    def test_handoff_is_refused_and_queued_while_restarting(self):
        self.start_restart()
        out = io.StringIO()
        with rm.store(self.args).txn() as st, contextlib.redirect_stdout(out):
            self.assertTrue(rm.refuse_while_restarting(st, "handoff #5", 5, "re-review"))
            self.assertEqual([(q["pr"], q["kind"]) for q in st["queue"]], [(5, "re-review")])
        self.assertTrue(out.getvalue().startswith("RESTARTING refused=handoff #5 queued=W"), out.getvalue())
        self.assertFalse(rm.refuse_while_restarting({"restart": {"phase": "done"}}, "handoff #5"))

    def test_handoff_marker_is_set_during_delivery_and_cleared_even_on_failure(self):
        seen = {}

        def deliver(args, s, k, n, kind, head, report):
            seen.update(rm.store(self.args).load()["handoff"])
            raise SystemExit(1)

        args = types.SimpleNamespace(state_dir=self.dir.name, pr=5, slot="1", kind="review", report=None, note=None,
                                     no_clear=False, force=False, allow_untrusted=False, dry_run=False)
        slot = {"k": "1", "agent": "claude", "status": "idle", "session": "s", "pane_id": "p1"}
        with mock.patch.object(rm, "slot_by_k", lambda k: slot), mock.patch.object(rm, "slot_health", lambda s: []), \
                mock.patch.object(rm, "dedicated_sessions", lambda n: []), \
                mock.patch.object(rm, "pr_target", lambda n: {"action": "review", "head_sha": "abcdef0123"}), \
                mock.patch.object(rm, "untrusted_reason", lambda t: None), mock.patch.object(rm, "viewer", lambda: "me"), \
                mock.patch.object(rm.gh, "gh_json", lambda *a, **k: {"reviewRequests": [{"login": "me"}]}), \
                mock.patch.object(rm, "deliver_handoff", deliver):
            with self.assertRaises(SystemExit):
                rm.cmd_handoff(args)
        self.assertEqual((seen["slot"], seen["pr"], seen["pid"]), ("1", 5, os.getpid()))
        self.assertNotIn("handoff", rm.store(self.args).load())

    def test_status_shows_restart_line(self):
        self.slots = []
        with rm.store(self.args).txn() as st:
            st["restart"] = {"id": "r1", "phase": "failed", "at": rm.iso(), "detail": "シェルに戻らない",
                             "log": "/x/restart.log"}
        args = types.SimpleNamespace(state_dir=self.dir.name, json=False)
        with mock.patch.object(rm, "lock_info", lambda: None), mock.patch.object(rm, "lock_cfg", lambda: None), \
                mock.patch.object(rm, "status_extra_lines", lambda: ("", [])), \
                mock.patch.object(rm.procs, "claude_procs_by_pane", lambda: {}), \
                mock.patch.object(rm.procs, "installed_claude_version", lambda: None):
            out = self.run_cmd(rm.cmd_status, args)
        self.assertIn("manager の再起動: failed", out)
        self.assertIn("シェルに戻らない", out)

    def run_worker(self, pane):
        with mock.patch.object(herdr, "call", pane.call), mock.patch.object(herdr, "agent_get", pane.agent_get), \
                mock.patch("hdlib.screen.at_prompt", pane.at_prompt), mock.patch("hdlib.screen.input_box", pane.input_box), \
                mock.patch.object(rm.supervisor, "pid_alive", lambda pid: False), \
                contextlib.redirect_stdout(io.StringIO()):
            rm.cmd_restart_worker(types.SimpleNamespace(state_dir=self.dir.name, id="r1"))
        return rm.store(self.args).load()["restart"]

    def test_worker_resumes_same_session(self):
        self.start_restart(pane="pM", session=MANAGER_SID, name="review-manager", command="cd /repo && claude --resume x")
        pane = FakeManagerPane()
        self.assertEqual(self.run_worker(pane)["phase"], "done")
        self.assertEqual((pane.prompts, pane.runs, pane.renamed),
                         (["/exit"], ["cd /repo && claude --resume x"], ["review-manager"]))

    def test_worker_abort_message_points_to_rm_status(self):
        self.start_restart(pane="pM", session="other-session", command="x")
        pane = FakeManagerPane()
        self.assertEqual(self.run_worker(pane)["phase"], "aborted")
        self.assertIn("rm.py status", pane.prompts[0])


if __name__ == "__main__":
    unittest.main()
