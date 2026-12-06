#!/usr/bin/env python3
"""Tests server/athena_feedback.py against a local fake hub (http.server) and a fake paseo on PATH.

Each test runs the script as `python3 -I athena_feedback.py ...` with HOME set to a temp folder, as systemd would, and
checks that nothing it prints holds the token, feedback text or the hub's address.

Run: python3 -m pytest -q server   (or python3 -I server/test_athena_feedback.py)
"""
import fcntl
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "athena_feedback.py")
TOKEN = "ath_agent_test-SECRET-token"
TEXT = "the hallway light SECRET-FEEDBACK-TEXT flickers"
SHOT = b"\xff\xd8\xff\xe0 fake jpeg bytes"
B32 = "abcdefghijklmnopqrstuvwxyz234567"

FAKE_PASEO = """#!{python} -I
import json, os, sys
with open(os.environ["FAKE_PASEO_LOG"], "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "path": os.environ.get("PATH", "")}}) + "\\n")
cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd in os.environ.get("FAKE_PASEO_FAIL", "").split(","):
    print("daemon not running", file=sys.stderr)
    sys.exit(1)
if cmd == "ls":
    print(os.environ.get("FAKE_PASEO_LS", "[]"))
elif cmd == "inspect":
    created = json.loads(os.environ.get("FAKE_PASEO_CREATED", "{{}}"))
    print(json.dumps({{"Id": sys.argv[2], "CreatedAt": created.get(sys.argv[2], "")}}))
"""


def fid(n):
    return "fb_" + "q" * 15 + B32[n]


def item(n, shot=False, **kw):
    d = {"id": fid(n), "receivedAt": f"2026-12-06T10:0{n % 10}:00Z", "deviceLabel": "Pixel", "platform": "android",
         "appVersion": "1.4.0", "category": "bug", "text": TEXT, "hasScreenshot": shot, "fromAdmin": False}
    d.update(kw)
    return d


def read(path, mode="r"):
    with open(path, mode) as f:
        return f.read()


def mode_of(path):
    return stat.S_IMODE(os.stat(path).st_mode)


