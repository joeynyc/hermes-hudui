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
_SUBMIT_TIMEOUT_S = 10  # then ask again, which is safe, see GatewayTurn._submit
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
        self._events: dict[queue.Queue, str] = {}  # one per turn, with its session
        self._membership = threading.Lock()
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
            for waiting in [*self._answers.values(), *self._events]:
                waiting.put(None)

    def _deliver(self, frame: dict) -> None:
        if "method" not in frame:
            if answer := self._answers.get(frame.get("id")):
                answer.put(frame)
        else:
            for events, session_id in list(self._events.items()):
                if session_id == frame["params"].get("session_id"):
                    events.put(frame["params"])

    def open(self, session_id: str | None) -> tuple[dict, queue.Queue]:
        """Resume or create a session and listen to it."""
        with self._membership:
            if session_id:
                opened = self.call("session.resume", session_id=session_id, omit_messages=True)
            else:
                opened = self.call(
                    "session.create",
                    request_id=uuid.uuid4().hex,
                    source="tool",
                    cwd=os.path.realpath(os.path.expanduser("~")),
                    row_cwd="",
                    client_env=_client_env(),
                )
            events: queue.Queue = queue.Queue()
            self._events[events] = opened["session_id"]
            return opened, events

    def close(self, opened: dict, events: queue.Queue) -> None:
        """Stop listening, and leave the session if no other turn listens to it.

        Hermes has one subscription per session and connection, so leaving would
        also cut off a newer turn in the same chat.
        """
        with self._membership:
            self._events.pop(events, None)
            self._used = time.monotonic()
            if opened["session_id"] in self._events.values():
                return
            try:
                # The command ends its session on exit as well.
                self.call(
                    "session.detach",
                    timeout=1,
                    session_id=opened["session_id"],
                    subscription_id=opened["subscription_id"],
                    end_reason="cli_close",
                )
            except (NotSent, Lost):
                pass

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
        on_session: Callable[[str], None],
        on_sent: Callable[[], None],
        on_event: Callable[[str, dict], None],
    ) -> tuple[dict, dict]:
        """Send ``text`` and return its final event and saved result.

        ``on_session`` gets the session just before the message is sent to it, so
        that the chat keeps it even if Hermes' answer is lost.
        Raises NotSent only before the message is sent. After that it is Lost.
        """
        try:
            return self._run(text, on_session, on_sent, on_event)
        finally:
            self._over.set()

    def _run(
        self, text: str, on_session: Callable, on_sent: Callable, on_event: Callable
    ) -> tuple[dict, dict]:
        self._link.connect()
        try:
            self._opened, self._events = self._link.open(self.session_id)
        except Lost as e:
            raise NotSent(str(e)) from None  # no message was part of that
        try:
            pending = self._opened.get("pending", [])
            if any(turn.get("status") == "unknown" for turn in pending):
                raise NotSent("paused")  # the command explains how to go on
            with self._lock:
                if self._stopped:
                    raise NotSent("stopped")
                self.sending = True
                self.session_id = self._opened["session_id"]
                on_session(self.session_id)
            try:
                receipt = self._submit(text)
            except NotSent as e:
                return {}, {"error": f"Hermes refused the message: {e}"}
            with self._lock:
                self._admission = receipt.get("admission_id")
                stopped = self._stopped
            on_sent()
            if stopped:
                self._cancel()
            if receipt.get("status") == "terminal":
                return self._saved()  # it ended while its answer was lost
            return self._follow(on_event)
        except Lost:
            if self._stopped and self._admission:
                # The request to cancel may be lost as well, and the message still runs.
                try:
                    self._reopen()
                    self._cancel()
                except NotSent:
                    pass
            raise
        finally:
            self._link.close(self._opened, self._events)

    def _submit(self, text: str) -> dict:
        """Hand over the message and return Hermes' receipt for it.

        Hermes runs a ``submission_id`` once and answers a repeat with the receipt
        it already has. So if the answer is lost, asking again is safe, and it is the
        only way to learn the name by which the message can be cancelled.
        """
        message = {
            "session_id": self.session_id,
            "submission_id": uuid.uuid4().hex,
            "text": text,
            # nobody is there to answer questions, like `hermes chat -q`
            "finite": True,
        }
        try:
            return self._link.call("prompt.submit", timeout=_SUBMIT_TIMEOUT_S, **message)
        except Lost:
            try:
                self._reopen()
                return self._link.call("prompt.submit", **message)
            except NotSent as e:
                raise Lost(str(e)) from None

    def _reopen(self) -> None:
        """Listen to the session anew, over a new connection if the old one is gone."""
        self._link.connect()
        before = self._opened, self._events
        self._opened, self._events = self._link.open(self.session_id)
        self._link.close(*before)

    def _saved(self) -> tuple[dict, dict]:
        while (receipt := self._receipt())["status"] != "terminal":
            time.sleep(1)
        return {"outcome": receipt.get("outcome")}, receipt.get("result") or {}

    def _follow(self, on_event: Callable) -> tuple[dict, dict]:
        while True:
            event = self._events.get()
            if event is None:
                raise Lost("disconnected")
            kind, payload = event.get("type"), event.get("payload") or {}
            if kind == "session.replay_gap":
                # The HUD fell behind and gets no more events; the result is saved.
                return self._saved()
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
