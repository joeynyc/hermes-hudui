import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

import backend.chat.engine as engine_module
import backend.collectors.gateway as gateway
import backend.hermes_cli as hermes_cli
from backend.api.cache import cache_clear


class FakeCli:
    """A launcher on PATH whose probes are counted and can be held open."""

    def __init__(self, path):
        self.path = path
        self.version = "hermes 1"
        self.returncode = 0
        self.calls = 0
        self.now = 1000.0
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.install()

    def install(self, body="#!/bin/sh\n"):
        self.path.write_text(body)
        self.path.chmod(0o755)

    def hold(self):
        self.started.clear()
        self.release = threading.Event()

    def run(self, argv, **_kwargs):
        assert argv == [str(self.path), "--version"]
        self.calls += 1
        result = SimpleNamespace(
            returncode=self.returncode, stdout=self.version, stderr=""
        )
        release = self.release
        self.started.set()
        assert release.wait(timeout=10)
        return result


@pytest.fixture
def cli(tmp_path, monkeypatch):
    for name in ("_cached", "_inflight", "_update_process"):
        monkeypatch.setattr(hermes_cli, name, None)
    fake = FakeCli(tmp_path / "hermes")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(
        hermes_cli, "time", SimpleNamespace(monotonic=lambda: fake.now)
    )
    monkeypatch.setattr(hermes_cli.subprocess, "run", fake.run)
    yield fake
    fake.release.set()


def _wait_for_refresh():
    inflight = hermes_cli._inflight
    if inflight is not None:
        inflight[1].result(timeout=10)


def test_success_is_reused_until_the_launcher_changes(cli) -> None:
    expected = ("ok", str(cli.path), "hermes 1")
    assert hermes_cli.hermes_cli_info() == expected
    assert hermes_cli.hermes_cli_info() == expected
    assert cli.calls == 1

    cli.version = "hermes 2"
    cli.install("#!/bin/sh\n# upgraded\n")
    assert hermes_cli.hermes_cli_info() == ("ok", str(cli.path), "hermes 2")


def test_missing_cli_is_noticed_despite_a_cached_success(cli) -> None:
    hermes_cli.hermes_cli_info()
    cli.path.unlink()
    assert hermes_cli.hermes_cli_info() == ("broken", "", "hermes CLI not found")


def test_failure_is_not_cached(cli) -> None:
    cli.returncode = 1
    assert hermes_cli.hermes_cli_info()[0] == "warning"
    cli.returncode = 0
    assert hermes_cli.hermes_cli_info()[0] == "ok"


@pytest.mark.parametrize(("returncode", "status"), [(0, "ok"), (1, "warning")])
def test_concurrent_callers_share_one_probe(cli, monkeypatch, returncode, status) -> None:
    callers = 8
    waiting = threading.Semaphore(0)

    class ObservedFuture(hermes_cli.Future):
        def result(self, timeout=None):
            waiting.release()
            return super().result(timeout)

    monkeypatch.setattr(hermes_cli, "Future", ObservedFuture)
    cli.returncode = returncode
    cli.hold()
    with ThreadPoolExecutor(callers) as pool:
        results = [pool.submit(hermes_cli.hermes_cli_info) for _ in range(callers)]
        try:
            for _ in range(callers):
                assert waiting.acquire(timeout=10)
        finally:
            cli.release.set()
        assert {r.result(timeout=10)[0] for r in results} == {status}
    assert cli.calls == 1


def test_expired_answer_is_served_while_one_refresh_runs(cli) -> None:
    hermes_cli.hermes_cli_info()
    cli.now += hermes_cli.VERSION_TTL
    cli.version = "hermes 2"
    cli.hold()

    assert hermes_cli.hermes_cli_info()[2] == "hermes 1"
    assert hermes_cli.hermes_cli_info()[2] == "hermes 1"
    assert cli.started.wait(timeout=10)
    cli.release.set()
    _wait_for_refresh()

    assert hermes_cli.hermes_cli_info()[2] == "hermes 2"
    assert cli.calls == 2


def test_failed_refresh_drops_the_expired_answer(cli) -> None:
    hermes_cli.hermes_cli_info()
    cli.now += hermes_cli.VERSION_TTL
    cli.returncode = 1
    hermes_cli.hermes_cli_info()
    _wait_for_refresh()
    assert hermes_cli.hermes_cli_info()[0] == "warning"


def test_old_version_is_not_served_after_the_update_action(
    cli, tmp_path, monkeypatch
) -> None:
    update = SimpleNamespace(pid=4242, returncode=None)
    update.poll = lambda: update.returncode
    monkeypatch.setattr(gateway.subprocess, "Popen", lambda *a, **k: update)
    monkeypatch.setattr(gateway, "_action_procs", {})
    gateway.run_action("hermes-update", hermes_dir=str(tmp_path / "home"))

    # A probe that began during the update must not survive it either.
    cli.hold()
    with ThreadPoolExecutor(2) as pool:
        during = pool.submit(hermes_cli.hermes_cli_info)
        assert cli.started.wait(timeout=10)
        held = cli.release

        update.returncode = 0
        cli.version = "hermes 2"
        cli.release = threading.Event()
        cli.release.set()
        try:
            after = pool.submit(hermes_cli.hermes_cli_info)
            assert after.result(timeout=5)[2] == "hermes 2"
        finally:
            held.set()
        assert during.result(timeout=10)[2] == "hermes 1"
    assert hermes_cli.hermes_cli_info()[2] == "hermes 2"


def test_clear_cache_endpoint_forgets_the_version(cli) -> None:
    hermes_cli.hermes_cli_info()
    cli.version = "hermes 2"
    cache_clear()
    assert hermes_cli.hermes_cli_info()[2] == "hermes 2"


@pytest.mark.parametrize("returncode", [0, 1])
def test_engine_starts_without_waiting_but_answers_truthfully(
    cli, monkeypatch, returncode
) -> None:
    monkeypatch.setattr(engine_module.ChatEngine, "_instance", None)
    cli.returncode = returncode
    cli.hold()
    engine = engine_module.ChatEngine()  # returns while the probe is held open
    assert cli.started.wait(timeout=10)

    with ThreadPoolExecutor(1) as pool:
        available = pool.submit(engine.is_available)
        assert not available.done()
        cli.release.set()
        assert available.result(timeout=10) is (returncode == 0)

    if returncode:
        with pytest.raises(engine_module.ChatNotAvailableError):
            engine.create_session()
    else:
        assert engine.create_session().is_active


def test_chat_uses_a_cli_installed_after_startup(cli, monkeypatch) -> None:
    monkeypatch.setattr(engine_module.ChatEngine, "_instance", None)
    cli.path.unlink()
    engine = engine_module.ChatEngine()
    assert engine.is_available() is False

    cli.install()
    commands = []

    def fake_popen(cmd, **_kwargs):
        commands.append(cmd)
        raise OSError("stop here")

    monkeypatch.setattr(engine_module.subprocess, "Popen", fake_popen)
    session = engine.create_session()
    list(engine.send_message(session.id, "hi").iter_events())
    assert commands[0][0] == str(cli.path)
