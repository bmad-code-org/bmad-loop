"""OpencodeHttpAdapter: unit tests + fake-binary E2E against a FakeOpencode.

The E2E cases spawn the adapter's real code path end to end: a fake `opencode`
binary (a stdlib-only HTTP server implementing the pinned 1.18.2 surface —
see the ``opencode_http`` module docstring) is launched by the adapter itself via the
conftest ``write_script_launcher`` shim, scripted per scenario through env vars
riding ``spec.env`` (the same channel the engine's BMAD_LOOP_* contract uses).
Everything binds 127.0.0.1; no real opencode binary or network access anywhere.
"""

from __future__ import annotations

import contextlib
import dataclasses
import inspect
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import (
    HAVE_PIDFD,
    RECORDED_CHILD_GLOB,
    bind_recorded_child,
    kill_recorded_child,
    preflight_pidfd_support,
    proc_starttime,
    recorded_child,
    recorded_children_swept,
    write_script_launcher,
)

from bmad_loop import runs
from bmad_loop.adapters import base as adapter_base
from bmad_loop.adapters import generic, opencode_http
from bmad_loop.adapters.base import (
    USAGE_LIMIT_BLOCKED,
    ZERO_TOKEN_TIMEOUT_EVIDENCE,
    AdapterTaskDirectoryError,
    SessionHandle,
    SessionResult,
    SessionSpec,
)
from bmad_loop.adapters.generic import BUDGET_NUDGE_TEXT, NUDGE_TEXT, STALL_NUDGE_TEXT
from bmad_loop.adapters.opencode_http import (
    _RESET,
    _TOOL_COLOR,
    USAGE_STASH_CAP,
    OpencodeDevAdapter,
    OpencodeHttpAdapter,
    OpencodeNudgeSendError,
    OpencodeServerError,
    _free_port,
    _now_ms,
    _parse_sse_lines,
    _role_color,
    _ServerSession,
    _sum_args,
    _sum_usage,
)
from bmad_loop.adapters.opencode_protocol import SUPPORTED, UsageFault, V1Protocol, V2Protocol
from bmad_loop.adapters.profile import get_profile
from bmad_loop.bmadconfig import ProjectPaths
from bmad_loop.journal import TASK_CYCLE_ARTIFACTS
from bmad_loop.model import UNATTRIBUTED_MODEL, TokenUsage
from bmad_loop.policy import LimitsPolicy, NotifyPolicy, Policy
from bmad_loop.process_host import ProcessHostError, get_process_host

# A pinned example timestamp from the pins file (§4): OpenCode `time.*` values
# are epoch MILLISECONDS. The proof-of-work floor must live in the same unit —
# a ns-vs-ms comparison is always False and silently disables the poll
# fallback, so these tests anchor the unit explicitly.
PINNED_EPOCH_MS = 1_784_218_739_410

# ---------------------------------------------------------------- FakeOpencode
#
# Scenario contract (FAKE_OPENCODE_SCENARIO):
#   completed          prompt -> write result.json -> SSE session.idle
#   nudge-then-complete first prompt idles result-less; the second (the nudge)
#                      writes the result and idles
#   stall              every prompt idles result-less, forever
#   busy-forever       the turn never finishes and never idles
#   busy-big-usage     busy-forever, but /session/:id/message reports an
#                      assistant message with huge token counts mid-turn
#                      (completed=0, so the poll fallback never reads it as
#                      proof-of-work) — the budget-guard runaway
#   big-usage-then-complete  same huge mid-turn usage, but the turn finishes
#                      after ~0.5s (result + idle) — the warn-mode runaway
#                      that runs to its natural end
#   die-after-result   prompt -> write result.json -> the server process exits
#   die-no-result      prompt -> the server process exits
#   sse-black-hole     the SSE stream closes right after connecting (every
#                      reconnect); the turn completes result+messages only —
#                      completion is reachable only via the HTTP poll fallback
#   html-health        the health route answers 200 text/html (the web-UI
#                      shell a server of another major serves for its routes)
#   sse-drop-once      completed, but the FIRST event stream closes right after
#                      server.connected, and the turn ends only once the reconnect
#                      is up (until then an HTTP probe reads busy) — the turn end
#                      arrives on the reconnect however slowly the client reconnects
#   provider-outage    (V2) the turn never finishes: the provider is down, so the
#                      stream carries `session.retry.scheduled` frames (the shape
#                      captured live from 2.0.27 on a closed port) and nothing else
#   provider-outage-after-work  the same, but Session.Info reports the tokens of
#                      work already done (the #764 veto's measurement)
#   provider-quota     (V2) the provider refuses on quota: no retry, the turn
#                      fails at once (`session.step.failed` + `session.execution.failed`,
#                      `provider.quota` status 402 — the shapes captured from 2.0.27)
#   provider-quota-settling  provider-quota in 2.0.27's real order: the session
#                      stays on `/api/session/active` ~0.5s AFTER its
#                      `session.execution.failed` is published
#   provider-quota-after-work  provider-quota, but Session.Info reports the
#                      tokens of work already done (the #764 veto's measurement)
#   background-child   (V2) the first turn starts a `background: true` child
#                      session and ends result-less while the child runs; ~1s
#                      later the child writes the result and goes idle. While
#                      a child exists `/api/session?parentID=<SESSION_ID>` lists
#                      it; while it runs `/api/session/active` lists it too
#   background-child-stuck  (V2) the parent writes the result and ends its turn;
#                      its background child runs forever
#   active-map-fault   (V2) completed, but `/api/session/active` answers 500
# FAKE_OPENCODE_START_FAILURES=N makes the first N spawns exit(1) pre-bind;
# FAKE_OPENCODE_START_FAILURE_LINE is printed to stdout just before each such exit.
# FAKE_OPENCODE_LOG_LINE: written to the server's own stdout at the top of every
# turn — i.e. into logs/<task_id>.server.out, which is the channel the env-fault
# post-mortem reads (NOT <task_id>.log, the curated conversation transcript).
# Unset = silent, so every other scenario is unaffected.
# FAKE_OPENCODE_VERSION: what `--version` prints (default "1.18.2"); read from
# the TEST process env, since the adapter probes `--version` before it builds the
# session env — set it with monkeypatch.setenv. A 2.x value also switches the
# server to its V2 mode: the `/api/*` surface pinned in the `opencode_protocol`
# module docstring (`data`-envelope frames, a `: heartbeat` SSE comment, the
# turn end as `session.execution.succeeded`, a child session's turn end first
# to prove the filter). Each mode answers the OTHER mode's GET routes with the
# web-UI HTML shell, so a cross-protocol call fails loudly. The V2 message route
# pages and orders as pinned (`limit`/`order`/`cursor`; every read is recorded in
# message_reads.jsonl); the busy-zero-* scenarios report a completed zero-token
# step V2-shaped (a provider error / an interrupt's `aborted`, no tokens).
# FAKE_OPENCODE_HISTORY=N (V2): N older user messages ahead of this run's, so a
# transcript spans several pages. FAKE_OPENCODE_DEFAULT_MODEL (V2): the
# `provider/model` `/api/model/default` answers ("" = none — `data: null`);
# `/api/model` lists mock/mock-1 (variants low|medium|high) and mock/mock-2
# (turbo).
# FAKE_OPENCODE_SPEC_PATH/_SPEC_TEXT: a bmad-dev-auto-style terminal spec the
# turn writes wherever a scenario writes its result (and at the start of
# busy-forever, for the post-kill rescue). Unset = no-op, like RESULT_PATH.
#
# Recordings under FAKE_OPENCODE_DIR: sessions.jsonl (incl. the Authorization
# header), prompts.jsonl, aborts.jsonl, streams.jsonl (one line per event-stream
# connect), pid (the server's own pid).

FAKE_OPENCODE = r"""
import itertools, json, os, re, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

VERSION = os.environ.get("FAKE_OPENCODE_VERSION", "1.18.2")

if sys.argv[1:] == ["--version"]:
    # The adapter's pre-spawn protocol detection: answered from the caller's own
    # env (the probe runs before any session env exists), so it is checked
    # before anything below reads FAKE_OPENCODE_DIR.
    print(VERSION, flush=True)
    sys.exit(0)

_VERSION_MATCH = re.search(r"(\d+)\.(\d+)\.(\d+)", VERSION)
V2 = bool(_VERSION_MATCH) and _VERSION_MATCH.group(1) == "2"
VERSION_NUM = _VERSION_MATCH.group(0) if _VERSION_MATCH else VERSION

SCENARIO = os.environ.get("FAKE_OPENCODE_SCENARIO", "completed")
REC_DIR = os.environ["FAKE_OPENCODE_DIR"]
RESULT_PATH = os.environ.get("FAKE_OPENCODE_RESULT_PATH", "")
LOG_LINE = os.environ.get("FAKE_OPENCODE_LOG_LINE", "")
SPEC_PATH = os.environ.get("FAKE_OPENCODE_SPEC_PATH", "")
SPEC_TEXT = os.environ.get("FAKE_OPENCODE_SPEC_TEXT", "")
START_FAILURES = int(os.environ.get("FAKE_OPENCODE_START_FAILURES", "0"))
HISTORY = int(os.environ.get("FAKE_OPENCODE_HISTORY", "0"))
DEFAULT_MODEL = os.environ.get("FAKE_OPENCODE_DEFAULT_MODEL", "mock/mock-1")

argv = sys.argv[1:]
assert argv and argv[0] == "serve", argv
PORT = int(argv[argv.index("--port") + 1])
HOST = argv[argv.index("--hostname") + 1]
print(f"FAKE_STDOUT_CANARY listening on {HOST}:{PORT}", flush=True)

if START_FAILURES:
    counter = os.path.join(REC_DIR, "start-count")
    n = 0
    if os.path.exists(counter):
        with open(counter, encoding="utf-8") as fh:
            n = int(fh.read().strip() or 0)
    with open(counter, "w", encoding="utf-8") as fh:
        fh.write(str(n + 1))
    if n < START_FAILURES:
        if os.environ.get("FAKE_OPENCODE_START_FAILURE_LINE"):
            print(os.environ["FAKE_OPENCODE_START_FAILURE_LINE"], flush=True)
        sys.exit(1)

SESSION_ID = "ses_fake0000000000000000000001"
CHILD_SESSION_ID = "ses_fakechild00000000000000001"
LOCK = threading.Lock()
STATE = {"busy": False, "completed_ms": 0, "prompts": 0, "streams": 0,
         "child": False, "child_busy": False}
EVENTS = []
EVENT_IDS = itertools.count(1)
USER_MSGS = []  # V2 inbox items, oldest first


def now_ms():
    return int(time.time() * 1000)


def record(name, obj):
    with LOCK:
        with open(os.path.join(REC_DIR, name), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj) + "\n")


def push(evt):
    with LOCK:
        EVENTS.append(evt)


def pop_events():
    with LOCK:
        out, EVENTS[:] = EVENTS[:], []
    return out


def idle_event():
    return {"type": "session.idle", "properties": {"sessionID": SESSION_ID}}


def v2_frame(etype, **data):
    # One V2 `/api/event` frame: the session id rides under `data`.
    return {"id": f"evt_fake{next(EVENT_IDS):08d}", "created": now_ms(), "type": etype,
            "data": data}


def turn_tokens():
    # The usage a finished turn reports (one assistant message's worth).
    if SCENARIO in ("busy-big-usage", "big-usage-then-complete"):
        return {"input": 4000000, "output": 1000000, "reasoning": 0,
                "cache": {"read": 0, "write": 0}}
    with LOCK:
        done = STATE["completed_ms"]
    if done or SCENARIO in ("provider-outage-after-work", "provider-quota-after-work"):
        return {"input": 100, "output": 50, "reasoning": 5, "cache": {"read": 7, "write": 3}}
    return {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}


def push_turn_start():
    if V2:
        push(v2_frame("session.execution.started", sessionID=SESSION_ID))
        push(v2_frame("session.step.started", sessionID=SESSION_ID))
        # A child (subagent) session's turn end shares the stream: it must not
        # read as this session's.
        push(v2_frame("session.execution.succeeded", sessionID=CHILD_SESSION_ID))


def push_idle():
    if not V2:
        push(idle_event())
        return
    push(v2_frame("session.text.ended", sessionID=SESSION_ID, text="Done."))
    push(v2_frame("session.step.ended", sessionID=SESSION_ID, finish="stop",
                  tokens=turn_tokens(), cost=0.01))
    push(v2_frame("session.usage.updated", sessionID=SESSION_ID, tokens=turn_tokens()))
    push(v2_frame("session.execution.succeeded", sessionID=SESSION_ID))


def write_result():
    if RESULT_PATH:
        with open(RESULT_PATH, "w", encoding="utf-8") as fh:
            json.dump({"ok": True, "workflow": "fake-triage"}, fh)


def write_spec():
    if SPEC_PATH:
        os.makedirs(os.path.dirname(SPEC_PATH), exist_ok=True)
        with open(SPEC_PATH, "w", encoding="utf-8") as fh:
            fh.write(SPEC_TEXT)


def finish_turn():
    with LOCK:
        STATE["completed_ms"] = now_ms()
        STATE["busy"] = False


def start_child():
    # A `background: true` subagent: listed under the parent, running.
    with LOCK:
        STATE["child"] = True
        STATE["child_busy"] = True


def finish_child_later():
    time.sleep(1.0)
    write_result()
    with LOCK:
        STATE["child_busy"] = False
    push(v2_frame("session.execution.succeeded", sessionID=CHILD_SESSION_ID))


def run_turn():
    with LOCK:
        STATE["busy"] = True
        n = STATE["prompts"]
    if LOG_LINE:
        print(LOG_LINE, flush=True)  # stdout is the adapter's tee'd session log
    # let the 204 flush before any scripted death tears the connection down
    time.sleep(0.15)
    push_turn_start()
    if SCENARIO == "sse-drop-once":
        deadline = time.time() + 10  # a reader that never reconnects fails the test
        while time.time() < deadline:
            with LOCK:
                if STATE["streams"] >= 2:
                    break
            time.sleep(0.02)
    if SCENARIO in ("completed", "sse-drop-once", "active-map-fault"):
        write_result(); write_spec(); finish_turn(); push_idle()
    elif SCENARIO == "background-child":
        if n == 1:
            start_child()
            threading.Thread(target=finish_child_later, daemon=True).start()
        finish_turn(); push_idle()
    elif SCENARIO == "background-child-stuck":
        start_child(); write_result(); finish_turn(); push_idle()
    elif SCENARIO == "nudge-then-complete":
        if n >= 2:
            write_result()
        finish_turn(); push_idle()
    elif SCENARIO == "stall":
        finish_turn(); push_idle()
    elif SCENARIO in ("busy-forever", "busy-big-usage", "busy-zero-errored", "busy-zero-aborted"):
        write_spec()  # visible only post-kill: the turn never ends or idles
    elif SCENARIO in ("provider-quota", "provider-quota-settling", "provider-quota-after-work"):
        error = {"type": "provider.quota", "status": 402,
                 "message": "You exceeded your current quota, please check your plan "
                            "and billing details.",
                 "response": {"body": '{"error": {"type": "insufficient_quota"}}'}}
        push(v2_frame("session.step.failed", sessionID=SESSION_ID,
                      assistantMessageID="msg_fakeasst1", error=error, files=[]))
        if SCENARIO == "provider-quota-settling":
            push(v2_frame("session.execution.failed", sessionID=SESSION_ID, error=error))
            time.sleep(0.5)
        with LOCK:
            STATE["busy"] = False  # the turn is over; nothing was spent
        if SCENARIO in ("provider-quota", "provider-quota-after-work"):
            push(v2_frame("session.execution.failed", sessionID=SESSION_ID, error=error))
    elif SCENARIO in ("provider-outage", "provider-outage-after-work"):
        for attempt in (2, 3, 4):  # live, the first retry is attempt 2
            push(v2_frame("session.retry.scheduled", sessionID=SESSION_ID,
                          assistantMessageID="msg_fakeasst1", attempt=attempt,
                          at=now_ms() + 1000 * attempt,
                          error={"type": "provider.transport",
                                 "message": "ConnectionRefused: Unable to connect. "
                                            "Is the computer able to access the url?"}))
    elif SCENARIO == "big-usage-then-complete":
        time.sleep(0.35)  # stay busy through several fast heartbeat samples
        write_result(); finish_turn(); push_idle()
    elif SCENARIO == "die-after-result":
        write_result(); os._exit(0)
    elif SCENARIO == "die-no-result":
        os._exit(0)
    elif SCENARIO == "sse-black-hole":
        write_result(); finish_turn()  # completion visible over HTTP only


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self):
        # The web-UI SPA shell a server answers for routes it does not own.
        body = b"<!doctype html><html><body>opencode</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if V2:
            self._get_v2()
        elif self.path.startswith("/api/") or (
            self.path == "/global/health" and SCENARIO == "html-health"
        ):
            self._html()
        elif self.path == "/global/health":
            self._json(200, {"healthy": True, "version": "1.18.2"})
        elif self.path == "/session/status":
            with LOCK:
                busy = STATE["busy"]
            self._json(200, {SESSION_ID: {"type": "busy"}} if busy else {})
        elif self.path.startswith("/session/") and self.path.endswith("/message"):
            with LOCK:
                done = STATE["completed_ms"]
            msgs = []
            if SCENARIO in ("busy-big-usage", "big-usage-then-complete"):
                msgs = [{
                    "info": {
                        "id": "msg_big1", "role": "assistant",
                        "time": {"created": now_ms() - 10, "completed": done},
                        "tokens": {"input": 4000000, "output": 1000000, "reasoning": 0,
                                   "cache": {"read": 0, "write": 0}},
                        "cost": 1.0,
                    },
                    "parts": [],
                }]
            elif SCENARIO in ("busy-zero-errored", "busy-zero-aborted"):
                # A finished zero-token step: a provider refusal (APIError) or
                # the step the timeout's abort cancelled (MessageAbortedError).
                name = "APIError" if SCENARIO == "busy-zero-errored" else "MessageAbortedError"
                msgs = [{
                    "info": {
                        "id": "msg_zero1", "role": "assistant",
                        "time": {"created": now_ms() - 10, "completed": now_ms()},
                        "tokens": {"input": 0, "output": 0, "reasoning": 0,
                                   "cache": {"read": 0, "write": 0}},
                        "error": {"name": name, "data": {"message": "fake"}},
                        "cost": 0,
                    },
                    "parts": [],
                }]
            elif done:
                msgs = [{
                    "info": {
                        "id": "msg_fake1", "role": "assistant",
                        "time": {"created": done - 10, "completed": done},
                        "tokens": {"input": 100, "output": 50, "reasoning": 5,
                                   "cache": {"read": 7, "write": 3}},
                        "cost": 0.01,
                    },
                    "parts": [],
                }]
            self._json(200, msgs)
        elif self.path == "/event":
            self._sse()
        else:
            self._json(404, {"name": "NotFoundError"})

    def _get_v2(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/info":
            if SCENARIO == "html-health":
                self._html()
            else:
                self._json(200, {"version": VERSION_NUM, "pid": os.getpid(),
                                 "urls": [f"http://{HOST}:{PORT}"],
                                 "paths": {"tmp": REC_DIR}, "capabilities": {}})
        elif path == "/api/event":
            self._sse()
        elif path == "/api/session/active":
            if SCENARIO == "active-map-fault":
                self._json(500, {"_tag": "InternalError"})
                return
            with LOCK:
                busy, child_busy = STATE["busy"], STATE["child_busy"]
            active = {SESSION_ID: {"type": "running"}} if busy else {}
            if child_busy:
                active[CHILD_SESSION_ID] = {"type": "running"}
            self._json(200, {"data": active})
        elif path == f"/api/session/{SESSION_ID}/message":
            self._message_page(parse_qs(urlsplit(self.path).query))
        elif path == f"/api/session/{SESSION_ID}":
            self._json(200, {"data": session_info()})
        elif path == "/api/session":
            parent = (parse_qs(urlsplit(self.path).query).get("parentID") or [""])[0]
            with LOCK:
                child = STATE["child"]
            children = [child_info()] if child and parent == SESSION_ID else []
            self._json(200, {"data": children, "cursor": {"previous": None, "next": None}})
        elif path in ("/api/model", "/api/model/default"):
            query = parse_qs(urlsplit(self.path).query)
            directory = (query.get("location[directory]") or [""])[0]
            if not os.path.isabs(directory):
                # the deepObject param is how V2 reads a location; a bare
                # `directory=` is ignored and falls back to the server's cwd
                self._json(404, {"_tag": "LocationNotFoundError"})
            elif path == "/api/model":
                self._json(200, {"location": {"directory": directory}, "data": MODELS})
            else:
                default = next((m for m in MODELS
                                if f"{m['providerID']}/{m['id']}" == DEFAULT_MODEL), None)
                self._json(200, {"location": {"directory": directory}, "data": default})
        elif path.startswith("/api/"):
            self._json(404, {"_tag": "NotFoundError"})
        else:
            self._html()  # every V1 route included: the web-UI shell

    def _message_page(self, query):
        # The pinned pagination: newest-first, `limit` 1..200 (a 400 outside it,
        # never clamped), `order` asc|desc, `cursor` walks on and may not be
        # combined with `order`; a full last page still carries a `next`, and
        # the walk ends on an empty page whose cursors are both null.
        record("message_reads.jsonl", {k: v[0] for k, v in query.items()})
        limit = int((query.get("limit") or ["50"])[0])
        if not 1 <= limit <= 200:
            self._json(400, {"_tag": "InvalidRequestError"})
            return
        if "cursor" in query and "order" in query:
            self._json(400, {"_tag": "InvalidCursorError"})
            return
        if "cursor" in query:
            order, offset = query["cursor"][0].split(":")
            offset = int(offset)
        else:
            order, offset = (query.get("order") or ["desc"])[0], 0
        msgs = v2_messages()  # oldest first
        if order == "desc":
            msgs.reverse()
        page = msgs[offset:offset + limit]
        nxt = f"{order}:{offset + limit}" if page else None
        prev = f"{order}:{max(offset - limit, 0)}" if page and offset else None
        self._json(200, {"data": page, "cursor": {"previous": prev, "next": nxt}})

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        with LOCK:
            STATE["streams"] += 1
            stream_no = STATE["streams"]
        record("streams.jsonl", {"n": stream_no, "path": self.path})

        def emit(evt):
            self.wfile.write(b"data: " + json.dumps(evt).encode("utf-8") + b"\n\n")
            self.wfile.flush()

        def beat():
            if V2:
                self.wfile.write(b": heartbeat\n\n")
                self.wfile.flush()
            else:
                emit({"type": "server.heartbeat", "properties": {}})

        try:
            emit(v2_frame("server.connected") if V2
                 else {"type": "server.connected", "properties": {}})
            if SCENARIO == "sse-black-hole":
                return  # close the stream: events are never deliverable
            if SCENARIO == "sse-drop-once" and stream_no == 1:
                beat()
                return  # the first stream breaks; queued events wait for the reconnect
            last_beat = time.time()
            while True:
                for evt in pop_events():
                    emit(evt)
                if time.time() - last_beat > 0.2:
                    beat()
                    last_beat = time.time()
                time.sleep(0.02)
        except OSError:
            return  # client went away

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if V2:
            self._post_v2(body)
        elif self.path == "/session":
            record("sessions.jsonl",
                   {"body": body, "auth": self.headers.get("Authorization", "")})
            self._json(200, {"id": SESSION_ID, "title": body.get("title", ""),
                             "cost": 0,
                             "tokens": {"input": 0, "output": 0, "reasoning": 0,
                                        "cache": {"read": 0, "write": 0}},
                             "time": {"created": now_ms(), "updated": now_ms()}})
        elif self.path.endswith("/prompt_async"):
            record("prompts.jsonl", body)
            with LOCK:
                STATE["prompts"] += 1
            threading.Thread(target=run_turn, daemon=True).start()
            self.send_response(204)
            self.end_headers()
        elif self.path.endswith("/abort"):
            record("aborts.jsonl", {"path": self.path})
            self._json(200, True)
        else:
            self._json(404, {"name": "NotFoundError"})

    def _post_v2(self, body):
        if self.path == "/api/session":
            record("sessions.jsonl",
                   {"body": body, "auth": self.headers.get("Authorization", "")})
            self._json(200, {"data": session_info(title=body.get("title", ""))})
        elif self.path == f"/api/session/{SESSION_ID}/prompt":
            record("prompts.jsonl", body)
            with LOCK:
                STATE["prompts"] += 1
                item = {"id": f"msg_fakeuser{STATE['prompts']:04d}",
                        "time": {"created": now_ms()}, "type": "user",
                        "payload": {"text": body.get("text", "")}, "delivery": "steer"}
                USER_MSGS.append(item)
            push(v2_frame("session.inbox.enqueued", sessionID=SESSION_ID, item=item))
            threading.Thread(target=run_turn, daemon=True).start()
            self._json(200, {"data": item})
        elif self.path == f"/api/session/{SESSION_ID}/interrupt":
            record("aborts.jsonl", {"path": self.path})
            with LOCK:
                busy = STATE["busy"]
            self._json(200, {"interrupted": busy})
        else:
            self._json(404, {"_tag": "NotFoundError"})


MODELS = [
    {"id": "mock-1", "modelID": "mock-1", "providerID": "mock", "name": "Mock 1",
     "variants": [{"id": "low", "settings": {"reasoningEffort": "low"}},
                  {"id": "medium", "settings": {"reasoningEffort": "medium"}},
                  {"id": "high", "settings": {"reasoningEffort": "high"}}]},
    {"id": "mock-2", "modelID": "mock-2", "providerID": "mock", "name": "Mock 2",
     "variants": [{"id": "turbo", "body": {"foo": "bar"}}]},
]


def session_info(title=""):
    # V2 `Session.Info`: `tokens` is the cumulative session aggregate.
    with LOCK:
        done = STATE["completed_ms"]
    return {"id": SESSION_ID, "title": title, "cost": 0.01 if done else 0,
            "tokens": turn_tokens(), "outcome": "succeeded" if done else None,
            "time": {"created": now_ms(), "updated": now_ms(), "idle": done or None}}


def child_info():
    # The background child's `Session.Info`, listed under the parent.
    return {"id": CHILD_SESSION_ID, "parentID": SESSION_ID, "title": "subagent", "cost": 0,
            "tokens": {"input": 10, "output": 5, "reasoning": 0,
                       "cache": {"read": 0, "write": 0}},
            "time": {"created": now_ms(), "updated": now_ms()}}


def v2_messages():
    # The whole V2 history, OLDEST first (the route pages and orders it): any
    # FAKE_OPENCODE_HISTORY filler, then this run's user messages, then the
    # turn's assistant message and its idle marker.
    with LOCK:
        done = STATE["completed_ms"]
        users = list(USER_MSGS)
    msgs = [{"id": f"msg_fakehist{i:05d}", "time": {"created": 1000 + i}, "type": "user",
             "text": f"old {i}"} for i in range(HISTORY)]
    msgs += [{"id": u["id"], "time": u["time"], "type": "user", "text": u["payload"]["text"]}
             for u in users]
    if SCENARIO in ("busy-zero-errored", "busy-zero-aborted"):
        # A finished zero-token step: a provider failure that exhausted its
        # retries, or the step an interrupt cancelled — both stamped completed,
        # neither carrying tokens.
        error = ({"type": "provider.transport", "message": "fake"}
                 if SCENARIO == "busy-zero-errored"
                 else {"type": "aborted", "message": "Step interrupted"})
        msgs.append({"id": "msg_fakezero1", "type": "assistant", "agent": "build",
                     "time": {"created": now_ms() - 10, "completed": now_ms()},
                     "model": {"id": "mock-1", "providerID": "mock"}, "content": [],
                     "finish": "error", "error": error, "cost": 0})
    elif done or SCENARIO in ("busy-big-usage", "big-usage-then-complete"):
        msgs.append({"id": "msg_fakeasst1", "type": "assistant", "agent": "build",
                     "time": {"created": (done or now_ms()) - 10, "streamed": done or None,
                              "completed": done or None},
                     "model": {"id": "mock-1", "providerID": "mock"}, "content": [],
                     "finish": "stop" if done else None, "tokens": turn_tokens(), "cost": 0.01})
    if done:
        msgs.append({"id": "msg_fakeidle1", "time": {"created": done}, "type": "idle",
                     "outcome": "succeeded"})
    return msgs


if sys.platform == "win32":
    # SO_REUSEADDR on Windows allows binding a port already in LISTEN — under
    # xdist two fakes could silently share one port. Bind exclusively instead.
    ThreadingHTTPServer.allow_reuse_address = False
ThreadingHTTPServer.daemon_threads = True
ThreadingHTTPServer.block_on_close = False

server = ThreadingHTTPServer((HOST, PORT), Handler)
with open(os.path.join(REC_DIR, "pid"), "w", encoding="utf-8") as fh:
    fh.write(str(os.getpid()))
server.serve_forever(poll_interval=0.05)
"""


# -------------------------------------------------------------------- helpers


def _policy(**limits) -> Policy:
    return Policy(limits=LimitsPolicy(**limits) if limits else LimitsPolicy())


def _shrink_timing(adapter: OpencodeHttpAdapter) -> OpencodeHttpAdapter:
    """Shrink every cadence for tests; the defaults are minutes of wall clock."""
    adapter.health_timeout_s = 10.0
    adapter.health_poll_s = 0.05
    adapter.reconnect_sleep_s = 0.05
    adapter.silence_threshold_s = 2.0
    adapter.poll_tick_s = 0.05
    adapter.result_grace_s = 0.5
    return adapter


def make_adapter(tmp_path: Path, binary: str = "opencode", **kwargs) -> OpencodeHttpAdapter:
    adapter = OpencodeHttpAdapter(
        run_dir=tmp_path / "run",
        policy=kwargs.pop("policy", _policy()),
        profile=get_profile("opencode"),
        binary=binary,
        **kwargs,
    )
    return _shrink_timing(adapter)


@pytest.fixture
def fake_opencode(tmp_path):
    """The fake `opencode` launcher plus its recording dir."""
    rec = tmp_path / "recordings"
    rec.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launcher = write_script_launcher(bin_dir, "opencode", FAKE_OPENCODE)
    return launcher, rec


def make_spec(
    tmp_path: Path,
    rec: Path,
    scenario: str,
    task_id: str = "t-1",
    timeout_s: float = 30.0,
    stall_nudges_cap: int | None = 6,
    extra_env: dict | None = None,
    **spec_kw,
) -> SessionSpec:
    env = {
        "FAKE_OPENCODE_SCENARIO": scenario,
        "FAKE_OPENCODE_DIR": str(rec),
        "FAKE_OPENCODE_RESULT_PATH": str(tmp_path / "run" / "tasks" / task_id / "result.json"),
        **(extra_env or {}),
    }
    return SessionSpec(
        task_id=task_id,
        role="triage",
        prompt="/bmad-loop-sweep run it",
        cwd=tmp_path,
        env=env,
        timeout_s=timeout_s,
        stall_nudges_cap=stall_nudges_cap,
        **spec_kw,
    )


def read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def assert_server_gone(rec: Path) -> None:
    """The fake's recorded pid must be dead once the adapter is done with it —
    `opencode serve` survives parent death, so a leak here is a real leak."""
    pid_file = rec / "pid"
    if not pid_file.is_file():
        return  # never got far enough to serve
    pid = int(pid_file.read_text(encoding="utf-8"))
    host = get_process_host()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if not host.is_alive(pid):
            return
        time.sleep(0.05)
    raise AssertionError(f"fake opencode server (pid {pid}) is still alive")


def prompt_texts(rec: Path) -> list[str]:
    # V1 prompt_async bodies carry `parts`; a V2 prompt body is `{"text": ...}`.
    return [
        p["parts"][0]["text"] if "parts" in p else p["text"]
        for p in read_jsonl(rec / "prompts.jsonl")
    ]


# ------------------------------------------------------------------ unit tests


def test_free_port_is_bindable():
    import socket

    port = _free_port()
    assert 0 < port < 65536
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", port))  # still free (racy by design, but just picked)


def test_ms_floor_unit_matches_opencode_timestamps():
    """OpenCode timestamps are epoch ms. The completion floor derives
    from time_ns // 1e6 and MUST be comparable to them: same unit, same epoch."""
    floor = time.time_ns() // 1_000_000
    assert abs(floor - _now_ms()) < 5_000
    # comparable to the pins' pinned example (a real 1.18.2 response value):
    # the floor is later than that 2026 timestamp but within the same magnitude.
    assert PINNED_EPOCH_MS < floor < PINNED_EPOCH_MS * 10


def test_config_content_shapes(tmp_path):
    adapter = make_adapter(tmp_path)
    spec = SessionSpec(task_id="t", role="triage", prompt="p", cwd=tmp_path)
    config = json.loads(adapter._config_content(spec))
    assert config["permission"] == "allow"
    # hermetic-skills recipe (adapter docstring): the project skill tree, absolute
    assert config["skills"]["paths"] == [str(tmp_path / ".claude" / "skills")]
    assert "model" not in config

    spec_model = SessionSpec(
        task_id="t", role="triage", prompt="p", cwd=tmp_path, model="anthropic/claude-x"
    )
    config = json.loads(adapter._config_content(spec_model))
    assert config["model"] == "anthropic/claude-x"

    # Reasoning effort never lands in the config blob (#643): the config schema
    # has no top-level `variant`, and `agent.<name>.variant` is inert unless that
    # agent also pins a model — it rides the prompt_async body instead.
    spec_effort = SessionSpec(
        task_id="t",
        role="triage",
        prompt="p",
        cwd=tmp_path,
        model="anthropic/claude-x",
        effort="max",
    )
    config = json.loads(adapter._config_content(spec_effort))
    assert config == json.loads(adapter._config_content(spec_model))
    assert "variant" not in json.dumps(config) and "effort" not in json.dumps(config)


def test_session_env_carries_contract(tmp_path):
    adapter = make_adapter(tmp_path)
    spec = SessionSpec(
        task_id="t", role="triage", prompt="p", cwd=tmp_path, env={"BMAD_LOOP_TASK_ID": "t"}
    )
    env = adapter._session_env(spec, "sekrit")
    assert env["BMAD_LOOP_TASK_ID"] == "t"
    assert env["OPENCODE_SERVER_PASSWORD"] == "sekrit"
    assert env["OPENCODE_DISABLE_EXTERNAL_SKILLS"] == "1"
    json.loads(env["OPENCODE_CONFIG_CONTENT"])  # valid JSON


# ------------------------------------------------------- serve argv (DW-374)


def _wrapper_adapter(tmp_path: Path, launch_args: tuple[str, ...], **kwargs) -> OpencodeHttpAdapter:
    profile = dataclasses.replace(get_profile("opencode"), launch_args=launch_args)
    return OpencodeHttpAdapter(
        run_dir=tmp_path / "run", policy=_policy(), profile=profile, binary="npx", **kwargs
    )


def test_serve_argv_default_profile_is_unchanged(tmp_path):
    """The shipped profile has no launch_args: the argv is exactly the pinned one."""
    adapter = make_adapter(tmp_path, extra_args=("--x", "1"))
    assert adapter._serve_argv("/bin/opencode", 4242) == [
        "/bin/opencode",
        "serve",
        "--port",
        "4242",
        "--hostname",
        "127.0.0.1",
        "--print-logs",
        "--x",
        "1",
    ]


def test_serve_argv_puts_launch_args_between_binary_and_serve(tmp_path):
    """DW-374: a wrapper profile (`npx -y opencode-ai`) must launch
    `npx -y opencode-ai serve …`, not `npx serve …`; extra_args stay last."""
    adapter = _wrapper_adapter(tmp_path, ("-y", "opencode-ai"), extra_args=("--x",))
    assert adapter._serve_argv("/usr/bin/npx", 7) == [
        "/usr/bin/npx",
        "-y",
        "opencode-ai",
        "serve",
        "--port",
        "7",
        "--hostname",
        "127.0.0.1",
        "--print-logs",
        "--x",
    ]


