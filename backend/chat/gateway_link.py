"""Chat over one open connection to Hermes' gateway (HERMES_HUD_CHAT_GATEWAY=1).

From Hermes 1.0 on, ``hermes chat -q`` hands the message to the gateway and prints
the answer once it is complete. ``hermes gateway attach --json`` gives other chat
clients the same access: an address and a ticket for one WebSocket. The HUD sends
what the command sends, so a turn runs under the same rules.

The ticket is a credential: nothing here may log it or put it into an exception.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from backend.collectors.utils import default_hermes_dir, load_yaml

_IDLE_S = 300  # an open connection keeps a gateway running that Hermes started on demand
_RETRY_S = 600  # after a refusal, use the command this long before asking again
_WARM_AGAIN_S = 60
_ATTACH_TIMEOUT_S = 75  # Hermes gives a gateway 60 s to start
_MAX_FRAME = 8 * 1024 * 1024  # as Hermes' own clients

# What `hermes chat` passes on from its shell. Hermes filters it again.
_ENV_NAMES = {
    "HERMES_EPHEMERAL_SYSTEM_PROMPT",
    "HERMES_PREFILL_MESSAGES_FILE",
    "HERMES_INFERENCE_PROVIDER",
    "HERMES_ENABLE_PROJECT_PLUGINS",
    "PATH",
    "VIRTUAL_ENV",
    "GOPATH",
    "GOROOT",
    "CARGO_HOME",
    "RUSTUP_HOME",
    "JAVA_HOME",
}
_ENV_PREFIXES = ("CONDA_", "NODE_", "NVM_", "PYENV_")
_SECRET_NAMES = (
    "KEY",
    "TOKEN",
    "SECRET",
    "PASSW",
    "CRED",
    "AUTH",
    "DSN",
    "WEBHOOK",
    "BEARER",
    "COOKIE",
)

# websockets logs the handshake, ticket included, at debug level.
_silent = logging.Logger("hermes-gateway")
_silent.disabled = True


class NotSent(Exception):
    """Hermes does not have the message, so the command may send it."""


class Lost(Exception):
    """Hermes may have the message, so it must never be sent again."""


class GatewayLink:
    def __init__(self, hermes: str | None):
        self._hermes = hermes
        self._connecting = threading.Lock()
        self._ws: Any = None
        self._ids = iter(range(1, 2**53))
        self._answers: dict[int, queue.Queue] = {}
        self._events: dict[str, queue.Queue] = {}
        self._used = 0.0
        self._refused_at: float | None = None
        self._warmed_at: float | None = None

    def warm(self) -> None:
        """Connect in the background, but only to a gateway that already runs."""
        now = time.monotonic()
        if self._ws or (self._warmed_at and now - self._warmed_at < _WARM_AGAIN_S):
            return
        self._warmed_at = now

        def attach() -> None:
            try:
                self.connect(start=False)
            except NotSent:
                pass  # the first message tries again and may start a gateway

        threading.Thread(target=attach, daemon=True).start()

    def connect(self, start: bool = True) -> None:
        with self._connecting:
            now = self._used = time.monotonic()
            if self._ws:
                return
            if self._refused_at and now - self._refused_at < _RETRY_S:
                raise NotSent("refused a moment ago")
            try:
                self._attach(start)
            except NotSent:
                if start:
                    self._refused_at = time.monotonic()
                raise

    def _attach(self, start: bool) -> None:
        command = [self._hermes, "gateway", "attach", "--json"]
        try:
            attached = subprocess.run(
                [*command, "--start"] if start else command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_ATTACH_TIMEOUT_S,
                cwd=os.path.expanduser("~"),
            )
            target = json.loads(attached.stdout)
            endpoint = target["endpoint"]
            if target["client_code_sha"] != endpoint["code_sha"]:
                raise NotSent("the gateway runs an older Hermes than the command")
        except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as e:
            # Not chained: the original can hold the command's output.
            raise NotSent(f"no address ({type(e).__name__})") from None
        opened: queue.Queue = queue.Queue()
        threading.Thread(target=self._hold, args=(target, opened), daemon=True).start()
        ws = opened.get()
        if ws is None:
            raise NotSent("no connection")
        try:
            owner = self.call("runtime.describe")
            creates = owner["session_create"]
            if (
                owner["profile_id"] != endpoint["profile_id"]
                or owner["instance_id"] != endpoint["instance_id"]
                or "tool" not in creates["sources"]
                or not {"cwd", "row_cwd", "client_env"} <= set(creates["parameters"])
            ):
                raise NotSent("the gateway does not offer what chat needs")
        except (NotSent, Lost, KeyError, TypeError) as e:
            ws.close()
            raise NotSent(str(e)) from None
        threading.Thread(target=self._close_when_idle, args=(ws,), daemon=True).start()

    def _close_when_idle(self, ws: Any) -> None:
        while self._ws is ws:
            left = _IDLE_S if self._events else self._used + _IDLE_S - time.monotonic()
            if left <= 0:
                ws.close()
                return
            time.sleep(left)

    def _hold(self, target: dict, opened: queue.Queue) -> None:
        """Open the connection, hand it over and read from it until it closes."""
        try:
            with connect(
                target["url"],
                subprotocols=target["protocols"],
                origin=None,
                proxy=None,
                ping_interval=None,
                max_size=_MAX_FRAME,
                logger=_silent,
            ) as ws:
                if ws.subprotocol != target["protocol"]:
                    return
                self._ws = ws
                opened.put(ws)
                for raw in ws:
                    self._deliver(json.loads(raw))
        except Exception:
            pass  # not opened, or lost; the ticket must not reach a traceback
        finally:
            self._ws = None
            opened.put(None)
            for waiting in [*self._answers.values(), *self._events.values()]:
                waiting.put(None)

    def _deliver(self, frame: dict) -> None:
        if "method" not in frame:
            if answer := self._answers.get(frame.get("id")):
                answer.put(frame)
        elif events := self._events.get(frame["params"].get("session_id")):
            events.put(frame["params"])

    def call(self, method: str, timeout: float = 30, **params: Any) -> dict:
        """Ask the gateway. NotSent if it refused or was never asked."""
        call_id = next(self._ids)
        answer = self._answers[call_id] = queue.Queue()
        try:
            ws = self._ws  # read after the queue is in place, see _hold
            if ws is None:
                raise NotSent("not connected")
            frame = {"jsonrpc": "2.0", "id": call_id, "method": method, "params": params}
            try:
                ws.send(json.dumps(frame))
                reply = answer.get(timeout=timeout)
            except (queue.Empty, WebSocketException, OSError):
                raise Lost(method) from None
            if reply is None:
                raise Lost(method)
            if "error" in reply:
                raise NotSent(str((reply["error"] or {}).get("message")))
            return reply["result"]
        finally:
            del self._answers[call_id]


class GatewayTurn:
    """One message. The engine stops and awaits it like a ``hermes chat`` process."""

    def __init__(self, link: GatewayLink, session_id: str | None):
        self.session_id = session_id
        self._link = link
        self.sending = False  # from here on Hermes may have the message
        self._lock = threading.Lock()
        self._stopped = False
        self._admission: str | None = None
        self._over = threading.Event()

    def poll(self) -> int | None:
        return 0 if self._over.is_set() else None

    def wait(self, timeout: float | None = None) -> int:
        if not self._over.wait(timeout):
            raise subprocess.TimeoutExpired("gateway turn", timeout or 0)
        return 0

    def terminate(self) -> None:
        with self._lock:
            self._stopped = True
            if not self.sending:
                self._over.set()  # and it will not be sent
            admission = self._admission
        if admission:
            self._cancel()

    kill = terminate

    def _cancel(self) -> None:
        """Stop this message only, whether it waits in the queue or runs."""
        try:
            self._link.call(
                "prompt.cancel",
                timeout=2,
                session_id=self.session_id,
                admission_id=self._admission,
            )
        except (NotSent, Lost):
            pass  # it was over already, or its loss is reported to run()

    def run(
        self,
        text: str,
        on_sent: Callable[[], None],
        on_event: Callable[[str, dict], None],
    ) -> tuple[dict, dict]:
        """Send ``text`` and return its final event and saved result.

        Raises NotSent only before the message is sent. After that it is Lost.
        """
        try:
            return self._run(text, on_sent, on_event)
        finally:
            self._over.set()

    def _run(self, text: str, on_sent: Callable, on_event: Callable) -> tuple[dict, dict]:
        link = self._link
        link.connect()
        try:
            if self.session_id:
                opened = link.call(
                    "session.resume", session_id=self.session_id, omit_messages=True
                )
            else:
                opened = link.call(
                    "session.create",
                    request_id=uuid.uuid4().hex,
                    source="tool",
                    cwd=os.path.realpath(os.path.expanduser("~")),
                    row_cwd="",
                    client_env=_client_env(),
                )
        except Lost as e:
            raise NotSent(str(e)) from None  # no message was part of that
        sid = opened["session_id"]
        events = link._events[sid] = queue.Queue()
        try:
            if any(turn.get("status") == "unknown" for turn in opened.get("pending", [])):
                raise NotSent("paused")  # the command explains how to go on
            with self._lock:
                if self._stopped:
                    raise NotSent("stopped")
                self.sending = True
            try:
                # finite: nobody is there to answer questions, like `hermes chat -q`
                receipt = link.call(
                    "prompt.submit",
                    session_id=sid,
                    submission_id=uuid.uuid4().hex,
                    text=text,
                    finite=True,
                )
            except NotSent as e:
                return {}, {"error": f"Hermes refused the message: {e}"}
            with self._lock:
                self.session_id = sid
                self._admission = receipt.get("admission_id")
                stopped = self._stopped
            on_sent()
            if stopped:
                self._cancel()
            return self._follow(events, on_event)
        finally:
            link._events.pop(sid, None)
            link._used = time.monotonic()
            try:
                # The command ends its session on exit as well.
                link.call(
                    "session.detach",
                    timeout=1,
                    session_id=sid,
                    subscription_id=opened["subscription_id"],
                    end_reason="cli_close",
                )
            except (NotSent, Lost):
                pass

    def _follow(self, events: queue.Queue, on_event: Callable) -> tuple[dict, dict]:
        while True:
            event = events.get()
            if event is None:
                raise Lost("disconnected")
            kind, payload = event.get("type"), event.get("payload") or {}
            if kind == "session.replay_gap":
                # The HUD fell behind and gets no more events; the result is saved.
                while (receipt := self._receipt())["status"] != "terminal":
                    time.sleep(1)
                return {"outcome": receipt.get("outcome")}, receipt.get("result") or {}
            # A message cancelled in the queue carries its id only in the payload.
            admission = event.get("admission_id") or payload.get("admission_id")
            if admission != self._admission:
                continue  # another message in this chat, such as one from a terminal
            if kind == "message.complete":
                try:
                    return payload, self._receipt().get("result") or {}
                except Lost:
                    return payload, {}
            if kind == "approval.request":
                self._answer("approval.respond", payload, choice="deny")
            elif kind == "clarify.request":
                self._answer("clarify.respond", payload, answer="")
            else:
                on_event(kind, payload)

    def _receipt(self) -> dict:
        try:
            return self._link.call(
                "prompt.receipt",
                session_id=self.session_id,
                admission_id=self._admission,
                include_result=True,
            )
        except NotSent as e:
            raise Lost(str(e)) from None

    def _answer(self, method: str, asked: dict, **answer: str) -> None:
        """Hermes should not ask in a finite turn. If it does, never agree."""
        try:
            self._link.call(
                method,
                session_id=self.session_id,
                execution_generation=asked.get("execution_generation"),
                prompt_id=asked.get("prompt_id"),
                **answer,
            )
        except (NotSent, Lost):
            pass


def _client_env() -> dict[str, str]:
    names = set(_ENV_NAMES)
    try:
        config = load_yaml((Path(default_hermes_dir()) / "config.yaml").read_text("utf-8"))
        names.update(config["terminal"]["client_env_passthrough"])
    except Exception:
        pass  # not configured
    return {
        name: value
        for name, value in os.environ.items()
        if (name in names or name.startswith(_ENV_PREFIXES))
        and not any(secret in name.upper() for secret in _SECRET_NAMES)
    }
