"""A read-only live web view of the board (``openswarm board``).

Standard library only: a small ``ThreadingHTTPServer`` serves one static page
(``static/board.html``) and two JSON endpoints that the page polls.

- ``GET /``                        the page
- ``GET /api/swarms``              ``{"swarms": [...], "home": ...}`` newest first
- ``GET /api/swarm/<id>?since=N``  ``{"state": ..., "messages": [...]}``
- ``GET /api/swarm/<id>/member/<name>?turn=N``  a worker's turns and the steps of one
- ``GET /api/swarm/<id>/projection``  the deterministic view (see :mod:`openswarm.projection`),
  as a weak ``ETag`` that ``If-None-Match`` can answer with ``304``
- ``GET /api/swarm/<id>/events``    ``text/event-stream``: one ``projection`` summary frame and
  the ``message`` frames since the last one, whenever the swarm's files change (~500ms)
- ``GET /api/swarm/<id>/messages?before=<seq>&limit=200``  history, newest page first, with
  ``has_earlier`` / ``total_count`` / ``next_before``
- ``GET /api/swarm/<id>/media?path=<p>``  a screenshot of the progress reel, only from the
  folders this swarm declared (:func:`openswarm.projection.resolve_media`)
- ``GET /api/harnesses``           the harnesses installed here, for the forms
- ``GET /api/lessons``, ``POST /api/lessons``  the coordinator's lessons (``{"text"}``)

The user's actions (see :mod:`openswarm.user`), all ``POST``:

- ``/api/swarms``                  start a swarm (``{"title"?, "cwd", "agent"?}``)
- ``/api/swarm/<id>/post``         post (``{"text", "channel"?}``)
- ``/api/swarm/<id>/preview``      who that post would wake, without posting it
- ``/api/swarm/<id>/add``          add an agent (``{"name", "backend", "model"?, "effort"?, "cwd"?, "brief"?}``)
- ``/api/swarm/<id>/stop``, ``/kill``, ``/revive``  stop an agent's turn, end the agent,
  bring an ended one back (``{"name"}``; ``"all"`` revives every ended agent)
- ``/api/swarm/<id>/end``          end every agent (the swarm can be revived later)
- ``/api/swarm/<id>/delete``       delete the swarm

Everything is read through :class:`openswarm.store.Swarm`. The server writes only for
a page on this machine: the board must listen on loopback and the request must carry
the ``X-OpenSwarm`` header, which a page from another site cannot send.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import sys
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from . import lessons, progress, projection, user
from .harnesses import catalog, default_backend, labels, worker_access
from .store import LIVE_STATES, Swarm, coordinator_waiting, home, mentions, unread_for_coordinator

BRIEF_LIMIT = 2000
MESSAGE_LIMIT = 500  # one page of history
SSE_POLL_SECONDS = 0.5  # how often the live stream looks at the files
SSE_MAX_SECONDS = 900   # a stream ends and the page opens a new one
SSE_MESSAGE_LIMIT = 50  # posts one frame batch may carry
MEDIA_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".webp": "image/webp", ".gif": "image/gif"}
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,199}$")
_ACTION_RE = re.compile(r"^/api/swarm/([^/]+)/(post|preview|add|stop|kill|revive|end|delete)/?$")
_AGENT_FIELDS = ("name", "backend", "model", "effort", "cwd", "brief")
CATALOG_SECONDS = 60  # listing models can run a CLI: reuse the answer for a while
_catalog: dict[str, Any] = {"at": 0.0, "rows": []}
_LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1"}


def _static(name: str) -> bytes:
    return files("openswarm").joinpath("static", name).read_bytes()


def _is_loopback(host: str) -> bool:
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _swarm(swarm_id: str) -> Swarm:
    """The swarm a read request names: an exact id, a unique prefix or a path."""
    if not _ID_RE.match(swarm_id) or ".." in swarm_id:
        raise LookupError(f"no swarm matches {swarm_id!r}")
    return Swarm.find(swarm_id)


def annotate(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add who each post called, so the page can show it without parsing the text itself."""
    for msg in messages:
        text = str(msg.get("text", ""))
        msg["mentions"] = sorted(mentions(text))
        fyi = mentions(text, fyi=True) - mentions(text)
        if fyi:
            msg["fyi"] = sorted(fyi)
    return messages