def test_spawn_hands_popen_the_wrapper_argv(tmp_path, monkeypatch):
    """End to end through `_spawn_server`: Popen receives the resolved wrapper
    binary, then launch_args, then `serve` and the adapter-owned flags."""
    adapter = _wrapper_adapter(tmp_path, ("-y", "opencode-ai"))
    seen: list[list[str]] = []

    class _Stop(Exception):
        pass

    def fake_popen(argv, **_kw):
        seen.append(list(argv))
        raise _Stop

    monkeypatch.setattr(opencode_http.shutil, "which", lambda name: f"/resolved/{name}")
    monkeypatch.setattr(opencode_http.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(adapter, "_protocol_for", lambda _resolved: (V1Protocol(), (1, 18, 2)))
    spec = SessionSpec(task_id="t", role="triage", prompt="p", cwd=tmp_path)
    with pytest.raises(_Stop):
        adapter._spawn_server(spec)
    assert len(seen) == 1
    argv = seen[0]
    assert argv[:4] == ["/resolved/npx", "-y", "opencode-ai", "serve"]
    assert argv[4:6] == ["--port", argv[5]] and argv[5].isdigit()
    assert argv[6:] == ["--hostname", "127.0.0.1", "--print-logs"]


def test_spawn_give_up_error_names_the_wrapper_launch(tmp_path, monkeypatch):
    """When every SPAWN_ATTEMPTS spawn dies, the give-up OpencodeServerError names
    what was actually launched — `npx -y opencode-ai serve`, not `npx serve` — so
    the operator reading it is not sent chasing the wrong command.

    ABLATION: revert the message to `{self.binary} serve` and this reddens."""
    adapter = _wrapper_adapter(tmp_path, ("-y", "opencode-ai"))
    spawned: list[list[str]] = []

    class _DeadProcess:
        returncode = 1

        def poll(self):
            return 1

    def fake_popen(argv, **_kw):
        spawned.append(list(argv))
        return _DeadProcess()

    monkeypatch.setattr(opencode_http.shutil, "which", lambda name: f"/resolved/{name}")
    monkeypatch.setattr(opencode_http.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(adapter, "_protocol_for", lambda _resolved: (V1Protocol(), (1, 18, 2)))
    monkeypatch.setattr(adapter, "_await_healthy", lambda _sess: False)
    spec = SessionSpec(task_id="t", role="triage", prompt="p", cwd=tmp_path)
    with pytest.raises(opencode_http.OpencodeServerError) as excinfo:
        adapter._spawn_server(spec)
    assert len(spawned) == opencode_http.SPAWN_ATTEMPTS
    message = str(excinfo.value)
    assert (
        f"could not start `npx -y opencode-ai serve` after {opencode_http.SPAWN_ATTEMPTS}"
        in message
    )
    assert "rc=1" in message


@pytest.mark.parametrize(
    "binary, launch_args, needle",
    [
        pytest.param("opencode", ("serve",), "'serve'", id="serve"),
        pytest.param("npx", ("-y", "opencode-ai", "--port"), "'--port'", id="port"),
        pytest.param("opencode", ("--port=4096",), "'--port=4096'", id="port-eq"),
        pytest.param("opencode", ("--hostname",), "'--hostname'", id="hostname"),
        pytest.param("opencode", ("--hostname=0.0.0.0",), "'--hostname=0.0.0.0'", id="host-eq"),
        pytest.param("opencode", ("--print-logs",), "'--print-logs'", id="print-logs"),
        pytest.param(
            "opencode", ("--print-logs=false",), "'--print-logs=false'", id="print-logs-eq"
        ),
        pytest.param("python3", (), "needs a program", id="python3"),
        pytest.param("python", (), "needs a program", id="python"),
        pytest.param("/usr/bin/python3.12", (), "needs a program", id="python-path"),
        pytest.param("C:\\Py\\PYTHON.EXE", (), "needs a program", id="win-exe"),
        pytest.param("pythonw", (), "needs a program", id="pythonw"),
        pytest.param("py", (), "needs a program", id="py"),
        pytest.param("pypy", (), "needs a program", id="pypy"),
        pytest.param("pypy3", (), "needs a program", id="pypy3"),
        pytest.param("sh", (), "needs a program", id="sh"),
        pytest.param("bash", (), "needs a program", id="bash"),
        pytest.param("zsh", (), "needs a program", id="zsh"),
        pytest.param("dash", (), "needs a program", id="dash"),
        pytest.param("node", (), "needs a program", id="node"),
        pytest.param("nodejs", (), "needs a program", id="nodejs"),
        pytest.param("bun", (), "needs a program", id="bun"),
        pytest.param("deno", (), "needs a program", id="deno"),
        pytest.param("perl", (), "needs a program", id="perl"),
        pytest.param("ruby", (), "needs a program", id="ruby"),
        pytest.param("env", (), "needs a program", id="env"),
        pytest.param("npx", (), "needs a program", id="npx"),
        pytest.param("bunx", (), "needs a program", id="bunx"),
        pytest.param("pnpx", (), "needs a program", id="pnpx"),
        pytest.param("C:\\nodejs\\npx.cmd", (), "needs a program", id="win-cmd-shim"),
        pytest.param("C:\\tools\\py.bat", (), "needs a program", id="win-bat-shim"),
        pytest.param("C:\\x\\node.com", (), "needs a program", id="win-com"),
        # Options only: `serve` still lands in the script/module slot.
        pytest.param("python3", ("-u",), "needs a program", id="python-u"),
        pytest.param("python3", ("-m",), "needs a program", id="python-m-no-module"),
        pytest.param("node", ("--inspect",), "needs a program", id="node-inspect"),
        pytest.param("npx", ("-y",), "needs a program", id="npx-y-no-package"),
    ],
)
def test_launch_args_unservable_flags_unservable_shapes(binary, launch_args, needle):
    reason = opencode_http.launch_args_unservable(binary, launch_args)
    assert reason is not None and needle in reason


@pytest.mark.parametrize(
    "binary, launch_args",
    [
        pytest.param("opencode", (), id="default"),
        pytest.param("npx", ("-y", "opencode-ai"), id="npx-wrapper"),
        pytest.param("bunx", ("opencode-ai",), id="bunx"),
        pytest.param("pnpx", ("opencode-ai",), id="pnpx"),
        pytest.param("C:\\nodejs\\npx.cmd", ("-y", "opencode-ai"), id="win-npx-shim"),
        pytest.param("env", ("opencode",), id="env-program"),
        pytest.param("node", ("/opt/opencode/bin/opencode.js",), id="node-script"),
        pytest.param("python3", ("-m", "some_launcher"), id="python-with-program"),
        pytest.param("pythonic", (), id="not-an-interpreter"),
        pytest.param("/opt/sh/opencode", (), id="interpreter-dir-not-basename"),
        pytest.param("opencode", ("--portal",), id="port-prefix-not-flag"),
        pytest.param("pyenv", (), id="py-prefix-not-interpreter"),
        pytest.param("opencode.cmd", (), id="win-opencode-shim"),
    ],
)
def test_launch_args_unservable_is_silent_on_servable_shapes(binary, launch_args):
    assert opencode_http.launch_args_unservable(binary, launch_args) is None


@pytest.mark.parametrize(
    "extra_args, needle",
    [
        pytest.param(("--port", "5000"), "'--port'", id="port"),
        pytest.param(("--model", "x", "--hostname", "0.0.0.0"), "'--hostname'", id="hostname"),
        pytest.param(("--print-logs",), "'--print-logs'", id="print-logs"),
        pytest.param(("--port=1",), "'--port=1'", id="port-eq"),
        pytest.param(("--hostname=0.0.0.0",), "'--hostname=0.0.0.0'", id="hostname-eq"),
        pytest.param(("--print-logs=false",), "'--print-logs=false'", id="print-logs-eq"),
    ],
)
def test_extra_args_unservable_flags_owned_flags(extra_args, needle):
    """DW-483: extra_args land AFTER the owned flags in `_serve_argv`, so a repeat
    overrides the port the health poll dials."""
    reason = opencode_http.extra_args_unservable(extra_args)
    assert reason is not None and needle in reason and "extra_args" in reason


@pytest.mark.parametrize(
    "extra_args",
    [
        pytest.param((), id="empty"),
        pytest.param(("serve",), id="serve-is-a-positional-here"),
        pytest.param(("--portal",), id="port-prefix-not-flag"),
        pytest.param(("--model", "anthropic/claude"), id="unrelated-flag"),
    ],
)
def test_extra_args_unservable_is_silent_on_non_colliding_args(extra_args):
    assert opencode_http.extra_args_unservable(extra_args) is None


def test_extra_args_unservable_owns_every_serve_argv_flag(tmp_path):
    """The owned flags are read off `_serve_argv` itself, so a flag added there
    without widening the predicate reddens here."""
    argv = make_adapter(tmp_path)._serve_argv("/bin/opencode", 4242)
    flags = {token for token in argv[argv.index("serve") + 1 :] if token.startswith("--")}
    for flag in flags:
        assert opencode_http.extra_args_unservable((flag,)) is not None, flag


def test_sse_parser_accumulates_and_tolerates_junk():
    lines = [
        "data: " + json.dumps({"type": "server.connected", "properties": {}}),
        "",
        ": a comment",
        "id: 42",
        "data: not json",
        "",
        "data: " + json.dumps({"type": "session.idle", "properties": {"sessionID": "ses_1"}}),
        "",
    ]
    events = list(_parse_sse_lines(lines))
    assert [e["type"] for e in events] == ["server.connected", "session.idle"]


def test_parse_sse_lines_reports_each_dropped_frame():
    """DW-462: an undecodable payload is still skipped, but reported to the
    caller's `on_drop` — the frames around it parse exactly as before."""
    lines = [
        "data: not json",
        "",
        "data: " + json.dumps({"type": "server.connected", "properties": {}}),
        "",
        "data: {",
        "",
    ]
    drops: list[str] = []
    events = list(_parse_sse_lines(lines, drops.append))
    assert [e["type"] for e in events] == ["server.connected"]
    assert len(drops) == 2 and all(d.startswith("JSONDecodeError: ") for d in drops)


class _FakeSseResp:
    def __init__(self, status_code, lines, end_exc):
        self.status_code = status_code
        self._lines = lines
        self._end_exc = end_exc

    def iter_lines(self):
        yield from self._lines
        if self._end_exc is not None:
            raise self._end_exc


class _FakeSseHttpx:
    """Stands in for the httpx module inside `_sse_loop`, one scripted stream
    attempt per connect: ``("raise", exc)`` fails the connect,
    ``("stream", status, lines, end_exc)`` answers and streams ``lines`` then
    raises ``end_exc`` (None = clean end), and ``("stop", exc)`` is the teardown
    — it sets ``sse_stop`` and raises as the killed server's socket would."""

    def __init__(self, sess, attempts):
        self.sess = sess
        self.attempts = list(attempts)
        self.paths: list[str] = []

    def Timeout(self, *_a, **_kw):  # noqa: N802 - mirrors httpx.Timeout
        return None

    def Client(self, **_kw):  # noqa: N802 - mirrors httpx.Client
        fake = self

        class _Client:
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            @contextlib.contextmanager
            def stream(self, _method, path):
                fake.paths.append(path)
                kind, *rest = fake.attempts.pop(0)
                if kind == "stop":
                    fake.sess.sse_stop.set()
                if kind in ("raise", "stop"):
                    raise rest[0]
                yield _FakeSseResp(*rest)

        return _Client()


def test_sse_loop_crumbs_each_stream_break_once(tmp_path):
    """DW-462 acceptance: a raising stream still degrades to a `gap` (the wait
    loop's poll fallback is unchanged), but each break is crumbed once —
    `sse-stream-failed` at its first failure with the error and the running
    dropped-frame count, `sse-stream-recovered` at the next connect — never once
    per failed reconnect, and never for the teardown's own socket close. The
    session's first undecodable frame is crumbed and every one is counted."""
    adapter = make_adapter(tmp_path)
    adapter.reconnect_sleep_s = 0.0
    sess = _ServerSession(process=None, port=0, base_url="", password="", log_fh=None)
    heartbeat = "data: " + json.dumps({"type": "server.heartbeat", "properties": {}})
    adapter._httpx = _FakeSseHttpx(
        sess,
        [
            ("raise", RuntimeError("refused")),
            ("raise", RuntimeError("refused")),
            (
                "stream",
                200,
                ["data: nope", "", heartbeat, "", "data: {", ""],
                RuntimeError("reset"),
            ),
            ("stream", 503, [], None),  # the same break: no second crumb
            ("stop", RuntimeError("closed by teardown")),
        ],
    )

    adapter._sse_loop(sess, "t-sse")

    crumbs = [
        {k: v for k, v in ln.items() if k != "ts"} for ln in _lifecycle_lines(adapter, "t-sse")
    ]
    assert crumbs[0] == {
        "event": "sse-stream-failed",
        "error": "RuntimeError: refused",
        "frames_dropped": 0,
    }
    assert crumbs[1] == {"event": "sse-stream-recovered", "failures": 2}
    assert crumbs[2]["event"] == "sse-frame-dropped"
    assert crumbs[2]["error"].startswith("JSONDecodeError: ")
    assert crumbs[3] == {
        "event": "sse-stream-failed",
        "error": "RuntimeError: reset",
        "frames_dropped": 2,
    }
    assert len(crumbs) == 4
    assert sess.sse_frames_dropped == 2 and sess.sse_failures == 2
    # behaviour unchanged: one gap per ended stream, none after the stop
    gaps = []
    while not sess.events.empty():
        gaps.append(sess.events.get_nowait())
    assert gaps == ["gap"] * 4
    assert sess.sse_connected.is_set()


def test_sse_loop_healthy_stream_writes_no_crumb(tmp_path):
    """A stream that connects and ends cleanly leaves the lifecycle file alone."""
    adapter = make_adapter(tmp_path)
    adapter.reconnect_sleep_s = 0.0
    sess = _ServerSession(process=None, port=0, base_url="", password="", log_fh=None)
    frame = "data: " + json.dumps({"type": "server.heartbeat", "properties": {}})
    adapter._httpx = _FakeSseHttpx(
        sess, [("stream", 200, [frame, ""], None), ("stop", RuntimeError("closed"))]
    )

    adapter._sse_loop(sess, "t-sse")

    assert _lifecycle_lines(adapter, "t-sse") == []
    assert sess.sse_frames_dropped == 0


def test_heartbeat_carries_sse_frames_dropped(tmp_path, monkeypatch):
    """DW-462: the running dropped-frame count reaches heartbeat.json, where an
    operator watching a live session can see a stream shipping garbage."""
    adapter = make_adapter(tmp_path)
    clock = _install_clock(monkeypatch)
    (adapter.tasks_dir / "t-1").mkdir(parents=True)

    def advance():
        clock["mono"] += 11.0

    sess = _timeout_driven_session(adapter, advance)
    sess.sse_frames_dropped = 3
    adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"), _timeout_spec(tmp_path)
    )
    hb = json.loads((adapter.tasks_dir / "t-1" / "heartbeat.json").read_text(encoding="utf-8"))
    assert hb["sse_frames_dropped"] == 3
    assert hb["usage_sample_failures"] == 0


def test_sse_dispatch_filters_child_sessions(tmp_path):
    """A child/subagent session's idle must not read as the parent's turn-end,
    but its frames DO count as activity (the parent is silent while a child
    streams — the tmux pane-log analogue)."""
    from bmad_loop.adapters.opencode_http import _ServerSession

    adapter = make_adapter(tmp_path)
    sess = _ServerSession(process=None, port=0, base_url="", password="", log_fh=None)
    sess.session_id = "ses_parent"
    adapter._dispatch_sse(sess, {"type": "server.heartbeat", "properties": {}})
    assert sess.activity == 0 and sess.events.empty()
    adapter._dispatch_sse(sess, {"type": "session.idle", "properties": {"sessionID": "ses_child"}})
    assert sess.activity == 1 and sess.events.empty()
    adapter._dispatch_sse(
        sess, {"type": "message.part.updated", "properties": {"sessionID": "ses_child"}}
    )
    assert sess.activity == 2 and sess.events.empty()
    adapter._dispatch_sse(sess, {"type": "session.idle", "properties": {"sessionID": "ses_parent"}})
    assert sess.events.get_nowait() == "idle"
    adapter._dispatch_sse(
        sess, {"type": "session.error", "properties": {"sessionID": "ses_parent"}}
    )
    assert sess.events.get_nowait() == "error"


# ------------------------------- readable run logs + structured event JSONL
#
# The opencode-http adapter keeps three on-disk sinks per session:
#   <task_id>.log              — the readable transcript: curated one-line human
#                                progress via _render_inline ([bmad] lines only).
#   <task_id>.server.out       — the spawned server's own stdout/stderr (INFO /
#                                diagnostic lines), kept apart so <task_id>.log
#                                reads as a clean conversation, not a jumble.
#   <task_id>.sse.jsonl        — one JSON record per acted-on frame except the
#                                per-token deltas: the trace for post-hoc replay
#                                (_emit_event), gated by the sse_trace knob.
# The two text sinks (transcript + server stdout) are written from disjoint
# sources (SSE reader thread vs the server process); the JSONL is written from
# the SSE reader thread. These are pure unit tests: canned event dicts straight
# through _dispatch_sse, no real or fake opencode binary (the zero-token
# invariant from PR #167).


def _sess_with_sinks(tmp_path: Path, task_id: str = "t-log"):
    """A _ServerSession wired to real .log (binary append) and .sse.jsonl
    text sinks under tmp_path, so dispatch behaviour is assertable file-to-file.
    Mirrors how _spawn_server wires the real sinks (O_APPEND log + append jsonl)."""
    adapter = make_adapter(tmp_path)
    log_path = tmp_path / f"{task_id}.log"
    event_path = tmp_path / f"{task_id}.sse.jsonl"
    sess = _ServerSession(
        process=None,
        port=0,
        base_url="",
        password="",
        log_fh=log_path.open("ab"),
        event_fh=event_path.open("a", encoding="utf-8"),
    )
    sess.session_id = "ses_test"
    return adapter, sess, log_path, event_path


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _log_text(path: Path) -> str:
    # The transcript log now carries CRLF line endings (the TUI renders it
    # through a pyte terminal emulator); normalize to LF so assertions check
    # logical content, not the wire encoding. ANSI color escapes (the cyan
    # [bmad] marker) are stripped too so content assertions stay color-agnostic.
    if not path.is_file():
        return ""
    return _ANSI_RE.sub("", path.read_bytes().decode("utf-8").replace("\r\n", "\n"))


def test_inline_line_returns_none_for_unhandled_types():
    """_inline_line is the curate/no-op switch: None for anything not worth a
    live line, so those frames leave the run log byte-identical to today."""
    adapter = make_adapter(Path("/tmp"))  # no session built; _inline_line is pure
    assert adapter._inline_line("server.heartbeat", {}, "assistant") is None
    assert adapter._inline_line("server.connected", {}, "assistant") is None
    assert adapter._inline_line("session.created", {"sessionID": "x"}, "assistant") is None
    assert adapter._inline_line("session.idle", {"sessionID": "x"}, "assistant") is None
    assert adapter._inline_line("catalog.updated", {}, "assistant") is None
    assert adapter._inline_line("totally.unknown", {"sessionID": "x"}, "assistant") is None
    # message.updated renders no line (role refresh lives in _render_inline)
    assert (
        adapter._inline_line("message.updated", {"info": {"role": "assistant"}}, "assistant")
        is None
    )
    # empty/whitespace text carries no live value → None
    assert (
        adapter._inline_line("message.part.updated", {"part": {"text": "  "}}, "assistant") is None
    )
    assert adapter._inline_line("message.part.updated", {"part": {}}, "assistant") is None
    # message.part.delta never renders inline — it duplicates the complete
    # text message.part.updated already carries (and is kept out of the trace
    # for the same reason)
    assert adapter._inline_line("message.part.delta", {"delta": "wor"}, "assistant") is None
    assert adapter._inline_line("message.part.delta", {"delta": ""}, "assistant") is None
    # permission.updated does not exist on this surface at all (the live ask
    # frame is permission.asked) — nothing may be keyed to the dead name.
    assert (
        adapter._inline_line(
            "permission.updated", {"permission": {"type": "edit", "pattern": "src/**"}}, "assistant"
        )
        is None
    )


def test_inline_line_renders_each_curated_type():
    """Every event type worth a live line renders deterministically. The type
    strings and which of them actually fire on 1.18.2 are pinned in the adapter's
    module docstring (live probes 2026-07-16 / 2026-07-25) — notably there is no
    tool.call / tool.response on this SSE surface at all. The message.part.*
    prefix is the role recorded for that part's message id (tracked in
    _render_inline from message.updated.info.role)."""
    adapter = make_adapter(Path("/tmp"))
    assert adapter._inline_line("message.part.updated", {"part": {"text": "hi"}}, "assistant") == (
        f"\n{_role_color('assistant')}[bmad] assistant:{_RESET}\nhi\n"
    )
    assert adapter._inline_line("message.part.updated", {"part": {"text": "hi"}}, "user") == (
        f"\n{_role_color('user')}[bmad] user:{_RESET}\nhi\n"
    )
    # roles are distinct hues — the map pins them, so assistant != user colour
    assert _role_color("assistant") != _role_color("user")
    # an unseen role still renders, falling back to the default hue (no crash)
    assert adapter._inline_line("message.part.updated", {"part": {"text": "hi"}}, "system") == (
        f"\n{_role_color('system')}[bmad] system:{_RESET}\nhi\n"
    )
    # multi-line part.text: blank line above the role-colored header, then the
    # full body (internal newlines preserved) directly beneath — reads as a
    # contiguous block, not a prefix on every line.
    assert (
        adapter._inline_line(
            "message.part.updated",
            {"part": {"text": "para one\n\npara two\npara three"}},
            "assistant",
        )
        == f"\n{_role_color('assistant')}[bmad] assistant:{_RESET}\npara one\n\npara two\npara three\n"
    )
    assert adapter._inline_line(
        "command.executed", {"name": "Read", "arguments": None}, "assistant"
    ) == (f"{_TOOL_COLOR}[bmad] cmd: Read{_RESET}\n")
    assert adapter._inline_line("file.edited", {"file": "src/app.py"}, "assistant") == (
        f"{_TOOL_COLOR}[bmad] file: src/app.py{_RESET}\n"
    )
    # Permission fields are the live 1.18.2 ones: the ask frame is
    # permission.asked (permission.updated does not exist) carrying a
    # `permission` STRING plus a `patterns` list, and the reply carries `reply`.
    assert (
        adapter._inline_line(
            "permission.asked",
            {
                "id": "per_1",
                "permission": "bash",
                "patterns": ["echo permcheck"],
                "metadata": {"command": "echo permcheck"},
                "always": ["echo *"],
            },
            "assistant",
        )
        == f'{_TOOL_COLOR}[bmad] perm ask: bash ["echo permcheck"]{_RESET}\n'
    )
    # no patterns at all still names the permission rather than printing '?'
    assert adapter._inline_line("permission.asked", {"permission": "edit"}, "assistant") == (
        f"{_TOOL_COLOR}[bmad] perm ask: edit{_RESET}\n"
    )
    assert adapter._inline_line(
        "permission.replied", {"requestID": "per_1", "reply": "once"}, "assistant"
    ) == (f"{_TOOL_COLOR}[bmad] perm reply: once{_RESET}\n")


def test_inline_line_renders_session_error():
    """session.error ends the session via the queue put in _dispatch_sse; without
    a line here the transcript would simply stop mid-turn with no stated cause.
    Role-less like the other tool-family markers, so it takes the same hue. The
    error payload has no pinned shape on this surface, so any shape summarizes
    rather than raising or printing a bare '?'."""
    adapter = make_adapter(Path("/tmp"))
    assert adapter._inline_line(
        "session.error", {"sessionID": "x", "error": {"name": "ProviderAuthError"}}, "assistant"
    ) == (f'{_TOOL_COLOR}[bmad] error: {{"name": "ProviderAuthError"}}{_RESET}\n')
    # a bare string payload
    assert adapter._inline_line("session.error", {"error": "boom"}, "assistant") == (
        f"{_TOOL_COLOR}[bmad] error: boom{_RESET}\n"
    )
    # no detail at all still marks the failure — the line is the signal
    assert adapter._inline_line("session.error", {"sessionID": "x"}, "assistant") == (
        f"{_TOOL_COLOR}[bmad] error:{_RESET}\n"
    )
    # long payloads are truncated like any other one-line summary
    long_line = adapter._inline_line("session.error", {"error": "x" * 500}, "assistant")
    assert long_line is not None and "…" in long_line


def test_dispatch_session_error_renders_line_and_still_queues_error(tmp_path):
    """The inline line is additive: the control-path 'error' put still happens."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    adapter._dispatch_sse(
        sess,
        {"type": "session.error", "properties": {"sessionID": "ses_test", "error": "boom"}},
    )
    assert "[bmad] error: boom\n" in _log_text(log_path)
    assert sess.events.get_nowait() == "error"
    assert [r["type"] for r in read_jsonl(event_path)] == ["session.error"]


def test_dispatch_writes_assistant_text_to_log_and_jsonl(tmp_path):
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    adapter._dispatch_sse(
        sess,
        {
            "type": "message.part.updated",
            "properties": {"sessionID": "ses_test", "part": {"text": "hello"}},
        },
    )
    assert "\n[bmad] assistant:\nhello\n" in _log_text(log_path)
    # raw bytes still carry the assistant-role SGR (the write path does not strip it)
    assert _role_color("assistant") in log_path.read_bytes().decode("utf-8")
    records = read_jsonl(event_path)
    assert len(records) == 1
    assert records[0]["type"] == "message.part.updated"
    assert records[0]["properties"]["part"]["text"] == "hello"


def test_message_updated_keys_role_by_message_id(tmp_path):
    """``message.updated`` carries ``info.role`` under ``info.id`` but renders no
    line of its own; it records the role keyed by opencode message id so the
    following ``message.part.updated`` line prefixes with the right speaker
    (user vs assistant)."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    # a user turn: message.updated(role=user, id=u1) then the user's prompt text
    adapter._dispatch_sse(
        sess,
        {
            "type": "message.updated",
            "properties": {"sessionID": "ses_test", "info": {"id": "msg_u1", "role": "user"}},
        },
    )
    adapter._dispatch_sse(
        sess,
        {
            "type": "message.part.updated",
            "properties": {
                "sessionID": "ses_test",
                "part": {"text": "do the thing", "messageID": "msg_u1"},
            },
        },
    )
    assert sess.msg_roles["msg_u1"] == "user"
    log = _log_text(log_path)
    assert "\n[bmad] user:\ndo the thing\n" in log
    assert "assistant: do the thing" not in log
    # message.updated itself renders no inline line, but IS in the JSONL trace
    types = [r["type"] for r in read_jsonl(event_path)]
    assert types == ["message.updated", "message.part.updated"]


def test_role_lookup_survives_out_of_order_message_updated(tmp_path):
    """``message.updated`` frames re-emit out of order: a stale user re-emit can
    land mid-assistant-turn. Keying role by message id (not "last seen") keeps
    the assistant's reply labeled ``assistant:`` even when a user re-emit
    arrives between the assistant's announcement and its reply text."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    # assistant announced
    adapter._dispatch_sse(
        sess,
        {
            "type": "message.updated",
            "properties": {"sessionID": "ses_test", "info": {"id": "msg_a1", "role": "assistant"}},
        },
    )
    # stale re-emit for the earlier user message (must NOT clobber the assistant)
    adapter._dispatch_sse(
        sess,
        {
            "type": "message.updated",
            "properties": {"sessionID": "ses_test", "info": {"id": "msg_u1", "role": "user"}},
        },
    )
    # assistant's reply part arrives — must still be labeled assistant:
    adapter._dispatch_sse(
        sess,
        {
            "type": "message.part.updated",
            "properties": {
                "sessionID": "ses_test",
                "part": {"text": "done", "messageID": "msg_a1"},
            },
        },
    )
    log = _log_text(log_path)
    assert "\n[bmad] assistant:\ndone\n" in log
    assert "user: done" not in log


def test_part_without_known_message_id_falls_back_to_assistant(tmp_path):
    """A part whose message id has no recorded role falls back to ``assistant``
    so the line still renders rather than dropping."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    adapter._dispatch_sse(
        sess,
        {
            "type": "message.part.updated",
            "properties": {
                "sessionID": "ses_test",
                "part": {"text": "hi", "messageID": "msg_unseen"},
            },
        },
    )
    assert "\n[bmad] assistant:\nhi\n" in _log_text(log_path)


def test_dispatch_skips_empty_text_and_drops_deltas_from_both_sinks(tmp_path):
    """Empty/whitespace part text carries no live value, so it renders nothing
    while still being traced. message.part.delta is dropped from BOTH sinks: its
    tokens concatenate byte-exactly to the text message.part.updated already
    carries complete (pinned live), so tracing them re-stores text the file
    already holds — and logs/ is never trimmed by retention, so those bytes are
    permanent. Deltas also must not consume a seq: the trace's seq numbering has
    to match the lines actually in the file."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    for evt in (
        {
            "type": "message.part.updated",
            "properties": {"sessionID": "ses_test", "part": {"text": ""}},
        },
        {
            "type": "message.part.updated",
            "properties": {"sessionID": "ses_test", "part": {"text": "   "}},
        },
        {
            "type": "message.part.delta",
            "properties": {"sessionID": "ses_test", "delta": "streaming token"},
        },
    ):
        adapter._dispatch_sse(sess, evt)
    assert _log_text(log_path) == ""
    records = read_jsonl(event_path)
    assert [r["type"] for r in records] == ["message.part.updated", "message.part.updated"]
    assert [r["seq"] for r in records] == [1, 2]
    assert sess.event_seq == 2  # the delta burned no sequence number


def test_dispatch_writes_command_file_permission_lines(tmp_path):
    """The role-less marker family, dispatched with the payload shapes 1.18.2
    actually sends: command.executed carries a sessionID, file.edited carries
    none (it rides the session-less allowlist), and the permission pair uses
    permission/patterns + reply."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    for evt in (
        {
            "type": "command.executed",
            "properties": {"sessionID": "ses_test", "name": "Edit", "arguments": {"x": 1}},
        },
        {"type": "file.edited", "properties": {"file": "a.py"}},
        {
            "type": "permission.asked",
            "properties": {"sessionID": "ses_test", "permission": "bash", "patterns": ["rm *"]},
        },
        {
            "type": "permission.replied",
            "properties": {"sessionID": "ses_test", "requestID": "per_1", "reply": "deny"},
        },
    ):
        adapter._dispatch_sse(sess, evt)
    log = _log_text(log_path)
    assert "[bmad] cmd: Edit " in log
    assert "[bmad] file: a.py\n" in log
    assert '[bmad] perm ask: bash ["rm *"]\n' in log
    assert "[bmad] perm reply: deny\n" in log
    types = [r["type"] for r in read_jsonl(event_path)]
    assert types == ["command.executed", "file.edited", "permission.asked", "permission.replied"]


# ------------------------------------------------------------ tool-part render
#
# Agent tool use has no event of its own on this SSE surface: no tool.call, no
# tool.response, and command.executed never fires for it (0 frames across live
# bash/write/read/edit). It arrives as message.part.updated with a `tool`-typed
# part — which carries NO `part.text`, so the tool branch has to sit above
# _inline_line's empty-text bail-out to be reachable at all.
#
# A tool part re-fires on every state transition with the same part id
# (pending → running → terminal), so the render is gated on a TERMINAL status.
# That gate, not the rendering, is the correctness claim here — see the ABLATION
# note above test_tool_part_renders_once_per_call.


def _tool_part(status: str, **state) -> dict:
    """A `tool`-typed message part in the given state, shaped like 1.18.2's
    ToolPart (same part id across every transition of one call)."""
    return {
        "id": "prt_tool1",
        "sessionID": "ses_test",
        "messageID": "msg_a1",
        "type": "tool",
        "callID": "toolu_1",
        "tool": "bash",
        "state": {"status": status, **state},
    }


def _dispatch_tool(adapter, sess, part: dict) -> None:
    adapter._dispatch_sse(
        sess,
        {"type": "message.part.updated", "properties": {"sessionID": "ses_test", "part": part}},
    )


def test_tool_line_renders_name_and_input_summary():
    """The terminal fire renders the tool name plus a one-line input summary —
    the "what did the agent just do" the transcript exists for. state.output is
    deliberately absent from the line (it is a whole command's stdout or a whole
    file on this surface); the complete payload stays in the SSE trace."""
    adapter = make_adapter(Path("/tmp"))  # _inline_line is pure
    line = adapter._inline_line(
        "message.part.updated",
        {"part": _tool_part("completed", input={"command": "echo hi"}, output="OUTPUT_MARKER")},
        "assistant",
    )
    assert line == f'{_TOOL_COLOR}[bmad] tool: bash {{"command": "echo hi"}}{_RESET}\n'
    assert "OUTPUT_MARKER" not in line  # output is traced, never rendered inline
    # a tool with no input still names itself rather than dropping
    assert adapter._inline_line(
        "message.part.updated", {"part": _tool_part("completed", input={}, output="")}, "assistant"
    ) == (f"{_TOOL_COLOR}[bmad] tool: bash{_RESET}\n")
    # long inputs truncate like any other one-line summary
    long_line = adapter._inline_line(
        "message.part.updated",
        {"part": _tool_part("completed", input={"command": "x" * 500})},
        "assistant",
    )
    assert long_line is not None and "…" in long_line


def test_tool_line_marks_a_failed_call():
    """`error` is the other terminal status (ToolState is a 4-variant union), and
    a tool that failed is precisely what a reader goes to the transcript for —
    so it renders, with the error appended to the same line shape."""
    adapter = make_adapter(Path("/tmp"))
    assert adapter._inline_line(
        "message.part.updated",
        {"part": _tool_part("error", input={"command": "false"}, error="exit status 1")},
        "assistant",
    ) == (
        f'{_TOOL_COLOR}[bmad] tool: bash {{"command": "false"}} -> error: exit status 1{_RESET}\n'
    )
    # an error with no detail still marks the failure — the marker is the signal
    assert adapter._inline_line(
        "message.part.updated", {"part": _tool_part("error", input={})}, "assistant"
    ) == (f"{_TOOL_COLOR}[bmad] tool: bash -> error{_RESET}\n")


def test_tool_part_renders_to_the_log(tmp_path):
    """End to end through _dispatch_sse: a completed tool call lands in the
    readable transcript (this is the half of the feature that rendered nothing
    at all before — tool parts have no part.text)."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    _dispatch_tool(adapter, sess, _tool_part("completed", input={"file": "a.py"}, output="ok"))
    assert '[bmad] tool: bash {"file": "a.py"}\n' in _log_text(log_path)
    # role-less: no "[bmad] assistant:" header is emitted for a tool part
    assert "[bmad] assistant:" not in _log_text(log_path)
    assert _TOOL_COLOR in log_path.read_bytes().decode("utf-8")


# ABLATION (both directions run 2026-07-25). "One line per tool" is a PLACEMENT
# claim, and it is also what a renderer that emits NOTHING satisfies — so the
# presence ablation alone would not test the gate:
#   (a) delete the `part.get("type") == "tool"` branch from _inline_line → all
#       five tool tests fail; this one at `assert 0 == 1` on the count.
#   (b) INVERSE: drop the `status not in _TOOL_TERMINAL_STATES` gate from
#       _tool_line so it renders on every transition → this test fails on the
#       FIRST intermediate assert (pending rendered '[bmad] tool: bash'), which
#       is the proof the mutation actually fires: the pending and running frames
#       really do reach the branch, so the count assertion is not passing
#       vacuously. Left to run to completion the count is 3 != 1, with running
#       and completed rendering byte-identical lines.
# The intermediate "nothing yet" asserts are the placement claim stated directly;
# the count is the backstop.


def test_tool_part_renders_once_per_call(tmp_path):
    """One tool call = one transcript line, even though the part re-fires on
    pending, running and the terminal status with the same part id. The trace
    keeps all three fires: the sinks split curated-vs-complete by design."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    # the live progression: pending (no input yet) → running → completed
    _dispatch_tool(adapter, sess, _tool_part("pending", input={}, raw=""))
    assert _log_text(log_path) == ""  # nothing rendered while it is queued
    _dispatch_tool(adapter, sess, _tool_part("running", input={"command": "echo hi"}))
    assert _log_text(log_path) == ""  # nor while it runs
    _dispatch_tool(
        adapter, sess, _tool_part("completed", input={"command": "echo hi"}, output="hi\n")
    )

    log = _log_text(log_path)  # ANSI-stripped, CRLF normalized
    assert log.count("[bmad] tool: bash") == 1
    assert log == '[bmad] tool: bash {"command": "echo hi"}\n'
    # all three fires are in the trace — only the transcript is deduplicated
    records = read_jsonl(event_path)
    assert [r["properties"]["part"]["state"]["status"] for r in records] == [
        "pending",
        "running",
        "completed",
    ]


def test_tool_part_never_shadows_assistant_text(tmp_path):
    """The tool branch sits inside the message.part.updated arm, above the
    empty-text bail-out — it must not swallow ordinary text parts on the way."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    for part in (
        {"type": "text", "text": "thinking about it", "messageID": "msg_a1"},
        _tool_part("completed", input={"command": "ls"}, output="a.py"),
        {"type": "text", "text": "done", "messageID": "msg_a1"},
    ):
        _dispatch_tool(adapter, sess, part)
    log = _log_text(log_path)
    assert "\n[bmad] assistant:\nthinking about it\n" in log
    assert '[bmad] tool: bash {"command": "ls"}\n' in log
    assert "\n[bmad] assistant:\ndone\n" in log
    assert log.index("thinking about it") < log.index("tool: bash") < log.index("done")


def test_jsonl_seq_is_monotonic_with_ts_and_shape(tmp_path):
    """Each traced event gets one JSONL record with a monotonic seq, the raw
    type, the raw properties, and an epoch-ms ts that never goes backwards
    across the batch."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    for n in range(4):
        adapter._dispatch_sse(
            sess,
            {"type": "session.diff", "properties": {"sessionID": "ses_test", "diff": [str(n)]}},
        )
    records = read_jsonl(event_path)
    assert [r["seq"] for r in records] == [1, 2, 3, 4]
    assert all(set(r) == {"seq", "type", "properties", "ts"} for r in records)
    ts = [r["ts"] for r in records]
    assert ts == sorted(ts)  # epoch ms, non-decreasing within the batch
    # epoch ms, not ns and not seconds — the unit every opencode time.* field
    # uses, and the unit the poll fallback's floor comparison assumes
    assert all(abs(r["ts"] - _now_ms()) < 60_000 for r in records)
    assert all(r["properties"]["diff"] == [str(i)] for i, r in enumerate(records))


def test_unhandled_session_event_recorded_in_jsonl_not_log(tmp_path):
    """A session-scoped event _render_inline does not curate (e.g. session.diff)
    still passes the sessionID filter, so it lands in the complete-trace JSONL —
    but writes no human-readable line. The two sinks split by design: curated
    human log vs complete machine trace."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    adapter._dispatch_sse(
        sess, {"type": "session.diff", "properties": {"sessionID": "ses_test", "diff": []}}
    )
    assert _log_text(log_path) == ""
    records = read_jsonl(event_path)
    assert len(records) == 1 and records[0]["type"] == "session.diff"


def test_no_session_id_event_filtered_from_both_sinks(tmp_path):
    """An event with no matching sessionID (noise like catalog.updated) is
    filtered before either sink fires — neither a log line nor a JSONL record."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    adapter._dispatch_sse(sess, {"type": "catalog.updated", "properties": {}})
    assert _log_text(log_path) == ""
    assert read_jsonl(event_path) == []
    assert sess.event_seq == 0


# ----------------------------------------------- session-less type allowlist
#
# Some frames worth logging carry no sessionID at all: file.edited is exactly
# {"file": "/abs/path"} live, and 1.18.2 pins it additionalProperties:false over
# that one key — so the sessionID filter in _dispatch_sse drops it above both
# sinks and its render branch is unreachable without an explicit exemption.
# _SESSIONLESS_TYPES is that exemption, and it is sound ONLY because bmad-loop
# spawns one opencode serve per session, which makes a server-global frame
# unambiguously this session's.
#
# It is an allowlist rather than "allow anything session-less" because the
# session-less traffic is mostly noise that says nothing about the run:
# plugin.added alone was 90 of 388 frames in the live probe.
#
# ABLATION (verified 2026-07-25): revert _dispatch_sse's filter to the plain
# `props.get("sessionID") != sess.session_id` and the two tests that assert a
# session-less frame REACHES a sink fail. The two negative tests below
# (non-allowlisted, control-queue) keep passing under that ablation — they
# assert absence, which holds however the frame was dropped, so they document
# scope rather than prove reachability. The positive test carries that claim.


