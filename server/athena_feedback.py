#!/usr/bin/env python3
"""Glue between athena-hub's feedback inbox and the athena feedback agent (a Paseo agent on the agent box).

    athena_feedback.py poll                                      # the timer: pull new feedback, hand it to the agent
    athena_feedback.py status <id-or-prefix> <status> "<note>"   # triaged|building|shipped|declined, shown to the sender
    athena_feedback.py can-ship                                  # exit 0 if the agent may merge another change today
    athena_feedback.py record-ship <id-or-prefix> <commit>       # after a merge to main

poll (systemd user timer athena-feedback.timer, every 5 min):
  - <dir>/STOP exists (the kill switch): log one line and exit 0 without touching anything.
  - One run at a time (flock on <dir>/.poll.lock); a run that finds the lock held exits 0.
  - GET /v1/agent/feedback; each new item is written to <dir>/inbox/<id>/item.json (and screenshot.jpg when it has one)
    through a temp folder and a rename, and only then acked. A crash or failed ack between the two re-delivers the item,
    which is acked again without a second folder; an id already in inbox/, parked/ or done/ is never saved twice.
  - Items in inbox/ not yet handed over (claims.tsv: id TAB epoch), or handed over more than 24 h ago and still there, go
    to the open feedback agent (Paseo label role=athena-feedback) with `paseo send --behavior steer`, or a new agent is
    started with `paseo run`. If Paseo can't be asked, nothing is claimed and the next run tries again (never a second
    agent on a guess).
  The poll never builds or ships anything itself.

status: POST /v1/agent/feedback/{id}/status. The note is one plain line of at most 300 characters (control and bidi
characters are removed). Network errors, 429 and 5xx are retried with backoff. Exit 0 set, 1 the hub could not be reached
or kept failing (try again later), 2 usage or setup error, 3 the hub refused it (unknown id, token, validation).

can-ship: exit 0 when STOP is absent and fewer than 5 ships are recorded for today (UTC) in <dir>/ships.tsv; else exit 1
with the reason. record-ship appends "<UTC time> TAB <id> TAB <commit>" to ships.tsv.

Settings: ATHENA_HUB_URL, ATHENA_AGENT_TOKEN_FILE and ATHENA_FEEDBACK_DIR, else ~/.config/athena/feedback.json
({"hubUrl", "tokenFile", "dir", "repoDir", "runbook", "wikiDir"}), else the defaults below. The agent token (scopes
feedback:read/ack/status) is read from its file, sent only as a bearer to the configured hub (https; http only for
localhost), never through a proxy or a redirect, and never printed. Logs (stderr, so the journal) hold ids, counts and
error kinds: never feedback text, the token or URLs. Folders are 0700 and files 0600. Python 3 standard library only.
"""
import argparse
import datetime
import fcntl
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~")
CONFIG = os.path.join(HOME, ".config", "athena", "feedback.json")
DEFAULTS = {
    "tokenFile": os.path.join(HOME, ".config", "athena", "agent-token"),
    "dir": os.path.join(HOME, "athena-feedback"),
    "repoDir": os.path.join(HOME, "Projects", "athena"),
    "wikiDir": os.path.join(HOME, "agent-wiki"),
    "runbook": os.path.join(HOME, "agent-wiki", "projects", "pf1007-photo-frame", "runbooks", "feedback-agent.md"),
}
# paseo is a node script and systemd user units don't get the login PATH, so put node (the fnm default) and bun on it
TOOL_DIRS = [os.path.join(HOME, p) for p in (".local/share/fnm/aliases/default/bin", ".bun/bin", ".local/bin")]