def swarm_payload(swarm_id: str, since: int = 0) -> dict[str, Any]:
    """The JSON body of ``/api/swarm/<id>``. Raises ``LookupError`` if unknown."""
    swarm = _swarm(swarm_id)
    state = swarm.read_state()
    for name, member in (state.get("members") or {}).items():
        brief = member.get("brief")
        if isinstance(brief, str) and len(brief) > BRIEF_LIMIT:
            member["brief"] = brief[:BRIEF_LIMIT]
            member["brief_truncated"] = True
        if member.get("role") == "worker":
            activity = progress.current_activity(swarm.logs, name, member)
            if activity:
                member["activity"] = activity
    members = state.get("members") or {}
    coord = members.get("coordinator")
    live = any(m.get("role") == "worker" and m.get("state") in LIVE_STATES for m in members.values())
    if isinstance(coord, dict) and live:
        # posts for the coordinator that it has not read, and whether it is waiting to see them
        unread = unread_for_coordinator(coord, swarm.messages(coord.get("last_read_seq", 0)))
        state["coordinator_inbox"] = {"waiting": coordinator_waiting(coord),
                                      "unread": [m["seq"] for m in unread],
                                      "oldest": unread[0]["time"] if unread else None}
    messages = annotate(swarm.messages(since))
    return {"state": state, "messages": messages, "harnesses": labels()}


def projection_payload(swarm_id: str) -> tuple[dict[str, Any], str]:
    """The JSON body of ``/api/swarm/<id>/projection`` and its weak ETag."""
    payload = projection.project(_swarm(swarm_id))
    return payload, projection.etag(payload)


def messages_payload(swarm_id: str, before: int | None = None, limit: int = 200) -> dict[str, Any]:
    """The JSON body of ``/api/swarm/<id>/messages``: the newest ``limit`` posts older than
    ``before`` (all of them by default), with what is left further back."""
    swarm = _swarm(swarm_id)
    page_size = max(1, min(int(limit), MESSAGE_LIMIT))
    everything = annotate(swarm.messages(0))
    stop = swarm.read_state().get("head", 0) + 1 if before is None else int(before)
    earlier = [m for m in everything if m.get("seq", 0) < stop]
    page = earlier[-page_size:]
    return {"messages": page, "has_earlier": len(earlier) > len(page), "total_count": len(everything),
            "next_before": page[0]["seq"] if page else None}


def harnesses_payload() -> dict[str, Any]:
    """The JSON body of ``/api/harnesses``: what the forms offer."""
    if time.time() - _catalog["at"] > CATALOG_SECONDS:
        _catalog.update(at=time.time(), rows=catalog())
    folders: list[str] = []
    for s in Swarm.list_all():
        cwd = s.get("cwd")
        if cwd and cwd not in folders and os.path.isdir(cwd):
            folders.append(cwd)
    return {"harnesses": _catalog["rows"], "default": default_backend(), "access": worker_access(),
            "folders": folders[:8], "cwd": os.getcwd()}


def _field(data: dict[str, Any], key: str, required: bool = True) -> str:
    """A string field. ``required``: present and not blank; otherwise it may be absent ("")."""
    value = data.get(key)
    if value is None and not required:
        return ""
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError(f"send {key!r} as a non-empty string")
    return value


def _text(data: dict[str, Any]) -> str:
    """The ``text`` field, which must be sent but may be empty."""
    if not isinstance(data.get("text"), str):
        raise ValueError('send {"text": "..."}')
    return data["text"]


def _agent(data: Any) -> dict[str, str]:
    if not isinstance(data, dict):
        raise ValueError("send the agent as an object")
    return {key: _field(data, key, key in ("name", "backend")) for key in _AGENT_FIELDS}