def test_sessionless_allowlisted_type_renders_and_traces(tmp_path):
    """file.edited has no sessionID at all, yet reaches BOTH sinks — the
    allowlist exempts it from the filter, and the trace stays consistent with the
    transcript (it is the file you read to explain a rendered line)."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    adapter._dispatch_sse(sess, {"type": "file.edited", "properties": {"file": "/abs/src/app.py"}})
    assert "[bmad] file: /abs/src/app.py\n" in _log_text(log_path)
    records = read_jsonl(event_path)
    assert [r["type"] for r in records] == ["file.edited"]
    assert records[0]["properties"] == {"file": "/abs/src/app.py"}


def test_sessionless_non_allowlisted_type_writes_nothing(tmp_path):
    """The allowlist is not a blanket exemption. plugin.added is session-less
    too and was 90 of 388 live frames; it must still be dropped above both
    sinks, burning no seq. Same for the file watcher, which fires for any change
    under the project (not just the agent's) and double-reports file.edited."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    for etype in ("plugin.added", "file.watcher.updated", "server.instance.disposed"):
        adapter._dispatch_sse(sess, {"type": etype, "properties": {"plugin": "x", "file": "y"}})
    assert _log_text(log_path) == ""
    assert read_jsonl(event_path) == []
    assert sess.event_seq == 0
    # liveness is unaffected: these frames still counted as activity, exactly as
    # before the allowlist existed (that counter sits above the filter)
    assert sess.activity == 3


def test_sessionless_allowlist_does_not_touch_the_control_queue(tmp_path):
    """The allowlist is a logging exemption only. A session-less frame must never
    reach the idle/error puts — those stay keyed to this session's id, or a
    foreign server-global frame could end the turn."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    for etype in ("session.idle", "session.error"):
        adapter._dispatch_sse(sess, {"type": etype, "properties": {}})
    assert sess.events.empty()
    # and an allowlisted one does not either
    adapter._dispatch_sse(sess, {"type": "file.edited", "properties": {"file": "a.py"}})
    assert sess.events.empty()


def test_unhashable_event_type_never_raises_in_the_filter(tmp_path):
    """The allowlist membership test sits OUTSIDE the try/except that guards the
    two sinks, so it must not raise on a server-controlled `type`: `in` on a
    frozenset raises TypeError for an unhashable value, hence the isinstance
    narrowing ahead of it."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    for etype in ({"a": 1}, ["file.edited"], {"file.edited"}):
        adapter._dispatch_sse(sess, {"type": etype, "properties": {}})  # must not raise
    assert _log_text(log_path) == ""
    assert read_jsonl(event_path) == []
    # the control path still works after them
    adapter._dispatch_sse(sess, {"type": "session.idle", "properties": {"sessionID": "ses_test"}})
    assert sess.events.get_nowait() == "idle"


def test_render_inline_noops_when_log_fh_is_none(tmp_path):
    """A bare _ServerSession (log_fh=None, as built by the older unit tests)
    must not raise when a curated event is dispatched — inline rendering is
    best-effort, never a crash path."""
    adapter = make_adapter(tmp_path)
    sess = _ServerSession(process=None, port=0, base_url="", password="", log_fh=None)
    sess.session_id = "ses_test"
    adapter._dispatch_sse(
        sess,
        {
            "type": "message.part.updated",
            "properties": {"sessionID": "ses_test", "part": {"text": "x"}},
        },
    )
    # event_fh defaults to None too: no jsonl written, no seq bumped
    assert sess.event_seq == 0


# --------------------------------------------- logging never breaks the stream
#
# Both sinks are written from _dispatch_sse ABOVE the idle/error queue puts, and
# both walk nested .get chains into server-controlled payloads. A frame that
# ships a string (or a list, or null) where the renderer expects a dict raises
# AttributeError. Unguarded, that propagates out of _dispatch_sse into the SSE
# reader's connection-level `except Exception` in _sse_loop, which treats it as
# a dead connection: it tears the stream down, puts a `gap`, sleeps, and
# reconnects — losing whatever the server had already buffered on that
# connection. That is a logging bug degrading completion signaling, so these
# tests assert the two properties that matter: the malformed frame does not
# raise, and a following session.idle still reaches the control queue.
#
# ABLATION (verified 2026-07-25): delete the try/except around the two helper
# calls in _dispatch_sse and the five tests below that feed a wrong-shaped
# payload through the RENDER path fail with AttributeError. The sixth
# (test_unserializable_properties_...) still passes ablated — its protection is
# _emit_event's own narrow `except (OSError, TypeError, ValueError)` around
# json.dumps, not this guard. It is kept as a regression test for that inner
# catch; do not read it as evidence for the outer one.

MALFORMED_FRAMES = [
    # part is a string, not a dict → _render_inline's part.get("messageID")
    {"type": "message.part.updated", "properties": {"part": "not-a-dict"}},
    # part is a list → same chain, different wrong shape
    {"type": "message.part.updated", "properties": {"part": ["text"]}},
    # info is a string → _render_inline's info.get("id") on the role refresh
    {"type": "message.updated", "properties": {"info": "not-a-dict"}},
    # a tool part whose state is a truthy non-dict → `part.get("state") or {}`
    # keeps it, then state.get("status") blows up. (The permission frames no
    # longer offer this shape: post-correction they read `permission` /
    # `patterns` / `reply` straight off props, which is always a dict here.)
    {"type": "message.part.updated", "properties": {"part": {"type": "tool", "state": "running"}}},
]


@pytest.mark.parametrize("frame", MALFORMED_FRAMES, ids=lambda f: f["type"])
def test_malformed_frame_never_breaks_dispatch(tmp_path, frame):
    """A server-shaped payload the renderer can't walk must not escape dispatch."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    event = {**frame, "properties": {**frame["properties"], "sessionID": "ses_test"}}

    adapter._dispatch_sse(sess, event)  # must not raise

    # and the control path is untouched: the next idle still queues
    adapter._dispatch_sse(sess, {"type": "session.idle", "properties": {"sessionID": "ses_test"}})
    assert sess.events.get_nowait() == "idle"


def test_malformed_frame_does_not_lose_the_trace_record(tmp_path):
    """_emit_event runs before _render_inline inside the guard, so the frame that
    broke rendering is still in the trace — which is the file you would read to
    diagnose it."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    adapter._dispatch_sse(
        sess,
        {
            "type": "message.part.updated",
            "properties": {"sessionID": "ses_test", "part": "not-a-dict"},
        },
    )
    records = read_jsonl(event_path)
    assert [r["type"] for r in records] == ["message.part.updated"]
    assert records[0]["properties"]["part"] == "not-a-dict"
    assert _log_text(log_path) == ""  # rendering aborted, nothing half-written


def test_unserializable_properties_never_break_dispatch(tmp_path):
    """The trace's own failure mode: json.dumps raising on a payload it can't
    encode must not take the stream down either. Held by _emit_event's own
    catch rather than the outer guard (see the ABLATION note above)."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    adapter._dispatch_sse(
        sess,
        {
            "type": "message.part.updated",
            "properties": {"sessionID": "ses_test", "part": {"text": "hi"}, "blob": {1, 2}},
        },
    )
    adapter._dispatch_sse(sess, {"type": "session.idle", "properties": {"sessionID": "ses_test"}})
    assert sess.events.get_nowait() == "idle"
    # the unserializable record is dropped, but the readable line still landed
    # and the trace keeps working for the frames that follow
    assert [r["type"] for r in read_jsonl(event_path)] == ["session.idle"]
    assert "\n[bmad] assistant:\nhi\n" in _log_text(log_path)


def test_non_string_event_type_is_dropped(tmp_path):
    """`type` absent or non-string can match no branch below, so the frame is
    dropped rather than traced — it is not something the adapter acted on."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    adapter._dispatch_sse(sess, {"properties": {"sessionID": "ses_test"}})
    adapter._dispatch_sse(sess, {"type": 7, "properties": {"sessionID": "ses_test"}})
    assert read_jsonl(event_path) == []
    assert _log_text(log_path) == ""
    assert sess.events.empty()


def test_sum_args_truncates_and_handles_shapes():
    """_sum_args keeps a command's arguments on one log line: short passthrough,
    dict→json, long→truncated with an ellipsis, falsy→empty."""
    assert _sum_args(None) == ""
    assert _sum_args("") == ""
    assert _sum_args({"a": 1}) == '{"a": 1}'
    assert _sum_args([1, 2]) == "[1, 2]"
    long = _sum_args("x" * 500)
    assert len(long) == 120 and long.endswith("\u2026")


def test_sum_usage_maps_opencode_tokens():
    messages = [
        {"info": {"role": "user", "tokens": {"input": 999}}},  # not assistant: ignored
        {
            "info": {
                "role": "assistant",
                "tokens": {
                    "input": 100,
                    "output": 50,
                    "reasoning": 5,
                    "cache": {"read": 7, "write": 3},
                },
            }
        },
        {
            "info": {
                "role": "assistant",
                "tokens": {
                    "input": 10,
                    "output": 20,
                    "reasoning": 0,
                    "cache": {"read": 1, "write": 2},
                },
            }
        },
        {"info": {"role": "assistant"}},  # tokenless (e.g. aborted): ignored
    ]
    usage = _sum_usage(messages)
    assert usage == TokenUsage(
        input_tokens=110, output_tokens=75, cache_read_tokens=8, cache_creation_tokens=5
    )
    # Untracked is None, never a zero (DW-364): a zero reads as a measured
    # no-spend session, which the base adapter classifies as an env fault.
    assert _sum_usage("garbage") is None
    assert _sum_usage([]) is None
    assert _sum_usage([{"info": {"role": "user", "tokens": {"input": 9}}}]) is None
    assert _sum_usage([{"info": {"role": "assistant"}}]) is None
    assert _sum_usage([{"info": {"role": "assistant", "tokens": {}}}]) is None
    zero = {"input": 0, "output": 0}
    # All-zero tokens on a still-in-flight first step: no usage signal yet.
    assert _sum_usage([{"info": {"role": "assistant", "tokens": zero}}]) is None
    # A completed assistant message makes the zero a measured one.
    assert (
        _sum_usage([{"info": {"role": "assistant", "tokens": zero, "time": {"completed": 1}}}])
        == TokenUsage()
    )
    # An aborted step is stamped completed by opencode's cleanup; still in flight.
    aborted = {"name": "MessageAbortedError", "data": {"message": "Aborted"}}
    assert (
        _sum_usage(
            [
                {
                    "info": {
                        "role": "assistant",
                        "tokens": zero,
                        "time": {"completed": 1},
                        "error": aborted,
                    }
                }
            ]
        )
        is None
    )


def _v1_assistant(provider: str | None, model: str | None, **tokens) -> dict:
    info: dict = {"role": "assistant", "tokens": {"input": 1, **tokens}, "time": {"completed": 1}}
    if provider is not None:
        info["providerID"] = provider
    if model is not None:
        info["modelID"] = model
    return {"info": info}


def test_v1_usage_collects_provider_models():
    """V1 usage carries the distinct `"<providerID>/<modelID>"` ids of the
    assistant messages, first-seen order; a user message's ids are ignored, and
    a message missing either half (or naming an empty one) adds none."""
    messages = [
        {"info": {"role": "user", "providerID": "openai", "modelID": "gpt-user"}},
        _v1_assistant("anthropic", "claude-sonnet-4-5"),
        _v1_assistant("openai", "gpt-5"),
        _v1_assistant("anthropic", "claude-sonnet-4-5"),
        _v1_assistant("openai", None),
        _v1_assistant("", "orphan"),
    ]
    usage, fault = V1Protocol().usage(None, "ses_1", messages)
    assert fault is None and usage is not None
    assert usage.input_tokens == 5
    assert usage.models == ("anthropic/claude-sonnet-4-5", "openai/gpt-5")


def test_v1_usage_tracks_models_found_none():
    """A tracked V1 usage whose assistant messages name no model is `()` —
    tracked, nothing found — never None ("not tracked")."""
    usage, fault = V1Protocol().usage(None, "ses_1", [_v1_assistant(None, None)])
    assert fault is None and usage is not None
    assert usage.models == ()


def test_missing_httpx_names_the_extra(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "httpx", None)
    with pytest.raises(OpencodeServerError, match=r"bmad-loop\[opencode\]"):
        make_adapter(tmp_path)


def test_missing_binary_is_a_clean_error(tmp_path):
    adapter = make_adapter(tmp_path, binary="definitely-not-a-real-binary-xyz")
    spec = SessionSpec(task_id="t", role="triage", prompt="p", cwd=tmp_path)
    with pytest.raises(OpencodeServerError, match="not found on PATH"):
        adapter.start_session(spec)


@pytest.mark.parametrize(
    "task_id_kind", ["absolute", "parent-traversal", "empty", "windows-reserved"]
)
def test_start_session_refuses_unconfined_task_id_without_side_effects(tmp_path, task_id_kind):
    adapter = make_adapter(tmp_path, binary="definitely-not-a-real-binary-xyz")
    spawn_calls = []
    adapter._spawn_server = lambda spec: spawn_calls.append(spec)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "prompt.txt").write_text("theirs", encoding="utf-8")
    for artifact in TASK_CYCLE_ARTIFACTS:
        (outside / artifact).write_text("theirs", encoding="utf-8")
    before = {path.name: path.read_bytes() for path in outside.iterdir()}
    task_ids = {
        "absolute": str(outside),
        "parent-traversal": str(Path("..") / ".." / "outside"),
        "empty": "",
        "windows-reserved": "CON",
    }
    task_id = task_ids[task_id_kind]
    escaped_log = adapter.logs_dir / f"{task_id}.server.out"
    spec = SessionSpec(task_id=task_id, role="triage", prompt="p", cwd=tmp_path)

    with pytest.raises(AdapterTaskDirectoryError, match="expected one clean path segment"):
        adapter.start_session(spec)

    assert {path.name: path.read_bytes() for path in outside.iterdir()} == before
    assert list(adapter.tasks_dir.iterdir()) == []
    assert list(adapter.logs_dir.iterdir()) == []
    assert not escaped_log.exists()
    assert spawn_calls == []
    assert adapter._sessions == {}


def test_start_session_refuses_symlinked_task_directory_without_side_effects(tmp_path):
    adapter = make_adapter(tmp_path, binary="definitely-not-a-real-binary-xyz")
    spawn_calls = []
    adapter._spawn_server = lambda spec: spawn_calls.append(spec)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "prompt.txt").write_text("theirs", encoding="utf-8")
    for artifact in TASK_CYCLE_ARTIFACTS:
        (outside / artifact).write_text("theirs", encoding="utf-8")
    before = {path.name: path.read_bytes() for path in outside.iterdir()}
    task_id = "clean-task"
    task_dir = adapter.tasks_dir / task_id
    try:
        task_dir.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")
    spec = SessionSpec(task_id=task_id, role="triage", prompt="p", cwd=tmp_path)

    with pytest.raises(AdapterTaskDirectoryError, match="symlink or junction"):
        adapter.start_session(spec)

    assert task_dir.is_symlink()
    assert {path.name: path.read_bytes() for path in outside.iterdir()} == before
    assert list(adapter.logs_dir.iterdir()) == []
    assert spawn_calls == []
    assert adapter._sessions == {}


@pytest.mark.parametrize("name", generic.RESULT_FILE_ARTIFACTS)
def test_start_session_refuses_a_redirected_mixin_artifact_without_side_effects(tmp_path, name):
    """The inherited `_ResultFileMixin` writes the heartbeat and both breadcrumb
    files under the task directory, so a reused directory carrying a symlink under
    one of those names is the same hazard the generic adapter refuses: the heartbeat
    overwrite truncates the link's target, a breadcrumb append lands outside the run.
    This adapter validated `messages.json` alone — its own file — and let the three
    mixin writes through.

    Parametrized over `generic.RESULT_FILE_ARTIFACTS` so a fourth mixin write is a
    new row here, not a new gap.

    Ablation: validate `(task_dir / "messages.json",)` alone again and every row
    reddens on the raise."""
    adapter = make_adapter(tmp_path, binary="definitely-not-a-real-binary-xyz")
    spawn_calls = []
    adapter._spawn_server = lambda spec: spawn_calls.append(spec)
    outside = tmp_path / "outside-target"
    outside.write_text("theirs", encoding="utf-8")
    task_id = "reused-task"
    task_dir = adapter.tasks_dir / task_id
    task_dir.mkdir(parents=True)
    try:
        (task_dir / name).symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    spec = SessionSpec(task_id=task_id, role="triage", prompt="p", cwd=tmp_path)

    with pytest.raises(AdapterTaskDirectoryError, match="symlink or junction"):
        adapter.start_session(spec)

    assert outside.read_text(encoding="utf-8") == "theirs"
    assert (task_dir / name).is_symlink()
    assert not (task_dir / "prompt.txt").exists()  # refused before the first write
    assert spawn_calls == []


def test_start_session_refuses_symlinked_tasks_root_without_side_effects(tmp_path):
    adapter = make_adapter(tmp_path, binary="definitely-not-a-real-binary-xyz")
    spawn_calls = []
    adapter._spawn_server = lambda spec: spawn_calls.append(spec)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "theirs.txt").write_text("theirs", encoding="utf-8")
    before = {path.name: path.read_bytes() for path in outside.iterdir()}
    adapter.tasks_dir.rmdir()
    try:
        adapter.tasks_dir.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")
    spec = SessionSpec(task_id="clean-task", role="triage", prompt="p", cwd=tmp_path)

    with pytest.raises(AdapterTaskDirectoryError, match="tasks directory is a symlink"):
        adapter.start_session(spec)

    assert adapter.tasks_dir.is_symlink()
    assert {path.name: path.read_bytes() for path in outside.iterdir()} == before
    assert list(adapter.logs_dir.iterdir()) == []
    assert spawn_calls == []
    assert adapter._sessions == {}


def test_start_session_refuses_junction_like_tasks_root_before_mutation(tmp_path, monkeypatch):
    adapter = make_adapter(tmp_path, binary="definitely-not-a-real-binary-xyz")
    spawn_calls = []
    adapter._spawn_server = lambda spec: spawn_calls.append(spec)
    monkeypatch.setattr(adapter_base, "is_link_like", lambda path: Path(path) == adapter.tasks_dir)
    spec = SessionSpec(task_id="clean-task", role="triage", prompt="p", cwd=tmp_path)

    with pytest.raises(AdapterTaskDirectoryError, match="tasks directory is a symlink"):
        adapter.start_session(spec)

    assert list(adapter.tasks_dir.iterdir()) == []
    assert list(adapter.logs_dir.iterdir()) == []
    assert spawn_calls == []
    assert adapter._sessions == {}


def test_start_session_replaces_prompt_symlink_without_following_it(tmp_path):
    adapter = make_adapter(tmp_path, binary="definitely-not-a-real-binary-xyz")
    task_id = "clean-task"
    task_dir = adapter.tasks_dir / task_id
    task_dir.mkdir()
    outside_prompt = tmp_path / "outside-prompt.txt"
    outside_prompt.write_text("theirs", encoding="utf-8")
    prompt_path = task_dir / "prompt.txt"
    try:
        prompt_path.symlink_to(outside_prompt)
    except OSError as exc:
        pytest.skip(f"file symlinks unavailable: {exc}")
    spec = SessionSpec(task_id=task_id, role="triage", prompt="p", cwd=tmp_path)

    with pytest.raises(OpencodeServerError, match="not found on PATH"):
        adapter.start_session(spec)

    assert outside_prompt.read_text(encoding="utf-8") == "theirs"
    assert not prompt_path.is_symlink()
    assert prompt_path.read_text(encoding="utf-8") == "p\n"
    assert adapter._sessions == {}


def test_start_session_replaces_prompt_hardlink_without_following_it(tmp_path):
    adapter = make_adapter(tmp_path, binary="definitely-not-a-real-binary-xyz")
    task_id = "clean-task"
    task_dir = adapter.tasks_dir / task_id
    task_dir.mkdir()
    outside_prompt = tmp_path / "outside-prompt.txt"
    outside_prompt.write_text("theirs", encoding="utf-8")
    prompt_path = task_dir / "prompt.txt"
    try:
        os.link(outside_prompt, prompt_path)
    except OSError as exc:
        pytest.skip(f"hardlinks unavailable: {exc}")
    spec = SessionSpec(task_id=task_id, role="triage", prompt="p", cwd=tmp_path)

    with pytest.raises(OpencodeServerError, match="not found on PATH"):
        adapter.start_session(spec)

    assert outside_prompt.read_text(encoding="utf-8") == "theirs"
    assert prompt_path.stat().st_ino != outside_prompt.stat().st_ino
    assert prompt_path.read_text(encoding="utf-8") == "p\n"
    assert adapter._sessions == {}


def test_start_session_refuses_redirected_messages_before_mutation(tmp_path):
    adapter = make_adapter(tmp_path, binary="definitely-not-a-real-binary-xyz")
    spawn_calls = []
    adapter._spawn_server = lambda spec: spawn_calls.append(spec)
    task_dir = adapter.tasks_dir / "clean-task"
    task_dir.mkdir()
    outside = tmp_path / "outside-messages.json"
    outside.write_text("theirs", encoding="utf-8")
    try:
        (task_dir / "messages.json").symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"file symlinks unavailable: {exc}")
    spec = SessionSpec(task_id="clean-task", role="triage", prompt="p", cwd=tmp_path)

    with pytest.raises(AdapterTaskDirectoryError, match="artifact is a symlink"):
        adapter.start_session(spec)

    assert outside.read_text(encoding="utf-8") == "theirs"
    assert not (task_dir / "prompt.txt").exists()
    assert list(adapter.logs_dir.iterdir()) == []
    assert spawn_calls == []
    assert adapter._sessions == {}


@pytest.mark.parametrize("suffix", [".log", ".server.out", ".sse.jsonl"])
def test_start_session_refuses_redirected_log_path_before_mutation(tmp_path, suffix):
    adapter = make_adapter(tmp_path, binary="definitely-not-a-real-binary-xyz")
    spawn_calls = []
    adapter._spawn_server = lambda spec: spawn_calls.append(spec)
    outside = tmp_path / "outside.log"
    outside.write_text("theirs", encoding="utf-8")
    try:
        (adapter.logs_dir / f"clean-task{suffix}").symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"file symlinks unavailable: {exc}")
    spec = SessionSpec(task_id="clean-task", role="triage", prompt="p", cwd=tmp_path)

    with pytest.raises(AdapterTaskDirectoryError, match="artifact is a symlink"):
        adapter.start_session(spec)

    assert outside.read_text(encoding="utf-8") == "theirs"
    assert not (adapter.tasks_dir / "clean-task").exists()
    assert spawn_calls == []
    assert adapter._sessions == {}


def test_start_session_refuses_redirected_logs_root_before_mutation(tmp_path):
    adapter = make_adapter(tmp_path, binary="definitely-not-a-real-binary-xyz")
    spawn_calls = []
    adapter._spawn_server = lambda spec: spawn_calls.append(spec)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / "clean-task.server.out"
    outside_file.write_text("theirs", encoding="utf-8")
    adapter.logs_dir.rmdir()
    try:
        adapter.logs_dir.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")
    spec = SessionSpec(task_id="clean-task", role="triage", prompt="p", cwd=tmp_path)

    with pytest.raises(AdapterTaskDirectoryError, match="artifact directory is a symlink"):
        adapter.start_session(spec)

    assert outside_file.read_text(encoding="utf-8") == "theirs"
    assert not (adapter.tasks_dir / "clean-task").exists()
    assert spawn_calls == []
    assert adapter._sessions == {}


def test_start_session_refuses_junction_like_task_directory_before_mutation(tmp_path, monkeypatch):
    """The adapter consumes the shared predicate's Windows-junction verdict.

    platform_util's reparse-tag tests own junction detection itself; an ordinary
    directory standing in here makes this composition arm run on every platform.
    """
    adapter = make_adapter(tmp_path, binary="definitely-not-a-real-binary-xyz")
    spawn_calls = []
    adapter._spawn_server = lambda spec: spawn_calls.append(spec)
    task_id = "clean-task"
    task_dir = adapter.tasks_dir / task_id
    task_dir.mkdir()
    (task_dir / "prompt.txt").write_text("theirs", encoding="utf-8")
    for artifact in TASK_CYCLE_ARTIFACTS:
        (task_dir / artifact).write_text("theirs", encoding="utf-8")
    before = {path.name: path.read_bytes() for path in task_dir.iterdir()}
    monkeypatch.setattr(adapter_base, "is_link_like", lambda path: Path(path) == task_dir)
    spec = SessionSpec(task_id=task_id, role="triage", prompt="p", cwd=tmp_path)

    with pytest.raises(AdapterTaskDirectoryError, match="symlink or junction"):
        adapter.start_session(spec)

    assert {path.name: path.read_bytes() for path in task_dir.iterdir()} == before
    assert list(adapter.logs_dir.iterdir()) == []
    assert spawn_calls == []
    assert adapter._sessions == {}


def test_start_session_drops_every_reused_task_cycle_artifact(tmp_path):
    """Parity with GenericAdapter: both adapters own a tasks/<id>/ dir, so both must
    drop a prior cycle's artifacts before a re-armed run reusing the id lands there.
    No fake server needed: the unlinks run BEFORE _spawn_server's PATH check raises,
    so a missing binary still exercises them.

    That parity is now STRUCTURAL rather than asserted twice in prose: both adapters
    loop over `journal.TASK_CYCLE_ARTIFACTS`, this test iterates the same constant,
    and `test_portability_guard.test_task_cycle_artifacts_named_only_through_the_constant`
    refuses the bare literal that would let one adapter drift from the other. A third
    artifact added to the constant is covered here with no edit."""
    adapter = make_adapter(tmp_path, binary="definitely-not-a-real-binary-xyz")
    spec = SessionSpec(task_id="t-1", role="triage", prompt="p", cwd=tmp_path)
    task_dir = adapter.tasks_dir / "t-1"
    task_dir.mkdir(parents=True, exist_ok=True)
    assert TASK_CYCLE_ARTIFACTS, "the constant is the list under test; an empty one is vacuous"
    stale = [task_dir / name for name in TASK_CYCLE_ARTIFACTS]
    for path in stale:
        path.write_text(
            json.dumps({"escalations": [{"severity": "CRITICAL", "detail": "last cycle"}]}),
            encoding="utf-8",
        )

    with pytest.raises(OpencodeServerError, match="not found on PATH"):
        adapter.start_session(spec)
    assert [p for p in stale if p.exists()] == []

    # ...and the ordinary case — nothing left behind — reaches the same spawn error,
    # i.e. the unlinks are missing_ok and did not become the failure themselves
    with pytest.raises(OpencodeServerError, match="not found on PATH"):
        adapter.start_session(spec)


def test_kill_unknown_handle_is_a_noop(tmp_path):
    adapter = make_adapter(tmp_path)
    adapter.kill(SessionHandle(task_id="never-started", native_id="ses_x"))


@pytest.mark.skipif(
    not (sys.platform.startswith("linux") and HAVE_PIDFD),
    reason="the detached child is identified by its /proc start time and signalled "
    "through os.pidfd_open — both Linux-only facilities, and the pidfd calls must "
    "also exist in this Python build",
)
def test_kill_process_reaps_detached_descendant(tmp_path):
    """#183 mirror on the HTTP transport, deterministic without a real opencode
    binary: a focused _kill_process test with a real Popen server whose body
    detaches a child into its own session (``start_new_session=True`` — Python's
    portable setsid; macOS ships no setsid(1) utility, so the root SIGTERM cannot
    reach it) against the REAL process host. After _kill_process the detached child
    is reaped, proving the pre-signal descendant harvest + reap covers a straggler
    the pane/pgid kill would leak (a live opencode binary is not required, and the
    live-server harness cannot easily be made to detach a child — noted in the
    report).

    DW-136: this test never holds a bare pid. The server records the same
    ``<pid> <starttime>`` identity the stories fakes write, and every signal —
    the liveness poll and the cleanup kill alike — goes out through a pidfd bound
    while that pair still matched, so a recycled pid can neither fake a survivor
    nor absorb the cleanup SIGKILL.
    """
    adapter = make_adapter(tmp_path)
    adapter.kill_wait_s = 3.0
    # RECORDED_CHILD_GLOB-shaped, so `recorded_children_swept` can rediscover this
    # child from disk if the pre-bind region below raises before any fd names it.
    child_pid_file = tmp_path / ".bmad-loop" / "runs" / "r0" / "tasks" / "t0" / "fake-child.pid"
    child_pid_file.parent.mkdir(parents=True, exist_ok=True)
    assert child_pid_file.relative_to(tmp_path).match(
        RECORDED_CHILD_GLOB
    ), f"{child_pid_file} is outside RECORDED_CHILD_GLOB ({RECORDED_CHILD_GLOB})"
    publication_target = tmp_path / "direct-write-target"
    child_pid_file.symlink_to(publication_target)
    # Fail before anything is spawned if this host cannot open or signal a pidfd.
    preflight_pidfd_support()
    # The "server" detaches a session-leader child, records its identity (start time
    # read from /proc by splitting after the last ")" — field index 19, exactly as
    # `recorded_child`'s parser and the stories fakes do), then idles so the child is
    # provably alive at harvest: the server (process.pid) is the parent of the
    # detached child, so host.descendants(server) finds it before the SIGTERM. The
    # record lands via a sibling temp file plus os.replace, because the strict parser
    # makes a torn read fatal rather than merely lucky. If the read or parse fails
    # instead, the child is killed through the server's own Popen handle (reuse-safe,
    # and the only cleanup path left: with no identity file, nothing downstream can
    # ever authenticate that process).
    server_body = (
        "import os, subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'],"
        " start_new_session=True)\n"
        "try:\n"
        "    stat = open(f'/proc/{p.pid}/stat', encoding='utf-8').read()\n"
        "    starttime = stat[stat.rindex(')') + 1:].split()[19]\n"
        f"    idfile = {str(child_pid_file)!r}\n"
        "    tmp = idfile + '.tmp'\n"
        "    with open(tmp, 'w', encoding='utf-8') as fh:\n"
        "        fh.write(f'{p.pid} {starttime}\\n')\n"
        "    os.replace(tmp, idfile)\n"
        "except BaseException:\n"
        "    p.kill()\n"
        "    p.wait()\n"
        "    raise\n"
        "time.sleep(300)\n"
    )
    process: subprocess.Popen | None = None
    detached_fd: int | None = None
    try:
        # The pre-bind window: the grandchild is running under its own session but no
        # fd names it until the bind below. The 10s wait and the two asserts inside are
        # all raise points, and a `start_new_session=True` sleep(300) that escapes them
        # is unreapable by any authenticated path — so the sweeper covers the stretch.
        with recorded_children_swept(tmp_path):
            process = subprocess.Popen([sys.executable, "-c", server_body])
            deadline = time.monotonic() + 10
            while not child_pid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert child_pid_file.is_file(), "server never recorded its detached child"
            assert (
                not child_pid_file.is_symlink()
            ), "the recorder must replace, not write through, the published identity name"
            detached_pid, detached_start = recorded_child(child_pid_file)
            # sanity: the recorded pid is the setsid'd process and is currently alive —
            # binding succeeds only while /proc still reports the recorded start time.
            detached_fd = bind_recorded_child(detached_pid, detached_start)
            assert detached_fd is not None, (
                f"the recorded detached child {detached_pid} was already gone (or its start "
                f"time no longer matches {detached_start}) before the kill under test ran"
            )

        sess = _ServerSession(process=process, port=0, base_url="", password="", log_fh=None)
        adapter._kill_process(sess)

        assert process.poll() is not None  # root server reaped
        reap_deadline = time.monotonic() + 10
        while True:
            try:
                # Signal 0 through the bound fd keeps the old alive-or-zombie
                # semantics without ever naming the raw number again.
                signal.pidfd_send_signal(detached_fd, 0)
            except ProcessLookupError:
                break  # detached child reaped by the descendant sweep
            assert time.monotonic() < reap_deadline, f"detached child {detached_pid} survived"
            time.sleep(0.05)
    finally:
        # The child goes through its authenticated fd; the server goes through the
        # Popen handle this test owns — `kill()` no-ops once `returncode` is set, and
        # an unreaped pid cannot be recycled, so neither path can hit a stranger.
        try:
            kill_recorded_child(detached_fd)
        finally:
            if process is not None:
                process.kill()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass


def test_detached_descendant_row_is_gated_to_linux_only():
    """DW-136: the row above authenticates its child by /proc start time and signals
    it through a pidfd, both Linux-only. Its gate must say exactly that.

    The old gate admitted macOS whenever psutil was importable — a host where neither
    facility exists, so the only way to clean up was the bare-pid SIGKILL this change
    removed. Widen the gate back and there is no authenticated signal to widen it to,
    which is why the condition is pinned at the source level rather than by its value:
    on Linux every candidate condition evaluates to False alike.
    """
    marks = [
        m for m in test_kill_process_reaps_detached_descendant.pytestmark if m.name == "skipif"
    ]
    assert len(marks) == 1, f"expected exactly one skipif gate, got {marks}"
    # Assert the gate's VALUE on this host, not a re-spelling of its own condition:
    # `args[0] == (not sys.platform.startswith("linux"))` compares two expressions that
    # agree everywhere for any platform-shaped condition, so it can never fail. This
    # form does: a gate hardcoded True, or one keyed to the wrong platform, is caught
    # on whichever leg it wrongly skips (CI runs ubuntu and windows).
    # The second operand is a capability, not a platform: a Linux interpreter built
    # without the pidfd calls must skip too, or the row dies on an AttributeError.
    skips_here = bool(marks[0].args[0])
    if sys.platform.startswith("linux") and HAVE_PIDFD:
        assert not skips_here, "the gate skips the row on a Linux host that has pidfds"
    else:
        assert skips_here, "the gate admits a host with no /proc start times or no pidfd"
    reason = marks[0].kwargs["reason"]
    assert "/proc" in reason and "pidfd" in reason, reason

    # ALL whitespace stripped, so `trunk fmt` re-wrapping the decorator across lines
    # cannot silently break these substring checks.
    source = "".join(inspect.getsource(test_kill_process_reaps_detached_descendant).split())
    gate = source.split("deftest_kill_process_reaps_detached_descendant")[0]
    assert 'sys.platform.startswith("linux")andHAVE_PIDFD' in gate, gate
    assert "psutil" not in gate, gate


@pytest.mark.skipif(
    not (sys.platform.startswith("linux") and HAVE_PIDFD),
    reason="plants a /proc-authenticated identity and reaps it through os.pidfd_open — "
    "both Linux-only facilities, and the pidfd calls must also exist in this Python build",
)
def test_detached_descendant_row_sweeps_a_recorded_child_when_setup_fails(tmp_path, monkeypatch):
    """DW-136 mirror of the stories DW-137 row: the row above spawns a session-leader
    grandchild inside its pre-bind window, where a 10-second wait and two asserts can
    all raise before any fd names it. Nothing else can clean that process up — it is
    outside the server's process group and its number must never be signalled blind —
    so the `recorded_children_swept` wrap is the only cleanup path. Delete the wrap and
    the planted child below survives this test by ~5 minutes.

    The row's own `recorded_child` binding is patched to raise, which is the shape a
    torn or malformed record would take; the sweeper's copy lives in `conftest` and is
    a different binding, so it still parses the planted file normally.
    """
    planted = tmp_path / ".bmad-loop" / "runs" / "r0" / "tasks" / "t9" / "fake-child.pid"
    planted.parent.mkdir(parents=True)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        starttime = proc_starttime(proc.pid)
        assert starttime is not None, f"planted child {proc.pid} has no /proc identity"
        planted.write_text(f"{proc.pid} {starttime}\n", encoding="utf-8")

        def malformed(_pid_file):
            raise AssertionError("must hold exactly two positive ASCII-decimal tokens")

        with monkeypatch.context() as patch:
            patch.setattr(sys.modules[__name__], "recorded_child", malformed)
            with pytest.raises(AssertionError, match="positive ASCII-decimal"):
                test_kill_process_reaps_detached_descendant(tmp_path)
        assert proc.wait(timeout=10) == -signal.SIGKILL
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


def test_kill_process_strikes_root_before_reraising_bad_host_override(tmp_path, monkeypatch):
    """The process-host lookup precedes the first signal; an explicit-but-bogus
    BMAD_LOOP_PROCESS_HOST must still raise loudly (never silently mis-signal), but
    the server must not be left alive behind the raise — one legacy Popen root
    strike fires, then ProcessHostError propagates (the tmux adapter's
    strike-before-reraise doctrine, mirrored)."""

    class _FakePopen:
        pid = 4242

        def __init__(self):
            self.terminated = 0
            self.killed = 0

        def poll(self):
            return None  # alive → _kill_process must not early-return

        def terminate(self):
            self.terminated += 1

        def kill(self):
            self.killed += 1

    adapter = make_adapter(tmp_path)
    process = _FakePopen()
    sess = _ServerSession(process=process, port=0, base_url="", password="", log_fh=None)
    monkeypatch.setenv("BMAD_LOOP_PROCESS_HOST", "bogus-host-name")
    get_process_host.cache_clear()
    try:
        with pytest.raises(ProcessHostError):
            adapter._kill_process(sess)
        if sys.platform == "win32":
            assert process.killed == 1  # the win32 legacy strike is Popen.kill()
        else:
            assert process.terminated == 1  # struck once before the raise
    finally:
        get_process_host.cache_clear()


class _ReapRecordingHost:
    """Minimal host for the reap-gate unit test: nobody dies on SIGTERM, so the
    force-kill loop is what settles survivors — proving the identity gate, not
    terminate, decides who gets force-killed. identity is None for ``no_identity``."""

    def __init__(self, alive=(), no_identity=()):
        self.alive = set(alive)
        self.no_identity = set(no_identity)
        self.terminated: list[int] = []
        self.force_killed: list[int] = []

    def identity(self, pid):
        return None if pid in self.no_identity else float(pid)

    def alive_and_ours(self, pid, identity):
        if pid not in self.alive:
            return False
        return identity is None or identity == self.identity(pid)

    def terminate(self, pid):
        self.terminated.append(pid)  # deliberately does NOT kill — force_kill settles it

    def force_kill(self, pid):
        self.force_killed.append(pid)
        self.alive.discard(pid)


def test_reap_descendants_never_signals_none_identity(tmp_path):
    """_reap_descendants signals only identity-confirmed stragglers; a
    None-identity survivor (a possible pid reuse) is never signalled AT ALL — no
    terminate, no force-kill, no poll burn (even a SIGTERM to a recycled pid kills
    an innocent process) — the ProcessHost contract, mirrored on the HTTP teardown
    (opencode_http.py:_reap_descendants)."""
    adapter = make_adapter(tmp_path)
    adapter.kill_wait_s = 0.1  # bound the poll: nobody dies on terminate here
    host = _ReapRecordingHost(alive={200, 400}, no_identity={400})
    tree = {200: 200.0, 400: None}  # 200 identity-confirmed at harvest, 400 unconfirmable
    adapter._reap_descendants(host, tree)
    assert host.terminated == [200]  # the unconfirmable 400 is never asked to stop
    assert host.force_killed == [200]  # only the confirmed pid escalated
    assert 400 not in host.force_killed


def test_read_usage_returns_stash_by_session_id(tmp_path):
    from bmad_loop.adapters.base import SessionResult

    adapter = make_adapter(tmp_path)
    adapter._usage["ses_1"] = TokenUsage(input_tokens=1)
    assert adapter.read_usage(SessionResult(status="completed", session_id="ses_1")).total == 1
    assert adapter.read_usage(SessionResult(status="completed", session_id="ses_2")) is None
    assert adapter.read_usage(SessionResult(status="completed")) is None


def test_read_usage_keeps_the_stashed_models(tmp_path):
    """The stash hands back the captured TokenUsage itself: `models` (out of
    equality, so asserted directly) survives `_stash_usage` → `read_usage`."""
    adapter = make_adapter(tmp_path)
    adapter._stash_usage("ses_1", TokenUsage(input_tokens=1, models=("openai/gpt-5",)))
    got = adapter.read_usage(SessionResult(status="completed", session_id="ses_1"))
    assert got is not None and got.models == ("openai/gpt-5",)


def test_stash_usage_bounded_by_cap_evicting_oldest_first(tmp_path):
    """DW-117: `_usage` is session-keyed and read AFTER `run()` returns, so it
    cannot ride `_evict_task_state`; the bound lives at the write site."""
    adapter = make_adapter(tmp_path)
    overflow = 5
    for i in range(USAGE_STASH_CAP + overflow):
        adapter._stash_usage(f"ses_{i}", TokenUsage(input_tokens=i))

    assert len(adapter._usage) == USAGE_STASH_CAP
    # the `overflow` oldest ids are gone, oldest-first
    for i in range(overflow):
        assert adapter.read_usage(SessionResult(status="completed", session_id=f"ses_{i}")) is None
    # the boundary survivor and the newest id both still read back
    for i in (overflow, USAGE_STASH_CAP + overflow - 1):
        got = adapter.read_usage(SessionResult(status="completed", session_id=f"ses_{i}"))
        assert got == TokenUsage(input_tokens=i)