ID_RE = re.compile(r"fb_[a-z2-7]{16}")   # the hub's feedback ids; anything else is never used as a path
STATUSES = ("triaged", "building", "shipped", "declined")
# fromAdmin: the hub says an admin (Amber) sent it; the runbook treats that as her decision, never needing approval
ITEM_FIELDS = ("id", "receivedAt", "category", "platform", "appVersion", "deviceLabel", "text", "hasScreenshot", "fromAdmin")
MAX_NOTE = 300
DAILY_CAP = 5
RENAG_SECONDS = 24 * 3600
PAGE = 50                                # the hub's largest page
MAX_ROUNDS = 20
MAX_LIST = 8 * 1024 * 1024
MAX_SHOT = 32 * 1024 * 1024
AGENT_LABEL = "role=athena-feedback"
AGENT_PROVIDER = "claude/claude-opus-5-5"
OPEN_AGENT = ("running", "idle", "initializing")   # initializing: one started by the previous run, still coming up
STATUS_ATTEMPTS = 4
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f؜‎‏  ‪-‮⁦-⁩﻿]")


class SetupError(Exception):
    """Missing or bad settings (token, hub URL, config file): exit 2."""


class Usage(Exception):
    """A mistake in the arguments: exit 2."""


class HubError(Exception):
    """A hub call that failed. .code is the HTTP status (None for network errors)."""

    def __init__(self, what, code=None, retry_after=0.0):
        super().__init__(what)
        self.code = code
        self.retry_after = retry_after

    @property
    def transient(self):
        return self.code is None or self.code >= 500 or self.code in (408, 429)


class HandoffError(Exception):
    """Paseo could not be asked; the items stay unclaimed for the next run."""


def log(msg):
    print(f"athena-feedback: {msg}", file=sys.stderr, flush=True)


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


# ---- settings and files ---------------------------------------------------------------------------------------------

class Settings:
    def __init__(self):
        cfg = {}
        try:
            with open(CONFIG, encoding="utf-8") as f:
                cfg = json.load(f)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            raise SetupError(f"{CONFIG} could not be read ({type(e).__name__})") from None
        if not isinstance(cfg, dict):
            raise SetupError(f"{CONFIG} must hold a JSON object")

        def pick(env, key):
            value = os.environ.get(env, "") if env else ""
            return os.path.expanduser(str(value or cfg.get(key) or DEFAULTS[key]))

        self.hub_url = os.environ.get("ATHENA_HUB_URL") or str(cfg.get("hubUrl") or "")
        self.token_file = pick("ATHENA_AGENT_TOKEN_FILE", "tokenFile")
        self.dir = pick("ATHENA_FEEDBACK_DIR", "dir")
        self.repo = pick(None, "repoDir")
        self.wiki = pick(None, "wikiDir")
        self.runbook = pick(None, "runbook")
        self.inbox = os.path.join(self.dir, "inbox")
        self.done = os.path.join(self.dir, "done")
        # Items the agent left for Amber (branch only, "Needs Amber"): kept out of inbox/ so the 24 h re-nag doesn't
        # hand them over (and alert her) again every day
        self.parked = os.path.join(self.dir, "parked")
        self.stop = os.path.join(self.dir, "STOP")
        self.claims = os.path.join(self.dir, "claims.tsv")
        self.ships = os.path.join(self.dir, "ships.tsv")


def private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