def act(path: str, data: dict[str, Any]) -> dict[str, Any]:
    """Carry out a write request from the board. Raises ``LookupError`` (404) or
    ``ValueError`` (400)."""
    if path == "/api/lessons":
        return {"text": lessons.write(_text(data)), "limit": lessons.LIMIT}
    if path == "/api/swarms":
        agent = data.get("agent")
        return user.create(_field(data, "title", False), _field(data, "cwd"), _agent(agent) if agent else None)
    match = _ACTION_RE.match(path)
    if not match:
        raise LookupError("not found")
    swarm_id = unquote(match.group(1))
    if not _ID_RE.match(swarm_id) or ".." in swarm_id:
        raise LookupError(f"no swarm matches {swarm_id!r}")
    swarm, action = Swarm.find(swarm_id), match.group(2)
    if swarm.id != swarm_id:  # a prefix or path: write only to the swarm named exactly
        raise LookupError(f"no swarm has the id {swarm_id!r}")
    if action == "post":
        return user.post(swarm, _text(data), _field(data, "channel", False) or "main")
    if action == "preview":
        return user.preview(swarm, _text(data))
    if action == "add":
        return user.add(swarm, _agent(data))
    if action == "stop":
        return user.stop(swarm, _field(data, "name"))
    if action == "kill":
        return user.kill(swarm, _field(data, "name"))
    if action == "revive":
        return user.revive(swarm, _field(data, "name"))
    if action == "end":
        return user.end(swarm)
    return user.delete(swarm)


def member_payload(swarm_id: str, name: str, turn: int | None = None) -> dict[str, Any]:
    """The JSON body of ``/api/swarm/<id>/member/<name>``. Raises ``LookupError`` if unknown."""
    swarm = _swarm(swarm_id)
    member = (swarm.read_state().get("members") or {}).get(name)
    if not member or member.get("role") != "worker":
        raise LookupError(f"no worker named {name!r}")
    return progress.member_progress(swarm.logs, name, member, turn)