def test_stash_usage_rewrite_replaces_without_evicting(tmp_path):
    """Re-stashing a live session must not evict a peer: only a NEW key evicts."""
    adapter = make_adapter(tmp_path)
    for i in range(USAGE_STASH_CAP):  # exactly full, so any eviction is observable
        adapter._stash_usage(f"ses_{i}", TokenUsage(input_tokens=i))

    adapter._stash_usage("ses_10", TokenUsage(input_tokens=999))  # a mid-order live id

    assert len(adapter._usage) == USAGE_STASH_CAP  # count unchanged, nothing dropped
    assert adapter.read_usage(SessionResult(status="completed", session_id="ses_10")) == TokenUsage(
        input_tokens=999
    )  # replaced in place
    assert adapter.read_usage(  # the oldest peer was NOT evicted by the re-write
        SessionResult(status="completed", session_id="ses_0")
    ) == TokenUsage(input_tokens=0)


def test_usage_stash_survives_session_teardown(tmp_path):
    """DW-129: `read_usage(result)` runs AFTER `run()`/`kill()` return, so the
    `_usage` stash must outlive teardown — which is precisely why DW-117 put the
    capacity bound at the write site (`_stash_usage`) rather than on a lifecycle
    hook. Until this row the invariant was only observed INCIDENTALLY, by three
    fake-binary E2E cases that happen to read usage after `run()` has already
    torn the session down: `test_e2e_completed`,
    `test_e2e_budget_enforce_trips_nudges_and_aborts_over_budget` and
    `test_e2e_dev_synthesizes_terminal_spec`. This row pins it directly at the
    kill seam instead, so the guarantee no longer depends on an E2E keeping that
    incidental ordering.

    The kill path is real (no stub of `kill`, `_teardown` or `_kill_process`),
    but with `client`, `sse_thread`, `server_fh` and `event_fh` all None the legs
    that actually execute are `sse_stop.set()`, `_kill_process` and
    `log_fh.close()` — `_abort` short-circuits on `client is None` and the four
    optional-sink branches are skipped. That is enough: closing `log_fh` is
    teardown's LAST leg, so asserting it proves teardown ran to completion rather
    than stopping at `_kill_process`.

    Ablation (run manually, DW-129): inserting `self._usage.clear()` at the top of
    `kill()` reddens this row — `read_usage` returns None — along with the three
    E2E cases above, so the assertion is load-bearing rather than passing for an
    unrelated reason.
    """
    adapter = make_adapter(tmp_path)
    # Bounds _kill_process's terminate -> wait -> force-kill ladder, so a slow
    # SIGTERM cannot stall this row.
    adapter.kill_wait_s = 3.0
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    # A real handle: _teardown closes it, guarded only by `except OSError`. Bound
    # here so the `finally` can reclaim it if an assertion below fires first.
    log_fh = (tmp_path / "t-1.log").open("w", encoding="utf-8")
    try:
        sess = _ServerSession(
            process=process,
            port=0,
            base_url="",
            password="",
            log_fh=log_fh,
        )
        sess.session_id = "ses_1"
        adapter._stash_usage("ses_1", TokenUsage(input_tokens=7))
        adapter._sessions["t-1"] = sess

        adapter.kill(SessionHandle(task_id="t-1", native_id="ses_1"))

        assert "t-1" not in adapter._sessions  # kill() popped it
        assert process.poll() is not None  # _kill_process reaped the child
        assert sess.log_fh.closed  # ...and teardown ran through to its last leg
        assert adapter.read_usage(
            SessionResult(status="completed", session_id="ses_1")
        ) == TokenUsage(input_tokens=7)
    finally:
        with contextlib.suppress(OSError):
            log_fh.close()
        process.kill()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


def test_capture_usage_stashes_through_the_cap(tmp_path):
    """The cap must bind the PRODUCTION write site, not just `_stash_usage`:
    `_capture_usage` is the only caller, so an assignment that bypassed the
    helper would restore the unbounded growth."""
    adapter = make_adapter(tmp_path)
    messages = [{"info": {"role": "assistant", "tokens": {"input": 3, "output": 1}}}]

    class _Client200:
        def get(self, path):
            class _Resp:
                status_code = 200

                def json(self):
                    return messages

            return _Resp()

    for i in range(USAGE_STASH_CAP + 2):
        task_id = f"t{i}"
        # without the task dir the transcript dump fails and the call returns None
        (adapter.tasks_dir / task_id).mkdir(parents=True)
        sess = _ServerSession(process=None, port=0, base_url="", password="", log_fh=None)
        sess.session_id = f"ses_{i}"
        sess.client = _Client200()
        handle = SessionHandle(task_id=task_id, native_id=sess.session_id)
        assert adapter._capture_usage(handle, sess) is not None  # the capture really ran

    assert len(adapter._usage) == USAGE_STASH_CAP
    assert adapter.read_usage(SessionResult(status="completed", session_id="ses_0")) is None
    newest = USAGE_STASH_CAP + 1
    assert adapter.read_usage(
        SessionResult(status="completed", session_id=f"ses_{newest}")
    ) == TokenUsage(input_tokens=3, output_tokens=1)


class _ScriptedGetClient:
    """A control client whose ``/message`` GET answers come off a script, one per
    call: an int is a bare status code, an Exception is raised, anything else is
    a 200 whose body is that value. The last entry repeats once the script runs
    out. Every other GET (the wait loop's ``/session/status`` probe) is a 404, so
    it reads as unknown and consumes nothing."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.posts: list[str] = []

    def get(self, path):
        if not path.endswith("/message"):
            answer: object = 404
        elif len(self.answers) > 1:
            answer = self.answers.pop(0)
        else:
            answer = self.answers[0]
        if isinstance(answer, Exception):
            raise answer

        class _Resp:
            status_code = answer if isinstance(answer, int) else 200

            @staticmethod
            def json():
                return answer

        return _Resp()

    def post(self, path, **_kw):
        self.posts.append(path)

        class _Resp:
            status_code = 200

        return _Resp()

    def close(self):
        pass


_HEALTHY_MESSAGES = [
    {"info": {"role": "assistant", "tokens": {"input": 3, "output": 1}, "time": {"completed": 1}}}
]


def test_sample_weighted_usage_separates_faults_from_inert(tmp_path):
    """DW-461: the budget guard's mid-session sample never breaks the wait loop,
    and a sample that FAILED (transport error, non-200, malformed body) is told
    apart from one that is merely inert (no live session yet, nothing tallied),
    so the loop can crumb the streak instead of leaving enforce mode silently off."""
    adapter = make_adapter(tmp_path)
    spec = SessionSpec(task_id="t", role="triage", prompt="p", cwd=tmp_path)
    sess = _ServerSession(process=None, port=0, base_url="", password="", log_fh=None)
    assert adapter._sample_weighted_usage(sess, spec) == (None, None)  # no session id yet

    sess.session_id = "ses_1"
    sess.client = _ScriptedGetClient(RuntimeError("connection refused"))
    assert adapter._sample_weighted_usage(sess, spec) == (
        None,
        "RuntimeError: connection refused",
    )
    sess.client = _ScriptedGetClient(500)
    assert adapter._sample_weighted_usage(sess, spec) == (None, "HTTP 500")
    sess.client = _ScriptedGetClient({"error": "not a list"})
    weighted, fault = adapter._sample_weighted_usage(sess, spec)
    assert weighted is None and fault == "payload is dict, not a message list"
    sess.client = _ScriptedGetClient(["not-a-message"])
    weighted, fault = adapter._sample_weighted_usage(sess, spec)
    assert weighted is None and fault is not None and fault.startswith("malformed message list")

    # healthy: nothing tallied yet is inert, not a fault; a tally is a sample
    sess.client = _ScriptedGetClient([])
    assert adapter._sample_weighted_usage(sess, spec) == (None, None)
    sess.client = _ScriptedGetClient(_HEALTHY_MESSAGES)
    assert adapter._sample_weighted_usage(sess, spec) == (4, None)


@pytest.mark.parametrize(
    "payload",
    [
        "garbage",
        {"messages": []},
        ["not-a-message"],
        [{"info": "not-a-dict"}],
        [{"info": {"role": "assistant", "time": "later", "tokens": {"input": 1}}}],
        [{"info": {"role": "assistant", "tokens": {"input": 1, "cache": "warm"}}}],
        [{"info": {"role": "assistant", "tokens": {"input": "many"}}}],
        [{"info": {"role": "assistant", "tokens": {"input": [1]}}}],
    ],
    ids=["str", "dict", "entry", "info", "time", "cache", "count-str", "count-list"],
)
def test_tally_messages_malformed_is_unknown_with_a_fault(payload):
    """DW-461: a malformed usage payload is None ("unknown") with a fault, never a
    real-looking zero or a partial sum, and `_sum_usage` itself never raises on
    one (the wrong-shaped entries used to raise into the callers' catch-alls)."""
    usage, fault = opencode_http._tally_messages(payload)
    assert usage is None and fault
    assert _sum_usage(payload) is None


def test_tally_messages_healthy_and_untracked_carry_no_fault():
    """The DW-461 fault channel is for malformed bodies only: a tally, an empty
    list and an untracked (tokens-less) list all answer with fault None."""
    assert opencode_http._tally_messages(_HEALTHY_MESSAGES) == (
        TokenUsage(input_tokens=3, output_tokens=1),
        None,
    )
    assert opencode_http._tally_messages([]) == (None, None)
    assert opencode_http._tally_messages([{"info": {"role": "assistant"}}]) == (None, None)
    # a non-dict tokens block is still "no usage on this message", not a fault
    assert opencode_http._tally_messages([{"info": {"role": "assistant", "tokens": "n/a"}}]) == (
        None,
        None,
    )


def _capture(adapter, client, task_id="t-cap", make_dir=True):
    if make_dir:
        (adapter.tasks_dir / task_id).mkdir(parents=True, exist_ok=True)
    sess = _ServerSession(process=None, port=0, base_url="", password="", log_fh=None)
    sess.session_id = f"ses_{task_id}"
    sess.client = client
    handle = SessionHandle(task_id=task_id, native_id=sess.session_id)
    return adapter._capture_usage(handle, sess), sess


def _capture_crumbs(adapter, task_id="t-cap"):
    return [
        ln for ln in _lifecycle_lines(adapter, task_id) if ln["event"] == "usage-capture-failed"
    ]


@pytest.mark.parametrize(
    ("answer", "error"),
    [(RuntimeError("connection refused"), "RuntimeError: connection refused"), (502, "HTTP 502")],
    ids=["transport", "non-200"],
)
def test_capture_usage_fetch_fault_is_crumbed(tmp_path, answer, error):
    """DW-461: the pre-teardown usage read failing is crumbed (`stage=fetch`) and
    stashes nothing, so read_usage() answers None — untracked, never zero."""
    adapter = make_adapter(tmp_path)
    transcript, sess = _capture(adapter, _ScriptedGetClient(answer))
    assert transcript is None
    assert adapter._usage == {}
    (crumb,) = _capture_crumbs(adapter)
    assert crumb["stage"] == "fetch" and crumb["error"] == error


def test_capture_usage_malformed_payload_is_crumbed_and_still_dumped(tmp_path):
    """DW-461: a malformed body stashes nothing (usage unknown, not zero) and is
    crumbed `stage=payload`; the raw body is still dumped — it is the evidence."""
    adapter = make_adapter(tmp_path)
    transcript, sess = _capture(adapter, _ScriptedGetClient({"oops": True}))
    assert transcript is not None
    assert json.loads(Path(transcript).read_text(encoding="utf-8")) == {"oops": True}
    assert adapter.read_usage(SessionResult(status="timeout", session_id=sess.session_id)) is None
    (crumb,) = _capture_crumbs(adapter)
    assert crumb["stage"] == "payload"
    assert crumb["error"] == "payload is dict, not a message list"


def test_capture_usage_dump_fault_is_crumbed_and_keeps_the_usage(tmp_path):
    """DW-461: an unwritable transcript is crumbed `stage=dump`, and the tally is
    stashed before the dump, so the write fault no longer costs the usage."""
    adapter = make_adapter(tmp_path)
    # no task dir: the dump's write_text raises FileNotFoundError; the crumb's own
    # write creates the dir, so it still lands
    transcript, sess = _capture(adapter, _ScriptedGetClient(_HEALTHY_MESSAGES), make_dir=False)
    assert transcript is None
    assert adapter.read_usage(
        SessionResult(status="completed", session_id=sess.session_id)
    ) == TokenUsage(input_tokens=3, output_tokens=1)
    (crumb,) = _capture_crumbs(adapter)
    assert crumb["stage"] == "dump" and crumb["error"].startswith("FileNotFoundError")


def test_capture_usage_healthy_writes_no_crumb(tmp_path):
    adapter = make_adapter(tmp_path)
    transcript, sess = _capture(adapter, _ScriptedGetClient(_HEALTHY_MESSAGES))
    assert transcript is not None
    assert adapter.read_usage(
        SessionResult(status="completed", session_id=sess.session_id)
    ) == TokenUsage(input_tokens=3, output_tokens=1)
    assert _lifecycle_lines(adapter, "t-cap") == []


def test_usage_sample_fault_streak_is_crumbed_at_transitions(tmp_path, monkeypatch):
    """DW-461 acceptance, the generic adapter's DW-452 model on the HTTP
    transport: a streak of failed budget samples crumbs `usage-sample-failed`
    once at its first failure and `usage-sample-recovered` (with its length) at
    the first clean sample — never once per failed tick — and heartbeat.json
    carries the running streak. The guard's verdicts are unchanged: the session
    still runs to its timeout."""
    adapter = make_adapter(tmp_path)
    clock = _install_clock(monkeypatch)
    (adapter.tasks_dir / "t-1").mkdir(parents=True)

    def advance():
        clock["mono"] += generic.HEARTBEAT_INTERVAL_S + 1  # every tick samples

    sess = _timeout_driven_session(adapter, advance)
    sess.client = _ScriptedGetClient(503, RuntimeError("reset"), 503, _HEALTHY_MESSAGES)
    beats: list[dict] = []
    real_write = adapter._write_heartbeat

    def record(task_id, payload):
        beats.append(dict(payload))
        real_write(task_id, payload)

    adapter._write_heartbeat = record
    spec = SessionSpec(
        task_id="t-1",
        role="dev",
        prompt="p",
        cwd=tmp_path,
        timeout_s=(generic.HEARTBEAT_INTERVAL_S + 1) * 6,
        token_budget=1_000_000,
        token_budget_mode="warn",
    )

    result = adapter.wait_for_completion(SessionHandle(task_id="t-1", native_id="ses_1"), spec)

    assert result.status == "timeout"
    events = [
        {k: v for k, v in ln.items() if k != "ts"}
        for ln in _lifecycle_lines(adapter)
        if ln["event"].startswith("usage-sample")
    ]
    assert events == [
        {"event": "usage-sample-failed", "error": "HTTP 503"},
        {"event": "usage-sample-recovered", "failures": 3},
    ]
    # the heartbeat precedes each tick's sample, so it lags the streak by one
    assert [b["usage_sample_failures"] for b in beats[:5]] == [0, 1, 2, 3, 0]
    assert all(b["sse_frames_dropped"] == 0 for b in beats)


# ----------------------------------------------- protocol detection (#847)
#
# OpenCode 2.x replaces the 1.x binary under the same name and answers every V1
# route with its web-UI shell, so the adapter reads the major from `--version`
# before spawning. These drive the real detection path: the fake launcher
# answers `--version` from FAKE_OPENCODE_VERSION.


def _lifecycle(tmp_path: Path, task_id: str = "t-1") -> list[dict]:
    return read_jsonl(tmp_path / "run" / "tasks" / task_id / "session-lifecycle.jsonl")


def _count_version_probes(monkeypatch) -> list[list[str]]:
    """Record every `--version` argv the adapter hands childrun, calling through."""
    calls: list[list[str]] = []
    real = opencode_http.childrun.run_argv

    def counting(argv, **kwargs):
        calls.append(list(argv))
        return real(argv, **kwargs)

    monkeypatch.setattr(opencode_http.childrun, "run_argv", counting)
    return calls


def test_detects_protocol_from_version_output(tmp_path, fake_opencode, monkeypatch):
    """The fake's `--version` answer picks the V1 codec, the session runs to
    completion over it, and the detected version is crumbed once."""
    launcher, rec = fake_opencode
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "1.19.0")
    calls = _count_version_probes(monkeypatch)
    adapter = make_adapter(tmp_path, binary=str(launcher))
    seen: list[tuple[type, str]] = []
    real_await = adapter._await_healthy

    def spy(sess):
        seen.append((type(sess.protocol), sess.server_version))
        return real_await(sess)

    monkeypatch.setattr(adapter, "_await_healthy", spy)

    result = adapter.run(make_spec(tmp_path, rec, "completed"))

    assert result.status == "completed"
    # Every health wait carries the detected codec. Not exactly one wait: a slow
    # first start on a loaded runner, or a free-port collision, takes the spawn
    # loop's fresh-port retry, which re-waits with the same protocol.
    assert seen and set(seen) == {(V1Protocol, "1.19.0")}
    assert calls == [[str(launcher), "--version"]]
    crumbs = [c for c in _lifecycle(tmp_path) if c["event"] == "opencode-server-version"]
    assert len(crumbs) == 1
    assert {k: crumbs[0][k] for k in ("version", "major", "verdict")} == {
        "version": "1.19.0",
        "major": 1,
        "verdict": "ok",
    }
    assert_server_gone(rec)


def test_version_detection_is_cached_per_binary_identity(tmp_path, fake_opencode, monkeypatch):
    """One `--version` per binary identity: a second session on the same file
    reuses the answer, and a binary changed in place (an upgrade mid-run) is
    asked again."""
    launcher, rec = fake_opencode
    calls = _count_version_probes(monkeypatch)
    adapter = make_adapter(tmp_path, binary=str(launcher))
    resolved = opencode_http.shutil.which(str(launcher))
    assert resolved is not None

    assert adapter._protocol_for(resolved)[1] == (1, 18, 2)
    assert adapter._protocol_for(resolved)[1] == (1, 18, 2)
    assert len(calls) == 1

    # An in-place upgrade: same path, new content (size) and mtime.
    stat = os.stat(resolved)
    with open(resolved, "a", encoding="utf-8") as fh:
        fh.write("\n" if sys.platform == "win32" else "\n# upgraded\n")
    os.utime(resolved, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "1.19.0")
    assert adapter._protocol_for(resolved)[1] == (1, 19, 0)
    assert len(calls) == 2


def test_unsupported_major_is_refused_with_clear_message(tmp_path, fake_opencode, monkeypatch):
    """A major the adapter does not speak is refused before any server is
    spawned, with an error naming what was found, what is supported and where to
    read more — never the opaque "not healthy in time" of #847.

    ABLATION: drop the `unsupported-major` guard in `_protocol_for` and the
    session spawns against an unknown API — this reddens."""
    launcher, rec = fake_opencode
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "opencode v3.1.0")
    adapter = make_adapter(tmp_path, binary=str(launcher))

    with pytest.raises(OpencodeServerError) as excinfo:
        adapter.start_session(make_spec(tmp_path, rec, "completed"))

    message = str(excinfo.value)
    assert "opencode 3.1.0" in message
    assert "1.x (>= 1.18.0)" in message and "2.x (>= 2.0.21)" in message
    assert "docs/setup-guide.md#opencode-versions" in message
    assert not (rec / "pid").exists()  # nothing was spawned
    assert adapter._sessions == {}


def test_unparseable_version_is_refused(tmp_path, fake_opencode, monkeypatch):
    """Output with no X.Y.Z is refused, quoting the first line it got."""
    launcher, rec = fake_opencode
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "garbage build")
    adapter = make_adapter(tmp_path, binary=str(launcher))

    with pytest.raises(OpencodeServerError) as excinfo:
        adapter.start_session(make_spec(tmp_path, rec, "completed"))

    message = str(excinfo.value)
    assert "could not read an OpenCode version" in message
    assert "'garbage build'" in message
    assert "docs/setup-guide.md#opencode-versions" in message
    assert not (rec / "pid").exists()


def test_every_supported_major_has_a_codec():
    """`_protocol_for` picks the codec by major; a major `SUPPORTED` admits with
    no codec would pass the verdict and then KeyError at spawn."""
    assert set(opencode_http._PROTOCOLS) == set(SUPPORTED)


def _deadline_after_first_html(monkeypatch, adapter):
    """Make `_await_healthy`'s deadline fall on the fake server's first HTML
    answer instead of on the wall clock.

    The fault reads the LAST probe before the deadline, and an HTML answer never
    reads healthy, so the poll always runs to its deadline. Any fixed deadline
    races the fake server's start-up: 0.5 s and then 3 s both lost to a loaded
    Windows runner. Here the adapter module's clock jumps past every deadline
    once a probe has answered HTML, and the 60 s deadline is only a backstop
    for a server that never starts. One attempt is enough, because a retry
    would only repeat the same verdict."""
    seen = threading.Event()

    class _Clock:
        def __getattr__(self, name):
            return getattr(time, name)

        def monotonic(self):
            return time.monotonic() + (1e6 if seen.is_set() else 0.0)

    for protocol in opencode_http._PROTOCOLS.values():
        real_health = protocol.health

        def health(self, client, _real=real_health):
            probe = _real(self, client)
            if probe.html:
                seen.set()
            return probe

        monkeypatch.setattr(protocol, "health", health)
    monkeypatch.setattr(opencode_http, "time", _Clock())
    monkeypatch.setattr(opencode_http, "SPAWN_ATTEMPTS", 1)
    adapter.health_timeout_s = 60.0


def test_html_health_reports_protocol_mismatch(tmp_path, fake_opencode, monkeypatch):
    """A server whose health route answers the web-UI HTML shell speaks another
    API than `--version` said; the give-up error says that instead of #847's bare
    "did not become healthy in time".

    ABLATION: drop the `if html:` fault in `_await_healthy` and this reddens."""
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    _deadline_after_first_html(monkeypatch, adapter)

    with pytest.raises(OpencodeServerError) as excinfo:
        adapter.start_session(make_spec(tmp_path, rec, "html-health"))

    message = str(excinfo.value)
    assert "answered HTML on the 1.x health endpoint" in message
    assert "different OpenCode API than `--version` reported (1.18.2)" in message
    assert "did not become healthy in time" not in message
    assert_server_gone(rec)


# ------------------------------------------------------------------- E2E tests


def test_e2e_completed(tmp_path, fake_opencode):
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "completed")

    result = adapter.run(spec)

    assert result.status == "completed"
    assert result.result_json == {"ok": True, "workflow": "fake-triage"}
    assert result.session_id and result.session_id.startswith("ses_")
    # transcript = the raw messages dump; usage stashed for read_usage
    assert result.transcript_path and Path(result.transcript_path).is_file()
    usage = adapter.read_usage(result)
    assert usage == TokenUsage(
        input_tokens=100, output_tokens=55, cache_read_tokens=7, cache_creation_tokens=3
    )
    # the prompt went through the profile's template
    assert prompt_texts(rec) == ["Use the bmad-loop-sweep skill now: run it"]
    # authenticated transport end to end
    sessions = read_jsonl(rec / "sessions.jsonl")
    assert sessions and sessions[0]["auth"].startswith("Basic ")
    # teardown: registry empty, server dead, log tee landed
    assert adapter._sessions == {}
    assert_server_gone(rec)
    assert (tmp_path / "run" / "logs" / "t-1.log").exists()
    # the server's own stdout is redirected to its own file, keeping the
    # readable transcript in <task>.log clean of server INFO noise
    server_log = (tmp_path / "run" / "logs" / "t-1.server.out").read_text()
    assert "FAKE_STDOUT_CANARY" in server_log
    assert "FAKE_STDOUT_CANARY" not in (tmp_path / "run" / "logs" / "t-1.log").read_text()
    # the SSE trace is on by default and named .sse.jsonl
    trace = read_jsonl(tmp_path / "run" / "logs" / "t-1.sse.jsonl")
    assert trace and "session.idle" in {r["type"] for r in trace}


def test_e2e_sse_trace_knob_off_never_opens_the_sink(tmp_path, fake_opencode):
    """sse_trace is a tier-1 instance knob, not a policy field: flipping it off
    means the file is never created at all (not created-then-empty), while the
    run itself and the readable transcript are unaffected."""
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    adapter.sse_trace = False
    spec = make_spec(tmp_path, rec, "completed")

    result = adapter.run(spec)

    assert result.status == "completed"
    assert not (tmp_path / "run" / "logs" / "t-1.sse.jsonl").exists()
    assert (tmp_path / "run" / "logs" / "t-1.log").exists()
    assert_server_gone(rec)


def test_e2e_result_less_stop_nudges_then_completes(tmp_path, fake_opencode):
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "nudge-then-complete")

    result = adapter.run(spec)

    assert result.status == "completed"
    texts = prompt_texts(rec)
    assert len(texts) == 2
    assert texts[1] == NUDGE_TEXT  # the wake-up carried the result-contract nudge
    assert_server_gone(rec)


def test_e2e_effort_rides_every_prompt_body_as_variant(tmp_path, fake_opencode):
    """#643: `SessionSpec.effort` is sent as the per-call `variant` on EVERY
    prompt_async body — the initial prompt AND the wake-up nudge. A nudge that
    dropped back to the provider default would be silent mid-session drift, so
    the value is stashed once on the server session and emitted by the single
    `_prompt` primitive both paths share."""
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "nudge-then-complete", effort="max")

    result = adapter.run(spec)

    assert result.status == "completed"
    bodies = read_jsonl(rec / "prompts.jsonl")
    assert len(bodies) == 2  # initial prompt + one nudge
    assert bodies[1]["parts"][0]["text"] == NUDGE_TEXT
    assert [b["variant"] for b in bodies] == ["max", "max"]
    assert_server_gone(rec)


def test_e2e_effort_unset_omits_variant_from_every_prompt_body(tmp_path, fake_opencode):
    """The inverse: with no effort the key is OMITTED, not sent empty, so the body
    of an effort-less session is byte-identical to the pre-#643 shape
    (`{"parts": [...]}` and nothing else) on the initial prompt and the nudge.

    ABLATION: drop the `if sess.variant` guard in `_prompt` (always send the key)
    and this reddens."""
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "nudge-then-complete")
    assert spec.effort == ""

    result = adapter.run(spec)

    assert result.status == "completed"
    bodies = read_jsonl(rec / "prompts.jsonl")
    assert len(bodies) == 2
    for body in bodies:
        assert "variant" not in body
        assert set(body) == {"parts"}
    assert_server_gone(rec)


def test_e2e_stall_after_nudge_budget(tmp_path, fake_opencode):
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "stall")

    result = adapter.run(spec)

    # default budget: 1 stop-nudge; the second result-less idle is a stall
    assert result.status == "stalled"
    assert result.result_json is None
    assert len(prompt_texts(rec)) == 2
    breadcrumbs = read_jsonl(tmp_path / "run" / "tasks" / "t-1" / "resultless-stops.jsonl")
    assert breadcrumbs and all(b["verdict"] == "no-result-json" for b in breadcrumbs)
    assert_server_gone(rec)


def test_e2e_monotonic_stall_cap(tmp_path, fake_opencode):
    """#149 on the HTTP transport: every result-less idle refills the per-silence
    wake budget, so only the monotonic spec.stall_nudges_cap bounds a session
    that keeps ending its turn without a result."""
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher), stop_without_result_nudges=0)
    adapter._stall_grace_s = 0.3
    adapter._stall_nudges = 99  # per-silence budget effectively unbounded
    spec = make_spec(tmp_path, rec, "stall", stall_nudges_cap=2, timeout_s=60.0)

    result = adapter.run(spec)

    assert result.status == "stalled"
    assert result.result_json is None
    texts = prompt_texts(rec)
    # initial prompt + exactly cap stall-nudges, then the stall verdict
    assert len(texts) == 3
    assert texts[1] == STALL_NUDGE_TEXT and texts[2] == STALL_NUDGE_TEXT
    assert_server_gone(rec)


def test_e2e_timeout_aborts(tmp_path, fake_opencode):
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "busy-forever", timeout_s=1.5)

    result = adapter.run(spec)

    assert result.status == "timeout"
    assert result.result_json is None
    aborts = read_jsonl(rec / "aborts.jsonl")
    assert aborts and "/abort" in aborts[0]["path"]
    assert_server_gone(rec)


def test_e2e_timeout_with_tracked_zero_usage_is_env_fault(tmp_path, fake_opencode):
    """DW-364 through the real adapter: the timeout exit captures a finished
    zero-token step, stashes it by session id, and the base post-mortem reads
    it back as a tracked zero."""
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "busy-zero-errored", timeout_s=1.5)

    result = adapter.run(spec)

    assert result.status == "timeout"
    assert adapter.read_usage(result) == TokenUsage()
    assert result.env_fault is True
    assert result.env_fault_evidence == ZERO_TOKEN_TIMEOUT_EVIDENCE


def test_e2e_timeout_on_aborted_zero_step_is_not_env_fault(tmp_path, fake_opencode):
    """The step the timeout's own abort cancelled is not a measured zero."""
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "busy-zero-aborted", timeout_s=1.5)

    result = adapter.run(spec)

    assert result.status == "timeout"
    assert adapter.read_usage(result) is None
    assert result.env_fault is False


# ------------------------------ mid-session token-budget guard (#158)
#
# Mirrors the generic-adapter guard on the HTTP transport: cumulative usage is
# sampled from GET /session/:id/message on the heartbeat cadence (the first
# tick always samples), and an enforce-mode trip nudges, arms the grace, then
# aborts the session and returns over_budget — the timeout path's exit shape.


def _budget_policy() -> Policy:
    return Policy(limits=LimitsPolicy(), notify=NotifyPolicy(desktop=False, file=True))


def test_e2e_budget_enforce_trips_nudges_and_aborts_over_budget(tmp_path, fake_opencode):
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher), policy=_budget_policy())
    spec = make_spec(
        tmp_path,
        rec,
        "busy-big-usage",
        timeout_s=30.0,
        token_budget=1_000_000,
        token_budget_mode="enforce",
        token_budget_grace_s=0.3,
    )

    result = adapter.run(spec)

    assert result.status == "over_budget"
    assert result.result_json is None
    # fake reports input 4M + output 1M, no cache: weighted = 5M
    assert result.budget_weighted == 5_000_000
    texts = prompt_texts(rec)
    assert len(texts) == 2 and texts[1] == BUDGET_NUDGE_TEXT
    aborts = read_jsonl(rec / "aborts.jsonl")
    assert aborts and "/abort" in aborts[0]["path"]
    # trip actions fired exactly once: one ATTENTION line, one breadcrumb
    attention = (tmp_path / "run" / "ATTENTION").read_text(encoding="utf-8")
    assert len(attention.splitlines()) == 1
    lifecycle = read_jsonl(tmp_path / "run" / "tasks" / "t-1" / "session-lifecycle.jsonl")
    tripped = [ln for ln in lifecycle if ln["event"] == "budget-tripped"]
    assert len(tripped) == 1
    assert tripped[0]["weighted"] == 5_000_000 and tripped[0]["mode"] == "enforce"
    # the verdict leaves a breadcrumb, like timeout-fired (#157 forensics)
    fired = [ln for ln in lifecycle if ln["event"] == "over-budget-fired"]
    assert len(fired) == 1
    assert fired[0]["weighted"] == 5_000_000 and fired[0]["zero_grace"] is False
    # usage was captured over HTTP before teardown
    assert result.transcript_path and Path(result.transcript_path).is_file()
    usage = adapter.read_usage(result)
    assert usage == TokenUsage(input_tokens=4_000_000, output_tokens=1_000_000)
    assert_server_gone(rec)


def test_e2e_budget_zero_grace_terminates_at_trip_without_nudge(tmp_path, fake_opencode):
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher), policy=_budget_policy())
    spec = make_spec(
        tmp_path,
        rec,
        "busy-big-usage",
        timeout_s=30.0,
        token_budget=1_000_000,
        token_budget_mode="enforce",
        token_budget_grace_s=0.0,
    )

    result = adapter.run(spec)

    assert result.status == "over_budget"
    assert result.budget_weighted == 5_000_000
    assert prompt_texts(rec) == ["Use the bmad-loop-sweep skill now: run it"]  # no nudge
    assert_server_gone(rec)


def test_e2e_budget_inert_under_cap(tmp_path, fake_opencode, monkeypatch):
    """A session whose weighted usage stays under its cap never trips: no
    ATTENTION, no breadcrumb, no budget_weighted on the completed result.
    The shrunk heartbeat guarantees samples actually observe the 5M weighted
    spend (the `completed` scenario would finish before ever reporting usage,
    leaving the comparison untested)."""
    monkeypatch.setattr(opencode_http, "HEARTBEAT_INTERVAL_S", 0.05)
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher), policy=_budget_policy())
    spec = make_spec(
        tmp_path,
        rec,
        "big-usage-then-complete",
        timeout_s=30.0,
        token_budget=10**9,
        token_budget_mode="enforce",
        token_budget_grace_s=240.0,
    )

    result = adapter.run(spec)

    assert result.status == "completed"
    assert result.budget_weighted is None
    assert not (tmp_path / "run" / "ATTENTION").exists()
    lifecycle_path = tmp_path / "run" / "tasks" / "t-1" / "session-lifecycle.jsonl"
    if lifecycle_path.exists():
        lifecycle = read_jsonl(lifecycle_path)
        assert not [ln for ln in lifecycle if ln["event"] == "budget-tripped"]
    assert_server_gone(rec)


def test_e2e_budget_warn_trips_once_and_completes(tmp_path, fake_opencode, monkeypatch):
    """Warn mode across MULTIPLE heartbeat samples (interval shrunk to 0.05s
    while the fake stays busy ~0.5s): exactly one ATTENTION line and one
    budget-tripped breadcrumb (the trip latch), NO nudge, NO abort while the
    session ran — it completes naturally with budget_weighted on the result."""
    monkeypatch.setattr(opencode_http, "HEARTBEAT_INTERVAL_S", 0.05)
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher), policy=_budget_policy())
    spec = make_spec(
        tmp_path,
        rec,
        "big-usage-then-complete",
        timeout_s=30.0,
        token_budget=1_000_000,
        token_budget_mode="warn",
        token_budget_grace_s=240.0,
    )

    handle = adapter.start_session(spec)
    try:
        result = adapter.wait_for_completion(handle, spec)
        # no abort while the session ran (kill() below aborts at teardown)
        assert not (rec / "aborts.jsonl").exists()
    finally:
        adapter.kill(handle)

    assert result.status == "completed"
    assert result.result_json == {"ok": True, "workflow": "fake-triage"}
    assert result.budget_weighted == 5_000_000
    assert prompt_texts(rec) == ["Use the bmad-loop-sweep skill now: run it"]  # no nudge
    attention = (tmp_path / "run" / "ATTENTION").read_text(encoding="utf-8")
    assert len(attention.splitlines()) == 1
    lifecycle = read_jsonl(tmp_path / "run" / "tasks" / "t-1" / "session-lifecycle.jsonl")
    tripped = [ln for ln in lifecycle if ln["event"] == "budget-tripped"]
    assert len(tripped) == 1
    assert tripped[0]["mode"] == "warn"
    assert [ln for ln in lifecycle if ln["event"] == "over-budget-fired"] == []
    assert_server_gone(rec)


# Clock-driven budget unit tests: the _timeout_driven_session machinery plus a
# fake control client whose /message answer reports runaway usage (weighted 5M).


class _BigUsageClient:
    def __init__(self):
        self.posts: list[str] = []

    def get(self, path):
        class _Resp:
            status_code = 200

            @staticmethod
            def json():
                return [
                    {
                        "info": {
                            "role": "assistant",
                            "tokens": {"input": 4_000_000, "output": 1_000_000},
                        }
                    }
                ]

        return _Resp()

    def post(self, path):
        self.posts.append(path)

        class _Resp:
            status_code = 200

        return _Resp()

    def close(self):
        pass


def _budget_unit_spec(tmp_path, grace_s: float, timeout_s: float = 30_000.0) -> SessionSpec:
    return SessionSpec(
        task_id="t-1",
        role="dev",
        prompt="p",
        cwd=tmp_path,
        timeout_s=timeout_s,
        token_budget=1_000_000,
        token_budget_mode="enforce",
        token_budget_grace_s=grace_s,
    )


def test_budget_grace_fires_on_wall_clock_when_monotonic_frozen(tmp_path, monkeypatch):
    """The #157 suspend signature on the budget grace: time.monotonic() stands
    still through a host suspend, so the monotonic grace alone would stretch
    the wrap-up window by the nap's length. The wall co-bound fires anyway."""
    adapter = make_adapter(tmp_path, policy=_budget_policy())
    clock = _install_clock(monkeypatch)
    (adapter.tasks_dir / "t-1").mkdir(parents=True)

    def advance():
        clock["wall"] += 11.0  # suspended host: wall counts on, monotonic frozen

    sess = _timeout_driven_session(adapter, advance)
    sess.client = _BigUsageClient()
    adapter.send_text = lambda handle, text: None  # nudge delivery not under test

    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"), _budget_unit_spec(tmp_path, grace_s=50.0)
    )

    assert result.status == "over_budget"
    assert result.budget_weighted == 5_000_000
    fired = [ln for ln in _lifecycle_lines(adapter) if ln["event"] == "over-budget-fired"]
    assert len(fired) == 1 and fired[0]["zero_grace"] is False


def test_budget_nudge_send_failure_still_arms_grace(tmp_path, monkeypatch):
    """A dead/hung server can reject the wrap-up nudge (the HTTP send raises);
    the trip must survive it and the grace still arm — the session is then
    scored via the normal paths (here: grace expiry → over_budget). The
    undelivered nudge is crumbed `nudge-send-failed` (`budget`, DW-503)."""
    adapter = make_adapter(tmp_path, policy=_budget_policy())
    clock = _install_clock(monkeypatch)
    (adapter.tasks_dir / "t-1").mkdir(parents=True)

    def advance():
        clock["mono"] += 11.0

    sess = _timeout_driven_session(adapter, advance)
    sess.client = _BigUsageClient()

    def boom(handle, text):
        raise OpencodeNudgeSendError("http send failed")

    adapter.send_text = boom

    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"), _budget_unit_spec(tmp_path, grace_s=50.0)
    )

    assert result.status == "over_budget"
    assert result.budget_weighted == 5_000_000
    (failed,) = [ln for ln in _lifecycle_lines(adapter) if ln["event"] == "nudge-send-failed"]
    assert failed["nudge"] == "budget"
    assert failed["error"] == "OpencodeNudgeSendError: http send failed"


def test_budget_zero_grace_dead_server_takes_crash_path(tmp_path, monkeypatch):
    """A trip coinciding with server death must not discard a landed artifact
    just because grace is 0: the zero-grace exit checks the process first and
    routes a dead server through the crash path, which honors the artifact."""
    adapter = make_adapter(tmp_path, policy=_budget_policy())
    _install_clock(monkeypatch)
    (adapter.tasks_dir / "t-1").mkdir(parents=True)
    (adapter.tasks_dir / "t-1" / "result.json").write_text('{"ok": true}')

    sess = _timeout_driven_session(adapter, lambda: None)
    sess.client = _BigUsageClient()

    class _DeadProc:
        def poll(self):
            return 1

    sess.process = _DeadProc()

    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"), _budget_unit_spec(tmp_path, grace_s=0.0)
    )

    assert result.status == "completed"  # crash path honored the artifact
    assert result.result_json == {"ok": True}
    assert result.budget_weighted == 5_000_000