def write_private(path, data):
    """A new 0600 file, fsynced. Callers write into a temp folder or rename afterwards, so it is never seen half written."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def append_private(path, line):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(path, 0o600)


def item_names(s):
    """Ids of the item folders in inbox/, parked/ and done/."""
    names = set()
    for d in (s.inbox, s.parked, s.done):
        try:
            names.update(n for n in os.listdir(d) if ID_RE.fullmatch(n) and os.path.isdir(os.path.join(d, n)))
        except OSError:
            pass
    return names


def resolve_id(s, arg):
    """A full id, or a prefix (with or without "fb_") of exactly one item folder in inbox/, parked/ or done/."""
    if ID_RE.fullmatch(arg):
        return arg  # the folder may already be gone; the hub decides whether it knows the id
    if not re.fullmatch(r"[a-z0-9_]{4,}", arg):
        raise Usage("give a feedback id (fb_...) or a unique prefix of one (at least 4 characters)")
    matches = sorted(n for n in item_names(s) if n.startswith(arg) or n.startswith("fb_" + arg))
    if not matches:
        raise Usage(f"no item in {s.inbox}, {s.parked} or {s.done} starts with {arg!r}")
    if len(matches) > 1:
        raise Usage(f"{arg!r} matches {len(matches)} items: give more of the id")
    return matches[0]


def clean_note(note):
    """One plain line: control and bidi characters become spaces, runs of whitespace one space."""
    return " ".join(_CTRL.sub(" ", str(note)).split())


# ---- the hub ----------------------------------------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # the bearer token must never follow a redirect to another place
        return None


def check_hub(url):
    u = urllib.parse.urlparse(url or "")
    local = u.hostname in ("localhost", "127.0.0.1", "::1")
    if not u.hostname or u.username or u.password or u.query or u.fragment:
        raise SetupError("set hubUrl in feedback.json (or ATHENA_HUB_URL) to the hub's base URL")
    if u.scheme != "https" and not (u.scheme == "http" and local):
        raise SetupError("the hub URL must be https:// (http:// only for localhost): the token is sent as a bearer")
    return url.rstrip("/")


def read_token(path):
    try:
        with open(path, encoding="utf-8") as f:
            token = f.read().strip()
        mode = os.stat(path).st_mode
    except OSError as e:
        raise SetupError(f"the agent token file {path} could not be read ({type(e).__name__})") from None
    if not token or any(c.isspace() or not c.isprintable() for c in token):
        raise SetupError(f"the agent token file {path} is empty or malformed")
    if mode & 0o077:
        log(f"warning: {path} is readable by other users; chmod 600 it")
    return token


class Hub:
    def __init__(self, url, token_file):
        self.base = check_hub(url)
        self.token = read_token(token_file)
        # No proxy handler (the token goes to the hub only) and no redirects
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)

    def call(self, method, path, body=None, limit=64 * 1024):
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json", "User-Agent": "athena-feedback"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with self.opener.open(req, timeout=30) as r:
                out = r.read(limit + 1)
        except urllib.error.HTTPError as e:
            try:
                retry = float(e.headers.get("Retry-After") or 0)
            except (TypeError, ValueError):
                retry = 0.0
            e.close()
            raise HubError(f"HTTP {e.code}", e.code, retry) from None
        except urllib.error.URLError as e:
            # Error kinds only: the messages can name the host
            reason = e.reason if isinstance(e.reason, BaseException) else e
            raise HubError(type(reason).__name__) from None
        except (OSError, http.client.HTTPException) as e:
            raise HubError(type(e).__name__) from None
        if len(out) > limit:
            raise HubError("response too large")
        return out

    def list_items(self):
        try:
            page = json.loads(self.call("GET", f"/v1/agent/feedback?limit={PAGE}", limit=MAX_LIST))
        except ValueError:
            raise HubError("unexpected response") from None
        items = page.get("items") if isinstance(page, dict) else None
        if not isinstance(items, list):
            raise HubError("unexpected response")
        return items


# ---- poll ---------------------------------------------------------------------------------------------------------------

def save_item(hub, item, s):
    """Writes a new item to inbox/<id>/ through a temp folder and a rename. True if written, False if already saved."""
    fid = item["id"]
    if any(os.path.isdir(os.path.join(d, fid)) for d in (s.inbox, s.parked, s.done)):
        return False
    tmp = os.path.join(s.inbox, f".{fid}.tmp")
    shutil.rmtree(tmp, ignore_errors=True)  # left by a run that crashed mid-save
    os.mkdir(tmp, 0o700)
    try:
        record = {k: item.get(k) for k in ITEM_FIELDS}
        if item.get("hasScreenshot") is True:
            try:
                shot = hub.call("GET", f"/v1/agent/feedback/{fid}/screenshot", limit=MAX_SHOT)
                write_private(os.path.join(tmp, "screenshot.jpg"), shot)
            except HubError as e:
                if e.code != 404:
                    raise  # not saved, not acked: the next run tries again
                record["screenshotMissing"] = True  # the hub lost the file; it will not come back
        write_private(os.path.join(tmp, "item.json"), (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        fsync_dir(tmp)
        os.rename(tmp, os.path.join(s.inbox, fid))
        fsync_dir(s.inbox)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return True


def pull(hub, s):
    """Saves then acks every unacked item. Returns (new items, whether everything worked)."""
    new, ok, acked = 0, True, set()
    for _ in range(MAX_ROUNDS):
        try:
            items = hub.list_items()
        except HubError as e:
            log(f"could not list feedback ({e})")
            return new, False
        progress = False
        for item in items:
            fid = item.get("id") if isinstance(item, dict) else None
            if not isinstance(fid, str) or not ID_RE.fullmatch(fid):
                log("skipped an item with an unexpected id (left unacked)")
                ok = False
                continue
            if fid in acked:
                continue  # acked this run but still listed: the next run tries again
            try:
                if save_item(hub, item, s):
                    new += 1
            except HubError as e:
                log(f"{fid}: screenshot download failed ({e}); not acked, the next run tries again")
                ok = False
                continue
            except OSError as e:
                log(f"{fid}: could not be saved ({type(e).__name__}); not acked")
                ok = False
                continue
            try:
                hub.call("POST", f"/v1/agent/feedback/{fid}/ack")
            except HubError as e:
                log(f"{fid}: saved but the ack failed ({e}); it will be delivered again and not saved twice")
                ok = False
                continue
            acked.add(fid)
            progress = True
        if len(items) < PAGE or not progress:
            break
    return new, ok


def read_claims(path):
    """id -> epoch seconds of the latest hand-over."""
    claims = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                p = line.rstrip("\n").split("\t")
                if len(p) == 2 and ID_RE.fullmatch(p[0]) and p[1].isdigit():
                    claims[p[0]] = max(claims.get(p[0], 0), int(p[1]))
    except FileNotFoundError:
        pass
    return claims


def waiting(s, now):
    """(never handed over, handed over 24+ h ago) ids among the inbox folders."""
    claims = read_claims(s.claims)
    fresh, renag = [], []
    try:
        names = sorted(os.listdir(s.inbox))
    except OSError:
        names = []
    for n in names:
        if not ID_RE.fullmatch(n) or not os.path.isdir(os.path.join(s.inbox, n)):
            continue
        at = claims.get(n)
        if at is None:
            fresh.append(n)
        elif now - at >= RENAG_SECONDS:
            renag.append(n)
    return fresh, renag


def tool_env():
    env = dict(os.environ)
    env["PATH"] = ":".join(TOOL_DIRS + [os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin"])
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def run_tool(cmd, env, timeout=120):
    try:
        r = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HandoffError(f"{os.path.basename(cmd[0])} {cmd[1]}: {type(e).__name__}") from None
    if r.returncode != 0:
        last = (r.stderr.strip().splitlines() or [""])[-1]
        raise HandoffError(f"{os.path.basename(cmd[0])} {cmd[1]} exited {r.returncode}" + (f": {clean_note(last)[:200]}" if last else ""))
    return r.stdout


def find_agent(paseo, env):
    """The id of the newest open feedback agent, or None when there is none. Raises HandoffError if Paseo can't say."""
    try:
        data = json.loads(run_tool([paseo, "ls", "-g", "--label", AGENT_LABEL, "--json"], env, timeout=60))
    except ValueError:
        raise HandoffError("paseo ls: unexpected output") from None
    agents = data if isinstance(data, list) else data.get("agents") if isinstance(data, dict) else None
    if not isinstance(agents, list):
        raise HandoffError("paseo ls: unexpected output")
    open_ids = [a["id"] for a in agents
                if isinstance(a, dict) and a.get("status") in OPEN_AGENT and isinstance(a.get("id"), str) and a["id"]]
    if len(open_ids) <= 1:
        return open_ids[0] if open_ids else None
    # Several open: the newest by CreatedAt. `ls` lists newest first, so that order breaks ties and covers inspect failures.
    best, best_key = open_ids[0], None
    for n, aid in enumerate(open_ids):
        try:
            created = str(json.loads(run_tool([paseo, "inspect", aid, "--json"], env, timeout=60)).get("CreatedAt") or "")
        except (HandoffError, ValueError, AttributeError):
            created = ""
        key = (created, -n)
        if best_key is None or key > best_key:
            best, best_key = aid, key
    return best