class FakeHub:
    """The agent routes of athena-hub, in memory. Records every request (method, path, had the right bearer)."""

    def __init__(self, inbox):
        self.inbox = inbox
        self.items = {}            # id -> item, in arrival order
        self.acked = set()
        self.shots = {}            # id -> bytes
        self.requests = []
        self.fail_ack = {}         # id -> how many acks to answer 500
        self.fail_shot = {}        # id -> status to answer instead of the screenshot
        self.fail_list = 0         # how many list calls to answer 500
        self.status_codes = []     # answers for successive status calls (then 204)
        self.status_bodies = []
        self.saved_at_ack = []     # (id, item.json and screenshot already on disk when the ack arrived)
        self.redirect_to = None
        hub = self

        class H(BaseHTTPRequestHandler):
            def reply(h, code, body=b"", ctype="application/json", headers=()):
                h.send_response(code)
                for k, v in headers:
                    h.send_header(k, v)
                if body:
                    h.send_header("Content-Type", ctype)
                h.send_header("Content-Length", str(len(body)))
                h.end_headers()
                h.wfile.write(body)

            def start(h):
                u = urllib.parse.urlparse(h.path)
                ok = h.headers.get("Authorization") == f"Bearer {TOKEN}"
                hub.requests.append((h.command, u.path, ok))
                if not ok:
                    h.reply(401, b'{"detail":"unauthorized"}')
                    return None
                return u

            def do_GET(h):
                u = h.start()
                if u is None:
                    return
                parts = u.path.strip("/").split("/")
                if u.path == "/v1/agent/feedback":
                    if hub.fail_list:
                        hub.fail_list -= 1
                        return h.reply(500, b'{"detail":"boom"}')
                    limit = int(urllib.parse.parse_qs(u.query).get("limit", ["50"])[0])
                    items = [i for k, i in hub.items.items() if k not in hub.acked][:limit]
                    return h.reply(200, json.dumps({"items": items}).encode())
                if len(parts) == 5 and parts[4] == "screenshot":
                    code = hub.fail_shot.get(parts[3])
                    if code:
                        return h.reply(code, b'{"detail":"x"}')
                    if parts[3] in hub.shots:
                        return h.reply(200, hub.shots[parts[3]], "image/jpeg")
                    return h.reply(404, b'{"detail":"not_found"}')
                h.reply(404, b'{"detail":"not_found"}')

            def do_POST(h):
                u = h.start()
                if u is None:
                    return
                body = h.rfile.read(int(h.headers.get("Content-Length") or 0))
                parts = u.path.strip("/").split("/")
                if len(parts) == 5 and parts[4] == "ack":
                    i = parts[3]
                    folder = os.path.join(hub.inbox, i)
                    on_disk = os.path.isfile(os.path.join(folder, "item.json")) and (
                        not hub.items.get(i, {}).get("hasScreenshot") or i not in hub.shots
                        or os.path.isfile(os.path.join(folder, "screenshot.jpg")))
                    hub.saved_at_ack.append((i, on_disk))
                    if hub.fail_ack.get(i):
                        hub.fail_ack[i] -= 1
                        return h.reply(500, b'{"detail":"boom"}')
                    hub.acked.add(i)
                    return h.reply(204)
                if len(parts) == 5 and parts[4] == "status":
                    hub.status_bodies.append(json.loads(body))
                    if hub.redirect_to:
                        return h.reply(302, headers=[("Location", hub.redirect_to + u.path)])
                    code = hub.status_codes.pop(0) if hub.status_codes else 204
                    return h.reply(code, b"" if code == 204 else b'{"detail":"x"}', headers=[("Retry-After", "0")] if code == 429 else ())
                h.reply(404, b'{"detail":"not_found"}')

            def log_message(h, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def add(self, *items):
        for i in items:
            self.items[i["id"]] = i

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def count(self, method, suffix):
        return sum(1 for m, p, _ in self.requests if m == method and p.endswith(suffix))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.realpath(self.tmp.name)
        self.dir = os.path.join(self.home, "athena-feedback")
        self.inbox = os.path.join(self.dir, "inbox")
        self.claims = os.path.join(self.dir, "claims.tsv")
        self.bin = os.path.join(self.home, "fakebin")
        os.makedirs(self.bin)
        self.install_paseo()
        self.paseo_log = os.path.join(self.home, "paseo.log")
        os.makedirs(os.path.join(self.home, ".config", "athena"))
        self.token_file = os.path.join(self.home, ".config", "athena", "agent-token")
        with open(self.token_file, "w") as f:
            f.write(TOKEN + "\n")
        os.chmod(self.token_file, 0o600)
        self.hub = FakeHub(self.inbox)
        self.extra_env = {}

    def tearDown(self):
        self.hub.close()
        self.tmp.cleanup()

    def install_paseo(self):
        path = os.path.join(self.bin, "paseo")
        with open(path, "w") as f:
            f.write(FAKE_PASEO.format(python=sys.executable))
        os.chmod(path, 0o755)

    def run_cli(self, *args, **env):
        e = {"HOME": self.home, "PATH": f"{self.bin}:/usr/bin:/bin", "ATHENA_HUB_URL": self.hub.url,
             "ATHENA_FEEDBACK_BACKOFF": "0.01", "FAKE_PASEO_LOG": self.paseo_log, "LANG": "C.UTF-8"}
        e.update(self.extra_env)
        e.update(env)
        r = subprocess.run([sys.executable, "-I", SCRIPT, *args], env=e, capture_output=True, text=True, timeout=60)
        out = r.stdout + r.stderr
        for secret in (TOKEN, "SECRET-FEEDBACK-TEXT", self.hub.url.split("//")[1], "?limit", "limit="):
            self.assertNotIn(secret, out, f"{secret!r} leaked into the output of {args}")
        return r

    def paseo_calls(self):
        try:
            with open(self.paseo_log) as f:
                return [json.loads(line) for line in f]
        except FileNotFoundError:
            return []

    def paseo_cmds(self):
        return [c["argv"][0] for c in self.paseo_calls()]

    def claimed(self):
        try:
            return [line.split("\t")[0] for line in read(self.claims).splitlines()]
        except FileNotFoundError:
            return []


class PollTest(Base):
    def test_saves_items_and_screenshot_before_acking_with_private_modes_then_starts_an_agent(self):
        self.hub.add(item(0, shot=True), item(1, fromAdmin=True))
        self.hub.shots[fid(0)] = SHOT
        r = self.run_cli("poll")
        self.assertEqual(0, r.returncode, r.stderr)
        self.assertEqual({fid(0), fid(1)}, self.hub.acked)
        self.assertEqual([(fid(0), True), (fid(1), True)], self.hub.saved_at_ack, "each item is on disk before its ack")
        a = os.path.join(self.inbox, fid(0))
        saved = json.loads(read(os.path.join(a, "item.json")))
        self.assertEqual({k: v for k, v in item(0, shot=True).items()}, saved)
        self.assertEqual(SHOT, read(os.path.join(a, "screenshot.jpg"), "rb"))
        self.assertFalse(os.path.exists(os.path.join(self.inbox, fid(1), "screenshot.jpg")))
        self.assertIs(True, json.loads(read(os.path.join(self.inbox, fid(1), "item.json")))["fromAdmin"], "Amber's own feedback is marked")
        for d in (self.dir, self.inbox, a, os.path.join(self.dir, "done")):
            self.assertEqual(0o700, mode_of(d), d)
        for f in (os.path.join(a, "item.json"), os.path.join(a, "screenshot.jpg"), self.claims):
            self.assertEqual(0o600, mode_of(f), f)
        self.assertEqual([], [n for n in os.listdir(self.inbox) if n.startswith(".")], "no temp folders left")
        self.assertTrue(all(ok for _, _, ok in self.hub.requests), "every request carried the bearer")

        calls = self.paseo_calls()
        self.assertEqual(["ls", "run"], [c["argv"][0] for c in calls])
        self.assertEqual(["ls", "-g", "--label", "role=athena-feedback", "--json"], calls[0]["argv"])
        run = calls[1]["argv"]
        self.assertEqual(["run", "--no-wait", "--cwd", os.path.join(self.home, "Projects", "athena"),
                          "--provider", "claude/claude-opus-5-5", "--mode", "auto", "--title", "athena feedback",
                          "--label", "role=athena-feedback"], run[:-1])
        self.assertIn("agent-wiki/projects/pf1007-photo-frame/runbooks/feedback-agent.md", run[-1])
        self.assertIn(self.inbox, run[-1])
        self.assertIn(os.path.join(self.home, ".local/share/fnm/aliases/default/bin"), calls[1]["path"].split(":"))
        self.assertEqual(sorted([fid(0), fid(1)]), sorted(self.claimed()))
        self.assertNotIn("SECRET-FEEDBACK-TEXT", read(self.paseo_log))

    def test_failed_ack_redelivers_without_a_second_folder_or_a_second_handoff(self):
        self.hub.add(item(0))
        self.hub.fail_ack[fid(0)] = 1
        r = self.run_cli("poll")
        self.assertEqual(1, r.returncode)
        self.assertIn("ack failed", r.stderr)
        self.assertNotIn(fid(0), self.hub.acked)
        folder = os.path.join(self.inbox, fid(0))
        before = read(os.path.join(folder, "item.json"))
        self.assertEqual([fid(0)], self.claimed(), "a saved item is handed over even when its ack failed")
        r = self.run_cli("poll")
        self.assertEqual(0, r.returncode, r.stderr)
        self.assertIn(fid(0), self.hub.acked)
        self.assertEqual([fid(0)], [n for n in os.listdir(self.inbox)])
        self.assertEqual(before, read(os.path.join(folder, "item.json")))
        self.assertEqual(["ls", "run"], self.paseo_cmds(), "no second hand-off for the re-delivered item")

    def test_screenshot_download_failure_saves_and_acks_nothing_until_it_works(self):
        self.hub.add(item(0, shot=True))
        self.hub.shots[fid(0)] = SHOT
        self.hub.fail_shot[fid(0)] = 503
        r = self.run_cli("poll")
        self.assertEqual(1, r.returncode)
        self.assertEqual([], os.listdir(self.inbox), "no folder and no temp folder")
        self.assertEqual(0, self.hub.count("POST", "/ack"))
        self.assertEqual([], self.paseo_calls())
        del self.hub.fail_shot[fid(0)]
        self.assertEqual(0, self.run_cli("poll").returncode)
        self.assertEqual(SHOT, read(os.path.join(self.inbox, fid(0), "screenshot.jpg"), "rb"))
        self.assertIn(fid(0), self.hub.acked)

    def test_a_screenshot_the_hub_lost_is_noted_and_the_item_still_saved(self):
        self.hub.add(item(0, shot=True))  # hasScreenshot, but the hub answers 404
        self.assertEqual(0, self.run_cli("poll").returncode)
        saved = json.loads(read(os.path.join(self.inbox, fid(0), "item.json")))
        self.assertTrue(saved["screenshotMissing"])
        self.assertIn(fid(0), self.hub.acked)

    def test_an_item_already_done_is_acked_again_but_not_saved_again(self):
        self.hub.add(item(0))
        self.assertEqual(0, self.run_cli("poll").returncode)
        os.rename(os.path.join(self.inbox, fid(0)), os.path.join(self.dir, "done", fid(0)))
        self.hub.acked.clear()  # the hub lists it again (as if the ack had been lost)
        self.assertEqual(0, self.run_cli("poll").returncode)
        self.assertEqual([], os.listdir(self.inbox))
        self.assertIn(fid(0), self.hub.acked)
        self.assertEqual(2, self.hub.count("POST", "/ack"))

    def test_more_than_one_page_is_pulled_in_one_run(self):
        self.hub.add(*[dict(item(0), id="fb_" + "r" * 14 + B32[i // 32] + B32[i % 32]) for i in range(60)])
        self.assertEqual(0, self.run_cli("poll").returncode)
        self.assertEqual(60, len(os.listdir(self.inbox)))
        self.assertEqual(60, len(self.hub.acked))

    def test_an_unexpected_id_is_never_used_as_a_path_or_acked(self):
        self.hub.add(dict(item(0), id="../../evil"), item(1))
        r = self.run_cli("poll")
        self.assertEqual(1, r.returncode)
        self.assertIn("unexpected id", r.stderr)
        self.assertEqual([fid(1)], os.listdir(self.inbox))
        self.assertEqual({fid(1)}, self.hub.acked)
        self.assertFalse(os.path.exists(os.path.join(self.home, "evil")))

    def test_kill_switch_does_nothing_and_exits_0(self):
        os.makedirs(self.dir)
        open(os.path.join(self.dir, "STOP"), "w").close()
        self.hub.add(item(0))
        r = self.run_cli("poll")
        self.assertEqual(0, r.returncode)
        self.assertEqual(1, len(r.stderr.strip().splitlines()))
        self.assertIn("STOP", r.stderr)
        self.assertEqual([], self.hub.requests)
        self.assertEqual([], self.paseo_calls())
        self.assertEqual(["STOP"], os.listdir(self.dir))

    def test_a_run_that_finds_the_lock_held_skips(self):
        os.makedirs(self.dir, mode=0o700)
        self.hub.add(item(0))
        with open(os.path.join(self.dir, ".poll.lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            r = self.run_cli("poll")
        self.assertEqual(0, r.returncode)
        self.assertIn("still running", r.stderr)
        self.assertEqual([], self.hub.requests)
        self.assertEqual(0, self.run_cli("poll").returncode)
        self.assertIn(fid(0), self.hub.acked)

    def test_claimed_items_are_not_handed_over_again_until_24_hours_later(self):
        self.hub.add(item(0))
        self.assertEqual(0, self.run_cli("poll").returncode)
        self.assertEqual(["ls", "run"], self.paseo_cmds())
        self.assertEqual(0, self.run_cli("poll").returncode)
        self.assertEqual(["ls", "run"], self.paseo_cmds(), "a fresh claim is not re-sent")
        with open(self.claims, "w") as f:
            f.write(f"{fid(0)}\t{int(time.time()) - 25 * 3600}\n")
        self.hub.add(item(1))
        self.extra_env["FAKE_PASEO_LS"] = json.dumps([{"id": "agent-1", "status": "idle"}])
        self.assertEqual(0, self.run_cli("poll").returncode)
        send = self.paseo_calls()[-1]["argv"]
        self.assertEqual(["send", "--no-wait", "--behavior", "steer", "agent-1"], send[:5])
        self.assertIn(f"1 item(s) in {self.inbox} ({fid(1)})", send[5])
        self.assertIn(f"more than 24 h after being handed to you: {fid(0)}", send[5])
        self.assertIn("runbooks/feedback-agent.md", send[5])
        n = len(self.paseo_calls())
        self.assertEqual(0, self.run_cli("poll").returncode)
        self.assertEqual(n, len(self.paseo_calls()), "both are claimed again")
        # an item moved to done/ is no longer nagged about
        with open(self.claims, "w") as f:
            f.write(f"{fid(0)}\t1\n{fid(1)}\t1\n")
        for i in (0, 1):
            os.rename(os.path.join(self.inbox, fid(i)), os.path.join(self.dir, "done", fid(i)))
        n = len(self.paseo_calls())
        self.assertEqual(0, self.run_cli("poll").returncode)
        self.assertEqual(n, len(self.paseo_calls()))

    def test_sends_to_the_newest_open_agent_and_ignores_closed_ones(self):
        self.hub.add(item(0))
        self.extra_env["FAKE_PASEO_LS"] = json.dumps([
            {"id": "closed-1", "status": "closed"},
            {"id": "old-1", "status": "idle"},
            {"id": "new-1", "status": "running"},
        ])
        self.extra_env["FAKE_PASEO_CREATED"] = json.dumps({"old-1": "2026-12-01T00:00:00Z", "new-1": "2026-12-05T00:00:00Z",
                                                           "closed-1": "2026-12-06T00:00:00Z"})
        self.assertEqual(0, self.run_cli("poll").returncode)
        cmds = self.paseo_calls()
        self.assertEqual("send", cmds[-1]["argv"][0])
        self.assertEqual("new-1", cmds[-1]["argv"][4])
        self.assertNotIn("run", self.paseo_cmds())
        self.assertNotIn(["inspect", "closed-1", "--json"], [c["argv"] for c in cmds])

    def test_an_agent_still_initializing_gets_a_message_not_a_second_agent(self):
        self.hub.add(item(0))
        self.extra_env["FAKE_PASEO_LS"] = json.dumps([{"id": "starting-1", "status": "initializing"}])
        self.assertEqual(0, self.run_cli("poll").returncode)
        self.assertEqual(["send", "--no-wait", "--behavior", "steer", "starting-1"], self.paseo_calls()[-1]["argv"][:5])
        self.assertNotIn("run", self.paseo_cmds())

    def test_parked_items_are_neither_handed_over_again_nor_saved_twice(self):
        self.hub.add(item(0))
        self.assertEqual(0, self.run_cli("poll").returncode)
        os.makedirs(os.path.join(self.dir, "parked"), exist_ok=True)
        os.rename(os.path.join(self.inbox, fid(0)), os.path.join(self.dir, "parked", fid(0)))
        with open(self.claims, "w") as f:
            f.write(f"{fid(0)}\t{int(time.time()) - 3 * 86400}\n")
        self.hub.acked.clear()
        self.hub.add(item(0))  # the hub delivers it again (say an ack was lost)
        n = len(self.paseo_calls())
        self.assertEqual(0, self.run_cli("poll").returncode)
        self.assertEqual(n, len(self.paseo_calls()), "no re-nag for a parked item")
        self.assertFalse(os.path.isdir(os.path.join(self.inbox, fid(0))), "not saved into inbox/ again")
        self.assertIn(fid(0), self.hub.acked, "acked again so the hub stops sending it")
        self.assertEqual(0, self.run_cli("status", fid(0)[:8], "triaged", "Needs Amber: which colour").returncode)

    def test_paseo_missing_retries_next_run_without_claiming(self):
        os.remove(os.path.join(self.bin, "paseo"))
        self.hub.add(item(0))
        r = self.run_cli("poll")
        self.assertEqual(1, r.returncode)
        self.assertIn("paseo not found", r.stderr)
        self.assertIn(fid(0), self.hub.acked, "saving and acking do not depend on Paseo")
        self.assertEqual([], self.claimed())
        self.install_paseo()
        self.assertEqual(0, self.run_cli("poll").returncode)
        self.assertEqual(["ls", "run"], self.paseo_cmds())
        self.assertEqual([fid(0)], self.claimed())

    def test_paseo_ls_failing_never_starts_a_second_agent(self):
        self.hub.add(item(0))
        r = self.run_cli("poll", FAKE_PASEO_FAIL="ls")
        self.assertEqual(1, r.returncode)
        self.assertIn("next run tries again", r.stderr)
        self.assertEqual(["ls"], self.paseo_cmds())
        self.assertEqual([], self.claimed())
        r = self.run_cli("poll", FAKE_PASEO_LS="not json")
        self.assertEqual(1, r.returncode)
        self.assertEqual(["ls", "ls"], self.paseo_cmds())
        self.assertEqual([], self.claimed())

    def test_paseo_send_or_run_failing_leaves_items_unclaimed(self):
        self.hub.add(item(0))
        r = self.run_cli("poll", FAKE_PASEO_FAIL="send", FAKE_PASEO_LS=json.dumps([{"id": "a", "status": "idle"}]))
        self.assertEqual(1, r.returncode)
        self.assertEqual([], self.claimed())
        r = self.run_cli("poll", FAKE_PASEO_FAIL="run")
        self.assertEqual(1, r.returncode)
        self.assertEqual([], self.claimed())
        self.assertEqual(0, self.run_cli("poll").returncode)
        self.assertEqual([fid(0)], self.claimed())

    def test_hub_down_still_hands_over_items_already_saved(self):
        self.hub.add(item(0))
        self.assertEqual(1, self.run_cli("poll", FAKE_PASEO_FAIL="ls").returncode)  # saved and acked, not handed over
        self.assertEqual([], self.claimed())
        self.hub.fail_list = 1
        r = self.run_cli("poll")
        self.assertEqual(1, r.returncode)
        self.assertIn("could not list feedback (HTTP 500)", r.stderr)
        self.assertEqual([fid(0)], self.claimed())

    def test_a_network_error_is_logged_by_kind_only(self):
        url = self.hub.url
        self.hub.close()
        self.hub = FakeHub(self.inbox)  # a live one for tearDown; the run uses the dead address
        r = self.run_cli("poll", ATHENA_HUB_URL=url)
        self.assertEqual(1, r.returncode)
        self.assertIn("could not list feedback (ConnectionRefusedError)", r.stderr)
        self.assertNotIn(url.split("//")[1], r.stderr)

    def test_setup_errors_exit_2(self):
        r = self.run_cli("poll", ATHENA_HUB_URL="http://hub.example.org")
        self.assertEqual(2, r.returncode)
        self.assertIn("https", r.stderr)
        r = self.run_cli("poll", ATHENA_HUB_URL="")
        self.assertEqual(2, r.returncode)
        os.remove(self.token_file)
        r = self.run_cli("poll")
        self.assertEqual(2, r.returncode)
        self.assertIn("token file", r.stderr)
        self.assertEqual([], self.hub.requests)

    def test_settings_come_from_feedback_json(self):
        other = os.path.join(self.home, "elsewhere")
        tok = os.path.join(self.home, "tok")
        with open(tok, "w") as f:
            f.write(TOKEN)
        os.chmod(tok, 0o600)
        with open(os.path.join(self.home, ".config", "athena", "feedback.json"), "w") as f:
            json.dump({"hubUrl": self.hub.url, "tokenFile": tok, "dir": other, "repoDir": "~/src/athena"}, f)
        os.remove(self.token_file)
        self.hub.add(item(0))
        r = self.run_cli("poll", ATHENA_HUB_URL="")
        self.assertEqual(0, r.returncode, r.stderr)
        self.assertTrue(os.path.isfile(os.path.join(other, "inbox", fid(0), "item.json")))
        self.assertIn(os.path.join(self.home, "src", "athena"), self.paseo_calls()[-1]["argv"])

    def test_a_token_file_others_can_read_gets_a_warning(self):
        os.chmod(self.token_file, 0o644)
        r = self.run_cli("poll")
        self.assertEqual(0, r.returncode)
        self.assertIn("readable by other users", r.stderr)


class StatusTest(Base):
    def setUp(self):
        super().setUp()
        for n in (0, 1):
            os.makedirs(os.path.join(self.inbox, fid(n)))
        os.makedirs(os.path.join(self.dir, "done", "fb_" + "z" * 16))

    def test_sets_a_status_with_a_cleaned_note(self):
        r = self.run_cli("status", fid(0), "triaged", "Will fix\nthe \x1b[31mclock‮  overlap‏")
        self.assertEqual(0, r.returncode, r.stderr)
        self.assertEqual(f"{fid(0)}: triaged", r.stdout.strip())
        self.assertEqual([{"status": "triaged", "note": "Will fix the [31mclock overlap"}], self.hub.status_bodies)
        self.assertEqual([("POST", f"/v1/agent/feedback/{fid(0)}/status", True)], self.hub.requests)

    def test_resolves_a_unique_prefix_in_inbox_or_done(self):
        self.assertEqual(0, self.run_cli("status", "fb_zzzz", "shipped", "Fixed").returncode)
        self.assertEqual(0, self.run_cli("status", "zzzzzz", "declined", "Out of scope").returncode)
        self.assertEqual([f"/v1/agent/feedback/fb_{'z' * 16}/status"] * 2, [p for _, p, _ in self.hub.requests])
        r = self.run_cli("status", "fb_qqqq", "triaged", "x")
        self.assertEqual(2, r.returncode)
        self.assertIn("matches 2 items", r.stderr)
        r = self.run_cli("status", "fb_nope", "triaged", "x")
        self.assertEqual(2, r.returncode)
        self.assertIn("no item", r.stderr)
        self.assertEqual(2, self.run_cli("status", "fb", "triaged", "x").returncode)
        self.assertEqual(2, self.run_cli("status", "../x", "triaged", "x").returncode)
        self.assertEqual(2, len(self.hub.requests))
        self.assertEqual(0, self.run_cli("status", "fb_" + "y" * 16, "building", "Working on it").returncode,
                         "a full id needs no local folder")

    def test_validates_status_and_note_before_calling_the_hub(self):
        self.assertEqual(2, self.run_cli("status", fid(0), "done", "x").returncode)
        self.assertEqual(2, self.run_cli("status", fid(0), "triaged").returncode)
        self.assertEqual(2, self.run_cli("status", fid(0), "triaged", " \n‮ ").returncode)
        r = self.run_cli("status", fid(0), "triaged", "x" * 301)
        self.assertEqual(2, r.returncode)
        self.assertIn("most is 300", r.stderr)
        self.assertEqual([], self.hub.requests)
        self.assertEqual(0, self.run_cli("status", fid(0), "triaged", "x" * 300 + "\x07").returncode)

    def test_retries_server_errors_and_429_then_succeeds(self):
        self.hub.status_codes = [500, 429, 503]
        r = self.run_cli("status", fid(0), "building", "On it")
        self.assertEqual(0, r.returncode, r.stderr)
        self.assertEqual(4, self.hub.count("POST", "/status"))
        self.assertIn("retrying", r.stderr)

    def test_gives_up_with_exit_1_when_the_hub_keeps_failing(self):
        self.hub.status_codes = [503] * 10
        r = self.run_cli("status", fid(0), "building", "On it")
        self.assertEqual(1, r.returncode)
        self.assertEqual(4, self.hub.count("POST", "/status"))
        self.assertIn("try again later", r.stderr)

    def test_unreachable_hub_exits_1(self):
        url = self.hub.url
        self.hub.close()
        self.hub = FakeHub(self.inbox)
        r = self.run_cli("status", fid(0), "building", "On it", ATHENA_HUB_URL=url)
        self.assertEqual(1, r.returncode)
        self.assertEqual(4, r.stderr.count("ConnectionRefusedError"))

    def test_refusals_are_not_retried_and_exit_3(self):
        for code, hint in ((404, "does not know this id"), (422, "rejected the status"), (401, "token was rejected"), (403, "lacks")):
            self.hub.requests.clear()
            self.hub.status_codes = [code]
            r = self.run_cli("status", fid(0), "shipped", "Fixed")
            self.assertEqual(3, r.returncode, code)
            self.assertIn(hint, r.stderr)
            self.assertEqual(1, len(self.hub.requests))

    def test_the_token_never_follows_a_redirect(self):
        other = FakeHub(self.inbox)
        try:
            self.hub.redirect_to = other.url
            r = self.run_cli("status", fid(0), "shipped", "Fixed")
            self.assertEqual(3, r.returncode)
            self.assertIn("HTTP 302", r.stderr)
            self.assertEqual([], other.requests)
        finally:
            other.close()


class ShipCapTest(Base):
    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.inbox, fid(0)))
        self.ships = os.path.join(self.dir, "ships.tsv")

    def today(self):
        return time.strftime("%Y-%m-%d", time.gmtime())

    def test_record_ship_appends_and_can_ship_stops_at_5_a_day(self):
        with open(self.ships, "w") as f:
            f.write(f"2020-01-01T00:00:00Z\t{fid(1)}\tabc1234\n" * 7)  # old days do not count
        for n in range(5):
            r = self.run_cli("can-ship")
            self.assertEqual(0, r.returncode, r.stderr)
            self.assertIn(f"{n} of 5", r.stdout)
            r = self.run_cli("record-ship", "fb_qqqq", f"{n:07x}")
            self.assertEqual(0, r.returncode, r.stderr)
            self.assertIn(f"{n + 1} of 5", r.stdout)
        r = self.run_cli("can-ship")
        self.assertEqual(1, r.returncode)
        self.assertIn("daily cap is 5", r.stderr)
        rows = [line.split("\t") for line in read(self.ships).splitlines()]
        self.assertEqual(12, len(rows))
        self.assertTrue(rows[-1][0].startswith(self.today()))
        self.assertEqual([fid(0), "0000004"], rows[-1][1:])
        self.assertEqual(0o600, mode_of(self.ships))
        r = self.run_cli("record-ship", fid(0), "deadbeef")
        self.assertEqual(0, r.returncode)
        self.assertIn("over the daily cap", r.stderr)

    def test_the_cap_counts_the_utc_day_whatever_the_local_time_zone(self):
        now = time.time()
        today = time.strftime("%Y-%m-%d", time.gmtime(now))
        yesterday = time.strftime("%Y-%m-%d", time.gmtime(now - 86400))
        with open(self.ships, "w") as f:
            f.write(f"{yesterday}T23:59:59Z\t{fid(1)}\taaaaaaa\n" * 4)
            f.write(f"{today}T00:00:00Z\t{fid(1)}\tbbbbbbb\n" * 4)
        for tz in ("Pacific/Kiritimati", "Pacific/Pago_Pago", "UTC"):  # UTC+14 and UTC-11: local dates differ
            r = self.run_cli("can-ship", TZ=tz)
            self.assertEqual(0, r.returncode, r.stderr)
            self.assertIn("4 of 5", r.stdout)

    def test_the_same_ship_is_recorded_once(self):
        self.assertEqual(0, self.run_cli("record-ship", fid(0), "ABCDEF1").returncode)
        r = self.run_cli("record-ship", fid(0), "abcdef1")
        self.assertIn("already recorded", r.stdout)
        self.assertEqual(1, len(read(self.ships).splitlines()))

    def test_record_ship_validates_its_arguments(self):
        self.assertEqual(2, self.run_cli("record-ship", fid(0), "not-a-hash").returncode)
        self.assertEqual(2, self.run_cli("record-ship", "fb_nope", "abcdef1").returncode)
        self.assertFalse(os.path.exists(self.ships))

    def test_can_ship_says_no_while_stop_exists(self):
        open(os.path.join(self.dir, "STOP"), "w").close()
        r = self.run_cli("can-ship")
        self.assertEqual(1, r.returncode)
        self.assertIn("kill switch", r.stderr)

    def test_a_malformed_ship_log_fails_closed(self):
        with open(self.ships, "w") as f:
            f.write("garbage\n")
        r = self.run_cli("can-ship")
        self.assertEqual(1, r.returncode)
        self.assertIn("malformed", r.stderr)


class CliTest(Base):
    def test_unknown_or_missing_subcommand_prints_usage_and_exits_2(self):
        for args in ((), ("frobnicate",)):
            r = self.run_cli(*args)
            self.assertEqual(2, r.returncode)
            self.assertIn("athena_feedback.py poll", r.stderr)


if __name__ == "__main__":
    unittest.main()