def test_budget_notify_failure_does_not_break_trip(tmp_path, monkeypatch):
    """observe-degrade: an ATTENTION append failure (disk full, perms) degrades
    to a missing notification; the trip and the over_budget verdict proceed."""
    from bmad_loop import gates as gates_mod

    adapter = make_adapter(tmp_path, policy=_budget_policy())
    _install_clock(monkeypatch)
    (adapter.tasks_dir / "t-1").mkdir(parents=True)

    def boom(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(gates_mod, "notify", boom)
    sess = _timeout_driven_session(adapter, lambda: None)
    sess.client = _BigUsageClient()

    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"), _budget_unit_spec(tmp_path, grace_s=0.0)
    )

    assert result.status == "over_budget"
    assert result.budget_weighted == 5_000_000


# ---------------- timeout instrumentation + wall-clock co-bound (#157)
#
# Mirrors the generic-adapter coverage on the HTTP transport: the fire moment
# stamps the result and one timeout-fired line in session-lifecycle.jsonl, and
# a wall-clock co-bound fires through a frozen time.monotonic() (the macOS-sleep
# signature) but may never EXTEND the deadline. There is no watcher here — a
# tick is one sess.events.get(), so a fake queue advances the steerable clock
# each tick, exactly as _ScriptedWatcher.on_call does for the generic adapter.


def _install_clock(monkeypatch, mono=1000.0, wall=5000.0):
    clock = {"mono": mono, "wall": wall}

    class _Clock:
        monotonic = staticmethod(lambda: clock["mono"])
        time = staticmethod(lambda: clock["wall"])
        sleep = staticmethod(lambda *_: None)
        time_ns = staticmethod(lambda: 0)

    monkeypatch.setattr(opencode_http, "time", _Clock)
    return clock


def _timeout_driven_session(adapter, advance, task_id="t-1"):
    """Register a live session whose event queue never yields a frame but runs
    ``advance`` each tick, so only a clock crossing its deadline can end the
    wait. client=None makes _abort/_capture_usage no-ops."""

    class _AliveProc:
        def poll(self):
            return None

    class _TickingQueue:
        def get(self, timeout=None):
            advance()
            raise queue.Empty

        def empty(self):
            return True

    sess = _ServerSession(process=_AliveProc(), port=0, base_url="", password="", log_fh=None)
    sess.session_id = "ses_1"
    sess.client = None
    sess.events = _TickingQueue()
    adapter._sessions[task_id] = sess
    # There is no real server behind the fake process, so the atexit sweep must
    # not try to signal its (absent) pid or close its (None) log handle.
    adapter._teardown = lambda _sess: None
    return sess


def _lifecycle_lines(adapter, task_id="t-1"):
    path = adapter.tasks_dir / task_id / "session-lifecycle.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _timeout_spec(tmp_path, timeout_s=30.0) -> SessionSpec:
    return SessionSpec(task_id="t-1", role="dev", prompt="p", cwd=tmp_path, timeout_s=timeout_s)


def test_timeout_monotonic_expiry_is_instrumented(tmp_path, monkeypatch):
    """A plain monotonic expiry records WHEN and BY WHICH CLOCK the deadline was
    declared elapsed — result stamps, one timeout-fired lifecycle line, and a
    heartbeat.json topped up while the loop still ran."""
    adapter = make_adapter(tmp_path)
    clock = _install_clock(monkeypatch)
    (adapter.tasks_dir / "t-1").mkdir(parents=True)  # start_session makes it in production

    def advance():
        clock["mono"] += 11.0  # wall frozen: only the monotonic clock expires

    _timeout_driven_session(adapter, advance)
    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"), _timeout_spec(tmp_path)
    )

    assert result.status == "timeout"
    assert result.timeout_expired_clock == "monotonic"
    assert result.timeout_fired_at == 5000.0  # the fake wall clock at fire time
    (fired,) = [ln for ln in _lifecycle_lines(adapter) if ln["event"] == "timeout-fired"]
    assert fired["expired_clock"] == "monotonic"
    assert fired["timeout_s"] == 30.0
    assert fired["mono_remaining_s"] <= 0
    hb = json.loads((adapter.tasks_dir / "t-1" / "heartbeat.json").read_text(encoding="utf-8"))
    assert hb["remaining_s"] == 30.0 and hb["stall_armed"] is False


def test_timeout_fires_on_wall_clock_when_monotonic_frozen(tmp_path, monkeypatch):
    """The #157 suspend signature on the HTTP transport: time.monotonic() stands
    still through a host suspend, so the monotonic deadline alone would stretch
    the session by the nap's length. The wall-clock co-bound fires anyway, and
    the wall-only expiry (monotonic time still to spare) is stamped as the
    evidence."""
    adapter = make_adapter(tmp_path)
    clock = _install_clock(monkeypatch)

    def advance():
        clock["wall"] += 11.0  # suspended host: wall counts on, monotonic frozen

    _timeout_driven_session(adapter, advance)
    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"), _timeout_spec(tmp_path)
    )

    assert result.status == "timeout"
    assert result.timeout_expired_clock == "wall"
    (fired,) = [ln for ln in _lifecycle_lines(adapter) if ln["event"] == "timeout-fired"]
    assert fired["expired_clock"] == "wall"
    assert fired["mono_remaining_s"] == 30.0  # the frozen clock never advanced


def test_timeout_wall_clock_step_back_cannot_extend_deadline(tmp_path, monkeypatch):
    """The co-bound may only EXPIRE the deadline, never stretch it: a wall clock
    stepped backward (an NTP correction) leaves the monotonic expiry on its
    original schedule."""
    adapter = make_adapter(tmp_path)
    clock = _install_clock(monkeypatch)
    ticks = {"n": 0}

    def advance():
        ticks["n"] += 1
        clock["mono"] += 11.0
        clock["wall"] -= 3600.0  # NTP step-back: must change nothing

    _timeout_driven_session(adapter, advance)
    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"), _timeout_spec(tmp_path)
    )

    assert result.status == "timeout"
    assert result.timeout_expired_clock == "monotonic"
    assert ticks["n"] == 3  # same tick count as an untouched wall clock


# ---------------------------- in-session hard-stop poll (#319)
#
# Contract parity: tests/test_generic_tmux.py carries the identically named pair
# over the tmux transport. `bmad-loop stop` lodges a mode-aware stop-request.json
# before it signals; the wait loop reads it twice per iteration and returns the
# non-completion `aborted` verdict, cancelling the in-flight HTTP turn exactly as
# the timeout arm does. The adapter never unlinks the file — the engine consumes
# it, and must still see it to attribute the stop.


class _AbortRecordingClient:
    """Minimal opencode HTTP client stand-in: records every POST path so a test
    can prove the abort really went out, and answers the usage GET
    `_capture_usage` makes on the way out."""

    def __init__(self):
        self.posts: list[str] = []

    def get(self, path):
        class _Resp:
            status_code = 200

            @staticmethod
            def json():
                return [{"info": {"role": "assistant", "tokens": {"input": 10, "output": 5}}}]

        return _Resp()

    def post(self, path):
        self.posts.append(path)

        class _Resp:
            status_code = 200

        return _Resp()

    def close(self):
        pass


def _lodge_stop_request(adapter, mode: str) -> Path:
    """Lodge a stop request of ``mode`` on this run's control-file channel, as
    ``bmad-loop stop`` does."""
    adapter.run_dir.mkdir(parents=True, exist_ok=True)
    path = adapter.run_dir / runs.STOP_REQUEST_FILE
    path.write_text(
        json.dumps({"requested_at": "2026-08-22T00:00:00", "mode": mode}), encoding="utf-8"
    )
    return path


def test_wait_aborts_on_hard_stop_request(tmp_path, monkeypatch):
    """A hard stop pending on the channel ends the wait on its very next
    iteration with the non-completion `aborted` verdict, and takes the timeout
    arm's exit shape: `_abort` cancels the in-flight turn, then `_capture_usage`
    reads usage back before teardown. Without the abort the HTTP turn would keep
    running server-side until the session is torn down.

    The verdict fires before the loop ever polls its event queue, so the
    steerable clock never advances: the pass is deterministic, not a race.

    Ablation: delete the `_hard_stop_requested()` arm from `wait_for_completion`
    and the clock runs the session to its scripted `timeout` verdict instead —
    proven red once, then restored.
    """
    adapter = make_adapter(tmp_path)
    clock = _install_clock(monkeypatch)
    (adapter.tasks_dir / "t-1").mkdir(parents=True)
    request = _lodge_stop_request(adapter, "hard")

    ticks = {"n": 0}

    def advance():
        ticks["n"] += 1
        clock["mono"] += 11.0  # only reached if the abort arm is gone

    sess = _timeout_driven_session(adapter, advance)
    sess.client = _AbortRecordingClient()

    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"), _timeout_spec(tmp_path)
    )

    assert result.status == "aborted"
    assert result.result_json is None  # an abort is never a completion path
    assert ticks["n"] == 0  # aborted before the first event-queue poll
    assert sess.client.posts == ["/session/ses_1/abort"]
    assert result.transcript_path == str(adapter.tasks_dir / "t-1" / "messages.json")
    fired = [ln for ln in _lifecycle_lines(adapter) if ln["event"] == "stop-abort-fired"]
    assert len(fired) == 1
    # The engine consumes the request when it raises; an adapter that unlinked it
    # would leave the engine unable to attribute the stop.
    assert request.is_file()


def test_wait_polls_the_hard_stop_channel_after_the_event_queue_too(tmp_path, monkeypatch):
    """The arm at the top of the loop is not enough by itself. Below the event-queue
    wait sit the dispatch legs — `_probe_completion`'s two GETs (not throttled: once
    a turn goes quiet past SILENCE_THRESHOLD_S they run every tick), a
    `_session_status` GET, or `_result_json(wait=True)`'s grace wait — each bounded
    only by the client's own timeouts. One iteration can outlast `stop_run`'s 10s
    grace window, and on native Windows that is the force-kill this issue exists to
    avoid. A second poll straight after the queue wait leaves at most one leg between
    two checks.

    The request is lodged *inside* the queue poll, so it is absent at the top-of-loop
    check and present immediately after — the interval the second poll covers.

    This does not make the interval unconditionally short, and the prose no longer
    claims it does: an in-flight socket read cannot be interrupted from this thread.

    Ablation: delete the second `_hard_stop_requested()` arm (below the queue wait)
    -> `_probe_completion` is called, because the loop enters the silent-turn
    dispatch leg and only notices the request on its next iteration. The verdict
    stays `aborted` either way, which is why the probe spy carries the proof and the
    status does not."""
    adapter = make_adapter(tmp_path)
    clock = _install_clock(monkeypatch)
    (adapter.tasks_dir / "t-1").mkdir(parents=True)
    adapter.silence_threshold_s = 0.0  # the quiet-turn leg fires on every tick

    probes: list[int] = []
    monkeypatch.setattr(
        type(adapter), "_probe_completion", lambda self, sess: (probes.append(1), False)[1]
    )

    lodged: list[str] = []

    def advance():
        if not lodged:  # absent at the top-of-loop check, present right after
            lodged.append("hard")
            _lodge_stop_request(adapter, "hard")
        clock["mono"] += 11.0  # makes the turn read as silent below the wait

    sess = _timeout_driven_session(adapter, advance)
    sess.client = _AbortRecordingClient()

    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"), _timeout_spec(tmp_path)
    )

    assert lodged == ["hard"]  # the interleave really happened
    assert result.status == "aborted"
    assert sess.client.posts == ["/session/ses_1/abort"]  # took the abort exit shape
    assert probes == []  # never entered the dispatch leg below the wait


def test_gap_keeps_probing_through_heartbeats_until_completion(tmp_path, monkeypatch):
    """A gap's lone probe can read busy before the turn settles, and the
    reconnected stream never replays a turn end it missed; heartbeats then keep
    the silence fallback disarmed for good. So the gap re-probes every tick
    until a substantive frame arrives and probes once after it. That frame may
    be child or session-less traffic and that probe may read busy, so the gap
    then re-probes every `silence_threshold_s` until completion.

    Ablation: drop `gap_activity` from the probe condition -> the fast ticks
    2-4 vanish; drop `gap_due` -> the slow re-probes (10, 16) vanish and the
    finished turn waits out its timeout.
    """
    adapter = make_adapter(tmp_path)
    clock = _install_clock(monkeypatch)
    (adapter.tasks_dir / "t-1").mkdir(parents=True)
    adapter.silence_threshold_s = 30.0  # heartbeats below keep the stream fresh

    ticks: list[int] = []
    probes: list[int] = []
    monkeypatch.setattr(
        type(adapter), "_probe_completion", lambda self, sess: (probes.append(len(ticks)), False)[1]
    )

    def advance():
        clock["mono"] += 5.0
        sess.last_frame_monotonic = clock["mono"]  # a `: heartbeat` every tick
        if len(ticks) == 4:
            sess.activity += 1  # the reconnected stream carries a real frame

    sess = _timeout_driven_session(adapter, advance)
    get_empty = sess.events.get

    def get(timeout=None):
        ticks.append(1)
        if len(ticks) == 1:
            advance()
            return "gap"
        return get_empty(timeout)

    sess.events.get = get

    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"),
        _timeout_spec(tmp_path, timeout_s=90.0),
    )

    assert result.status == "timeout"
    # gap tick, two heartbeat-only ticks, the tick that saw the frame, then one
    # re-probe per silence_threshold_s (30 s = 6 ticks)
    assert probes == [1, 2, 3, 4, 10, 16]


def test_gap_slow_reprobe_finds_the_missed_turn_end(tmp_path, monkeypatch):
    """The slow re-probe after a gap is what ends the turn: the probe that
    follows the post-gap frame reads busy, a later one reads settled, and the
    session completes instead of timing out."""
    adapter = make_adapter(tmp_path)
    clock = _install_clock(monkeypatch)
    (adapter.tasks_dir / "t-1").mkdir(parents=True)
    adapter.silence_threshold_s = 30.0

    ticks: list[int] = []
    probes: list[int] = []

    def probe(self, sess):
        probes.append(len(ticks))
        return len(ticks) >= 8  # settled only by the first slow re-probe

    monkeypatch.setattr(type(adapter), "_probe_completion", probe)
    monkeypatch.setattr(
        type(adapter), "_result_json", lambda self, handle, spec, wait=False: {"status": "done"}
    )

    def advance():
        clock["mono"] += 5.0
        sess.last_frame_monotonic = clock["mono"]
        if len(ticks) == 2:
            sess.activity += 1  # e.g. a child session's frame after reconnect

    sess = _timeout_driven_session(adapter, advance)
    get_empty = sess.events.get

    def get(timeout=None):
        ticks.append(1)
        if len(ticks) == 1:
            advance()
            return "gap"
        return get_empty(timeout)

    sess.events.get = get

    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"),
        _timeout_spec(tmp_path, timeout_s=90.0),
    )

    assert result.status == "completed"
    assert probes == [1, 2, 8]


def test_wait_ignores_graceful_stop_request(tmp_path, monkeypatch):
    """Graceful means *finish the in-flight item*, so a graceful request pending
    on the same channel must not touch a running session — only `hard` aborts.
    Every pre-#319 (modeless) body reads graceful, so this pins the back-compat
    case for the HTTP transport too.

    Ablation: widen the adapter's check to any pending request (drop the
    ``== "hard"`` comparison in `_hard_stop_requested`) and this test reddens
    with an `aborted` verdict.
    """
    adapter = make_adapter(tmp_path)
    clock = _install_clock(monkeypatch)
    (adapter.tasks_dir / "t-1").mkdir(parents=True)
    _lodge_stop_request(adapter, "graceful")

    def advance():
        clock["mono"] += 11.0

    sess = _timeout_driven_session(adapter, advance)
    sess.client = _AbortRecordingClient()

    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"), _timeout_spec(tmp_path)
    )

    # the loop ran on to its scripted verdict rather than aborting
    assert result.status == "timeout"
    events = [ln["event"] for ln in _lifecycle_lines(adapter)]
    assert "stop-abort-fired" not in events
    assert events.count("timeout-fired") == 1


# -------------------------- launch-stall transport parity (#411/#470)
#
# Two-way contract-parity link: tests/test_generic_tmux.py carries identically
# named T1/T2 tests under its matching launch-stall header. Changes to the
# shared completion-loop behavior must update both transports or record the
# deliberate divergence; T3 pins OpenCode's HTTP busy/retry safety branch.


def test_dev_stall_arms_at_launch_without_stop(tmp_path, monkeypatch):
    """A silent dev/review turn is bounded even if no idle event ever arrives.

    INVERSE ablation: restore launch initialization of ``stall_deadline`` and
    ``last_activity`` to ``None`` and this test times out with zero stall nudges.
    """
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 2
    adapter.silence_threshold_s = float("inf")
    clock = _install_clock(monkeypatch)
    (adapter.tasks_dir / "t-1").mkdir(parents=True)

    def advance():
        clock["mono"] += 11.0

    sess = _timeout_driven_session(adapter, advance)
    assert sess.activity == 0
    monkeypatch.setattr(adapter, "_session_status", lambda _sess: False)
    sent: list[str] = []
    monkeypatch.setattr(adapter, "send_text", lambda _handle, text: sent.append(text))
    heartbeats: list[dict] = []
    monkeypatch.setattr(
        adapter, "_write_heartbeat", lambda _task_id, payload: heartbeats.append(payload)
    )

    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"),
        _timeout_spec(tmp_path, timeout_s=100.0),
    )

    assert (result.status, sent) == ("stalled", [STALL_NUDGE_TEXT] * 2)
    assert heartbeats[0]["stall_armed"] is True


def test_dev_stall_nudge_send_failure_is_crumbed_and_loop_continues(tmp_path, monkeypatch):
    """DW-503: an undelivered stall nudge raises out of `send_text`; the stall
    site crumbs `nudge-send-failed` (`stall`) per failed attempt and the loop
    reaches the same `stalled` verdict as a delivered pair would. Ablation: drop
    the site's guard and the typed fault escapes `wait_for_completion`."""
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 2
    adapter.silence_threshold_s = float("inf")
    clock = _install_clock(monkeypatch)
    (adapter.tasks_dir / "t-1").mkdir(parents=True)

    def advance():
        clock["mono"] += 11.0

    _timeout_driven_session(adapter, advance)
    monkeypatch.setattr(adapter, "_session_status", lambda _sess: False)

    def boom(_handle, text):
        raise OpencodeNudgeSendError("prompt_async failed: 500")

    monkeypatch.setattr(adapter, "send_text", boom)

    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"),
        _timeout_spec(tmp_path, timeout_s=100.0),
    )

    assert result.status == "stalled"
    failed = [ln for ln in _lifecycle_lines(adapter) if ln["event"] == "nudge-send-failed"]
    assert [ln["nudge"] for ln in failed] == ["stall", "stall"]


def test_dev_activity_rearms_launch_stall_grace(tmp_path, monkeypatch):
    """Two productive launch ticks re-arm grace; one full silent grace stalls.

    ``test_sse_dispatch_filters_child_sessions`` proves that the manually
    incremented counter is shared parent/child SSE activity, not an invented
    test seam. Ablation target: delete the activity-change re-arm branch and
    this test stalls at the first productive grace crossing instead of tick 3.
    """
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 0
    adapter.silence_threshold_s = float("inf")
    clock = _install_clock(monkeypatch)
    (adapter.tasks_dir / "t-1").mkdir(parents=True)
    ticks = {"n": 0}
    sess: _ServerSession

    def advance_and_stream():
        ticks["n"] += 1
        clock["mono"] += 11.0
        if ticks["n"] <= 2:
            sess.activity += 1

    sess = _timeout_driven_session(adapter, advance_and_stream)
    monkeypatch.setattr(adapter, "_session_status", lambda _sess: False)
    sent: list[str] = []
    monkeypatch.setattr(adapter, "send_text", lambda _handle, text: sent.append(text))

    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"),
        _timeout_spec(tmp_path, timeout_s=100.0),
    )

    assert result.status == "stalled"
    assert (ticks["n"], sess.activity, sent) == (3, 2, [])


def test_dev_busy_status_rearms_launch_stall_grace_without_nudging(tmp_path, monkeypatch):
    """OpenCode busy/retry proof protects work after the nudge budget is spent.

    Ablation target: move the busy-status guard back under the positive nudge-
    budget branch and this test stalls instead of reaching the timeout.
    """
    adapter, _ = make_dev_adapter(tmp_path)
    adapter._stall_grace_s = 10.0
    adapter._stall_nudges = 0
    adapter.silence_threshold_s = float("inf")
    clock = _install_clock(monkeypatch)
    (adapter.tasks_dir / "t-1").mkdir(parents=True)
    ticks = {"n": 0}

    def advance():
        ticks["n"] += 1
        clock["mono"] += 11.0

    sess = _timeout_driven_session(adapter, advance)
    statuses = iter(("busy", "retry", "busy", "retry"))
    observed: list[str] = []

    class _StatusClient:
        def get(self, path):
            if path == "/session/status":
                status = next(statuses)
                observed.append(status)
                payload = {sess.session_id: {"type": status}}
            else:
                payload = []

            class _Resp:
                status_code = 200

                @staticmethod
                def json():
                    return payload

            return _Resp()

        def post(self, path):
            class _Resp:
                status_code = 200

            return _Resp()

        def close(self):
            pass

    sess.client = _StatusClient()
    sent: list[str] = []
    monkeypatch.setattr(adapter, "send_text", lambda _handle, text: sent.append(text))

    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_1"),
        _timeout_spec(tmp_path, timeout_s=35.0),
    )

    assert result.status == "timeout"
    assert (observed, sent, ticks["n"]) == (["busy", "retry", "busy", "retry"], [], 4)


def test_e2e_server_death_with_artifact_completes(tmp_path, fake_opencode):
    """Server death ≙ window death: the crash path vouches for a landed
    result.json (accept_result=True), so finished-then-died reads completed."""
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "die-after-result")

    result = adapter.run(spec)

    assert result.status == "completed"
    assert result.result_json == {"ok": True, "workflow": "fake-triage"}
    assert_server_gone(rec)


def test_e2e_server_death_without_artifact_crashes(tmp_path, fake_opencode):
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "die-no-result")

    result = adapter.run(spec)

    assert result.status == "crashed"
    assert result.result_json is None
    assert_server_gone(rec)


def test_e2e_sse_loss_degrades_to_poll_fallback(tmp_path, fake_opencode):
    """The stream closes after every connect, so session.idle is never
    deliverable; completion must arrive via GET /session/status + the
    message-level proof-of-work — in epoch-ms units (the regression test for
    the ns-vs-ms floor bug, which silently disables this whole path)."""
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "sse-black-hole")

    result = adapter.run(spec)

    assert result.status == "completed"
    assert result.result_json == {"ok": True, "workflow": "fake-triage"}
    assert_server_gone(rec)


# ----------------------------------------------- OpenCode 2.x (V2) lifecycle


@pytest.fixture
def v2_fake(fake_opencode, monkeypatch):
    """The fake in its V2 mode: `--version` and the server read the same env."""
    monkeypatch.setenv("FAKE_OPENCODE_VERSION", "opencode v2.0.27")
    return fake_opencode


def _v2_sess(session_id: str = "ses_parent") -> _ServerSession:
    sess = _ServerSession(
        process=None, port=0, base_url="", password="", log_fh=None, protocol=V2Protocol()
    )
    sess.session_id = session_id
    return sess


def _v2_frame(etype: str, **data) -> dict:
    return {"id": "evt_1", "created": PINNED_EPOCH_MS, "type": etype, "data": data}


def _sse_data(frame: dict) -> str:
    return "data: " + json.dumps(frame)


@pytest.mark.skipif(sys.platform == "win32", reason="`*` is not legal in a Windows name")
def test_v2_spawn_crumbs_refused_wildcard_skill_ids(tmp_path, v2_fake):
    """A project skill the V2 rules cannot re-allow (its id is a wildcard) is
    left denied, and the spawn says so — a skill that silently fails to load
    would read as a model mistake."""
    launcher, rec = v2_fake
    skill = tmp_path / ".claude" / "skills" / "*"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: star\n---\n", encoding="utf-8")
    adapter = make_adapter(tmp_path, binary=str(launcher))

    result = adapter.run(make_spec(tmp_path, rec, "completed"))

    assert result.status == "completed"
    crumbs = [c for c in _lifecycle(tmp_path) if c["event"] == "skill-ids-refused"]
    assert [c["ids"] for c in crumbs] == [["*"]]


def test_v1_spawn_refuses_a_session_needing_user_root_skills(tmp_path, fake_opencode):
    """opencode 1.x runs with OPENCODE_DISABLE_EXTERNAL_SKILLS, so a skill the
    engine located in a user root could never load: the session is refused
    before any server starts, naming the skills and both ways out."""
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "completed", user_skill_ids=("bmad-build-auto",))

    with pytest.raises(OpencodeServerError, match="cannot load skills from user roots") as exc:
        adapter.start_session(spec)

    assert "bmad-build-auto" in str(exc.value) and "2.x" in str(exc.value)
    assert not (tmp_path / "run" / "logs" / "t-1.server.out").exists()


def test_v2_spawn_allows_and_crumbs_the_user_root_skill_ids(tmp_path, v2_fake):
    """On 2.x the user-root ids join the allow-list after the project ids, and
    the spawn records which ones in the lifecycle log."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "completed", user_skill_ids=("bmad-build-auto",))

    result = adapter.run(spec)

    assert result.status == "completed"
    crumbs = [c for c in _lifecycle(tmp_path) if c["event"] == "skill-ids-user-allowed"]
    assert [c["ids"] for c in crumbs] == [["bmad-build-auto"]]
    rules = json.loads(adapter._config_content(spec, V2Protocol()))["permissions"]
    assert rules[-1] == {"action": "skill", "resource": "bmad-build-auto", "effect": "allow"}


def test_config_content_lists_an_existing_agents_skill_tree(tmp_path):
    """The opencode profile's extra tree (``.agents/skills``, where the skills
    CLI installs opencode's project skills) joins the config once it exists."""
    (tmp_path / ".agents" / "skills").mkdir(parents=True)
    adapter = make_adapter(tmp_path)
    spec = SessionSpec(task_id="t", role="triage", prompt="p", cwd=tmp_path)
    config = json.loads(adapter._config_content(spec))
    assert config["skills"]["paths"] == [
        str(tmp_path / ".claude" / "skills"),
        str(tmp_path / ".agents" / "skills"),
    ]


def test_v2_completed_scenario_end_to_end(tmp_path, v2_fake, monkeypatch):
    """A 2.x `--version` picks the V2 codec and one session runs to completion
    over `/api/*`: create with the task title and the project as its location,
    one `{"text"}` prompt, the turn end as `session.execution.succeeded` — and a
    child session's turn end on the same stream (the fake pushes one first) is
    not read as ours, or the result-less Stop would have nudged. Teardown
    interrupts through `/interrupt`."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))
    seen: list[tuple[type, str]] = []
    real_await = adapter._await_healthy

    def spy(sess):
        seen.append((type(sess.protocol), sess.server_version))
        return real_await(sess)

    monkeypatch.setattr(adapter, "_await_healthy", spy)

    result = adapter.run(make_spec(tmp_path, rec, "completed"))

    assert result.status == "completed"
    assert result.result_json == {"ok": True, "workflow": "fake-triage"}
    assert result.session_id == "ses_fake0000000000000000000001"
    # Every health wait carries the detected codec. Not exactly one wait: a slow
    # first start on a loaded runner, or a free-port collision, takes the spawn
    # loop's fresh-port retry, which re-waits with the same protocol.
    assert seen and set(seen) == {(V2Protocol, "2.0.27")}
    crumbs = [c for c in _lifecycle(tmp_path) if c["event"] == "opencode-server-version"]
    assert [(c["version"], c["major"], c["verdict"]) for c in crumbs] == [("2.0.27", 2, "ok")]
    sessions = read_jsonl(rec / "sessions.jsonl")
    assert [s["body"] for s in sessions] == [
        {"title": "t-1", "location": {"directory": str(tmp_path)}}
    ]
    assert sessions[0]["auth"].startswith("Basic ")
    assert read_jsonl(rec / "prompts.jsonl") == [
        {"text": "Use the bmad-loop-sweep skill now: run it"}
    ]
    assert [a["path"] for a in read_jsonl(rec / "aborts.jsonl")] == [
        "/api/session/ses_fake0000000000000000000001/interrupt"
    ]
    assert {s["path"] for s in read_jsonl(rec / "streams.jsonl")} == {"/api/event"}
    # Usage is the Session.Info aggregate (reasoning folded into output); the
    # transcript is every message, oldest first, read in one asc page.
    assert adapter.read_usage(result) == TokenUsage(
        input_tokens=100, output_tokens=55, cache_read_tokens=7, cache_creation_tokens=3
    )
    assert result.transcript_path
    messages = json.loads(Path(result.transcript_path).read_text(encoding="utf-8"))
    assert [m["type"] for m in messages] == ["user", "assistant", "idle"]
    assert messages[0]["text"] == "Use the bmad-loop-sweep skill now: run it"
    assert {"order": "asc", "limit": "200"} in read_jsonl(rec / "message_reads.jsonl")
    assert not [c for c in _lifecycle(tmp_path) if c["event"] == "usage-capture-failed"]
    # The trace records this session's frames in the `data` envelope.
    trace = read_jsonl(tmp_path / "run" / "logs" / "t-1.sse.jsonl")
    assert trace[-1]["type"] == "session.execution.succeeded"
    assert {r["properties"]["sessionID"] for r in trace} == {"ses_fake0000000000000000000001"}
    assert adapter._sessions == {}
    assert_server_gone(rec)


def test_v2_nudge_then_complete(tmp_path, v2_fake):
    """A result-less V2 turn end is a Stop: the adapter nudges over the V2
    prompt route and the second turn completes."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))

    result = adapter.run(make_spec(tmp_path, rec, "nudge-then-complete"))

    assert result.status == "completed"
    texts = prompt_texts(rec)
    assert len(texts) == 2
    assert texts[1] == NUDGE_TEXT
    assert_server_gone(rec)


@pytest.mark.parametrize(
    "scenario, status, result_json",
    [
        ("die-no-result", "crashed", None),
        ("die-after-result", "completed", {"ok": True, "workflow": "fake-triage"}),
    ],
)
def test_v2_server_death_is_crashed(tmp_path, v2_fake, scenario, status, result_json):
    """Server death ≙ window death on V2 too: crashed, a landed result honored."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))

    result = adapter.run(make_spec(tmp_path, rec, scenario))

    assert result.status == status
    assert result.result_json == result_json
    assert_server_gone(rec)


def test_v2_sse_reconnect(tmp_path):
    """The V2 reader reads `/api/event`, crumbs a break once, and the turn end
    delivered on the reconnect still queues `idle` — the reconnect is the same
    loop for both majors, only the path and the frame envelope differ."""
    adapter = make_adapter(tmp_path)
    adapter.reconnect_sleep_s = 0.0
    sess = _v2_sess()
    fake = _FakeSseHttpx(
        sess,
        [
            (
                "stream",
                200,
                [_sse_data(_v2_frame("server.connected")), "", ": heartbeat", ""],
                RuntimeError("reset"),
            ),
            (
                "stream",
                200,
                [
                    _sse_data(_v2_frame("server.connected")),
                    "",
                    _sse_data(_v2_frame("session.execution.succeeded", sessionID="ses_parent")),
                    "",
                ],
                None,
            ),
            ("stop", RuntimeError("closed by teardown")),
        ],
    )
    adapter._httpx = fake

    adapter._sse_loop(sess, "t-sse")

    assert fake.paths == ["/api/event"] * 3
    events = []
    while not sess.events.empty():
        events.append(sess.events.get_nowait())
    assert events == ["gap", "idle", "gap"]
    crumbs = [ln["event"] for ln in _lifecycle_lines(adapter, "t-sse")]
    assert crumbs == ["sse-stream-failed", "sse-stream-recovered"]


def test_v2_e2e_sse_reconnect_delivers_the_turn_end(tmp_path, v2_fake):
    """End to end: the first event stream breaks right after connecting; the
    turn end arrives on the reconnect and completes the session.

    The reconnect is slowed past the gap's per-tick probe cadence, the timing a
    slow runner hits anyway: the fake holds the turn busy until the reconnect,
    so the probe cannot complete the session over HTTP first.
    Ablation: drop the fake's wait for the second stream -> one stream."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))
    adapter.reconnect_sleep_s = 0.5

    result = adapter.run(make_spec(tmp_path, rec, "sse-drop-once"))

    assert result.status == "completed"
    assert len(read_jsonl(rec / "streams.jsonl")) >= 2
    assert len(prompt_texts(rec)) == 1
    assert_server_gone(rec)


def test_v2_heartbeat_comment_keeps_stream_fresh(tmp_path):
    """V2's heartbeat is an SSE comment, not a frame: it must keep the stream
    fresh for the wait loop's silence check (`last_frame_monotonic`) without
    counting as agent activity — a heartbeat re-arming the stall grace would
    hide a stalled session behind a healthy stream.

    ABLATION: make `_note_sse_comment` a no-op and `last_frame_monotonic` stays
    0.0 — this reddens."""
    adapter = make_adapter(tmp_path)
    adapter.reconnect_sleep_s = 0.0
    sess = _v2_sess()
    adapter._httpx = _FakeSseHttpx(
        sess,
        [
            ("stream", 200, [": heartbeat", "", ": heartbeat", ""], None),
            ("stop", RuntimeError("closed")),
        ],
    )
    before = time.monotonic()

    adapter._sse_loop(sess, "t-sse")

    assert sess.last_frame_monotonic >= before
    assert sess.activity == 0
    assert sess.events.get_nowait() == "gap"  # only the stream end
    assert sess.events.empty()


def test_sse_parser_reports_comments_and_yields_nothing_for_them():
    comments: list[None] = []
    lines = [": heartbeat", "", "data: " + json.dumps({"type": "x"}), "", ": hb"]
    events = list(_parse_sse_lines(lines, on_comment=lambda: comments.append(None)))
    assert [e["type"] for e in events] == ["x"]
    assert len(comments) == 2


def test_v2_dispatch_filters_child_sessions_and_maps_execution_events(tmp_path):
    """`server.connected` is liveness only; a child session's turn end counts
    as activity but is not ours; V1's `session.idle` (deprecated, never emitted
    on V2) queues nothing; every `session.execution.*` turn end queues
    `idle` — a failed execution included, since it never precedes a retry."""
    adapter = make_adapter(tmp_path)
    sess = _v2_sess()
    adapter._dispatch_sse(sess, _v2_frame("server.connected"))
    assert sess.activity == 0 and sess.last_frame_monotonic > 0
    adapter._dispatch_sse(sess, _v2_frame("session.execution.succeeded", sessionID="ses_child"))
    assert sess.activity == 1 and sess.events.empty()
    for stale in ("session.idle", "session.status", "session.error"):
        adapter._dispatch_sse(sess, _v2_frame(stale, sessionID="ses_parent"))
    assert sess.events.empty()
    # A V1-shaped frame names no session in the V2 envelope: filtered.
    adapter._dispatch_sse(
        sess, {"type": "session.execution.succeeded", "properties": {"sessionID": "ses_parent"}}
    )
    assert sess.events.empty()
    for etype, queued in [
        ("session.execution.succeeded", "idle"),
        ("session.execution.interrupted", "idle"),
        ("session.execution.failed", "idle"),
    ]:
        adapter._dispatch_sse(sess, _v2_frame(etype, sessionID="ses_parent"))
        assert sess.events.get_nowait() == queued, etype


def test_v2_dispatch_renders_form_created_of_this_session_only(tmp_path):
    """`form.created` names its session only inside the nested form: it must
    pass the session filter into both sinks for our session, and a child
    session's form must still be filtered out."""
    adapter, sess, log_path, event_path = _sess_with_sinks(tmp_path)
    sess.protocol = V2Protocol()
    fields = [{"key": "q0", "title": "Database", "description": "Which one?"}]
    for sid in ("ses_child", "ses_test"):
        form = {"id": "frm_1", "sessionID": sid, "title": "Questions", "fields": fields}
        adapter._dispatch_sse(sess, _v2_frame("form.created", form=form))
    adapter._dispatch_sse(sess, _v2_frame("form.cancelled", id="frm_1", sessionID="ses_test"))
    log = _log_text(log_path)
    assert log.count("[bmad] form ask:") == 1
    assert '[bmad] form ask: Questions ["Database: Which one?"]\n' in log
    assert "[bmad] form cancelled\n" in log
    assert [r["type"] for r in read_jsonl(event_path)] == ["form.created", "form.cancelled"]