class _Handler(BaseHTTPRequestHandler):
    server_version = "OpenSwarmBoard"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        pass

    # ---- responses ------------------------------------------------------

    def _send(self, status: int, body: bytes, ctype: str, etag: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if etag:
            self.send_header("ETag", etag)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, data: Any) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"error": message})

    def _host_ok(self) -> bool:
        """Refuse foreign Host headers on a loopback bind (DNS rebinding)."""
        if not getattr(self.server, "loopback_only", False):
            return True
        host = (self.headers.get("Host") or "").strip()
        if host.startswith("["):
            name = host[1:].split("]", 1)[0]
        else:
            name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        return not host or name.lower() in _LOOPBACK_NAMES

    # ---- the read views ---------------------------------------------------

    def _unreadable(self, exc: Exception) -> None:
        """state.json mid-rewrite, or the swarm gone: let the viewer retry."""
        self._error(HTTPStatus.SERVICE_UNAVAILABLE, f"swarm unreadable: {exc}")

    def _projection(self, swarm_id: str) -> None:
        try:
            payload, tag = projection_payload(swarm_id)
        except LookupError as exc:
            self._error(HTTPStatus.NOT_FOUND, str(exc))
            return
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self._unreadable(exc)
            return
        if projection.etag_matches(self.headers.get("If-None-Match", ""), tag):
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", tag)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(HTTPStatus.OK, body, "application/json; charset=utf-8", etag=tag)

    def _messages(self, swarm_id: str, query: dict[str, list[str]]) -> None:
        raw_before = (query.get("before") or [""])[0]
        raw_limit = (query.get("limit") or ["200"])[0]
        try:
            before = int(raw_before) if raw_before else None
            limit = int(raw_limit)
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, f"bad before or limit: {raw_before!r} {raw_limit!r}")
            return
        try:
            payload = messages_payload(swarm_id, before, limit)
        except LookupError as exc:
            self._error(HTTPStatus.NOT_FOUND, str(exc))
            return
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self._unreadable(exc)
            return
        self._json(HTTPStatus.OK, payload)

    def _media(self, swarm_id: str, query: dict[str, list[str]]) -> None:
        raw = (query.get("path") or [""])[0]
        try:
            swarm = _swarm(swarm_id)
            state = swarm.read_state()
        except LookupError as exc:
            self._error(HTTPStatus.NOT_FOUND, str(exc))
            return
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self._unreadable(exc)
            return
        path, reason = projection.resolve_media(swarm, state, raw)
        if path is None:
            status = (HTTPStatus.FORBIDDEN if reason.startswith("outside") else
                      HTTPStatus.REQUEST_ENTITY_TOO_LARGE if reason == "over the size limit" else
                      HTTPStatus.NOT_FOUND)
            self._error(status, reason)
            return
        self._send(HTTPStatus.OK, path.read_bytes(), MEDIA_TYPES[path.suffix.lower()])

    def _events(self, swarm_id: str) -> None:
        """Push the view as long as the browser keeps the connection open.

        One round of work per poll, and only when a file actually changed: the frame carries
        the summary and the ETag, so a page that has not changed asks for nothing.
        """
        try:
            swarm = _swarm(swarm_id)
            head = int(swarm.read_state().get("head", 0))
        except LookupError as exc:
            self._error(HTTPStatus.NOT_FOUND, str(exc))
            return
        except (OSError, ValueError) as exc:
            self._unreadable(exc)
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        sig: Any = None
        cursor = head  # the page loads history itself: the stream only carries what comes next
        deadline = time.monotonic() + SSE_MAX_SECONDS
        while time.monotonic() < deadline and swarm.dir.is_dir():
            now = _signature(swarm)
            if now != sig:
                sig = now
                for msg in annotate(swarm.messages(cursor))[:SSE_MESSAGE_LIMIT]:
                    cursor = max(cursor, int(msg.get("seq", 0)))
                    self._frame("message", msg)
                payload = projection.project(swarm)
                self._frame("projection", projection.summary(payload, projection.etag(payload)))
            time.sleep(SSE_POLL_SECONDS)

    def _frame(self, event: str, data: Any) -> None:
        body = f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"
        self.wfile.write(body.encode("utf-8"))
        self.wfile.flush()

    # ---- routing --------------------------------------------------------

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_POST(self) -> None:
        """Every write is the user's (see ``act``), and only for a page on this machine."""
        try:
            if not self._host_ok():
                self._error(HTTPStatus.FORBIDDEN, "forbidden host")
                return
            if not getattr(self.server, "loopback_only", False) or self.headers.get("X-OpenSwarm") != "1":
                self._error(HTTPStatus.FORBIDDEN, "only the board on this machine can write")
                return
            size = max(0, int(self.headers.get("Content-Length") or 0))
            data = json.loads(self.rfile.read(min(size, 4 * max(lessons.LIMIT, user.MAX_TEXT))) or b"{}")
            if not isinstance(data, dict):
                self._error(HTTPStatus.BAD_REQUEST, "send a JSON object")
                return
            try:
                out = act(urlsplit(self.path).path, data)
            except LookupError as exc:
                self._error(HTTPStatus.NOT_FOUND, str(exc))
                return
            except ValueError as exc:
                self._error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            self._json(HTTPStatus.OK, out)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            try:
                self._error(HTTPStatus.BAD_REQUEST, f"{type(exc).__name__}: {exc}")
            except OSError:
                pass

    def do_GET(self) -> None:
        try:
            self._route()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # never let one bad request take the board down
            try:
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, f"{type(exc).__name__}: {exc}")
            except OSError:
                pass

    def _route(self) -> None:
        if not self._host_ok():
            self._error(HTTPStatus.FORBIDDEN, "forbidden host")
            return
        url = urlsplit(self.path)
        path = url.path
        if path in ("/", "/index.html"):
            self._send(HTTPStatus.OK, self.server.page, "text/html; charset=utf-8")
        elif path in ("/favicon.ico", "/favicon.png"):
            self._send(HTTPStatus.OK, self.server.icon, "image/png")
        elif path == "/api/lessons":
            self._json(HTTPStatus.OK, {"text": lessons.read().strip(), "limit": lessons.LIMIT,
                                       "editable": bool(getattr(self.server, "loopback_only", False))})
        elif path == "/api/swarms":
            self._json(HTTPStatus.OK, {"swarms": Swarm.list_all(), "home": str(home())})
        elif path == "/api/harnesses":
            self._json(HTTPStatus.OK, harnesses_payload())
        elif path.startswith("/api/swarm/") and "/member/" in path:
            swarm_id, _, name = path[len("/api/swarm/"):].partition("/member/")
            raw_turn = (parse_qs(url.query).get("turn") or [""])[0]
            try:
                turn = int(raw_turn) if raw_turn else None
                payload = member_payload(unquote(swarm_id), unquote(name).strip("/"), turn)
            except ValueError:
                self._error(HTTPStatus.BAD_REQUEST, f"bad turn: {raw_turn!r}")
                return
            except LookupError as exc:
                self._error(HTTPStatus.NOT_FOUND, str(exc))
                return
            except (OSError, KeyError, TypeError) as exc:
                self._error(HTTPStatus.SERVICE_UNAVAILABLE, f"swarm unreadable: {exc}")
                return
            self._json(HTTPStatus.OK, payload)
        elif path.startswith("/api/swarm/"):
            swarm_id, _, sub = unquote(path[len("/api/swarm/"):]).strip("/").partition("/")
            query = parse_qs(url.query)
            if sub == "projection":
                self._projection(swarm_id)
            elif sub == "events":
                self._events(swarm_id)
            elif sub == "messages":
                self._messages(swarm_id, query)
            elif sub == "media":
                self._media(swarm_id, query)
            else:
                raw_since = (query.get("since") or ["0"])[0]
                try:
                    since = max(0, int(raw_since))
                except ValueError:
                    self._error(HTTPStatus.BAD_REQUEST, f"bad since: {raw_since!r}")
                    return
                try:
                    payload = swarm_payload(swarm_id, since)
                except LookupError as exc:
                    self._error(HTTPStatus.NOT_FOUND, str(exc))
                    return
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    # state.json mid-rewrite or the swarm being removed: let the page retry
                    self._unreadable(exc)
                    return
                self._json(HTTPStatus.OK, payload)
        else:
            self._error(HTTPStatus.NOT_FOUND, "not found")