def id_list(ids, most=12):
    return ", ".join(ids[:most]) + (f" and {len(ids) - most} more" if len(ids) > most else "")


def handoff(s, fresh, renag):
    env = tool_env()
    if os.path.isdir(os.path.join(s.wiki, ".git")):
        # So the agent reads the current runbook; a failure only means it reads the copy it has
        try:
            subprocess.run(["git", "-C", s.wiki, "pull", "-q", "--ff-only"], env=env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=True)
        except (OSError, subprocess.SubprocessError):
            log("wiki pull failed (ignored)")
    paseo = shutil.which("paseo", path=env["PATH"])
    if not paseo:
        raise HandoffError("paseo not found")
    agent = find_agent(paseo, env)
    if agent:
        parts = []
        if fresh:
            parts.append(f"New athena feedback: {len(fresh)} item(s) in {s.inbox} ({id_list(fresh)}).")
        if renag:
            parts.append(f"Still in the inbox more than 24 h after being handed to you: {id_list(renag)}.")
        parts.append(f"At your next stopping point (finish the step you are in first), process them following the runbook "
                     f"{s.runbook}. If {s.stop} exists, stop instead.")
        run_tool([paseo, "send", "--no-wait", "--behavior", "steer", agent, " ".join(parts)], env)
        log(f"handed {len(fresh)} new and {len(renag)} waiting item(s) to the open feedback agent")
    else:
        prompt = (f"You are the athena feedback agent. Read the runbook {s.runbook} first and follow it exactly. Then process "
                  f"every item in {s.inbox} ({len(fresh) + len(renag)} waiting), one at a time. If {s.stop} exists, stop.")
        run_tool([paseo, "run", "--no-wait", "--cwd", s.repo, "--provider", AGENT_PROVIDER, "--mode", "auto",
                  "--title", "athena feedback", "--label", AGENT_LABEL, prompt], env)
        log(f"started a feedback agent for {len(fresh) + len(renag)} item(s)")