def test_v2_html_health_reports_protocol_mismatch(tmp_path, v2_fake, monkeypatch):
    """`--version` said 2.x but `/api/info` answers the web-UI HTML shell: the
    give-up error names the mismatch on the 2.x health endpoint."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))
    _deadline_after_first_html(monkeypatch, adapter)

    with pytest.raises(OpencodeServerError) as excinfo:
        adapter.start_session(make_spec(tmp_path, rec, "html-health"))

    message = str(excinfo.value)
    assert "answered HTML on the 2.x health endpoint" in message
    assert "(2.0.27)" in message
    assert_server_gone(rec)


def test_v2_session_env_and_config_are_the_v2_dialect(tmp_path, monkeypatch):
    """The V2 session env drops V1's OPENCODE_DISABLE_EXTERNAL_SKILLS (absent
    from the V2 core — the permission rules hide external skills instead) and
    carries the V2-keyed config."""
    monkeypatch.delenv("OPENCODE_DISABLE_EXTERNAL_SKILLS", raising=False)
    adapter = make_adapter(tmp_path)
    spec = SessionSpec(task_id="t", role="triage", prompt="p", cwd=tmp_path)
    env = adapter._session_env(spec, "sekrit", V2Protocol())
    assert "OPENCODE_DISABLE_EXTERNAL_SKILLS" not in env
    assert env["OPENCODE_SERVER_PASSWORD"] == "sekrit"
    config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert "permission" not in config
    assert config["skills"] == [str(tmp_path / ".claude" / "skills")]
    assert config["permissions"][0] == {"action": "*", "resource": "*", "effect": "allow"}


# ------------------------------- OpenCode 2.x (V2) poll fallback, usage, effort


class _V2RouteClient:
    """A V2 control client answering GETs off a per-route script (the path
    before any query): an int is a bare status code, an Exception is raised,
    a callable is called with the params and its result read the same way,
    anything else is a 200 whose JSON body is that value. A route's last entry
    repeats; an unscripted route is a 404, except the child list and the
    active map, which default to a server with no subagents and nothing
    running. Every GET is recorded with its params."""

    def __init__(self, **routes):
        self.routes = {
            _V2_LIST: [_v2_children()],
            _V2_ACTIVE: [{"data": {}}],
            **{path: list(answers) for path, answers in routes.items()},
        }
        self.gets: list[tuple[str, dict | None]] = []
        self.posts: list[str] = []

    def get(self, path, params=None):
        self.gets.append((path, params))
        answers = self.routes.get(path) or [404]
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if callable(answer):
            answer = answer(params)
        if isinstance(answer, Exception):
            raise answer

        class _Resp:
            status_code = answer if isinstance(answer, int) else 200
            text = ""

            @staticmethod
            def json():
                return answer

        return _Resp()

    def post(self, path, **_kw):
        self.posts.append(path)

        class _Resp:
            status_code = 200

        return _Resp()

    def close(self):
        pass


_V2_SID = "ses_1"
_V2_ACTIVE = "/api/session/active"
_V2_MESSAGES = f"/api/session/{_V2_SID}/message"
_V2_INFO = f"/api/session/{_V2_SID}"
_V2_LIST = "/api/session"


def _v2_info(**tokens) -> dict:
    full = {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    full.update(tokens)
    return {"data": {"id": _V2_SID, "tokens": full}}


def _v2_child(session_id: str, parent_id: str, **tokens) -> dict:
    """A listed child `Session.Info`: `parentID` names its parent."""
    return {**_v2_info(**tokens)["data"], "id": session_id, "parentID": parent_id}


def _v2_children(*infos, next_cursor=None) -> dict:
    """One `GET /api/session` page."""
    return {"data": list(infos), "cursor": {"previous": None, "next": next_cursor}}


def _v2_tree(tree: dict):
    """A child-list answer off ``{parent id: [page, ...]}``: the first page by
    ``parentID``, a later one by ``cursor`` (``"<parent id>#<n>"``, the page
    index); a page is a child list body, a status code or an Exception, and a
    parent not in the tree has no children."""

    def answer(params):
        params = params or {}
        if "cursor" in params:
            parent, _, index = params["cursor"].partition("#")
            return tree[parent][int(index)]
        pages = tree.get(params.get("parentID"))
        return pages[0] if pages else _v2_children()

    return answer


def _v2_assistant(completed: int | None, **extra) -> dict:
    return {
        "id": "msg_a",
        "type": "assistant",
        "time": {"created": 1, "completed": completed},
        **extra,
    }


def _v2_page(*messages, next_cursor=None) -> dict:
    return {"data": list(messages), "cursor": {"previous": None, "next": next_cursor}}


def test_v2_completion_floor_ignores_stale_assistant_message(tmp_path):
    """The V2 poll fallback reads proof-of-work like V1: a session listed in
    `/api/session/active` is busy and never probed further; once absent, only an
    assistant message completed strictly after the floor is a completion, and
    consuming it advances the floor so it can never be consumed twice."""
    adapter = make_adapter(tmp_path)
    sess = _v2_sess(_V2_SID)
    sess.floor_ms = 5_000
    stale = _v2_page(_v2_assistant(4_999), {"id": "msg_u", "type": "user", "time": {"created": 1}})
    sess.client = _V2RouteClient(**{_V2_ACTIVE: [{"data": {}}], _V2_MESSAGES: [stale]})
    assert adapter._probe_completion(sess) is False
    assert sess.floor_ms == 5_000

    fresh = _v2_page(
        {"id": "msg_i", "type": "idle", "time": {"created": 6_001}, "outcome": "succeeded"},
        _v2_assistant(6_000),
        _v2_assistant(4_999),
    )
    sess.client = _V2RouteClient(**{_V2_ACTIVE: [{"data": {}}], _V2_MESSAGES: [fresh]})
    assert adapter._probe_completion(sess) is True
    assert sess.floor_ms == 6_000
    assert adapter._probe_completion(sess) is False  # consumed once

    # listed (a retry backoff included — the only type is `running`): busy,
    # the messages are never read
    sess.floor_ms = 0
    sess.client = _V2RouteClient(
        **{_V2_ACTIVE: [{"data": {_V2_SID: {"type": "running"}}}], _V2_MESSAGES: [fresh]}
    )
    assert adapter._probe_completion(sess) is False
    assert [path for path, _ in sess.client.gets] == [_V2_ACTIVE]


@pytest.mark.parametrize(
    "answer",
    [500, RuntimeError("refused"), {"data": None}, ["not", "a", "map"]],
    ids=["non-200", "transport", "no-map", "wrong-body"],
)
def test_v2_session_busy_unknown_is_never_settled(tmp_path, answer):
    """An unreadable `/api/session/active` is None (unknown), never False: the
    poll fallback must not read a failed probe as a settled session."""
    sess = _v2_sess(_V2_SID)
    sess.client = _V2RouteClient(**{_V2_ACTIVE: [answer]})
    assert make_adapter(tmp_path)._session_status(sess) is None


def test_v2_session_busy_absent_is_settled_and_listed_is_busy(tmp_path):
    adapter = make_adapter(tmp_path)
    sess = _v2_sess(_V2_SID)
    sess.client = _V2RouteClient(**{_V2_ACTIVE: [{"data": {"ses_other": {"type": "running"}}}]})
    assert adapter._session_status(sess) is False
    sess.client = _V2RouteClient(**{_V2_ACTIVE: [{"data": {_V2_SID: {"type": "running"}}}]})
    assert adapter._session_status(sess) is True


def test_v2_poll_fallback_after_sse_black_hole(tmp_path, v2_fake):
    """The V2 stream closes after every connect, so the turn end is never
    deliverable: completion arrives through `/api/session/active` + the
    assistant message's `time.completed` (epoch ms) on the newest-first page."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))

    result = adapter.run(make_spec(tmp_path, rec, "sse-black-hole"))

    assert result.status == "completed"
    assert result.result_json == {"ok": True, "workflow": "fake-triage"}
    assert len(prompt_texts(rec)) == 1
    # the proof-of-work read is the default (newest-first) first page
    assert {} in read_jsonl(rec / "message_reads.jsonl")
    assert_server_gone(rec)


def test_v2_busy_forever_times_out(tmp_path, v2_fake):
    """A turn that never ends times out and is interrupted over `/interrupt`.
    Nothing was spent and no step completed, so usage is untracked — None
    with no fault crumb, never a measured zero."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))

    result = adapter.run(make_spec(tmp_path, rec, "busy-forever", timeout_s=1.5))

    assert result.status == "timeout"
    assert result.result_json is None
    aborts = read_jsonl(rec / "aborts.jsonl")
    assert aborts and aborts[0]["path"].endswith("/interrupt")
    assert adapter.read_usage(result) is None
    assert result.env_fault is False
    assert not [c for c in _lifecycle(tmp_path) if c["event"] == "usage-capture-failed"]
    assert_server_gone(rec)


def test_v2_stall_scenario(tmp_path, v2_fake):
    """Every V2 turn ends result-less: one Stop nudge, then a stall."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))

    result = adapter.run(make_spec(tmp_path, rec, "stall"))

    assert result.status == "stalled"
    assert result.result_json is None
    texts = prompt_texts(rec)
    assert len(texts) == 2 and texts[1] == NUDGE_TEXT
    assert_server_gone(rec)


def test_v2_busy_big_usage_trips_budget(tmp_path, v2_fake):
    """The budget guard samples the V2 Session.Info aggregate mid-turn: 4M in +
    1M out trips a 1M enforce cap, nudges, then interrupts over_budget."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher), policy=_budget_policy())
    spec = make_spec(
        tmp_path,
        rec,
        "busy-big-usage",
        token_budget=1_000_000,
        token_budget_mode="enforce",
        token_budget_grace_s=0.3,
    )

    result = adapter.run(spec)

    assert result.status == "over_budget"
    assert result.budget_weighted == 5_000_000
    texts = prompt_texts(rec)
    assert len(texts) == 2 and texts[1] == BUDGET_NUDGE_TEXT
    aborts = read_jsonl(rec / "aborts.jsonl")
    assert aborts and aborts[0]["path"].endswith("/interrupt")
    assert adapter.read_usage(result) == TokenUsage(input_tokens=4_000_000, output_tokens=1_000_000)
    assert_server_gone(rec)


def test_v2_capture_usage_reads_session_tokens(tmp_path):
    """V2 usage is `GET /api/session/{id}` → `data.tokens`, the cumulative
    aggregate: reasoning folds into output, cache read/write map onto the
    cache fields, and the per-message tokens are NOT summed on top."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-cap").mkdir(parents=True)
    sess = _v2_sess(_V2_SID)
    sess.client = _V2RouteClient(
        **{
            _V2_MESSAGES: [_v2_page(_v2_assistant(9, tokens={"input": 999, "output": 999}))],
            _V2_INFO: [_v2_info(input=96, output=40, reasoning=8, cache={"read": 5, "write": 2})],
        }
    )
    handle = SessionHandle(task_id="t-cap", native_id=_V2_SID)

    transcript = adapter._capture_usage(handle, sess)

    assert transcript is not None
    assert adapter.read_usage(SessionResult(status="completed", session_id=_V2_SID)) == (
        TokenUsage(input_tokens=96, output_tokens=48, cache_read_tokens=5, cache_creation_tokens=2)
    )
    assert _lifecycle_lines(adapter, "t-cap") == []


def test_v2_capture_usage_collects_message_models(tmp_path):
    """V2 usage carries the `"<providerID>/<id>"` of each assistant message's
    `model` ref (variant ignored), distinct and first-seen, read from the
    transcript `_capture_usage` already fetched; user messages are ignored."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-cap").mkdir(parents=True)
    sess = _v2_sess(_V2_SID)
    sonnet = {"id": "claude-sonnet-4-5", "providerID": "anthropic", "variant": "high"}
    sess.client = _V2RouteClient(
        **{
            _V2_MESSAGES: [
                _v2_page(
                    {"id": "msg_u", "type": "user", "model": {"id": "x", "providerID": "y"}},
                    _v2_assistant(1, model=sonnet),
                    _v2_assistant(2, model={"id": "gpt-5", "providerID": "openai"}),
                    _v2_assistant(3, model={**sonnet, "variant": "low"}),
                )
            ],
            _V2_INFO: [_v2_info(input=10)],
        }
    )
    handle = SessionHandle(task_id="t-cap", native_id=_V2_SID)

    assert adapter._capture_usage(handle, sess) is not None

    got = adapter.read_usage(SessionResult(status="completed", session_id=_V2_SID))
    assert got == TokenUsage(input_tokens=10)
    assert got.models == ("anthropic/claude-sonnet-4-5", "openai/gpt-5")


@pytest.mark.parametrize(
    "messages",
    [
        pytest.param([{"id": "msg_u", "type": "user", "time": {"created": 1}}], id="no-assistant"),
        pytest.param([_v2_assistant(1)], id="no-model"),
        pytest.param([_v2_assistant(1, model={"id": "", "providerID": "openai"})], id="empty-id"),
    ],
)
def test_v2_usage_tracks_models_found_none(messages):
    """A tracked V2 usage whose transcript names no assistant model is `()`."""
    usage, fault = V2Protocol().usage(
        _V2RouteClient(**{_V2_INFO: [_v2_info(input=4)]}), _V2_SID, messages
    )
    assert fault is None and usage is not None
    assert usage.models == ()


def test_v2_usage_models_unknown_without_a_transcript():
    """No transcript (its read failed) leaves `models` None — unknown, never
    `()` — while the session-endpoint tokens still count."""
    usage, fault = V2Protocol().usage(
        _V2RouteClient(**{_V2_INFO: [_v2_info(input=4)]}), _V2_SID, None
    )
    assert fault is None and usage == TokenUsage(input_tokens=4)
    assert usage.models is None


@pytest.mark.parametrize(
    "messages, expected",
    [
        pytest.param([], None, id="nothing-ran"),
        pytest.param([_v2_assistant(None)], None, id="in-flight-step"),
        pytest.param(
            [_v2_assistant(7, finish="error", error={"type": "aborted", "message": "x"})],
            None,
            id="interrupted-step",
        ),
        pytest.param(
            [_v2_assistant(7, finish="error", error={"type": "provider.transport"})],
            TokenUsage(),
            id="provider-failure-is-a-measured-zero",
        ),
    ],
)
def test_v2_zero_usage_is_untracked_unless_a_step_completed(messages, expected):
    """V1's untracked rule on V2: a zero aggregate is a TRACKED zero only when
    an assistant step finished on its own (a provider failure counts — the
    env-fault classifier's signal); an in-flight or interrupted step is None."""
    client = _V2RouteClient(**{_V2_INFO: [_v2_info()]})
    assert V2Protocol().usage(client, _V2_SID, messages) == (expected, None)


@pytest.mark.parametrize(
    "answer, stage, error",
    [
        (502, "fetch", "HTTP 502"),
        (RuntimeError("connection refused"), "fetch", "RuntimeError: connection refused"),
        ({"data": {"tokens": "n/a"}}, "payload", "malformed session: TypeError"),
        ({"data": {"tokens": {"input": "many"}}}, "payload", "malformed session: ValueError"),
        ({"error": "no data"}, "payload", "malformed session: KeyError"),
    ],
    ids=["non-200", "transport", "tokens-not-object", "count-not-int", "no-data"],
)
def test_v2_usage_fetch_fault_is_crumbed_not_zero(tmp_path, answer, stage, error):
    """DW-461 on V2: a failed or malformed Session.Info read stashes nothing
    (read_usage None — unknown, never a zero) and is crumbed with its stage;
    the transcript, read fine, is still dumped.

    ABLATION: make `V2Protocol.usage` answer `TokenUsage()` on a non-200 and
    the non-200 case reddens."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-cap").mkdir(parents=True)
    sess = _v2_sess(_V2_SID)
    sess.client = _V2RouteClient(**{_V2_MESSAGES: [_v2_page(_v2_assistant(9))], _V2_INFO: [answer]})
    handle = SessionHandle(task_id="t-cap", native_id=_V2_SID)

    transcript = adapter._capture_usage(handle, sess)

    assert transcript is not None and Path(transcript).is_file()
    assert adapter.read_usage(SessionResult(status="timeout", session_id=_V2_SID)) is None
    (crumb,) = _capture_crumbs(adapter)
    assert crumb["stage"] == stage and crumb["error"].startswith(error)


def test_v2_sample_usage_separates_faults_from_inert(tmp_path):
    """The budget sample is one Session.Info GET a tick: a zero aggregate is
    inert, a failed or malformed read is a fault, a spend is a sample."""
    adapter = make_adapter(tmp_path)
    spec = SessionSpec(task_id="t", role="triage", prompt="p", cwd=tmp_path)
    sess = _v2_sess(_V2_SID)
    sess.client = _V2RouteClient(**{_V2_INFO: [_v2_info()]})
    assert adapter._sample_weighted_usage(sess, spec) == (None, None)
    sess.client = _V2RouteClient(**{_V2_INFO: [500]})
    assert adapter._sample_weighted_usage(sess, spec) == (None, "HTTP 500")
    sess.client = _V2RouteClient(**{_V2_INFO: [{"data": {}}]})
    weighted, fault = adapter._sample_weighted_usage(sess, spec)
    assert weighted is None and fault and fault.startswith("KeyError")
    sess.client = _V2RouteClient(**{_V2_INFO: [_v2_info(input=3, output=1)]})
    assert adapter._sample_weighted_usage(sess, spec) == (4, None)
    # never the transcript walk: the aggregate plus the (empty) child list
    assert [path for path, _ in sess.client.gets] == [_V2_INFO, _V2_LIST]


# A parent with two children over two list pages, a grandchild under the first,
# and two entries the walk must not count: a session naming another parent (a
# server ignoring the filter) and the parent itself listed under the grandchild
# (a cycle).
_V2_TREE = {
    _V2_SID: [
        _v2_children(_v2_child("ses_a", _V2_SID, input=20, output=2), next_cursor=f"{_V2_SID}#1"),
        _v2_children(
            _v2_child("ses_b", _V2_SID, input=300, reasoning=30),
            _v2_child("ses_stray", "ses_elsewhere", input=9999),
            next_cursor=f"{_V2_SID}#2",
        ),
        _v2_children(),
    ],
    "ses_a": [
        _v2_children(_v2_child("ses_a1", "ses_a", input=4000, cache={"read": 7, "write": 0}))
    ],
    "ses_a1": [_v2_children(_v2_child(_V2_SID, "ses_a1", input=50000))],
}


def test_v2_usage_sums_every_descendant_session(tmp_path):
    """DW-540: a 2.x session counts only its own steps, so recorded usage is
    the parent's aggregate plus every descendant's — the children list paged on
    its cursor, the walk recursing to the grandchild, a stray or cyclic entry
    never counted. Through `_capture_usage` the sum is what is stashed.

    ABLATION: make `V2Protocol.descendants` answer `([], None)` and this
    reddens (the parent alone, 100/10)."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-cap").mkdir(parents=True)
    sess = _v2_sess(_V2_SID)
    sess.client = _V2RouteClient(
        **{
            _V2_MESSAGES: [_v2_page(_v2_assistant(9))],
            _V2_INFO: [_v2_info(input=100, output=10)],
            _V2_LIST: [_v2_tree(_V2_TREE)],
        }
    )
    handle = SessionHandle(task_id="t-cap", native_id=_V2_SID)

    assert adapter._capture_usage(handle, sess) is not None

    assert adapter.read_usage(SessionResult(status="completed", session_id=_V2_SID)) == (
        TokenUsage(input_tokens=4420, output_tokens=42, cache_read_tokens=7)
    )
    lists = [params for path, params in sess.client.gets if path == _V2_LIST]
    assert lists[:3] == [
        {"parentID": _V2_SID, "limit": 200},
        {"cursor": f"{_V2_SID}#1", "limit": 200},  # the cursor carries the parentID
        {"cursor": f"{_V2_SID}#2", "limit": 200},
    ]
    assert {"parentID": "ses_a1", "limit": 200} in lists
    assert {"parentID": "ses_stray", "limit": 200} not in lists
    assert _lifecycle_lines(adapter, "t-cap") == []


def test_v2_sample_usage_counts_children_while_the_parent_reads_zero():
    """Mid-turn, a parent blocked on a foreground subagent reads all zeros
    while its child spends: the budget sample is the child's, not inert.

    ABLATION: make `V2Protocol.descendants` answer `([], None)` and the sample
    reads `(None, None)`."""
    client = _V2RouteClient(
        **{
            _V2_INFO: [_v2_info()],
            _V2_LIST: [_v2_tree({_V2_SID: [_v2_children(_v2_child("ses_a", _V2_SID, input=7))]})],
        }
    )
    assert V2Protocol().sample_usage(client, _V2_SID) == (TokenUsage(input_tokens=7), None)


@pytest.mark.parametrize(
    "tree, error",
    [
        pytest.param({_V2_SID: [503]}, f"child list of {_V2_SID}: HTTP 503", id="child-list"),
        pytest.param(
            {**_V2_TREE, "ses_a": [RuntimeError("boom")]},
            "RuntimeError: boom",
            id="grandchild-list",
        ),
        pytest.param(
            {_V2_SID: [{"data": "x"}]},
            f"child list of {_V2_SID} is str, not a list",
            id="malformed",
        ),
        pytest.param(
            {_V2_SID: [_v2_children({"parentID": _V2_SID})]},
            f"a child of {_V2_SID} has no session id",
            id="no-id",
        ),
        pytest.param(
            {_V2_SID: [_v2_children({**_v2_child("ses_a", _V2_SID), "tokens": "n/a"})]},
            "malformed child session ses_a: TypeError",
            id="child-tokens",
        ),
        pytest.param(
            {_V2_SID: [_v2_children(next_cursor=f"{_V2_SID}#1"), _v2_children(next_cursor="x")]},
            None,
            id="empty-page-ends",
        ),
        pytest.param(
            {_V2_SID: [_v2_children(_v2_child("ses_a", _V2_SID), next_cursor=f"{_V2_SID}#0")]},
            "child sessions did not end within 1000 pages",
            id="runaway-cursor",
        ),
    ],
)
def test_v2_child_walk_fault_is_never_a_parent_only_figure(tmp_path, tree, error):
    """DW-461 for the descendant walk: a child list failing at any depth, a
    malformed page, an id-less child, a child's malformed aggregate or a
    cursor that never runs dry stashes nothing and is crumbed
    `stage=children` — the parent's own 100 tokens never stand in for the
    tree. (An empty page ends a listing even with a `next`.)"""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-cap").mkdir(parents=True)
    sess = _v2_sess(_V2_SID)
    sess.client = _V2RouteClient(
        **{
            _V2_MESSAGES: [_v2_page(_v2_assistant(9))],
            _V2_INFO: [_v2_info(input=100)],
            _V2_LIST: [_v2_tree(tree)],
        }
    )
    handle = SessionHandle(task_id="t-cap", native_id=_V2_SID)

    assert adapter._capture_usage(handle, sess) is not None

    usage = adapter.read_usage(SessionResult(status="completed", session_id=_V2_SID))
    if error is None:
        assert usage == TokenUsage(input_tokens=100) and _capture_crumbs(adapter) == []
        return
    assert usage is None
    (crumb,) = _capture_crumbs(adapter)
    assert crumb["stage"] == "children" and crumb["error"].startswith(error)
    sess.client.routes[_V2_INFO] = [_v2_info(input=100)]
    sample, fault = V2Protocol().sample_usage(sess.client, _V2_SID)
    assert sample is None and fault and fault.startswith(error)


def _child_active_crumbs(adapter):
    return [
        ln
        for ln in _lifecycle_lines(adapter, "t-cap")
        if ln["event"].startswith("usage-child-active")
    ]


def test_v2_capture_journals_a_still_active_background_child(tmp_path):
    """A `background: true` subagent can outlive its parent's turn: capture
    counts what it has landed and journals `usage-child-active` naming it —
    never a session outside the tree, never the parent itself.

    ABLATION: drop the `_note_active_children` call in `_capture_usage` and
    the crumb is gone."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-cap").mkdir(parents=True)
    sess = _v2_sess(_V2_SID)
    running = {"type": "running"}
    sess.client = _V2RouteClient(
        **{
            _V2_MESSAGES: [_v2_page(_v2_assistant(9))],
            _V2_INFO: [_v2_info(input=100)],
            _V2_LIST: [_v2_tree(_V2_TREE)],
            _V2_ACTIVE: [{"data": {_V2_SID: running, "ses_a1": running, "ses_other": running}}],
        }
    )
    handle = SessionHandle(task_id="t-cap", native_id=_V2_SID)

    assert adapter._capture_usage(handle, sess) is not None

    usage = adapter.read_usage(SessionResult(status="completed", session_id=_V2_SID))
    assert usage is not None and usage.input_tokens == 4420
    (crumb,) = _child_active_crumbs(adapter)
    assert crumb["event"] == "usage-child-active" and crumb["sessions"] == ["ses_a1"]


@pytest.mark.parametrize(
    "active, error",
    [
        (500, "HTTP 500"),
        (RuntimeError("gone"), "RuntimeError: gone"),
        ({"data": []}, "active map is list, not an object"),
        ({"data": {"ses_a": {"type": "running"}}}, f"child list of {_V2_SID}: HTTP 502"),
    ],
    ids=["non-200", "transport", "malformed", "walk"],
)
def test_v2_capture_crumbs_an_unread_active_map(tmp_path, active, error):
    """Not knowing whether a child is still running is crumbed
    (`usage-child-active-failed`), never read as "none active"; the usage
    itself, read fine, is still stashed. The walk case fails only the second
    walk, the one the active check makes.

    ABLATION: answer `([], None)` on a non-200 in `active_descendants` and the
    non-200 case reddens."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-cap").mkdir(parents=True)
    sess = _v2_sess(_V2_SID)
    sess.client = _V2RouteClient(
        **{
            _V2_MESSAGES: [_v2_page(_v2_assistant(9))],
            _V2_INFO: [_v2_info(input=100)],
            _V2_LIST: [_v2_children(), 502],
            _V2_ACTIVE: [active],
        }
    )
    handle = SessionHandle(task_id="t-cap", native_id=_V2_SID)

    assert adapter._capture_usage(handle, sess) is not None

    assert adapter.read_usage(SessionResult(status="completed", session_id=_V2_SID)) == (
        TokenUsage(input_tokens=100)
    )
    (crumb,) = _child_active_crumbs(adapter)
    assert crumb["event"] == "usage-child-active-failed" and crumb["error"] == error


# ------------------------ OpenCode 2.x (V2) turn end held on a running subagent

_FAKE_CHILD_ID = "ses_fakechild00000000000000001"


def _descendant_crumbs(tmp_path: Path) -> list[dict]:
    return [c for c in _lifecycle(tmp_path) if c["event"].startswith("descendant-")]


def _descendant_adapter(tmp_path: Path, launcher, grace_s: float) -> OpencodeHttpAdapter:
    adapter = make_adapter(tmp_path, binary=str(launcher))
    adapter._stall_grace_s = grace_s
    adapter.descendant_poll_s = 0.1
    return adapter


def test_v2_turn_end_waits_for_a_background_child(tmp_path, v2_fake):
    """The parent's turn ends result-less while its background child still
    runs; the turn end is held until the child (which writes the result)
    goes idle, so the session completes on its first prompt without a nudge.

    ABLATION: drop the `_await_descendants` call in `_wait_loop`'s idle branch
    and the result-less turn end is nudged — a second prompt is sent."""
    launcher, rec = v2_fake
    adapter = _descendant_adapter(tmp_path, launcher, grace_s=10.0)

    result = adapter.run(make_spec(tmp_path, rec, "background-child"))

    assert result.status == "completed"
    assert result.result_json == {"ok": True, "workflow": "fake-triage"}
    assert len(prompt_texts(rec)) == 1
    started, ended = _descendant_crumbs(tmp_path)
    assert started["event"] == "descendant-wait-started"
    assert started["sessions"] == [_FAKE_CHILD_ID] and started["grace_s"] == 10.0
    assert ended["event"] == "descendant-wait-ended"
    assert ended["probe_failures"] == 0 and 0 < ended["waited_s"] < 10.0
    assert_server_gone(rec)


def test_v2_descendant_wait_times_out_naming_the_child(tmp_path, v2_fake):
    """A background child that outlives the stall grace: the wait journals
    `descendant-wait-timeout` naming it, then the turn end is handled as
    before (the parent's result completes the session).

    ABLATION: drop the `_await_descendants` call in `_wait_loop`'s idle branch
    and no `descendant-*` crumb is written."""
    launcher, rec = v2_fake
    adapter = _descendant_adapter(tmp_path, launcher, grace_s=0.8)

    result = adapter.run(make_spec(tmp_path, rec, "background-child-stuck"))

    assert result.status == "completed"
    assert result.result_json == {"ok": True, "workflow": "fake-triage"}
    assert len(prompt_texts(rec)) == 1
    started, timeout = _descendant_crumbs(tmp_path)
    assert started["event"] == "descendant-wait-started"
    assert started["sessions"] == [_FAKE_CHILD_ID]
    assert timeout["event"] == "descendant-wait-timeout"
    assert timeout["sessions"] == [_FAKE_CHILD_ID]
    assert timeout["waited_s"] >= 0.7 and timeout["probe_failures"] == 0
    assert "error" not in timeout
    assert_server_gone(rec)


def test_v2_descendant_probe_fault_waits_to_the_grace_bound(tmp_path, v2_fake):
    """`/api/session/active` answering 500 is never "none active": the wait
    starts with unknown `sessions` and the fault, crumbs
    `descendant-probe-failed` once for the streak, and lasts to the grace
    bound — never an early `descendant-wait-ended`.

    ABLATION: return True from `_await_descendants` when the first probe
    faults (read a fault as "none active") and no crumb is written."""
    launcher, rec = v2_fake
    adapter = _descendant_adapter(tmp_path, launcher, grace_s=0.8)

    result = adapter.run(make_spec(tmp_path, rec, "active-map-fault"))

    assert result.status == "completed"
    crumbs = _descendant_crumbs(tmp_path)
    assert [c["event"] for c in crumbs] == [
        "descendant-wait-started",
        "descendant-probe-failed",
        "descendant-wait-timeout",
    ]
    started, failed, timeout = crumbs
    assert started["sessions"] is None and started["error"] == "HTTP 500"
    assert failed["error"] == "HTTP 500"
    assert timeout["sessions"] is None and timeout["error"] == "HTTP 500"
    assert timeout["waited_s"] >= 0.7 and timeout["probe_failures"] >= 2
    assert_server_gone(rec)


def test_v2_session_deadline_cuts_the_descendant_wait(tmp_path, v2_fake):
    """A session deadline inside the wait cuts it (`descendant-wait-cut`,
    reason `timeout`) and the loop's own timeout arm takes the verdict.

    ABLATION: drop the deadline check in `_await_descendants` and the wait
    (its `wait_end`/`wall_end` already clamped to the session deadline) ends
    at the deadline as `descendant-wait-timeout` and returns True, so the
    parent's result completes the session — `completed`, not `timeout`."""
    launcher, rec = v2_fake
    adapter = _descendant_adapter(tmp_path, launcher, grace_s=30.0)

    result = adapter.run(make_spec(tmp_path, rec, "background-child-stuck", timeout_s=2.0))

    assert result.status == "timeout"
    events = [c["event"] for c in _lifecycle(tmp_path)]
    assert events.index("descendant-wait-cut") < events.index("timeout-fired")
    (cut,) = [c for c in _descendant_crumbs(tmp_path) if c["event"] == "descendant-wait-cut"]
    assert cut["reason"] == "timeout" and cut["sessions"] == [_FAKE_CHILD_ID]
    assert_server_gone(rec)


class _ProbeSpy:
    """A protocol stand-in answering `active_descendants` from a fixed reply,
    counting the calls."""

    def __init__(self, reply):
        self.reply = reply
        self.calls = 0

    def active_descendants(self, _client, _session_id):
        self.calls += 1
        return self.reply


class _Proc:
    def __init__(self, code=None):
        self.code = code

    def poll(self):
        return self.code


def _await(
    adapter,
    sess,
    *,
    deadline_in: float = 60.0,
    budget_in: float | None = None,
    tick=lambda: False,
) -> bool:
    budget_at = None if budget_in is None else time.monotonic() + budget_in
    return adapter._await_descendants(
        SessionHandle(task_id="t-d", native_id=sess.session_id),
        sess,
        deadline=time.monotonic() + deadline_in,
        wall_deadline=time.time() + deadline_in,
        budget_due=lambda: budget_at is not None and time.monotonic() >= budget_at,
        tick=tick,
    )


def test_descendant_wait_never_probes_without_grace_or_on_v1(tmp_path):
    """A zero stall grace (the plain adapter) never probes; a V1 session
    answers "none active" without a request — neither waits nor journals.

    ABLATION: drop the `grace <= 0` early return and the grace-0 case
    probes (and, the child being active, waits)."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-d").mkdir(parents=True)
    sess = _v2_sess(_V2_SID)
    spy = _ProbeSpy((["ses_child"], None))
    sess.protocol = spy  # type: ignore[assignment]
    adapter._stall_grace_s = 0.0
    assert _await(adapter, sess) is True
    assert spy.calls == 0

    adapter._stall_grace_s = 5.0
    v1 = _v2_sess(_V2_SID)
    v1.protocol = V1Protocol()
    v1.client = _V2RouteClient()
    v1.process = _Proc()  # type: ignore[assignment]
    assert _await(adapter, v1) is True
    assert v1.client.gets == []
    assert _lifecycle_lines(adapter, "t-d") == []


@pytest.mark.parametrize("reason", ["stop", "server-exited", "timeout", "budget"])
def test_descendant_wait_is_cut_by_stop_death_or_deadline(tmp_path, monkeypatch, reason):
    """A hard stop, server death, the session deadline or an expired
    enforce-mode budget grace cuts the wait short (False,
    `descendant-wait-cut` naming the reason and the still-active sessions) so
    the wait loop's own arms decide the verdict.

    ABLATION: drop the matching check in `_await_descendants` and the wait
    ends as `descendant-wait-timeout` and returns True instead — at its grace
    bound for stop / server-exited / budget, and at once for timeout, whose
    `wait_end`/`wall_end` are already clamped to the (past) session deadline."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-d").mkdir(parents=True)
    adapter._stall_grace_s = 0.3
    adapter.descendant_poll_s = 0.05
    sess = _v2_sess(_V2_SID)
    sess.protocol = _ProbeSpy((["ses_child"], None))  # type: ignore[assignment]
    sess.process = _Proc(0 if reason == "server-exited" else None)  # type: ignore[assignment]
    monkeypatch.setattr(adapter, "_hard_stop_requested", lambda: reason == "stop")

    assert (
        _await(
            adapter,
            sess,
            deadline_in=0.0 if reason == "timeout" else 60.0,
            budget_in=0.0 if reason == "budget" else None,
        )
        is False
    )

    started, cut = _lifecycle_lines(adapter, "t-d")
    assert started["event"] == "descendant-wait-started"
    assert cut["event"] == "descendant-wait-cut"
    assert cut["reason"] == reason and cut["sessions"] == ["ses_child"]


@pytest.mark.parametrize("reason", ["stop", "timeout", "budget"])
def test_descendant_wait_rechecks_cuts_after_an_empty_probe(tmp_path, monkeypatch, reason):
    """A stop, the session deadline or a budget grace that expires while the
    probe runs still cuts the wait when that probe reads "none active" — the
    empty answer must not hand the loop a turn end to read as `completed`.

    ABLATION: drop the `cut_reason()` recheck in the `not active` branch and
    the wait ends `descendant-wait-ended` (True) instead."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-d").mkdir(parents=True)
    adapter._stall_grace_s = 30.0
    adapter.descendant_poll_s = 0.01
    stopped = {"now": False}

    class _SlowEmpty:
        calls = 0

        def active_descendants(self, _client, _session_id):
            self.calls += 1
            if self.calls == 1:
                return ["ses_child"], None
            time.sleep(0.3)  # the cutoff lands during this probe
            stopped["now"] = True
            return [], None

    sess = _v2_sess(_V2_SID)
    sess.protocol = _SlowEmpty()  # type: ignore[assignment]
    sess.process = _Proc()  # type: ignore[assignment]
    monkeypatch.setattr(
        adapter, "_hard_stop_requested", lambda: reason == "stop" and stopped["now"]
    )

    assert (
        _await(
            adapter,
            sess,
            deadline_in=0.2 if reason == "timeout" else 60.0,
            budget_in=0.2 if reason == "budget" else None,
        )
        is False
    )

    started, cut = _lifecycle_lines(adapter, "t-d")
    assert started["event"] == "descendant-wait-started"
    assert cut["event"] == "descendant-wait-cut" and cut["reason"] == reason


@pytest.mark.parametrize("reason", ["stop", "timeout", "budget"])
def test_descendant_wait_rechecks_cuts_after_an_empty_first_probe(tmp_path, monkeypatch, reason):
    """The first probe gets the same recheck: a stop, the session deadline or
    a budget grace that expires while it runs cuts the wait even when it reads
    "none active". The cut is the only line journaled; no wait started.

    ABLATION: return True on the first empty answer without `cut_reason()`
    and the wait reads as "nothing active" (True, nothing journaled)."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-d").mkdir(parents=True)
    adapter._stall_grace_s = 30.0
    adapter.descendant_poll_s = 0.01
    stopped = {"now": False}

    class _SlowEmptyFirst:
        def active_descendants(self, _client, _session_id):
            time.sleep(0.3)  # the cutoff lands during this probe
            stopped["now"] = True
            return [], None

    sess = _v2_sess(_V2_SID)
    sess.protocol = _SlowEmptyFirst()  # type: ignore[assignment]
    sess.process = _Proc()  # type: ignore[assignment]
    monkeypatch.setattr(
        adapter, "_hard_stop_requested", lambda: reason == "stop" and stopped["now"]
    )

    assert (
        _await(
            adapter,
            sess,
            deadline_in=0.2 if reason == "timeout" else 60.0,
            budget_in=0.2 if reason == "budget" else None,
        )
        is False
    )

    (cut,) = _lifecycle_lines(adapter, "t-d")
    assert cut["event"] == "descendant-wait-cut"
    assert cut["reason"] == reason and cut["sessions"] == []


def test_descendant_wait_tick_settling_the_session_cuts_it_as_budget(tmp_path):
    """`tick` answering True (a zero-grace enforce trip sampled mid-wait)
    cuts the wait as `budget` at once.

    ABLATION: ignore `tick`'s answer and the wait runs to its grace bound
    (`descendant-wait-timeout`, True)."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-d").mkdir(parents=True)
    adapter._stall_grace_s = 0.3
    adapter.descendant_poll_s = 0.01
    sess = _v2_sess(_V2_SID)
    sess.protocol = _ProbeSpy((["ses_child"], None))  # type: ignore[assignment]
    sess.process = _Proc()  # type: ignore[assignment]

    assert _await(adapter, sess, tick=lambda: True) is False

    _started, cut = _lifecycle_lines(adapter, "t-d")
    assert cut["event"] == "descendant-wait-cut" and cut["reason"] == "budget"


def test_descendant_wait_grace_counts_the_first_probe(tmp_path):
    """The grace runs from before the first probe: a probe slower than the
    grace leaves no fresh grace to wait out after it.

    ABLATION: start the clock after the first probe and the wait polls on for
    a full grace, so it waits well past the probe's own duration."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-d").mkdir(parents=True)
    adapter._stall_grace_s = 0.5
    adapter.descendant_poll_s = 0.01

    class _SlowFirst:
        calls = 0

        def active_descendants(self, _client, _session_id):
            self.calls += 1
            if self.calls == 1:
                time.sleep(0.6)
            return ["ses_child"], None

    sess = _v2_sess(_V2_SID)
    sess.protocol = _SlowFirst()  # type: ignore[assignment]
    sess.process = _Proc()  # type: ignore[assignment]

    began = time.monotonic()
    assert _await(adapter, sess) is True
    elapsed = time.monotonic() - began

    _started, timeout = _lifecycle_lines(adapter, "t-d")
    assert timeout["event"] == "descendant-wait-timeout"
    assert elapsed < 0.9  # the 0.6s probe, not the probe plus a fresh 0.5s grace


@pytest.mark.parametrize("grace_s", [0.3, 0.0], ids=["grace", "zero-grace"])
def test_v2_budget_is_sampled_while_a_turn_end_waits_on_a_child(
    tmp_path, v2_fake, monkeypatch, grace_s
):
    """A background child spending past an enforce-mode cap while the parent's
    turn end is held trips the budget there, and the session ends `over_budget`
    rather than `completed` on the parent's result.

    ABLATION: hand `_await_descendants` the bare `beat` (no budget sample) and
    the `grace` case runs the wait to its grace bound, then the parent's result
    completes it."""
    monkeypatch.setattr(opencode_http, "HEARTBEAT_INTERVAL_S", 0.05)
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher), policy=_budget_policy())
    adapter._stall_grace_s = 3.0
    adapter.descendant_poll_s = 0.05
    waiting = {"now": False}
    real_wait = adapter._await_descendants

    def flagged_wait(*args, **kwargs):
        waiting["now"] = True
        return real_wait(*args, **kwargs)

    monkeypatch.setattr(adapter, "_await_descendants", flagged_wait)
    # Under the cap until the turn end is held, then the child's spend lands.
    monkeypatch.setattr(
        adapter,
        "_sample_weighted_usage",
        lambda _sess, _spec: (5_000_000 if waiting["now"] else 1, None),
    )
    spec = make_spec(
        tmp_path,
        rec,
        "background-child-stuck",
        token_budget=1_000_000,
        token_budget_mode="enforce",
        token_budget_grace_s=grace_s,
    )

    result = adapter.run(spec)

    assert result.status == "over_budget"
    assert result.budget_weighted == 5_000_000
    lifecycle = _lifecycle(tmp_path)
    (tripped,) = [c for c in lifecycle if c["event"] == "budget-tripped"]
    assert tripped["weighted"] == 5_000_000
    (cut,) = [c for c in lifecycle if c["event"] == "descendant-wait-cut"]
    assert cut["reason"] == "budget"
    (fired,) = [c for c in lifecycle if c["event"] == "over-budget-fired"]
    assert fired["zero_grace"] is (grace_s == 0.0)
    assert_server_gone(rec)