def _signature(swarm: Swarm) -> tuple[Any, ...]:
    """What the swarm's files look like right now: enough to know to send a frame, cheap
    enough to ask twice a second."""
    out = []
    for path in (swarm.state_path, swarm.board_path, projection.plan_path(swarm)):
        try:
            info = path.stat()
        except OSError:
            out.append(None)
        else:
            out.append((info.st_mtime_ns, info.st_size))
    return tuple(out)


class BoardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    loopback_only = True
    # The page is read once, at start: it must match this process's API even after
    # an upgrade replaces the files on disk.
    page = b""
    icon = b""

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class _BoardServer6(BoardServer):
    address_family = socket.AF_INET6


def make_server(host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    """Bind the board server (``port=0`` picks a free port) without serving."""
    cls = _BoardServer6 if ":" in host else BoardServer
    server = cls((host, port), _Handler)
    server.loopback_only = _is_loopback(host)
    server.page = _static("board.html")
    server.icon = _static("favicon.png")
    return server


def board_url(server: ThreadingHTTPServer, swarm_id: str | None = None) -> str:
    host, port = server.server_address[:2]
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}:{port}/" + (f"#{swarm_id}" if swarm_id else "")


def serve(host: str = "127.0.0.1", port: int = 8765, swarm_id: str | None = None,
          open_browser: bool = True) -> None:
    """Serve the live board until interrupted (Ctrl-C)."""
    if swarm_id:
        try:
            swarm_id = Swarm.find(swarm_id).id
        except LookupError as exc:
            print(f"openswarm board: {exc}; showing the newest swarm instead", file=sys.stderr)
            swarm_id = None
    server = make_server(host, port)
    url = board_url(server, swarm_id)
    print(f"OpenSwarm board on {url}  (Ctrl-C to stop)", flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