def cmd_poll(argv):
    argparse.ArgumentParser(prog="athena_feedback.py poll", description="Pull new feedback and hand it to the agent.").parse_args(argv)
    s = Settings()
    if os.path.exists(s.stop):
        log("STOP file present: doing nothing")
        return 0
    private_dir(s.dir)
    lock = os.open(os.path.join(s.dir, ".poll.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another poll is still running: skipping this one")
        os.close(lock)
        return 0
    try:
        private_dir(s.inbox)
        private_dir(s.done)
        private_dir(s.parked)
        hub = Hub(s.hub_url, s.token_file)
        new, ok = pull(hub, s)
        if new:
            log(f"saved {new} new item(s)")
        # Hand over what is waiting even when the hub failed: those items are already saved
        now = int(time.time())
        fresh, renag = waiting(s, now)
        if not fresh and not renag:
            return 0 if ok else 1
        try:
            handoff(s, fresh, renag)
        except HandoffError as e:
            log(f"hand-off failed ({e}); the next run tries again")
            return 1
        append_private(s.claims, "".join(f"{i}\t{now}\n" for i in fresh + renag))
        return 0 if ok else 1
    finally:
        os.close(lock)


# ---- status ---------------------------------------------------------------------------------------------------------------

def cmd_status(argv):
    p = argparse.ArgumentParser(prog="athena_feedback.py status", description="Set the status the sender sees for one item.")
    p.add_argument("id", help="feedback id (fb_...) or a unique prefix of an item in inbox/, parked/ or done/")
    p.add_argument("status", choices=STATUSES)
    p.add_argument("note", help=f"one short neutral line shown to the sender, at most {MAX_NOTE} characters")
    a = p.parse_args(argv)
    note = clean_note(a.note)
    if not note:
        raise Usage("the note is empty")
    if len(note) > MAX_NOTE:
        raise Usage(f"the note is {len(note)} characters; the most is {MAX_NOTE}")
    s = Settings()
    fid = resolve_id(s, a.id)
    hub = Hub(s.hub_url, s.token_file)
    backoff = float(os.environ.get("ATHENA_FEEDBACK_BACKOFF", "2"))
    last = None
    for attempt in range(1, STATUS_ATTEMPTS + 1):
        try:
            hub.call("POST", f"/v1/agent/feedback/{fid}/status", {"status": a.status, "note": note})
            print(f"{fid}: {a.status}")
            return 0
        except HubError as e:
            if not e.transient:
                hint = {401: "the agent token was rejected", 403: "the agent token lacks feedback:status",
                        404: "the hub does not know this id", 422: "the hub rejected the status or note"}.get(e.code)
                log(f"{fid}: the hub refused the status ({e}{': ' + hint if hint else ''})")
                return 3
            last = e
            if attempt < STATUS_ATTEMPTS:
                delay = max(backoff * 2 ** (attempt - 1), min(e.retry_after, 60.0))
                log(f"{fid}: status attempt {attempt} failed ({e}); retrying in {delay:g} s")
                time.sleep(delay)
    log(f"{fid}: the status was not set after {STATUS_ATTEMPTS} attempts ({last}); try again later")
    return 1


# ---- the daily cap ----------------------------------------------------------------------------------------------------------

def ships_today(path, today):
    """Rows in ships.tsv for today (UTC). Raises Usage on a malformed row, so the cap fails closed."""
    n = 0
    try:
        with open(path, encoding="utf-8") as f:
            for i, line in enumerate(f, 1):
                if not line.strip():
                    continue
                p = line.rstrip("\n").split("\t")
                if len(p) != 3 or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", p[0]):
                    raise Usage(f"{path} line {i} is malformed (fix it by hand)")
                n += p[0].startswith(today)
    except FileNotFoundError:
        pass
    return n


def cmd_can_ship(argv):
    argparse.ArgumentParser(prog="athena_feedback.py can-ship", description="May the agent merge another change today?").parse_args(argv)
    s = Settings()
    if os.path.exists(s.stop):
        print(f"no: the kill switch is on ({s.stop} exists)", file=sys.stderr)
        return 1
    try:
        n = ships_today(s.ships, utcnow().strftime("%Y-%m-%d"))
    except (Usage, OSError) as e:
        print(f"no: the ship log could not be read ({e if isinstance(e, Usage) else type(e).__name__})", file=sys.stderr)
        return 1
    if n >= DAILY_CAP:
        print(f"no: {n} ships recorded today (UTC); the daily cap is {DAILY_CAP}", file=sys.stderr)
        return 1
    print(f"yes: {n} of {DAILY_CAP} ships recorded today (UTC)")
    return 0


def cmd_record_ship(argv):
    p = argparse.ArgumentParser(prog="athena_feedback.py record-ship", description="Record a merge to main for the daily cap.")
    p.add_argument("id", help="feedback id (fb_...) or a unique prefix")
    p.add_argument("commit", help="the merged commit hash")
    a = p.parse_args(argv)
    commit = a.commit.lower()
    if not re.fullmatch(r"[0-9a-f]{7,40}", commit):
        raise Usage("the commit must be a hex hash (7 to 40 characters)")
    s = Settings()
    fid = resolve_id(s, a.id)
    private_dir(s.dir)
    now = utcnow()
    fd = os.open(s.ships, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            with open(s.ships, encoding="utf-8") as f:
                rows = [line.rstrip("\n").split("\t") for line in f]
        except OSError:
            rows = []
        if any(r[1:] == [fid, commit] for r in rows if len(r) == 3):
            print(f"{fid} {commit} is already recorded")
            return 0
        append_private(s.ships, f"{now.strftime('%Y-%m-%dT%H:%M:%SZ')}\t{fid}\t{commit}\n")
        n = ships_today(s.ships, now.strftime("%Y-%m-%d"))
    finally:
        os.close(fd)
    print(f"recorded: {n} of {DAILY_CAP} ships today (UTC)")
    if n > DAILY_CAP:
        print(f"warning: that is over the daily cap of {DAILY_CAP}", file=sys.stderr)
    return 0


COMMANDS = {"poll": cmd_poll, "status": cmd_status, "can-ship": cmd_can_ship, "record-ship": cmd_record_ship}


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if not args or args[0] not in COMMANDS:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    try:
        return COMMANDS[args[0]](args[1:])
    except (SetupError, Usage) as e:
        log(f"error: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