def test_descendant_probe_recovery_ends_a_faulted_wait(tmp_path):
    """A fault streak is crumbed once; a later probe that reads "none
    active" ends the wait (`descendant-wait-ended` counting the faults).

    ABLATION: crumb `descendant-probe-failed` on every fault and the streak
    writes two."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-d").mkdir(parents=True)
    adapter._stall_grace_s = 5.0
    adapter.descendant_poll_s = 0.01
    replies = iter([(None, "HTTP 500"), (None, "HTTP 500"), (None, "HTTP 503"), ([], None)])

    class _Seq:
        def active_descendants(self, _client, _session_id):
            return next(replies)

    sess = _v2_sess(_V2_SID)
    sess.protocol = _Seq()  # type: ignore[assignment]
    sess.process = _Proc()  # type: ignore[assignment]

    assert _await(adapter, sess) is True

    events = [(c["event"], c.get("error")) for c in _lifecycle_lines(adapter, "t-d")]
    assert events == [
        ("descendant-wait-started", "HTTP 500"),
        ("descendant-probe-failed", "HTTP 500"),
        ("descendant-wait-ended", None),
    ]
    assert _lifecycle_lines(adapter, "t-d")[-1]["probe_failures"] == 3


def _v2_modeled(session_id: str, parent_id: str, model, **tokens) -> dict:
    """A listed child `Session.Info` carrying a `model` ref (any value)."""
    return {**_v2_child(session_id, parent_id, **tokens), "model": model}


_REF_AX = {"id": "x", "providerID": "a", "variant": "high"}
_REF_BY = {"id": "y", "providerID": "b"}
_REF_CZ = {"id": "z", "providerID": "c"}


def _v2_models_client(tree: dict, **info_tokens) -> _V2RouteClient:
    return _V2RouteClient(
        **{_V2_INFO: [_v2_info(**(info_tokens or {"input": 100}))], _V2_LIST: [_v2_tree(tree)]}
    )


def test_v2_usage_models_fold_every_descendants_model_ref():
    """DW-619: a subagent that ran on another model is in `models` — the
    parent transcript's first, then each descendant's `Session.Info.model`
    ref in walk order (child, then grandchild), variant ignored; the token
    figure is the same sum as before.

    ABLATION: return `_v2_models(transcript)` from `V2Protocol.usage` and
    this reddens (`("a/x",)`)."""
    tree = {
        _V2_SID: [_v2_children(_v2_modeled("ses_a", _V2_SID, _REF_BY, input=20))],
        "ses_a": [_v2_children(_v2_modeled("ses_a1", "ses_a", _REF_CZ, output=3))],
    }
    usage, fault = V2Protocol().usage(
        _v2_models_client(tree), _V2_SID, [_v2_assistant(1, model=_REF_AX)]
    )
    assert fault is None
    assert usage == TokenUsage(input_tokens=120, output_tokens=3)
    assert usage.models == ("a/x", "b/y", "c/z")


@pytest.mark.parametrize(
    "child",
    [
        pytest.param(_v2_modeled("ses_a", _V2_SID, {**_REF_AX, "variant": "low"}), id="duplicate"),
        pytest.param(_v2_child("ses_a", _V2_SID), id="no-model-key"),
        pytest.param(_v2_modeled("ses_a", _V2_SID, None), id="model-null"),
    ],
)
def test_v2_usage_child_model_adds_nothing_new(child):
    """A child on the parent's model is not repeated, and a child with no
    `model` ref (it ran the server default, which the parent's transcript
    already names) contributes nothing — neither is a fault."""
    usage, fault = V2Protocol().usage(
        _v2_models_client({_V2_SID: [_v2_children(child)]}),
        _V2_SID,
        [_v2_assistant(1, model=_REF_AX)],
    )
    assert fault is None and usage is not None
    assert usage.models == ("a/x",)


@pytest.mark.parametrize(
    "ref, error",
    [
        pytest.param("b/y", "TypeError: model is str, not an object", id="string"),
        pytest.param({"id": "y"}, "ValueError: providerID is None", id="no-provider"),
        pytest.param({"providerID": "b", "id": ""}, "ValueError: id is ''", id="empty-id"),
        pytest.param({"providerID": "b", "id": 5}, "ValueError: id is 5", id="id-not-str"),
    ],
)
def test_v2_usage_malformed_child_model_is_a_models_fault(ref, error):
    """A malformed child ref keeps the whole token figure and every readable
    model (the parent's, a well-formed sibling's) and returns a `models`
    fault naming the child beside the usage — never a None usage.

    ABLATION: return `None` in place of the fold's fault and this reddens."""
    tree = {
        _V2_SID: [
            _v2_children(
                _v2_modeled("ses_bad", _V2_SID, ref, input=7),
                _v2_modeled("ses_b", _V2_SID, _REF_BY, input=3),
            )
        ]
    }
    usage, fault = V2Protocol().usage(
        _v2_models_client(tree), _V2_SID, [_v2_assistant(1, model=_REF_AX)]
    )
    assert usage == TokenUsage(input_tokens=110)
    assert usage.models == ("a/x", "b/y")
    assert fault is not None and fault.stage == "models"
    assert fault.error.startswith(f"child session ses_bad model: {error}")


def test_v2_usage_several_malformed_child_models_join_in_one_fault():
    tree = {
        _V2_SID: [
            _v2_children(
                _v2_modeled("ses_a", _V2_SID, "a/x"),
                _v2_modeled("ses_b", _V2_SID, {"id": "y"}),
            )
        ]
    }
    usage, fault = V2Protocol().usage(
        _v2_models_client(tree), _V2_SID, [_v2_assistant(1, model=_REF_AX)]
    )
    assert usage is not None and usage.models == ("a/x",)
    assert fault == UsageFault(
        "models",
        "child session ses_a model: TypeError: model is str, not an object; "
        "child session ses_b model: ValueError: providerID is None, not a non-empty string",
    )


@pytest.mark.parametrize("ref", [_REF_BY, "b/y"], ids=["well-formed", "malformed"])
def test_v2_usage_child_models_unconsulted_without_a_transcript(ref):
    """An unread transcript leaves `models` None — unknown — whatever the
    children's refs say, and a malformed one is not a fault then."""
    tree = {_V2_SID: [_v2_children(_v2_modeled("ses_a", _V2_SID, ref, input=1))]}
    usage, fault = V2Protocol().usage(_v2_models_client(tree), _V2_SID, None)
    assert fault is None and usage == TokenUsage(input_tokens=101)
    assert usage.models is None


@pytest.mark.parametrize("ref", [_REF_BY, "b/y"], ids=["well-formed", "malformed"])
def test_v2_usage_child_models_unconsulted_when_the_transcript_names_none(ref):
    """A transcript read but naming no model stays `()` (unresolved): a child
    ref never becomes element 0, and a malformed one is not a fault then.

    ABLATION: guard `_fold_child_models` on `models is None` only and both
    cases redden (`("b/y",)`; a `models` fault)."""
    tree = {_V2_SID: [_v2_children(_v2_modeled("ses_a", _V2_SID, ref, input=1))]}
    usage, fault = V2Protocol().usage(_v2_models_client(tree), _V2_SID, [_v2_assistant(1)])
    assert fault is None and usage == TokenUsage(input_tokens=101)
    assert usage.models == ()


def test_v2_usage_untracked_ignores_child_models():
    """A zero total with no completed step is untracked `(None, None)` even
    when a child's model ref is malformed."""
    tree = {_V2_SID: [_v2_children(_v2_modeled("ses_a", _V2_SID, "b/y"))]}
    client = _V2RouteClient(**{_V2_INFO: [_v2_info()], _V2_LIST: [_v2_tree(tree)]})
    assert V2Protocol().usage(client, _V2_SID, [_v2_assistant(None)]) == (None, None)


def test_v2_usage_reads_child_models_off_the_one_token_walk():
    """The models fold costs no request: `usage` makes the session GET and ONE
    descendant walk (a listing per session in the tree), and never fetches a
    child's messages."""
    tree = {
        _V2_SID: [_v2_children(_v2_modeled("ses_a", _V2_SID, _REF_BY))],
        "ses_a": [_v2_children(_v2_modeled("ses_a1", "ses_a", _REF_CZ))],
    }
    client = _v2_models_client(tree)
    usage, fault = V2Protocol().usage(client, _V2_SID, [_v2_assistant(1, model=_REF_AX)])
    assert fault is None and usage is not None and usage.models == ("a/x", "b/y", "c/z")
    assert client.gets == [
        (_V2_INFO, None),
        (_V2_LIST, {"parentID": _V2_SID, "limit": 200}),
        (_V2_LIST, {"parentID": "ses_a", "limit": 200}),
        (_V2_LIST, {"parentID": "ses_a1", "limit": 200}),
    ]


def _assert_split(usage) -> None:
    """The DW-618 invariants: `by_model` sums field-wise to the totals, and
    every key is an observed model or the sentinel."""
    assert usage is not None and usage.by_model is not None
    summed = TokenUsage()
    for each in usage.by_model.values():
        summed.add(each)
    assert summed == usage
    assert set(usage.by_model) <= {*usage.models, UNATTRIBUTED_MODEL}


def test_v1_usage_splits_tokens_per_message_model():
    """DW-618: V1 bills each assistant message's tokens to its
    `"<providerID>/<modelID>"`; a message missing either half is
    unattributed.

    ABLATION: bucket every message under the first model and the split
    names one model."""
    messages = [
        _v1_assistant("anthropic", "claude-sonnet-4-5", output=2),
        _v1_assistant("openai", "gpt-5", cache={"read": 4, "write": 1}),
        _v1_assistant("anthropic", "claude-sonnet-4-5", reasoning=3),
        _v1_assistant("openai", None),
    ]
    usage, fault = V1Protocol().usage(None, "ses_1", messages)
    assert fault is None
    _assert_split(usage)
    assert usage.by_model == {
        "anthropic/claude-sonnet-4-5": TokenUsage(input_tokens=2, output_tokens=5),
        "openai/gpt-5": TokenUsage(input_tokens=1, cache_read_tokens=4, cache_creation_tokens=1),
        UNATTRIBUTED_MODEL: TokenUsage(input_tokens=1),
    }


def test_v2_usage_splits_session_aggregates_per_model():
    """DW-618: a single-model parent's own aggregate bills to that model, and
    each descendant's aggregate to its `model` ref; a child without a ref
    (server default) is unattributed.

    ABLATION: bill the summed usage (parent + children) to the parent's model
    and the split overshoots the totals."""
    tree = {
        _V2_SID: [
            _v2_children(
                _v2_modeled("ses_a", _V2_SID, _REF_BY, input=20),
                _v2_child("ses_b", _V2_SID, input=5),
            )
        ],
        "ses_a": [_v2_children(_v2_modeled("ses_a1", "ses_a", _REF_CZ, output=3))],
    }
    usage, fault = V2Protocol().usage(
        _v2_models_client(tree), _V2_SID, [_v2_assistant(1, model=_REF_AX)]
    )
    assert fault is None
    _assert_split(usage)
    assert usage.by_model == {
        "a/x": TokenUsage(input_tokens=100),
        "b/y": TokenUsage(input_tokens=20),
        "c/z": TokenUsage(output_tokens=3),
        UNATTRIBUTED_MODEL: TokenUsage(input_tokens=5),
    }


def test_v2_usage_multi_model_parent_is_unattributed():
    """A parent whose transcript names two models (a mid-session switch) has
    one aggregate and no per-step split: it bills to the sentinel, while a
    child still bills to its own ref.

    ABLATION: bill the parent to `parent_models[0]` and `a/x` holds it."""
    tree = {_V2_SID: [_v2_children(_v2_modeled("ses_a", _V2_SID, _REF_CZ, input=20))]}
    usage, fault = V2Protocol().usage(
        _v2_models_client(tree),
        _V2_SID,
        [_v2_assistant(1, model=_REF_AX), _v2_assistant(2, model=_REF_BY)],
    )
    assert fault is None
    _assert_split(usage)
    assert usage.by_model == {
        "c/z": TokenUsage(input_tokens=20),
        UNATTRIBUTED_MODEL: TokenUsage(input_tokens=100),
    }


@pytest.mark.parametrize("bad", [None, "a/x", {"id": "x"}], ids=["absent", "string", "half"])
def test_v2_usage_parent_with_an_unreadable_model_ref_is_unattributed(bad):
    """An assistant message whose `model` ref is missing or malformed is still
    in the parent's aggregate, so the one readable model does not own that
    aggregate: it bills to the sentinel (the model list is unchanged).

    ABLATION: bill the parent to the sole model `_v2_models` reads and `a/x`
    holds the whole aggregate."""
    tree = {_V2_SID: [_v2_children()]}
    odd = _v2_assistant(2) if bad is None else _v2_assistant(2, model=bad)
    usage, fault = V2Protocol().usage(
        _v2_models_client(tree), _V2_SID, [_v2_assistant(1, model=_REF_AX), odd]
    )
    assert fault is None
    _assert_split(usage)
    assert usage.models == ("a/x",)
    assert usage.by_model == {UNATTRIBUTED_MODEL: TokenUsage(input_tokens=100)}


def test_v2_usage_split_unknown_without_a_transcript():
    """An unread transcript leaves `models` None, and `by_model` with it."""
    tree = {_V2_SID: [_v2_children(_v2_modeled("ses_a", _V2_SID, _REF_BY, input=1))]}
    usage, fault = V2Protocol().usage(_v2_models_client(tree), _V2_SID, None)
    assert fault is None and usage is not None
    assert usage.by_model is None


def test_v2_usage_split_is_sentinel_only_when_the_transcript_names_none():
    """`models == ()` consults no child ref, so every aggregate — the
    parent's and a well-formed child's — bills to the sentinel."""
    tree = {_V2_SID: [_v2_children(_v2_modeled("ses_a", _V2_SID, _REF_BY, input=7))]}
    usage, fault = V2Protocol().usage(_v2_models_client(tree), _V2_SID, [_v2_assistant(1)])
    assert fault is None
    _assert_split(usage)
    assert usage.by_model == {UNATTRIBUTED_MODEL: TokenUsage(input_tokens=107)}


def test_v2_usage_split_bills_a_malformed_child_ref_to_the_sentinel():
    """A malformed child ref bills that child to the sentinel; the ref stays
    the one `models` fault, with no new one from the split."""
    tree = {_V2_SID: [_v2_children(_v2_modeled("ses_a", _V2_SID, "b/y", input=7))]}
    usage, fault = V2Protocol().usage(
        _v2_models_client(tree), _V2_SID, [_v2_assistant(1, model=_REF_AX)]
    )
    assert fault is not None and fault.stage == "models"
    assert fault.error.startswith("child session ses_a model: TypeError")
    _assert_split(usage)
    assert usage.by_model == {
        "a/x": TokenUsage(input_tokens=100),
        UNATTRIBUTED_MODEL: TokenUsage(input_tokens=7),
    }


def test_v2_capture_stashes_child_models(tmp_path):
    """Through `_capture_usage`, the stashed usage's `models` lists the
    parent's model first and the subagent's after it."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-cap").mkdir(parents=True)
    sess = _v2_sess(_V2_SID)
    sess.client = _V2RouteClient(
        **{
            _V2_MESSAGES: [_v2_page(_v2_assistant(9, model=_REF_AX))],
            _V2_INFO: [_v2_info(input=100)],
            _V2_LIST: [_v2_tree({_V2_SID: [_v2_children(_v2_modeled("ses_a", _V2_SID, _REF_BY))]})],
        }
    )
    handle = SessionHandle(task_id="t-cap", native_id=_V2_SID)

    assert adapter._capture_usage(handle, sess) is not None

    got = adapter.read_usage(SessionResult(status="completed", session_id=_V2_SID))
    assert got is not None and got.models == ("a/x", "b/y")
    assert _lifecycle_lines(adapter, "t-cap") == []


def test_v2_capture_crumbs_partial_models_and_still_stashes(tmp_path):
    """A malformed child model ref costs neither the usage nor the active-child
    check: the full figure is stashed, one `usage-models-partial` row names
    the child, no `usage-capture-failed` row is written, and a still-running
    child is still journaled.

    ABLATION: drop the `usage-models-partial` note in `_capture_usage` and
    the crumb is gone; gate `_note_active_children` on `usage_fault is None`
    again and the `usage-child-active` row is gone."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-cap").mkdir(parents=True)
    sess = _v2_sess(_V2_SID)
    running = {"type": "running"}
    sess.client = _V2RouteClient(
        **{
            _V2_MESSAGES: [_v2_page(_v2_assistant(9, model=_REF_AX))],
            _V2_INFO: [_v2_info(input=100)],
            _V2_LIST: [
                _v2_tree({_V2_SID: [_v2_children(_v2_modeled("ses_a", _V2_SID, "b/y", input=5))]})
            ],
            _V2_ACTIVE: [{"data": {_V2_SID: running, "ses_a": running}}],
        }
    )
    handle = SessionHandle(task_id="t-cap", native_id=_V2_SID)

    assert adapter._capture_usage(handle, sess) is not None

    got = adapter.read_usage(SessionResult(status="completed", session_id=_V2_SID))
    assert got == TokenUsage(input_tokens=105) and got.models == ("a/x",)
    assert _capture_crumbs(adapter) == []
    lines = _lifecycle_lines(adapter, "t-cap")
    (partial,) = [ln for ln in lines if ln["event"] == "usage-models-partial"]
    assert partial["stage"] == "models"
    assert partial["error"] == "child session ses_a model: TypeError: model is str, not an object"
    (active,) = _child_active_crumbs(adapter)
    assert active["event"] == "usage-child-active" and active["sessions"] == ["ses_a"]


def test_v2_transcript_walks_all_pages(tmp_path, v2_fake, monkeypatch):
    """End to end: a history longer than the 200-message page cap is walked
    oldest-first via `cursor.next` until the empty last page, and dumped whole
    as messages.json."""
    monkeypatch.setenv("FAKE_OPENCODE_HISTORY", "450")
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))

    result = adapter.run(
        make_spec(tmp_path, rec, "completed", extra_env={"FAKE_OPENCODE_HISTORY": "450"})
    )

    assert result.status == "completed"
    assert result.transcript_path
    messages = json.loads(Path(result.transcript_path).read_text(encoding="utf-8"))
    assert len(messages) == 450 + 3
    assert [m["id"] for m in messages[:2]] == ["msg_fakehist00000", "msg_fakehist00001"]
    assert [m["type"] for m in messages[-3:]] == ["user", "assistant", "idle"]
    assert len({m["id"] for m in messages}) == len(messages)
    walk = [r for r in read_jsonl(rec / "message_reads.jsonl") if r.get("limit") == "200"]
    assert walk[-4:] == [
        {"order": "asc", "limit": "200"},
        {"cursor": "asc:200", "limit": "200"},
        {"cursor": "asc:400", "limit": "200"},
        {"cursor": "asc:600", "limit": "200"},
    ]
    assert_server_gone(rec)


@pytest.mark.parametrize(
    "pages, fault",
    [
        pytest.param([_v2_page(_v2_assistant(1), next_cursor="c1"), 503], "HTTP 503", id="page-2"),
        pytest.param([{"data": "x"}], "message page is str, not a list", id="malformed"),
        pytest.param([RuntimeError("boom")], "RuntimeError: boom", id="transport"),
        pytest.param(
            [_v2_page(_v2_assistant(1), next_cursor="again")],
            "message history did not end within 1000 pages",
            id="runaway-cursor",
        ),
    ],
)
def test_v2_transcript_fault_is_never_a_partial_history(pages, fault):
    """A page failing mid-walk, a malformed page, or a cursor that never runs
    dry is a fault with no transcript — never the pages read so far."""
    client = _V2RouteClient(**{_V2_MESSAGES: pages})
    assert V2Protocol().transcript(client, _V2_SID) == (None, fault)


def test_v2_effort_sets_model_variant_at_create(tmp_path, v2_fake):
    """V2's prompt has no variant: the effort rides the session's model ref at
    create — checked against the model's variants on `/api/model` — and every
    prompt (the nudge included) inherits it, so no prompt body carries one."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "nudge-then-complete", model="mock/mock-1", effort="high")

    result = adapter.run(spec)

    assert result.status == "completed"
    (session,) = read_jsonl(rec / "sessions.jsonl")
    assert session["body"]["model"] == {"id": "mock-1", "providerID": "mock", "variant": "high"}
    bodies = read_jsonl(rec / "prompts.jsonl")
    assert len(bodies) == 2 and all(set(body) == {"text"} for body in bodies)
    assert_server_gone(rec)


def test_v2_effort_without_model_uses_the_default_model(tmp_path, v2_fake, monkeypatch):
    monkeypatch.setenv("FAKE_OPENCODE_DEFAULT_MODEL", "mock/mock-2")
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(
        tmp_path,
        rec,
        "completed",
        effort="turbo",
        extra_env={"FAKE_OPENCODE_DEFAULT_MODEL": "mock/mock-2"},
    )

    assert adapter.run(spec).status == "completed"
    (session,) = read_jsonl(rec / "sessions.jsonl")
    assert session["body"]["model"] == {"id": "mock-2", "providerID": "mock", "variant": "turbo"}
    assert_server_gone(rec)


def test_v2_no_effort_sends_no_model_ref(tmp_path, v2_fake):
    """Without an effort the create body is unchanged: the policy model rides
    the config, and no model lookup is made."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))

    assert adapter.run(make_spec(tmp_path, rec, "completed", model="mock/mock-1")).status == (
        "completed"
    )
    (session,) = read_jsonl(rec / "sessions.jsonl")
    assert set(session["body"]) == {"title", "location"}
    assert_server_gone(rec)


@pytest.mark.parametrize(
    "model, effort, default, match",
    [
        pytest.param(
            "mock/mock-1",
            "nonsense",
            "mock/mock-1",
            r"effort 'nonsense' is not a variant of mock/mock-1 \(available: low, medium, high\)",
            id="unknown-variant",
        ),
        pytest.param(
            "mock/nope",
            "high",
            "mock/mock-1",
            r"effort 'high' needs the model's variants, but 'mock/nope' is not among",
            id="unknown-model",
        ),
        pytest.param(
            "",
            "high",
            "",
            r"effort 'high' is set but the opencode server has no default model",
            id="no-default-model",
        ),
    ],
)
def test_v2_unusable_effort_fails_the_session_start(
    tmp_path, v2_fake, monkeypatch, model, effort, default, match
):
    """V2 accepts ANY variant at create and only fails the turn at prompt time
    (pinned: `provider.no-route` "Variant unavailable"), so the adapter checks
    the effort against the model's variants first and refuses to start —
    loudly, naming the effort — rather than drop it or burn a result-less turn.

    ABLATION: drop the `spec.effort not in variants` raise and the
    unknown-variant case reddens (the session would start and complete)."""
    monkeypatch.setattr(V2Protocol, "model_settle_s", 0.3)
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(
        tmp_path,
        rec,
        "completed",
        model=model,
        effort=effort,
        extra_env={"FAKE_OPENCODE_DEFAULT_MODEL": default},
    )
    monkeypatch.setenv("FAKE_OPENCODE_DEFAULT_MODEL", default)

    with pytest.raises(OpencodeServerError, match=match):
        adapter.run(spec)

    assert read_jsonl(rec / "sessions.jsonl") == []  # no session was created
    assert adapter._sessions == {}
    assert_server_gone(rec)


def test_v2_zero_token_timeouts_classify_like_v1(tmp_path, v2_fake):
    """DW-364 on V2 end to end: a provider failure that exhausted its retries
    (a completed, token-less step) is a tracked zero → env fault; the step the
    timeout's own interrupt cancelled (`aborted`) is not a measured zero."""
    launcher, rec = v2_fake
    errored = make_adapter(tmp_path / "e", binary=str(launcher))
    result = errored.run(make_spec(tmp_path / "e", rec, "busy-zero-errored", timeout_s=1.5))
    assert result.status == "timeout"
    assert errored.read_usage(result) == TokenUsage()
    assert result.env_fault is True
    assert_server_gone(rec)

    aborted = make_adapter(tmp_path / "a", binary=str(launcher))
    result = aborted.run(make_spec(tmp_path / "a", rec, "busy-zero-aborted", timeout_s=1.5))
    assert result.status == "timeout"
    assert aborted.read_usage(result) is None
    assert result.env_fault is False
    assert_server_gone(rec)


# ------------------------------- OpenCode 2.x (V2) provider faults (env fault)


def test_v2_provider_error_log_classifies_transport_outage(tmp_path, v2_fake):
    """The V2 env-fault path end to end: 2.x logs no provider error to its own
    stdout, so the evidence is the adapter-authored `provider-errors.log` line
    the reader writes for each `session.retry.scheduled`. A turn that only ever
    retries a dead provider times out untracked (no tokens, no completed step —
    the zero-token rule cannot see it) and must still classify, off that file.

    ABLATION: drop `.provider-errors.log` from ENV_FAULT_LOG_SUFFIXES (or stop
    `_note_provider_error` writing) and env_fault reads False."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))

    result = adapter.run(make_spec(tmp_path, rec, "provider-outage", timeout_s=1.5))

    assert result.status == "timeout"
    assert result.result_json is None
    assert adapter.read_usage(result) is None  # untracked: the pattern did this
    assert result.env_fault is True
    assert result.env_fault_evidence.startswith(
        "provider-error event=session.retry.scheduled type=provider.transport"
    )
    logs = tmp_path / "run" / "logs"
    lines = (logs / "t-1.provider-errors.log").read_text(encoding="utf-8").splitlines()
    assert lines == [
        "provider-error event=session.retry.scheduled type=provider.transport status=- "
        f'attempt={n} message="ConnectionRefused: Unable to connect. Is the computer '
        'able to access the url?"'
        for n in (2, 3, 4)
    ]
    # The server log carries nothing (as on the real 2.x); the transcript is
    # never the source.
    assert "provider.transport" not in (logs / "t-1.server.out").read_text(encoding="utf-8")
    events = _lifecycle(tmp_path)
    assert [e["event"] for e in events][-1:] == ["env-fault-classified"]
    assert not [e for e in events if e["event"] == "env-fault-scan-failed"]
    assert_server_gone(rec)


def test_v2_provider_quota_failure_classifies_and_renders(tmp_path, v2_fake):
    """A quota refusal is not retried: the turn fails at once on
    `session.execution.failed`. The provider-errors log carries both frames'
    lines (never the response body), the failure is an environment fault, and
    the transcript shows the prompt and the error as `[bmad]` lines."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))

    result = adapter.run(make_spec(tmp_path, rec, "provider-quota", timeout_s=5.0))

    assert result.status in ("timeout", "stalled", "crashed"), result.status
    assert result.result_json is None
    assert result.env_fault is True
    assert "type=provider.quota status=402" in result.env_fault_evidence
    logs = tmp_path / "run" / "logs"
    lines = (logs / "t-1.provider-errors.log").read_text(encoding="utf-8").splitlines()
    # One pair per failed turn (the result-less turn end is nudged, and the
    # nudged turn fails the same way).
    events = [line.split(" type=")[0] for line in lines]
    assert events and len(events) % 2 == 0
    assert events == [
        "provider-error event=session.step.failed",
        "provider-error event=session.execution.failed",
    ] * (len(events) // 2)
    assert not any("insufficient_quota" in line for line in lines)
    transcript = (logs / "t-1.log").read_text(encoding="utf-8")
    assert "[bmad] user:" in transcript
    assert "Use the bmad-loop-sweep skill now: run it" in transcript
    assert "[bmad] error: provider.quota 402: You exceeded your current quota" in transcript
    assert_server_gone(rec)


def test_v2_failed_execution_ends_the_turn_while_still_listed_active(tmp_path, v2_fake):
    """2.0.27 publishes `session.execution.failed` BEFORE it drops the session
    from `/api/session/active`. The failure is still the turn end — nudged like
    any result-less Stop — never discarded because the busy probe read it
    listed; the heartbeat comments keep the stream fresh, so nothing else
    would recover it before the timeout.

    ABLATION: map `session.execution.failed` back to `error_types` and the run
    sends no nudge and times out."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))

    result = adapter.run(make_spec(tmp_path, rec, "provider-quota-settling", timeout_s=5.0))

    assert result.status != "timeout", result.status
    assert len(prompt_texts(rec)) >= 2  # the failed turn end was nudged
    assert result.env_fault is True
    assert_server_gone(rec)


def test_v2_capture_usage_survives_a_failed_transcript_walk(tmp_path):
    """V2 usage is the `Session.Info` aggregate, a read apart from the
    transcript: a walk that fails on page 2 is crumbed (`stage=fetch`) and no
    transcript is dumped, but the measured usage is still stashed.

    ABLATION: return on the transcript fault unconditionally and nothing is
    stashed."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-cap").mkdir(parents=True)
    sess = _v2_sess(_V2_SID)
    sess.client = _V2RouteClient(
        **{
            _V2_MESSAGES: [_v2_page(_v2_assistant(1), next_cursor="c1"), 503],
            _V2_INFO: [_v2_info(input=7, output=3)],
        }
    )
    handle = SessionHandle(task_id="t-cap", native_id=_V2_SID)

    assert adapter._capture_usage(handle, sess) is None

    assert adapter._usage[_V2_SID].total == 10
    (crumb,) = _capture_crumbs(adapter)
    assert crumb["stage"] == "fetch" and crumb["error"] == "HTTP 503"
    assert not (adapter.tasks_dir / "t-cap" / "messages.json").exists()


def test_v2_capture_usage_zero_without_transcript_stays_untracked(tmp_path):
    """Without the transcript a zero aggregate cannot be told from an in-flight
    first step, so it stays untracked (None) — never a measured zero."""
    adapter = make_adapter(tmp_path)
    (adapter.tasks_dir / "t-cap").mkdir(parents=True)
    sess = _v2_sess(_V2_SID)
    sess.client = _V2RouteClient(**{_V2_MESSAGES: [RuntimeError("boom")], _V2_INFO: [_v2_info()]})
    handle = SessionHandle(task_id="t-cap", native_id=_V2_SID)

    assert adapter._capture_usage(handle, sess) is None

    assert adapter._usage == {}
    (crumb,) = _capture_crumbs(adapter)
    assert crumb["error"] == "RuntimeError: boom"


def test_v2_provider_outage_after_work_is_overruled(tmp_path, v2_fake):
    """#764 on V2: the same outage lines in a session whose Session.Info reports
    tokens already spent are overruled — the session did real work, so it is
    charged like any other failure rather than paused."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))

    result = adapter.run(make_spec(tmp_path, rec, "provider-outage-after-work", timeout_s=1.5))

    assert result.status == "timeout"
    assert adapter.read_usage(result).total > 0
    assert result.env_fault is False
    assert result.env_fault_overruled is not None
    assert "type=provider.transport" in result.env_fault_overruled
    events = _lifecycle(tmp_path)
    assert [e["event"] for e in events][-1:] == ["env-fault-overruled"]
    assert_server_gone(rec)


def test_v2_provider_quota_after_work_is_a_live_sighting(tmp_path, v2_fake):
    """DW-592: a quota frame for this session, seen while it ran, is a LIVE
    usage-limit sighting — class blocked (opencode never retries a quota
    refusal), no reset — so tokens spent before it cannot overrule the env
    fault the way they overrule a tail-only match.

    ABLATION: drop the stamp in `wait_for_completion` and the #764 veto
    overrules the tail match (env_fault False, env_fault_overruled set)."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))

    result = adapter.run(make_spec(tmp_path, rec, "provider-quota-after-work", timeout_s=5.0))

    assert result.status in ("timeout", "stalled", "crashed"), result.status
    assert adapter.read_usage(result).total > 0
    assert result.usage_limited is not None
    assert result.usage_limited.startswith(
        "provider-error event=session.step.failed type=provider.quota status=402"
    )
    assert result.usage_limit_class == USAGE_LIMIT_BLOCKED
    assert result.usage_limit_resets is None
    assert result.env_fault is True
    assert result.env_fault_evidence == result.usage_limited
    assert result.env_fault_overruled is None
    (crumb,) = [e for e in _lifecycle(tmp_path) if e["event"] == "env-fault-classified"]
    assert crumb["usage_limited"] is True
    assert_server_gone(rec)


def test_usage_sighting_counts_only_this_sessions_frames(tmp_path):
    """A child session's quota frame shares the stream but is not this
    session's: no sighting, no provider-errors line. The parent's own frame
    is the sighting, and the first one sticks."""
    adapter = make_adapter(tmp_path)
    sess = _v2_sess()
    sess.lifecycle_task = "t-1"
    sess.provider_errors_path = tmp_path / "t-1.provider-errors.log"
    sess.provider_errors_path.touch()

    def quota(session_id: str, message: str) -> dict:
        return _v2_frame(
            "session.execution.failed",
            sessionID=session_id,
            error={"type": "provider.quota", "status": 402, "message": message},
        )

    adapter._dispatch_sse(sess, quota("ses_child", "child"))
    assert sess.usage_sighting is None
    assert sess.provider_errors_path.read_bytes() == b""

    adapter._dispatch_sse(sess, quota("ses_parent", "first"))
    adapter._dispatch_sse(sess, quota("ses_parent", "second"))
    assert sess.usage_sighting == (
        "provider-error event=session.execution.failed type=provider.quota status=402 "
        'attempt=- message="first"',
        USAGE_LIMIT_BLOCKED,
    )


@pytest.mark.parametrize("status", ["aborted", "over_budget"])
def test_usage_sighting_is_not_stamped_outside_env_fault_statuses(tmp_path, status):
    """Only an ENV_FAULT_STATUSES result reaches `_classify_env_fault` and its
    usage-limit pause, so a sighting followed by an aborted or over_budget
    result stamps nothing: the field would journal a pause that never happens.

    ABLATION: drop the status gate in `wait_for_completion` and the sighting
    lands on these results."""
    adapter = make_adapter(tmp_path)
    sess = _v2_sess()
    sess.usage_sighting = ("provider-error event=x type=provider.quota", USAGE_LIMIT_BLOCKED)
    adapter._sessions["t-1"] = sess
    adapter._teardown = lambda _sess: None  # no real server behind the session
    adapter._wait_loop = lambda handle, spec: SessionResult(status=status)

    result = adapter.wait_for_completion(
        SessionHandle(task_id="t-1", native_id="ses_parent"), _timeout_spec(tmp_path)
    )

    assert result.status == status
    assert result.usage_limited is None
    assert result.usage_limit_class is None


def test_rate_limit_and_transport_frames_are_no_sighting(tmp_path):
    """Only the profile's usage lists make a sighting: a retried rate limit or
    a transport fault stays an ordinary env fault (subject to the veto)."""
    adapter = make_adapter(tmp_path)
    sess = _v2_sess()
    sess.provider_errors_path = tmp_path / "t-1.provider-errors.log"
    for error_type in ("provider.rate-limit", "provider.transport"):
        adapter._dispatch_sse(
            sess,
            _v2_frame(
                "session.retry.scheduled",
                sessionID="ses_parent",
                attempt=2,
                error={"type": error_type, "status": 429, "message": "quota"},
            ),
        )
    assert sess.usage_sighting is None
    assert len(sess.provider_errors_path.read_text(encoding="utf-8").splitlines()) == 2


def test_provider_errors_log_is_created_at_spawn_on_v1(tmp_path, fake_opencode):
    """Every protocol creates the provider-errors log at spawn — V1 never writes
    a line to it — so a healthy V1 session's scan reads an empty file (a clean
    answer), never a missing one (a read-fault crumb)."""
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))

    result = adapter.run(make_spec(tmp_path, rec, "busy-forever", timeout_s=1.5))

    assert result.status == "timeout"
    assert result.env_fault is False
    assert (tmp_path / "run" / "logs" / "t-1.provider-errors.log").read_bytes() == b""
    assert not [e for e in _lifecycle(tmp_path) if e["event"] == "env-fault-scan-failed"]
    assert_server_gone(rec)


def test_stale_provider_errors_log_is_dropped_at_session_start(tmp_path, v2_fake):
    """The pause loop `test_env_fault_log_is_dropped_at_session_start` guards
    against, for the second scanned file: a re-armed run reusing a task id must
    not classify off the PREVIOUS cycle's provider-error line."""
    launcher, rec = v2_fake
    adapter = make_adapter(tmp_path, binary=str(launcher))
    stale = tmp_path / "run" / "logs" / "t-1.provider-errors.log"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text(
        "provider-error event=session.retry.scheduled type=provider.transport status=- "
        'attempt=1 message="stale"\n',
        encoding="utf-8",
    )

    result = adapter.run(make_spec(tmp_path, rec, "busy-forever", timeout_s=1.5))

    assert result.status == "timeout"
    assert result.env_fault is False, f"classified off a stale log: {result.env_fault_evidence}"
    assert stale.read_bytes() == b""


def test_provider_error_write_failure_is_crumbed_once(tmp_path):
    """A lost provider-error line is a lost classification, so the reader's
    append failing is visible — one `provider-errors-write-failed` crumb per
    session — and never kills the reader or the queue put behind it."""
    adapter = make_adapter(tmp_path)
    sess = _v2_sess()
    sess.lifecycle_task = "t-1"
    sess.provider_errors_path = tmp_path / "missing-dir" / "t-1.provider-errors.log"
    failed = _v2_frame(
        "session.execution.failed",
        sessionID="ses_parent",
        error={"type": "provider.transport", "message": "down"},
    )

    adapter._dispatch_sse(sess, failed)
    adapter._dispatch_sse(sess, failed)

    assert [sess.events.get_nowait(), sess.events.get_nowait()] == ["idle", "idle"]
    crumbs = [e for e in _lifecycle(tmp_path) if e["event"] == "provider-errors-write-failed"]
    assert len(crumbs) == 1
    assert crumbs[0]["frame"] == "session.execution.failed"
    assert crumbs[0]["error"].startswith("FileNotFoundError: ")


def test_e2e_spawn_retry_survives_one_early_death(tmp_path, fake_opencode):
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "completed", extra_env={"FAKE_OPENCODE_START_FAILURES": "1"})

    result = adapter.run(spec)

    assert result.status == "completed"
    assert int((rec / "start-count").read_text(encoding="utf-8")) == 2
    assert_server_gone(rec)


