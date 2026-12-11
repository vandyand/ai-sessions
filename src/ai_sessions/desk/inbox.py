"""Decision inbox: one local web page for every desk's coordinator requests.

Reads the same ``desk_requests`` rows ``ses desk request`` writes and records answers through
``RequestStore.answer`` / ``clarify``, so the existing handoff messages the requesting
coordinator. Serves on 127.0.0.1 only; POSTs need a per-process token held in memory.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

from .. import __version__
from .requests import DELEGATE, RequestConflict, RequestStore, request_current
from .store import Store
from .time_format import eastern_time, format_deadline

PORT = int(os.environ.get("AI_SESSIONS_INBOX_PORT", "8765"))
HISTORY = 40


def _when(stamp) -> str:
    try:
        return eastern_time(datetime.fromtimestamp(float(stamp), timezone.utc))
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _project(snapshot: dict) -> str:
    try:
        from ..cuebook import binding

        project = binding.project_for_folder(snapshot.get("cwd") or "")
        if project and binding.binding_for(project):
            return project["handle"]
    except Exception:
        pass
    return ""


def collect(store: Store) -> dict:
    """Open, waiting and recent closed requests across every desk."""
    open_, waiting, closed = [], [], []
    for row in store.list():
        name = row["name"]
        try:
            snapshot = store.get(name)
        except KeyError:
            continue
        project = _project(snapshot) if snapshot.get("explicit_requests") else ""
        for item in snapshot.get("explicit_requests", []):
            entry = {**item, "desk": name, "project": project}
            state = item.get("state")
            if state == "open" and request_current(snapshot, item):
                open_.append(entry)
            elif state in ("open", "waiting_coordinator"):
                waiting.append(entry)
            else:
                closed.append(entry)

    def deadline(entry):
        return (entry["request"].get("deadline") or "~", -entry.get("updated_at", 0))

    open_.sort(key=deadline)
    waiting.sort(key=lambda e: -e.get("updated_at", 0))
    closed.sort(key=lambda e: -e.get("updated_at", 0))
    return {"open": open_, "waiting": waiting, "closed": closed[:HISTORY]}


def resolve(item: dict, mode: str, value: str = "", text: str = "") -> tuple[str, str]:
    """Map a button press to (``answer`` | ``clarify``, text) that the store accepts."""
    request = item["request"]
    kind = request["kind"]
    labels = {o["label"].strip().casefold(): o["label"] for o in request.get("options", [])}
    if kind == "approval":
        labels = {"approve": "approve", "decline": "decline", "defer": "defer"}
    rec = (request.get("recommendation") or "").strip()
    if mode == "option":
        chosen = labels.get(value.strip().casefold())
        if chosen is None:
            raise ValueError("that option is no longer offered")
        return "answer", chosen
    if mode == "recommendation":
        if not rec:
            raise ValueError("this request has no recommendation")
        if kind == "guidance":
            return "answer", f"Go with your recommendation: {rec}"
        chosen = labels.get(rec.casefold()) or _leading_label(rec, labels)
        if chosen:
            return "answer", chosen
        return "clarify", f"Go with your recommendation: {rec}"
    if mode == "judgment":
        return "answer", DELEGATE
    if mode == "text":
        text = text.strip()
        if not text:
            raise ValueError("type or say an answer first")
        if kind == "guidance":
            return "answer", text
        chosen = labels.get(text.casefold())
        return ("answer", chosen) if chosen else ("clarify", text)
    raise ValueError("unknown button")


def _leading_label(rec: str, labels: dict) -> str | None:
    """A recommendation such as "Option B: because ..." names the label it starts with."""
    folded = rec.casefold()
    best = None
    for key, label in labels.items():
        if folded.startswith(key) and (len(folded) == len(key) or not folded[len(key)].isalnum()):
            if best is None or len(key) > len(best[0]):
                best = (key, label)
    return best[1] if best else None


def submit(store: Store, form: dict) -> str:
    desk, request_id = form["desk"], form["id"]
    revision, turn = int(form["revision"]), int(form["turn"])
    snapshot = store.get(desk)
    item = next((r for r in snapshot.get("explicit_requests", []) if r["id"] == request_id), None)
    if item is None or item["revision"] != revision or item["turn"] != turn:
        raise RequestConflict("the desk changed this request; reload to see the new version")
    action, text = resolve(item, form.get("mode", ""), form.get("value", ""), form.get("text", ""))
    from . import ask

    conversation = ask.transcript_text(ask.conversation(store, desk, request_id))
    note = form.get("text", "").strip()
    if note and form.get("mode") != "text":
        conversation = (conversation + "\n\n" if conversation else "") + (
            f"Andrew (note sent with the answer): {note}"
        )
    requests = RequestStore(store)
    method = requests.answer if action == "answer" else requests.clarify
    method(
        desk,
        request_id,
        revision,
        text,
        str(uuid.uuid4()),
        expected_turn=turn,
        conversation=conversation or None,
    )
    try:
        store.export(desk)
    except OSError:
        pass
    extra = " with your conversation" if conversation else ""
    return f"Sent to {desk}{extra}: {text}"


def plan_steps(project: str) -> list[dict]:
    from ..cuebook import beads_import, binding, vault

    record = binding.binding_for(binding.project_named(project))
    if not record:
        raise ValueError(f"{project} has no Cuebook plan")
    keys = vault.get_many([record["space_id"], record["admin"]])
    if len(keys) < 2:
        raise ValueError("the Cuebook keys are not in the vault")
    plan = record.get("plan") or f"{project}/plan"
    return beads_import.plan_steps(keys[record["admin"]], keys[record["space_id"]], plan)


# ---------------------------------------------------------------- rendering

CSS = """
*{box-sizing:border-box}body{overflow-wrap:anywhere;margin:0;font:16px/1.5 system-ui,-apple-system,Segoe UI,sans-serif;
color:#1d2433;background:#f4f5f7}main{max-width:860px;margin:0 auto;padding:16px}
h1{font-size:22px;margin:8px 0 4px}h2{font-size:17px;margin:28px 0 8px;color:#4a5263}
.card{background:#fff;border-radius:10px;padding:16px 18px;margin:12px 0;box-shadow:0 1px 3px #0001}
.meta{font-size:14px;color:#5d6575;display:flex;gap:10px;flex-wrap:wrap}
.q{font-size:18px;font-weight:600;margin:6px 0 8px}.label{font-weight:600;margin-top:10px}
.rec{background:#eef6ee;border-left:4px solid #2f8a3e;padding:8px 12px;border-radius:6px;margin:10px 0}
.due{color:#a3361d;font-weight:600}ul{margin:4px 0;padding-left:20px}
.opt{margin:6px 0}.opt b{display:block}
.row{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
button{font:inherit;min-height:42px;padding:8px 14px;border-radius:8px;border:1px solid #9aa3b5;
background:#fff;cursor:pointer}button.primary{background:#2457c5;color:#fff;border-color:#2457c5}
textarea{width:100%;min-height:72px;font:inherit;padding:8px;border-radius:8px;border:1px solid #9aa3b5;margin-top:12px}
details{margin-top:8px}summary{cursor:pointer;color:#2457c5}
.flash{background:#e7f0ff;border-radius:8px;padding:10px 14px;margin:10px 0}
.err{background:#fdecea}.empty{color:#5d6575;padding:12px 0}
a{color:#2457c5}pre{white-space:pre-wrap;margin:0;font:inherit}
.thread{margin-top:14px;border-top:1px solid #e3e6ec;padding-top:8px}
.msg{padding:8px 12px;border-radius:8px;margin:8px 0}.msg.me{background:#eef2fb}
.msg.bot{background:#f7f8fa;border:1px solid #e3e6ec}.msg.bad{background:#fdecea}
.who{font-size:13px;color:#5d6575}.pending{color:#5d6575;font-style:italic}
.hint{font-size:14px;color:#5d6575;margin-top:4px}
.step{display:flex;gap:10px;padding:6px 0;border-bottom:1px solid #eee}.st{color:#5d6575;min-width:70px}
"""

SCRIPT = """
let shown=%d;setInterval(async()=>{try{const r=await fetch('/count');const n=(await r.json()).open;
document.title=(n?'('+n+') ':'')+'Decisions';const busy=document.activeElement&&
document.activeElement.tagName==='TEXTAREA'&&document.activeElement.value;
if(n!==shown&&!busy&&!document.querySelector('.pending'))location.reload()}catch(e){}},30000);
async function poll(card){const f=card.querySelector('form');const q=new URLSearchParams({desk:f.desk.value,id:f.id.value});
for(;;){await new Promise(r=>setTimeout(r,2000));try{const r=await fetch('/chat?'+q);const d=await r.json();
card.querySelector('.thread').outerHTML=d.html;if(!d.busy)return}catch(e){}}}
async function ask(btn){const card=btn.closest('.card');const f=card.querySelector('form');const t=f.text.value.trim();
const status=card.querySelector('.hint');if(!t){status.textContent='Type or say a question first.';f.text.focus();return}
btn.disabled=true;status.textContent='';try{const r=await fetch('/ask',{method:'POST',body:new URLSearchParams(
{token:f.token.value,desk:f.desk.value,id:f.id.value,text:t})});const d=await r.json();
if(!r.ok){status.textContent=d.error||'Could not ask.';return}f.text.value='';card.querySelector('.thread').outerHTML=d.html;
await poll(card)}finally{btn.disabled=false}}
document.querySelectorAll('.pending').forEach(p=>poll(p.closest('.card')));
"""


def _e(value) -> str:
    return html.escape(str(value or ""))


URL = re.compile(r"https?://[^\s<>'\"]+[^\s<>'\".,;:!?)]")


def _rich(value) -> str:
    """Escaped text with web links made clickable."""
    text, out, last = str(value or ""), [], 0
    for match in URL.finditer(text):
        out.append(html.escape(text[last : match.start()]))
        url = html.escape(match.group(0))
        out.append(f'<a href="{url}" target="_blank" rel="noopener">{url}</a>')
        last = match.end()
    out.append(html.escape(text[last:]))
    return "".join(out)


MD_LINK = re.compile(r"\[([^\]\n]{1,200})\]\(<?([^)>\s]+)>?\)")
BOLD = re.compile(r"\*\*([^*\n]{1,300})\*\*")


def _path(target: str) -> str:
    return target[1:] if re.match(r"/[A-Za-z]:", target) else target


def _md(text: str) -> str:
    """Assistant text: links clickable, **bold** kept, everything else escaped."""
    out = _rich(MD_LINK.sub(lambda m: f"{m.group(1)} ({_path(m.group(2))})", text or ""))
    return BOLD.sub(r"<b>\1</b>", out)


def thread(turns: list[dict], busy_since: float | None) -> str:
    parts = ['<div class="thread">']
    for t in turns:
        if t["role"] == "human":
            parts.append(
                f'<div class="msg me"><div class="who">You</div><pre>{_e(t["text"])}</pre></div>'
            )
        else:
            cls = "msg bot bad" if t.get("error") else "msg bot"
            parts.append(
                f'<div class="{cls}"><div class="who">Assistant · {_when(t.get("at"))}</div>'
                f"<pre>{_md(t['text'])}</pre></div>"
            )
    if busy_since:
        seconds = int(time.time() - busy_since)
        parts.append(
            f'<div class="pending">Reading the project files, sessions and docs… {seconds} s. '
            "Answers usually take 30 seconds to 2 minutes.</div>"
        )
    parts.append("</div>")
    return "".join(parts)


def _card(entry: dict, token: str, live: bool, turns=(), busy_since=None) -> str:
    r = entry["request"]
    parts = ['<div class="card">']
    meta = [_e(entry["desk"])]
    if entry.get("project"):
        meta.append(
            f'<a href="/plan?project={_e(entry["project"])}">{_e(entry["project"])} plan</a>'
        )
    meta.append(f"asked {_when(entry.get('updated_at'))}")
    if r.get("deadline"):
        meta.append(f'<span class="due">due {_e(format_deadline(r["deadline"]))}</span>')
    parts.append(f'<div class="meta">{" · ".join(meta)}</div>')
    parts.append(f'<div class="q">{_e(r["question"])}</div>')
    parts.append(f"<pre>{_rich(r['context'])}</pre>")
    if r.get("kind") == "approval":
        parts.append(
            f'<div class="label">Scope</div><pre>{_e(r.get("scope"))}</pre>'
            f'<div class="label">Limit</div><pre>{_e(r.get("limit"))}</pre>'
        )
    if r.get("options"):
        parts.append('<div class="label">Options</div>')
        for o in r["options"]:
            parts.append(
                f'<div class="opt"><b>{_e(o["label"])}</b>{_e(o.get("consequence"))}</div>'
            )
    if r.get("recommendation"):
        reason = (
            f"<br>{_e(r.get('recommendation_reason'))}" if r.get("recommendation_reason") else ""
        )
        parts.append(
            f'<div class="rec"><b>Recommended:</b> {_e(r["recommendation"])}{reason}</div>'
        )
    if r.get("deferral_consequence"):
        parts.append(
            f'<div class="label">If this waits</div><pre>{_e(r["deferral_consequence"])}</pre>'
        )
    for chat in entry.get("discussion", []):
        who = "You" if chat.get("by") == "human" else entry["desk"]
        parts.append(f'<div class="meta">{_e(who)}:</div><pre>{_e(chat.get("text"))}</pre>')
    detail = [f"<li>{_rich(x)}</li>" for x in r.get("evidence", [])]
    parts.append(
        f"<details><summary>Why it's asked, what continues, evidence</summary>"
        f'<div class="label">Why</div><pre>{_e(r.get("rationale"))}</pre>'
        f'<div class="label">Task</div><pre>{_e(r.get("task"))}</pre>'
        f'<div class="label">Work that continues meanwhile</div><pre>{_e(r.get("continues"))}</pre>'
        f'<div class="label">Evidence</div><ul>{"".join(detail)}</ul></details>'
    )
    if live:
        hidden = "".join(
            f'<input type="hidden" name="{k}" value="{_e(v)}">'
            for k, v in (
                ("token", token),
                ("desk", entry["desk"]),
                ("id", entry["id"]),
                ("revision", entry["revision"]),
                ("turn", entry["turn"]),
            )
        )
        parts.append(thread(list(turns), busy_since))
        buttons = []
        if r.get("recommendation"):
            buttons.append(
                '<button class="primary" name="mode" value="recommendation">Go with your recommendation</button>'
            )
        buttons.append('<button name="mode" value="judgment">Use your best judgment</button>')
        labels = (
            ["approve", "decline", "defer"]
            if r.get("kind") == "approval"
            else [o["label"] for o in r.get("options", [])]
        )
        form = (
            f'<form method="post" action="/answer">{hidden}'
            '<textarea name="text" aria-label="Question or answer" '
            'placeholder="Ask about this decision, or type your answer"></textarea>'
            '<div class="row"><button type="button" onclick="ask(this)">Ask</button>'
            '<button name="mode" value="text">Send as my answer</button></div>'
            '<div class="hint" role="status"></div>'
            '<div class="label">Decide</div>'
            f'<div class="row">{"".join(buttons)}</div>'
        )
        if labels:
            opts = "".join(
                f'<button name="value" value="{_e(label)}" formaction="/answer?mode=option">'
                f"{_e(label.capitalize() if r.get('kind') == 'approval' else label)}</button>"
                for label in labels
            )
            form += f'<div class="row">{opts}</div>'
        form += "</form>"
        parts.append(form)
    else:
        state = {
            "waiting_coordinator": "Sent; the desk is working on it",
            "answered": "Answered",
            "deferred": "Deferred",
            "superseded": "Replaced by a newer request",
            "expired": "Expired",
        }.get(entry.get("state"), "Being revised by the desk")
        if turns:
            parts.append(
                f"<details><summary>Your conversation ({len(turns)} messages)</summary>"
                f"{thread(list(turns), busy_since)}</details>"
            )
        answer = f": {_e(entry['answer'])}" if entry.get("answer") else ""
        parts.append(
            f'<div class="meta"><b>{state}{answer}</b> · {_when(entry.get("updated_at"))}</div>'
        )
    parts.append("</div>")
    return "".join(parts)


def page(data: dict, token: str, flash: str = "", error: bool = False, chats=None) -> str:
    chats = chats or (lambda entry: ((), None))

    def card(entry, live):
        turns, since = chats(entry)
        return _card(entry, token, live, turns, since)

    count = len(data["open"])
    body = [f"<h1>Decisions waiting on you: {count}</h1>"]
    if flash:
        body.append(f'<div class="flash{" err" if error else ""}">{_e(flash)}</div>')
    if data["open"]:
        body.extend(card(e, True) for e in data["open"])
    else:
        body.append(
            '<div class="empty">Nothing waiting. New questions from any desk appear here.</div>'
        )
    if data["waiting"]:
        body.append(f"<h2>With the desks ({len(data['waiting'])})</h2>")
        body.extend(card(e, False) for e in data["waiting"])
    if data["closed"]:
        body.append(f"<details><summary>Answered and replaced ({len(data['closed'])})</summary>")
        body.extend(card(e, False) for e in data["closed"])
        body.append("</details>")
    title = f"({count}) Decisions" if count else "Decisions"
    return _doc(title, "".join(body), SCRIPT % count)


def plan_page(project: str, steps: list[dict] | None, error: str = "") -> str:
    body = [f'<p><a href="/">← Decisions</a></p><h1>{_e(project)} plan</h1>']
    if error:
        body.append(f'<div class="flash err">{_e(error)}</div>')
    elif not steps:
        body.append('<div class="empty">No open steps.</div>')
    else:
        body.append(f'<div class="meta">{len(steps) - 1} open steps</div><div class="card">')
        for s in steps:
            v = s.get("version", {})
            if v.get("schema") == "cue.plan@1":
                continue
            title = (v.get("data") or {}).get("title") or v.get("id")
            pad = 16 * max(0, s.get("depth", 1) - 1)
            body.append(
                f'<div class="step" style="padding-left:{pad}px"><span class="st">{_e(s.get("state"))}</span>'
                f"<span>{_e(title)}</span></div>"
            )
        body.append("</div>")
    return _doc(f"{project} plan", "".join(body), "")


def _doc(title: str, body: str, script: str) -> str:
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{_e(title)}</title><style>{CSS}</style></head><body><main>{body}</main>"
        f"<script>{script}</script></body></html>"
    )


# ---------------------------------------------------------------- server


def make_handler(store: Store, token: str, port: int, stop: threading.Event, runner=None):
    from . import ask

    if runner is None:
        from ..harnesses.desk_ask import run_model as runner
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, body, kind="text/html; charset=utf-8", headers=()):
            raw = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _local(self) -> bool:
            if self.headers.get("Host") not in hosts:
                self._send(403, "Forbidden", "text/plain")
                return False
            return True

        def do_GET(self):
            if not self._local():
                return
            url = urlparse(self.path)
            query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            if url.path == "/health":
                self._send(
                    200,
                    json.dumps({"version": __version__, "pid": os.getpid()}),
                    "application/json",
                )
            elif url.path == "/chat":
                desk, request_id = query.get("desk", ""), query.get("id", "")
                since = ask.busy(desk, request_id)
                body = {
                    "html": thread(ask.conversation(store, desk, request_id), since),
                    "busy": bool(since),
                }
                self._send(200, json.dumps(body), "application/json")
            elif url.path == "/count":
                self._send(
                    200, json.dumps({"open": len(collect(store)["open"])}), "application/json"
                )
            elif url.path == "/plan":
                project = query.get("project", "")
                try:
                    self._send(200, plan_page(project, plan_steps(project)))
                except Exception as error:  # network, vault or binding
                    self._send(200, plan_page(project, None, f"Could not load the plan: {error}"))
            elif url.path == "/":
                self._send(
                    200,
                    page(
                        collect(store),
                        token,
                        query.get("flash", ""),
                        query.get("error") == "1",
                        chats=lambda e: (
                            ask.conversation(store, e["desk"], e["id"]),
                            ask.busy(e["desk"], e["id"]),
                        ),
                    ),
                )
            else:
                self._send(404, "Not found", "text/plain")

        def do_POST(self):
            if not self._local():
                return
            url = urlparse(self.path)
            if url.path == "/quit":
                if self.headers.get("X-Inbox-Quit") != "1":
                    self._send(403, "Forbidden", "text/plain")
                    return
                self._send(200, "bye", "text/plain")
                stop.set()
                return
            if url.path == "/ask":
                length = min(int(self.headers.get("Content-Length") or 0), 64_000)
                form = {
                    k: v[-1] for k, v in parse_qs(self.rfile.read(length).decode("utf-8")).items()
                }
                if not secrets.compare_digest(form.get("token", ""), token):
                    self._send(
                        403,
                        json.dumps({"error": "Reload the page and try again."}),
                        "application/json",
                    )
                    return
                desk, request_id = form.get("desk", ""), form.get("id", "")
                try:
                    ask.ask(store, desk, request_id, form.get("text", ""), runner=runner)
                except (ValueError, KeyError) as error:
                    self._send(
                        400, json.dumps({"error": str(error).strip("'")}), "application/json"
                    )
                    return
                body = {
                    "html": thread(
                        ask.conversation(store, desk, request_id), ask.busy(desk, request_id)
                    ),
                }
                self._send(200, json.dumps(body), "application/json")
                return
            if url.path != "/answer":
                self._send(404, "Not found", "text/plain")
                return
            length = min(int(self.headers.get("Content-Length") or 0), 64_000)
            form = {k: v[-1] for k, v in parse_qs(self.rfile.read(length).decode("utf-8")).items()}
            form.update({k: v[-1] for k, v in parse_qs(url.query).items()})
            if not secrets.compare_digest(form.get("token", ""), token):
                self._redirect("This page is out of date; it has been reloaded.", True)
                return
            try:
                self._redirect(f"{submit(store, form)} ({_clock()})", False)
            except (RequestConflict, ValueError, KeyError) as error:
                self._redirect(f"Not sent: {error}", True)

        def _redirect(self, flash, error):
            query = urlencode({"flash": flash, **({"error": "1"} if error else {})})
            self._send(303, "", "text/plain", (("Location", f"/?{query}"),))

    return Handler


def _clock() -> str:
    return eastern_time(datetime.now(timezone.utc)).split(" ", 1)[1]


def serve(port: int = PORT, store: Store | None = None) -> int:
    store = store or Store()
    stop = threading.Event()
    server = ThreadingHTTPServer(
        ("127.0.0.1", port), make_handler(store, secrets.token_urlsafe(24), port, stop)
    )
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        stop.wait()
    except KeyboardInterrupt:
        pass
    server.shutdown()
    return 0


def _health(port: int) -> dict | None:
    try:
        with urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
            return json.loads(response.read())
    except Exception:
        return None


def ensure(port: int = PORT) -> str:
    """Start the background server if needed (restarting an older version); return its URL."""
    url = f"http://127.0.0.1:{port}/"
    health = _health(port)
    if health and health.get("version") != __version__:
        try:
            req = Request(url + "quit", data=b"", headers={"X-Inbox-Quit": "1"}, method="POST")
            urlopen(req, timeout=3).read()
        except Exception:
            pass
        for _ in range(20):
            if _health(port) is None:
                break
            time.sleep(0.25)
        health = None
    if health is None:
        options = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt":
            options["creationflags"] = (
                subprocess.CREATE_NO_WINDOW
                | subprocess.DETACHED_PROCESS
                | subprocess.CREATE_NEW_PROCESS_GROUP
            )
        else:
            options["start_new_session"] = True
        python = sys.executable
        if os.name == "nt" and python.lower().endswith("python.exe"):
            quiet = python[:-10] + "pythonw.exe"
            python = quiet if os.path.exists(quiet) else python
        subprocess.Popen(
            [python, "-m", "ai_sessions.desk.inbox", "serve", "--port", str(port)], **options
        )
        for _ in range(40):
            if _health(port):
                break
            time.sleep(0.25)
        else:
            raise RuntimeError(f"the inbox did not start on port {port}")
    return url


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="ses inbox", description="Open the decision inbox for every desk's questions."
    )
    parser.add_argument(
        "action", nargs="?", choices=("open", "serve", "url", "stop"), default="open"
    )
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args(argv)
    if args.action == "serve":
        return serve(args.port)
    if args.action == "stop":
        if _health(args.port):
            req = Request(
                f"http://127.0.0.1:{args.port}/quit",
                data=b"",
                headers={"X-Inbox-Quit": "1"},
                method="POST",
            )
            urlopen(req, timeout=3).read()
            print("Inbox stopped.")
        else:
            print("The inbox is not running.")
        return 0
    try:
        url = ensure(args.port)
    except RuntimeError as error:
        print(f"ses inbox: {error}", file=sys.stderr)
        return 2
    if args.action == "url":
        print(url)
        return 0
    print(f"Decision inbox: {url}")
    webbrowser.open(url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