def test_e2e_spawn_gives_up_after_attempts(tmp_path, fake_opencode):
    """The give-up error has to point at the file that actually holds the
    diagnostics. Server stdout is redirected to <task>.server.out, so naming
    <task>.log — which now carries only the SSE-rendered transcript, and is
    EMPTY when the server never got far enough to stream anything — would send
    an operator to a blank file on every failed spawn."""
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "completed", extra_env={"FAKE_OPENCODE_START_FAILURES": "99"})
    logs = tmp_path / "run" / "logs"

    with pytest.raises(OpencodeServerError, match="after 3 attempts") as excinfo:
        adapter.run(spec)

    assert adapter._sessions == {}
    message = str(excinfo.value)
    assert str(logs / "t-1.server.out") in message
    assert str(logs / "t-1.log") not in message
    # and the path it names holds the goods: every attempt appended to one
    # server log, so all 3 spawns' stdout is there to read
    server_out = (logs / "t-1.server.out").read_text(encoding="utf-8")
    assert server_out.count("FAKE_STDOUT_CANARY") == 3
    # the transcript is the file that would have been useless here
    assert (logs / "t-1.log").read_bytes() == b""


_DB_DOWNGRADE_LINE = (
    "Error: Unexpected error, check log file at /x/opencode.log for more details\n"
    "Database is not empty and has no session table"
)


def test_e2e_spawn_give_up_names_the_v1_db_downgrade_cause(tmp_path, fake_opencode):
    """DW-544: a 1.x server dying at startup on a database a 2.x server created
    gets a give-up error naming that database and the remedy, not just rc=1.

    ABLATION: make `_startup_death_cause` return "" and this reddens."""
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    data_home = tmp_path / "xdg-data"
    spec = make_spec(
        tmp_path,
        rec,
        "completed",
        extra_env={
            "FAKE_OPENCODE_START_FAILURES": "99",
            "FAKE_OPENCODE_START_FAILURE_LINE": _DB_DOWNGRADE_LINE,
            "XDG_DATA_HOME": str(data_home),
        },
    )

    with pytest.raises(OpencodeServerError, match="after 3 attempts") as excinfo:
        adapter.run(spec)

    message = str(excinfo.value)
    assert "rc=1 during startup" in message
    assert str(tmp_path / "run" / "logs" / "t-1.server.out") in message
    assert str(data_home / "opencode" / "opencode.db") in message
    assert "Database is not empty and has no session table" in message
    assert "move that file aside" in message
    assert "docs/setup-guide.md#opencode-versions" in message


def test_e2e_spawn_give_up_without_the_marker_names_no_db_cause(tmp_path, fake_opencode):
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "completed", extra_env={"FAKE_OPENCODE_START_FAILURES": "99"})

    with pytest.raises(OpencodeServerError, match="after 3 attempts") as excinfo:
        adapter.run(spec)

    message = str(excinfo.value)
    assert message.rstrip().endswith("t-1.server.out")
    assert "opencode.db" not in message
    assert "setup-guide" not in message


def test_startup_death_cause_crumbs_an_unreadable_server_log(tmp_path):
    """An unreadable log degrades visibly — a `server-log-unread` crumb — and
    reads as no cause, so the generic give-up message stands.

    ABLATION: drop the `_note_lifecycle` call and this reddens."""
    adapter = make_adapter(tmp_path)
    missing = tmp_path / "run" / "logs" / "gone.server.out"

    assert adapter._startup_death_cause("t-1", missing, {}, 0) == ""

    crumbs = [e for e in _lifecycle(tmp_path) if e["event"] == "server-log-unread"]
    assert len(crumbs) == 1
    assert crumbs[0]["path"] == str(missing)
    assert crumbs[0]["error"].startswith("FileNotFoundError: ")


@pytest.mark.parametrize(
    "env, expected",
    [
        pytest.param(
            {"XDG_DATA_HOME": "/d", "HOME": "/h"}, Path("/d/opencode/opencode.db"), id="xdg"
        ),
        pytest.param(
            {"XDG_DATA_HOME": "", "HOME": "/h"},
            Path("/h/.local/share/opencode/opencode.db"),
            id="home",
        ),
    ],
)
def test_opencode_db_path_follows_the_spawn_env(env, expected):
    assert opencode_http._opencode_db_path(env) == expected


def test_opencode_db_path_falls_back_to_the_user_home():
    """No XDG_DATA_HOME and no HOME (the usual Windows env): `Path.home()`."""
    expected = Path.home() / ".local" / "share" / "opencode" / "opencode.db"
    assert opencode_http._opencode_db_path({}) == expected


def test_spawn_give_up_skips_the_db_cause_on_v2(tmp_path, monkeypatch):
    """The downgrade refusal is a 1.x startup death; a V2 spawn never reads it."""
    adapter = make_adapter(tmp_path)

    class _DeadProcess:
        returncode = 1

        def poll(self):
            return 1

    def fake_popen(_argv, stdout, **_kw):
        stdout.write(_DB_DOWNGRADE_LINE.encode() + b"\n")
        stdout.flush()
        return _DeadProcess()

    monkeypatch.setattr(opencode_http.shutil, "which", lambda name: f"/resolved/{name}")
    monkeypatch.setattr(opencode_http.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(adapter, "_protocol_for", lambda _resolved: (V2Protocol(), (2, 0, 27)))
    monkeypatch.setattr(adapter, "_await_healthy", lambda _sess: False)
    spec = SessionSpec(task_id="t", role="triage", prompt="p", cwd=tmp_path)
    with pytest.raises(OpencodeServerError) as excinfo:
        adapter._spawn_server(spec)
    assert "rc=1" in str(excinfo.value)
    assert "opencode.db" not in str(excinfo.value)


@pytest.mark.parametrize("marker_on_final", [False, True], ids=["earlier-only", "final"])
def test_spawn_give_up_reads_the_db_cause_from_the_final_attempt_only(
    tmp_path, monkeypatch, marker_on_final
):
    """Every attempt appends to one server log, so the diagnosis must read only
    the final attempt's output: a downgrade refusal an earlier attempt logged
    never explains a later, different death. The `final` row is the control.

    ABLATION: seek from 0 instead of the attempt offset in `_startup_death_cause`
    and the `earlier-only` row reddens."""
    adapter = make_adapter(tmp_path)
    calls = 0

    class _DeadProcess:
        returncode = 1

        def poll(self):
            return 1

    def fake_popen(_argv, stdout, **_kw):
        nonlocal calls
        calls += 1
        final = calls == opencode_http.SPAWN_ATTEMPTS
        line = _DB_DOWNGRADE_LINE if (calls == 1 or (final and marker_on_final)) else "boom"
        stdout.write(line.encode() + b"\n")
        stdout.flush()
        return _DeadProcess()

    monkeypatch.setattr(opencode_http.shutil, "which", lambda name: f"/resolved/{name}")
    monkeypatch.setattr(opencode_http.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(adapter, "_protocol_for", lambda _resolved: (V1Protocol(), (1, 14, 0)))
    monkeypatch.setattr(adapter, "_await_healthy", lambda _sess: False)
    spec = SessionSpec(task_id="t", role="triage", prompt="p", cwd=tmp_path)
    with pytest.raises(OpencodeServerError) as excinfo:
        adapter._spawn_server(spec)
    assert calls == opencode_http.SPAWN_ATTEMPTS
    assert ("opencode.db" in str(excinfo.value)) is marker_on_final


def test_spawn_open_failure_closes_the_sinks_already_open(tmp_path, fake_opencode, monkeypatch):
    """A failing sink `open()` must not strand the sinks opened before it.

    All three sinks open ABOVE the retry loop's try/except, so an `open()` that
    fails partway — ENOSPC, EMFILE, a permission race — propagates straight out
    of `_spawn_server` without ever reaching the loop's handler. Only the guard
    around the opens themselves can close what was already handed out; without
    it those handles stay open for as long as the propagating traceback keeps
    this frame alive. One sink had nothing to leak here; three do.
    """
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(tmp_path, rec, "completed")
    opened: dict = {}
    real_open = Path.open

    def flaky_open(self, *args, **kwargs):
        # the LAST of the three sinks to open — so .log and .sse.jsonl are both
        # already live when it blows up
        if self.name.endswith(".server.out"):
            raise OSError(28, "No space left on device")
        fh = real_open(self, *args, **kwargs)
        opened[self.name] = fh
        return fh

    monkeypatch.setattr(Path, "open", flaky_open)

    with pytest.raises(OSError, match="No space left"):
        adapter._spawn_server(spec)

    # both earlier sinks were opened, and both were closed on the way out
    assert set(opened) >= {"t-1.log", "t-1.sse.jsonl"}, sorted(opened)
    still_open = [name for name, fh in opened.items() if not fh.closed]
    assert still_open == [], f"leaked sink handles: {still_open}"


def test_close_spawn_sinks_survives_a_failing_close(tmp_path):
    """A close that raises must not displace the failure being reported.

    Both callers are already reporting something worse — one is mid-`raise`, the
    other is about to raise `OpencodeServerError` — so an OSError from a
    flush-on-close would replace the real diagnosis. It must also not strand the
    sinks after it in the loop.
    """
    adapter = make_adapter(tmp_path)
    closed = []

    class _Fh:
        def __init__(self, name, boom=False):
            self.name, self._boom = name, boom

        def close(self):
            closed.append(self.name)
            if self._boom:
                raise OSError(5, "Input/output error")

    # the FIRST sink fails to close: an unguarded loop would propagate here and
    # never reach the other two
    adapter._close_spawn_sinks(_Fh("log", boom=True), _Fh("server"), _Fh("event"))

    assert closed == ["log", "server", "event"]
    # and None (sse_trace off, or the sink whose open was the failure) is skipped
    adapter._close_spawn_sinks(_Fh("log2"), None, None)
    assert closed[-1] == "log2"


# --------------------------------------------- OpencodeDevAdapter (Phase 4)
#
# Dev/review sessions run the generic bmad-dev-auto skill, which writes NO
# result.json: the outcome lives in the terminal spec it leaves on disk,
# synthesized via devcontract by _DevSynthesisMixin — the same machinery
# GenericDevAdapter uses, composed over the HTTP transport.

_DONE_SPEC = (
    "---\nstatus: done\nbaseline_revision: abc123\n---\n\n"
    "## Auto Run Result\n\nStatus: done\nImplemented.\n"
)


def make_dev_adapter(
    tmp_path: Path, binary: str = "opencode", **kwargs
) -> tuple[OpencodeDevAdapter, Path]:
    impl = tmp_path / "impl"
    impl.mkdir(exist_ok=True)
    # project root == tmp_path so rebased(spec.cwd=tmp_path) is a no-op: these
    # sessions run in place, where cwd == the project root.
    paths = ProjectPaths(
        project=tmp_path,
        implementation_artifacts=impl,
        planning_artifacts=tmp_path / "plan",
    )
    adapter = OpencodeDevAdapter(
        run_dir=tmp_path / "run",
        policy=kwargs.pop("policy", _policy()),
        profile=get_profile("opencode"),
        binary=binary,
        paths=paths,
        **kwargs,
    )
    return _shrink_timing(adapter), impl


def make_dev_spec(
    tmp_path: Path,
    rec: Path,
    scenario: str,
    spec_path: Path,
    spec_text: str = _DONE_SPEC,
    story_key: str = "3-1",
    task_id: str = "3-1-dev-1",
    timeout_s: float = 30.0,
    extra_env: dict | None = None,
) -> SessionSpec:
    env = {
        "FAKE_OPENCODE_SCENARIO": scenario,
        "FAKE_OPENCODE_DIR": str(rec),
        # Deliberately NO FAKE_OPENCODE_RESULT_PATH: the dev skill writes no
        # result.json, and the dev adapter must never lean on one.
        "FAKE_OPENCODE_SPEC_PATH": str(spec_path),
        "FAKE_OPENCODE_SPEC_TEXT": spec_text,
        "BMAD_LOOP_STORY_KEY": story_key,
        **(extra_env or {}),
    }
    return SessionSpec(
        task_id=task_id,
        role="dev",
        prompt=f"/bmad-dev-auto {story_key}",
        cwd=tmp_path,
        env=env,
        timeout_s=timeout_s,
        stall_nudges_cap=6,
    )


def test_dev_knobs_configured(tmp_path):
    """_configure_dev_knobs over the HTTP knob names: no result-contract stop
    nudges (the skill writes no result.json), stall grace + wake budget from
    policy — same contract as GenericDevAdapter."""
    adapter, _ = make_dev_adapter(
        tmp_path, policy=_policy(dev_stall_grace_s=123, dev_stall_nudges=4)
    )
    assert adapter._stop_nudges == 0
    assert adapter._stall_grace_s == 123.0
    assert adapter._stall_nudges == 4


def test_dev_probe_alive_never_none(tmp_path):
    """The post-kill liveness seam: poll() on the retained Popen handle is
    always answerable (True/False), never the tri-state unknown a tmux probe
    can hit — and a task with no retained process owns nothing alive."""

    class _Proc:
        def __init__(self, rc):
            self._rc = rc

        def poll(self):
            return self._rc

    adapter, _ = make_dev_adapter(tmp_path)
    handle = SessionHandle(task_id="t", native_id="ses_x")
    assert adapter._probe_alive(handle) is False  # never spawned
    adapter._server_procs["t"] = _Proc(None)
    assert adapter._probe_alive(handle) is True  # kill silently failed: keep verdict
    adapter._server_procs["t"] = _Proc(0)
    assert adapter._probe_alive(handle) is False


def test_dev_result_json_ignores_result_file(tmp_path):
    """MRO pin: _DevSynthesisMixin's spec synthesis shadows the core adapter's
    result.json read-back — a stray result.json with no spec on disk is not a
    dev result."""
    adapter, _ = make_dev_adapter(tmp_path)
    task_dir = adapter.tasks_dir / "3-1-dev-1"
    task_dir.mkdir(parents=True)
    (task_dir / "result.json").write_text('{"ok": true}', encoding="utf-8")
    spec = SessionSpec(
        task_id="3-1-dev-1",
        role="dev",
        prompt="/bmad-dev-auto 3-1",
        cwd=tmp_path,
        env={"BMAD_LOOP_STORY_KEY": "3-1"},
    )
    handle = SessionHandle(task_id="3-1-dev-1", native_id="ses_x")
    assert adapter._result_json(handle, spec, wait=False) is None


def test_e2e_dev_synthesizes_terminal_spec(tmp_path, fake_opencode):
    launcher, rec = fake_opencode
    adapter, impl = make_dev_adapter(tmp_path, binary=str(launcher))
    spec = make_dev_spec(tmp_path, rec, "completed", impl / "spec-3-1-foo.md")

    result = adapter.run(spec)

    assert result.status == "completed"
    rj = result.result_json
    assert rj["workflow"] == "auto-dev"
    assert rj["status"] == "done"
    assert rj["baseline_commit"] == "abc123"  # mapped from baseline_revision
    assert rj["story_key"] == "3-1"
    assert rj["escalations"] == []
    assert "post_kill_reconciled" not in rj  # vouched by the idle, not rescued
    # transport parity with the classic path: usage, template, teardown
    assert adapter.read_usage(result) == TokenUsage(
        input_tokens=100, output_tokens=55, cache_read_tokens=7, cache_creation_tokens=3
    )
    assert prompt_texts(rec) == ["Use the bmad-dev-auto skill now: 3-1"]
    assert adapter._sessions == {}
    assert_server_gone(rec)


def test_e2e_dev_retained_park_marker_is_not_reowned_by_unrelated_rewrite(tmp_path, fake_opencode):
    """The HTTP transport also captures marker provenance before prompting."""
    launcher, rec = fake_opencode
    adapter, impl = make_dev_adapter(tmp_path, binary=str(launcher))
    spec_path = impl / "spec-3-1-foo.md"
    parked = (
        "---\nstatus: awaiting-operator\nbaseline_revision: abc123\n"
        "operator_actions:\n  - publish the TXT record\n---\n\n# Story\n\n"
        "## Auto Run Result\n\nStatus: awaiting-operator\nParked.\n"
    )
    spec_path.write_text(parked)
    spec = make_dev_spec(
        tmp_path,
        rec,
        "completed",
        spec_path,
        spec_text=parked.replace("# Story", "# Story\n\nUnrelated session edit."),
    )

    result = adapter.run(spec)

    assert result.status == "completed"
    assert result.result_json["status"] == "awaiting-operator"
    assert result.result_json["park_asserted"] is False
    assert_server_gone(rec)


def test_e2e_dev_stories_mode_resolves_by_id(tmp_path, fake_opencode, monkeypatch):
    """Folder+id dispatch (BMAD_LOOP_SPEC_FOLDER): the story spec is resolved
    at its deterministic id-keyed path — never via the mtime scan."""
    launcher, rec = fake_opencode
    adapter, impl = make_dev_adapter(tmp_path, binary=str(launcher))

    def boom(*a, **k):
        raise AssertionError("stories mode must not call the mtime scan")

    monkeypatch.setattr(generic.devcontract, "find_result_artifact", boom)
    spec = make_dev_spec(
        tmp_path,
        rec,
        "completed",
        tmp_path / "epic" / "stories" / "1-foo.md",
        story_key="1",
        task_id="1-dev-1",
        extra_env={"BMAD_LOOP_SPEC_FOLDER": "epic"},
    )

    result = adapter.run(spec)

    assert result.status == "completed"
    assert result.result_json["status"] == "done"
    assert result.result_json["story_key"] == "1"
    assert_server_gone(rec)


def test_e2e_dev_post_kill_rescue(tmp_path, fake_opencode):
    """#61 over HTTP: the turn wrote its terminal spec but its idle was never
    seen (the fake stays busy forever), so the loop times out — a verdict
    reached under a live server, where the artifact is advisory (#48/#53).
    run()'s kill settles the liveness question; _post_kill_reconcile re-probes
    the now-dead server process and rescues the self-consistent done spec."""
    launcher, rec = fake_opencode
    adapter, impl = make_dev_adapter(tmp_path, binary=str(launcher))
    spec = make_dev_spec(tmp_path, rec, "busy-forever", impl / "spec-3-1-foo.md", timeout_s=1.5)

    result = adapter.run(spec)

    assert result.status == "completed"
    assert result.result_json["status"] == "done"
    assert result.result_json["post_kill_reconciled"] is True
    assert_server_gone(rec)


# ------------------------------------- _server_procs retention bound (DW-106)
#
# `_server_procs` retains a live `subprocess.Popen` per task past kill(), so an
# entry per completed session pinned one for the adapter's lifetime. It is the
# one per-task store `_DevSynthesisMixin` cannot reach, so OpencodeDevAdapter
# overrides the mixin's `_evict_task_state` seam and delegates up; `run()`'s
# `finally` is still provably past `_post_kill_reconcile`, which base `run()`
# calls INSIDE the call the mixin's `try` wraps. Ablation note: absence alone is
# a weak assertion here — `_probe_alive` reads a missing key as "never spawned"
# and answers False, exactly what a dead process answers — so the ordering row
# asserts the entry is PRESENT at probe time, not just the verdict.


def test_e2e_dev_run_evicts_the_retained_server_proc(tmp_path, fake_opencode):
    """The bound itself: a normal completed session leaves no process handle behind.

    Also pins the override's `super()._evict_task_state(task_id)` delegation. The
    override is the ONLY `_evict_task_state` on this transport's MRO, so dropping
    that call bounds `_server_procs` while every mixin-owned store leaks here —
    a regression no generic-adapter row can see."""
    launcher, rec = fake_opencode
    adapter, impl = make_dev_adapter(tmp_path, binary=str(launcher))
    spec = make_dev_spec(tmp_path, rec, "completed", impl / "spec-3-1-foo.md")

    result = adapter.run(spec)

    assert result.status == "completed"
    assert adapter._server_procs == {}
    # the delegation up the MRO really happened: all four mixin stores evicted too
    assert spec.task_id not in adapter._launch_auto_run_results
    assert spec.task_id not in adapter._fm_fallback_obs
    assert spec.task_id not in adapter._fm_transition_obs
    assert spec.task_id not in adapter._contract_nudge_sent
    assert_server_gone(rec)


def test_e2e_dev_server_proc_outlives_the_post_kill_probe(tmp_path, fake_opencode):
    """Eviction must land after the LAST in-lifecycle reader: `_post_kill_reconcile`
    settles liveness through `_probe_alive`, which answers from this very store.
    Records that the entry was still present when the rescue probed, and the
    verdict it computed from it."""
    launcher, rec = fake_opencode
    adapter, impl = make_dev_adapter(tmp_path, binary=str(launcher))
    spec = make_dev_spec(tmp_path, rec, "busy-forever", impl / "spec-3-1-foo.md", timeout_s=1.5)

    probes: list[tuple[bool, bool | None]] = []
    real_probe = adapter._probe_alive

    def recording(handle):
        verdict = real_probe(handle)
        probes.append((handle.task_id in adapter._server_procs, verdict))
        return verdict

    adapter._probe_alive = recording

    result = adapter.run(spec)

    # present at probe time, and provably dead -> the rescue was allowed to run
    assert probes == [(True, False)]
    assert result.status == "completed"
    assert result.result_json["post_kill_reconciled"] is True
    assert adapter._server_procs == {}
    assert_server_gone(rec)


def test_e2e_dev_run_evicts_the_server_proc_when_wait_raises(tmp_path, fake_opencode):
    """The store DW-106 is actually about is a live `Popen`, and an operator stop is
    exactly when it leaks: a raising `wait_for_completion` never reaches
    `_post_kill_reconcile`, so only the `finally` covers it. base `run()`'s inner
    `finally` still tears the server down; the mixin's outer `finally` drops the
    handle to it, and the original exception reaches the caller unchanged."""
    launcher, rec = fake_opencode
    adapter, impl = make_dev_adapter(tmp_path, binary=str(launcher))
    spec = make_dev_spec(tmp_path, rec, "completed", impl / "spec-3-1-foo.md")

    started: list[bool] = []

    def raising(handle, running_spec):
        # the launch really happened: there is a live process handle to leak
        started.append(running_spec.task_id in adapter._server_procs)
        raise RuntimeError("stop requested")

    adapter.wait_for_completion = raising

    with pytest.raises(RuntimeError, match="stop requested"):
        adapter.run(spec)

    assert started == [True]
    assert "3-1-dev-1" not in adapter._server_procs
    assert_server_gone(rec)


def test_e2e_dev_run_evicts_only_the_returning_task_ids_server_proc(tmp_path, fake_opencode):
    """Scoped to `spec.task_id`: another dev session in flight on the same adapter
    keeps its handle, so its own post-kill reconcile can still settle liveness."""
    launcher, rec = fake_opencode
    adapter, impl = make_dev_adapter(tmp_path, binary=str(launcher))

    class _Proc:
        def poll(self):
            return None  # still running

    adapter._server_procs["3-2-dev-1"] = _Proc()
    spec = make_dev_spec(tmp_path, rec, "completed", impl / "spec-3-1-foo.md")

    result = adapter.run(spec)

    assert result.status == "completed"
    assert "3-1-dev-1" not in adapter._server_procs
    # the survivor is still usable, not merely present
    other = SessionHandle(task_id="3-2-dev-1", native_id="ses_y")
    assert adapter._probe_alive(other) is True
    assert_server_gone(rec)


def test_e2e_dev_wait_loop_drives_observe_tick(tmp_path, fake_opencode, monkeypatch):
    """Cross-adapter parity (#276 M2): the OpenCode wait loop invokes _observe_tick
    from its heartbeat-throttled block, exactly as the generic adapter does. The
    first tick always fires (last_heartbeat is None), so any run drives the hook —
    with this session's handle and the very spec that was dispatched. OpencodeDev-
    Adapter shares _DevSynthesisMixin, so the observation seam is live over HTTP."""
    launcher, rec = fake_opencode
    adapter, impl = make_dev_adapter(tmp_path, binary=str(launcher))
    spec = make_dev_spec(tmp_path, rec, "completed", impl / "spec-3-1-foo.md")

    seen: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        adapter, "_observe_tick", lambda handle, s: seen.append((handle.task_id, s is spec))
    )

    result = adapter.run(spec)

    assert result.status == "completed"
    assert seen and all(tid == "3-1-dev-1" and same for tid, same in seen)
    assert_server_gone(rec)


# --------------------------------------------------------------- env fault (#194)
# The HTTP adapter went without env-fault classification entirely while the tmux
# adapter had it, because the hook was implemented on GenericAdapter rather than
# shared — so a 5-hour provider quota outage read as three healthy stories timing
# out and burned their retry budgets. The classifier now lives in EnvFaultMixin;
# these tests assert this adapter actually inherits it, which is the regression
# that matters (the mechanics themselves are covered in test_generic_tmux.py).
#
# This adapter's log is the `opencode serve` process's own stdout/stderr, not a
# tmux pane capture, so the lines below keep the server's logfmt SHAPE and the
# provider's verbatim AI_APICallError text (that text is what the patterns key
# on) — but every session/run identifier is a synthetic stand-in, not the real
# one from the outage, which came from a private client project's run.
_EF_TASK = "17-1b-dev-1"

_QUOTA_LINE = (
    'timestamp=2026-07-26T13:12:53.262Z level=ERROR run=fake0001 message="stream error" '
    "providerID=zai-coding-plan modelID=glm-5.2 session.id=ses_fake0000000000000000000001 "
    'small=false agent=general mode=subagent error.error="AI_APICallError: Usage limit '
    'reached for 5 hour. Your limit will reset at 2026-07-26 22:49:46"'
)
_SOCKET_LINE = (
    'timestamp=2026-07-26T22:52:57.193Z level=ERROR run=fake0002 message="stream error" '
    'providerID=zai-coding-plan modelID=glm-5.2 error.error="AI_APICallError: Cannot '
    'connect to API: The socket connection was closed unexpectedly."'
)


def _ef_classify(adapter, status, *, result_json=None, task_id=_EF_TASK):
    handle = SessionHandle(task_id=task_id, native_id=task_id)
    spec = SessionSpec(task_id=task_id, role="dev", prompt="/x", cwd=adapter.run_dir)
    return adapter._classify_env_fault(
        handle, spec, SessionResult(status=status, result_json=result_json)
    )


def _write_ef_log(adapter, text: str, task_id: str = _EF_TASK) -> None:
    """Writes to whatever file the adapter actually scans, not a hardcoded name.

    These unit tests are deliberately blind to WHICH file that is — asserting the
    suffix here would just restate the implementation. Pinning the wiring is
    test_e2e_env_fault_classified_through_run's job, and it is the only thing that
    caught the scan pointing at the wrong file after <task_id>.log became the
    conversation transcript.

    The other scanned files are created empty, as the spawn creates them: a
    missing one is a read fault (crumbed), not the clean answer these tests
    are about."""
    for scanned in adapter._env_fault_log_paths(task_id):
        scanned.touch()
    adapter._env_fault_log_path(task_id).write_text(text, encoding="utf-8")


@pytest.mark.parametrize("line", [_QUOTA_LINE, _SOCKET_LINE])
def test_opencode_classifies_provider_quota_as_env_fault(tmp_path, line):
    """The headline regression: a timed-out session whose server log carries the
    provider's refusal is an environment fault, not a failed story attempt."""
    adapter = make_adapter(tmp_path)
    _write_ef_log(adapter, f"listening on 127.0.0.1\n{line}\ncleanup prune=7.days\n")
    result = _ef_classify(adapter, "timeout")
    assert result.env_fault is True
    assert result.status == "timeout"  # the verdict string is unchanged
    assert "AI_APICallError" in result.env_fault_evidence


def test_opencode_env_fault_overruled_by_nonzero_usage(tmp_path):
    """#764 on the HTTP transport: a provider refusal in the server log of a
    session whose tracked usage is nonzero is overruled — the session did real
    work, so it is charged and retried rather than paused."""
    adapter = make_adapter(tmp_path)
    adapter.read_usage = lambda r: TokenUsage(output_tokens=12)
    _write_ef_log(adapter, _QUOTA_LINE + "\n")
    result = _ef_classify(adapter, "timeout")
    assert result.env_fault is False
    assert result.env_fault_evidence is None
    assert result.env_fault_overruled is not None
    assert "Usage limit reached" in result.env_fault_overruled
    events = [
        json.loads(line)
        for line in (adapter.tasks_dir / _EF_TASK / "session-lifecycle.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert [e["event"] for e in events] == ["env-fault-overruled"]
    assert events[0]["tokens"] == 12


def test_opencode_env_fault_writes_lifecycle_breadcrumb(tmp_path):
    adapter = make_adapter(tmp_path)
    _write_ef_log(adapter, _QUOTA_LINE + "\n")
    _ef_classify(adapter, "timeout")
    events = [
        json.loads(line)
        for line in (adapter.tasks_dir / _EF_TASK / "session-lifecycle.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert [e["event"] for e in events] == ["env-fault-classified"]
    assert events[0]["status"] == "timeout"
    assert "Usage limit reached" in events[0]["evidence"]


def test_opencode_healthy_timeout_is_not_an_env_fault(tmp_path):
    """The other half: an ordinary timeout whose log holds only normal server
    chatter stays a real dev attempt. Classifying this would let a genuinely
    stuck story pause the run forever instead of retrying."""
    adapter = make_adapter(tmp_path)
    _write_ef_log(
        adapter,
        "timestamp=2026-07-26T15:45:39.732Z level=INFO message=stream "
        "providerID=zai-coding-plan modelID=glm-5.2\ncleanup prune=7.days\n",
    )
    result = _ef_classify(adapter, "timeout")
    assert result.env_fault is False
    assert result.env_fault_evidence is None


def test_opencode_env_fault_skips_completed_and_result_bearing(tmp_path):
    """`completed` never reaches the scan, and a result-bearing verdict is a
    session that did real work — a reconcile upgrade must not be re-classified."""
    adapter = make_adapter(tmp_path)
    _write_ef_log(adapter, _QUOTA_LINE + "\n")
    assert _ef_classify(adapter, "completed").env_fault is False
    assert _ef_classify(adapter, "timeout", result_json={"status": "done"}).env_fault is False
    assert not (adapter.tasks_dir / _EF_TASK / "session-lifecycle.jsonl").exists()


def test_opencode_env_fault_missing_log_declines_with_a_crumb(tmp_path):
    """Best-effort doctrine: an unreadable log leaves the verdict untouched — and
    says so (DW-460). This host reaches the crumb through the same
    `_note_lifecycle` it inherits from `_ResultFileMixin`, and names each file it
    actually scans (`.server.out`, then `.provider-errors.log`), not the
    transcript — one crumb per unreadable file."""
    adapter = make_adapter(tmp_path)
    result = _ef_classify(adapter, "timeout", task_id="never-ran")
    assert result.env_fault is False
    events = _lifecycle_lines(adapter, "never-ran")
    assert [e["event"] for e in events] == ["env-fault-scan-failed"] * 2
    assert [e["stage"] for e in events] == ["read", "read"]
    assert [e["log"] for e in events] == [
        str(adapter.logs_dir / "never-ran.server.out"),
        str(adapter.logs_dir / "never-ran.provider-errors.log"),
    ]
    assert all(e["error"].startswith("FileNotFoundError: ") for e in events)


def test_opencode_env_fault_clean_scan_leaves_no_crumb(tmp_path):
    """The healthy half of DW-460: a readable log with no match is an answer, and
    writes nothing."""
    adapter = make_adapter(tmp_path)
    _write_ef_log(adapter, "cleanup prune=7.days\n")
    assert _ef_classify(adapter, "timeout").env_fault is False
    assert _lifecycle_lines(adapter, _EF_TASK) == []


def test_e2e_env_fault_classified_through_run(tmp_path, fake_opencode):
    """The wiring, not just the inheritance: every test above calls
    _classify_env_fault directly, and all of them would still pass if
    CodingCLIAdapter.run() never invoked the hook for this adapter — which is
    exactly the regression (#194 went unclassified here for that reason).

    So drive a real session end to end: the fake server logs the provider's
    refusal to its own stdout (logs/<task_id>.server.out — NOT <task_id>.log, the
    curated conversation transcript) at the top of a turn that then never
    finishes, the session idles out its clock, and the SessionResult that comes
    back out of run() must carry the classification."""
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    spec = make_spec(
        tmp_path,
        rec,
        "busy-forever",
        timeout_s=1.5,
        extra_env={"FAKE_OPENCODE_LOG_LINE": _QUOTA_LINE},
    )

    result = adapter.run(spec)

    assert result.status == "timeout"  # the verdict string is unchanged
    assert result.result_json is None
    assert result.env_fault is True
    assert "Usage limit reached" in result.env_fault_evidence
    # The signal came off the SERVER log specifically. Named literally rather than
    # via adapter._env_fault_log_path, because this assertion exists to catch the
    # scan being pointed at the wrong file — resolving the path through the code
    # under test would make it agree with any answer. <task_id>.log is the curated
    # conversation transcript and must NOT be the source here.
    logs = tmp_path / "run" / "logs"
    assert "AI_APICallError" in (logs / "t-1.server.out").read_text(encoding="utf-8")
    assert "AI_APICallError" not in (logs / "t-1.log").read_text(encoding="utf-8")
    events = read_jsonl(tmp_path / "run" / "tasks" / "t-1" / "session-lifecycle.jsonl")
    assert [e["event"] for e in events][-1:] == ["env-fault-classified"]
    assert_server_gone(rec)


def test_env_fault_log_is_dropped_at_session_start(tmp_path, fake_opencode):
    """A re-armed run reusing a task_id must not classify off the PREVIOUS cycle's
    provider error.

    This is the pause loop the classifier would otherwise create for itself: an
    env fault PAUSEs the run, the operator re-arms and resumes, and the next
    session — however healthy its own log — rescans the stale refusal and pauses
    again, forever. GenericAdapter.start_session unlinks its pane tee for exactly
    this reason; the server sink needs the same treatment.

    Drives a real session so the unlink is exercised through the actual spawn
    path, not asserted against a hand-placed file."""
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    stale = adapter._env_fault_log_path("t-1")
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text(_QUOTA_LINE + "\n", encoding="utf-8")

    # This cycle times out with the provider saying NOTHING (no FAKE_OPENCODE_LOG_LINE),
    # so it is eligible for classification and the only quota line anywhere is the
    # stale one. Deliberately a non-completed verdict: `completed` short-circuits
    # the classifier before it reads a byte, so it would pass with or without the
    # unlink and prove nothing.
    spec = make_spec(tmp_path, rec, "busy-forever", timeout_s=1.5)
    result = adapter.run(spec)

    assert result.status == "timeout"
    assert result.env_fault is False, f"classified off a stale log: {result.env_fault_evidence}"
    # No token-bearing assistant message: untracked, never stashed as a zero (DW-364).
    assert adapter.read_usage(result) is None
    assert "Usage limit reached" not in stale.read_text(encoding="utf-8", errors="replace")


# ---------------------------------- undelivered nudges are not "sent" (DW-503)
#
# `send_text` used to swallow every `_prompt` fault, so the `_DevSynthesisMixin`
# contract nudge's else-arm always crumbed `contract-nudge-sent`. It now raises
# the typed `OpencodeNudgeSendError` (a `MultiplexerError`), which the mixin's
# existing except-arm turns into `nudge-send-failed`; the wait loop's own nudge
# sites catch it locally so the completion loop never breaks.


def test_send_text_raises_typed_fault_on_prompt_failure(tmp_path):
    """The transport contract itself: a failing `_prompt` surfaces as the typed
    seam fault, chained from the cause, and a nudge to an unknown task is
    undelivered too — never a silent return."""
    adapter = make_adapter(tmp_path)
    _timeout_driven_session(adapter, lambda: None)
    cause = OpencodeServerError("prompt_async failed: 500 boom")

    def failing(_sess, _text):
        raise cause

    adapter._prompt = failing

    with pytest.raises(OpencodeNudgeSendError) as info:
        adapter.send_text(SessionHandle(task_id="t-1", native_id="ses_1"), "nudge")
    assert isinstance(info.value, generic.MultiplexerError)
    assert info.value.__cause__ is cause
    assert str(info.value) == "OpencodeServerError: prompt_async failed: 500 boom"

    with pytest.raises(OpencodeNudgeSendError, match="no live opencode session"):
        adapter.send_text(SessionHandle(task_id="gone", native_id="ses_2"), "nudge")


def test_dev_contract_nudge_send_failure_crumbs_failed_not_sent(tmp_path, monkeypatch):
    """The seam DW-503 is about: an opencode dev session's contract nudge whose
    `prompt_async` fails goes through the REAL `send_text`, so the shared mixin
    crumbs `nudge-send-failed` (`contract`) and never `contract-nudge-sent`; the
    exactly-once budget still holds and the next stable Stop synthesizes.
    Ablation: restore the swallowing `send_text` and `contract-nudge-sent`
    reappears while `nudge-send-failed` vanishes."""
    adapter, impl = make_dev_adapter(tmp_path)
    monkeypatch.setattr(generic, "RESULT_GRACE_S", 0.0)
    task_id = "3-1-dev-1"
    (adapter.tasks_dir / task_id).mkdir(parents=True)
    _timeout_driven_session(adapter, lambda: None, task_id=task_id)
    calls = {"n": 0}

    def failing(_sess, _text):
        calls["n"] += 1
        raise OpencodeServerError("prompt_async failed: 503 unavailable")

    adapter._prompt = failing
    spec_file = impl / "spec-3-1-foo.md"
    spec_file.write_text("---\nstatus: done\nbaseline_revision: abc123\n---\n\n# Story\n\nDone.\n")
    handle = SessionHandle(task_id=task_id, native_id="ses_1", launched_ns=0)
    spec = SessionSpec(
        task_id=task_id,
        role="dev",
        prompt="/bmad-dev-auto 3-1",
        cwd=tmp_path,
        env={"BMAD_LOOP_STORY_KEY": "3-1"},
    )

    assert adapter._result_json(handle, spec, wait=True) is None

    assert calls["n"] == 1
    events = _lifecycle_lines(adapter, task_id)
    assert [ln for ln in events if ln["event"] == "contract-nudge-sent"] == []
    (failed,) = [ln for ln in events if ln["event"] == "nudge-send-failed"]
    assert failed["nudge"] == "contract"
    assert failed["error"] == (
        "OpencodeNudgeSendError: OpencodeServerError: prompt_async failed: 503 unavailable"
    )

    # second stable Stop: already attempted -> no retry, and the fallback harvests
    rj = adapter._result_json(handle, spec, wait=True)
    assert rj is not None and rj["synthesized_from_frontmatter"] is True
    assert calls["n"] == 1


def test_e2e_result_less_stop_nudge_send_failure_is_crumbed(tmp_path, fake_opencode):
    """The stop-nudge site over a real server: the wake-up nudge's POST fails,
    the site crumbs `nudge-send-failed` (`stop`) and the loop settles through
    its ordinary verdict paths instead of raising out of `run()`."""
    launcher, rec = fake_opencode
    adapter = make_adapter(tmp_path, binary=str(launcher))
    adapter._stall_grace_s = 0.0
    spec = make_spec(tmp_path, rec, "nudge-then-complete", timeout_s=2.5)
    real_prompt = adapter._prompt
    calls = {"n": 0}

    def fail_the_nudge(sess, text):
        calls["n"] += 1
        if calls["n"] > 1:
            raise OpencodeServerError("prompt_async failed: 500 nudge refused")
        real_prompt(sess, text)

    adapter._prompt = fail_the_nudge

    result = adapter.run(spec)

    # the wake-up never reached the server, so no second idle arrives: the loop
    # runs out the clock exactly as it did when the fault was swallowed
    assert result.status == "timeout"
    assert prompt_texts(rec)[1:] == []
    failed = [ln for ln in _lifecycle_lines(adapter) if ln["event"] == "nudge-send-failed"]
    assert [ln["nudge"] for ln in failed] == ["stop"]
    assert_server_gone(rec)
