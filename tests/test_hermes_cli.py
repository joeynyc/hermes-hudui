import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

import backend.chat.engine as engine_module
import backend.collectors.gateway as gateway
import backend.hermes_cli as hermes_cli
from backend.api.cache import cache_clear
from backend.cache import DEFAULT_TTL


class FakeCli:
    """A launcher on PATH whose probes are counted and can be held open."""

    def __init__(self, path):
        self.path = path
        self.version = "hermes 1"
        self.returncode = 0
        self.calls = 0
        self.now = 1000.0
        self.clock_read = threading.Semaphore(0)
        self.started = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.install()

    def install(self, body="#!/bin/sh\n"):
        self.path.write_text(body)
        self.path.chmod(0o755)

    def hold(self):
        self.started.clear()
        self.release.clear()

    def monotonic(self):
        self.now += 0.001
        self.clock_read.release()
        return self.now

    def run(self, argv, **_kwargs):
        assert argv == [str(self.path), "--version"]
        self.calls += 1
        result = SimpleNamespace(
            returncode=self.returncode, stdout=self.version, stderr=""
        )
        self.started.set()
        assert self.release.wait(timeout=10)
        return result


@pytest.fixture
def cli(tmp_path, monkeypatch):
    fake = FakeCli(tmp_path / "hermes")
    monkeypatch.setattr(hermes_cli, "_last", None)
    monkeypatch.setattr(hermes_cli, "_cleared_at", 0.0)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(hermes_cli, "time", SimpleNamespace(monotonic=fake.monotonic))
    monkeypatch.setattr(hermes_cli.subprocess, "run", fake.run)
    yield fake
    fake.release.set()


def test_success_is_reused_until_the_launcher_changes(cli) -> None:
    expected = ("ok", str(cli.path), "hermes 1")
    assert hermes_cli.hermes_cli_info() == expected
    assert hermes_cli.hermes_cli_info() == expected
    assert cli.calls == 1

    cli.version = "hermes 2"
    cli.install("#!/bin/sh\n# upgraded\n")
    assert hermes_cli.hermes_cli_info() == ("ok", str(cli.path), "hermes 2")


def test_expired_version_is_never_served(cli) -> None:
    hermes_cli.hermes_cli_info()
    cli.version = "hermes 2"  # upgraded without touching the launcher
    cli.now += DEFAULT_TTL
    assert hermes_cli.hermes_cli_info()[2] == "hermes 2"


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
def test_concurrent_callers_share_one_probe(cli, returncode, status) -> None:
    callers = 8
    cli.returncode = returncode
    cli.hold()
    with ThreadPoolExecutor(callers) as pool:
        results = [pool.submit(hermes_cli.hermes_cli_info) for _ in range(callers)]
        try:
            # Each caller reads the clock on arrival; the prober reads it twice.
            for _ in range(callers + 1):
                assert cli.clock_read.acquire(timeout=10)
        finally:
            cli.release.set()
        assert {r.result(timeout=10)[0] for r in results} == {status}
    assert cli.calls == 1


def test_clearing_the_cache_also_disowns_a_running_probe(cli) -> None:
    cli.hold()
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(hermes_cli.hermes_cli_info)
        assert cli.started.wait(timeout=10)
        cache_clear()  # must not wait for the probe
        cli.version = "hermes 2"
        cli.release.set()
        assert running.result(timeout=10)[2] == "hermes 1"
    assert hermes_cli.hermes_cli_info()[2] == "hermes 2"


def test_old_version_is_not_served_after_the_update_action(
    cli, tmp_path, monkeypatch
) -> None:
    update = SimpleNamespace(pid=4242, returncode=None)
    update.poll = lambda: update.returncode
    monkeypatch.setattr(gateway.subprocess, "Popen", lambda *a, **k: update)
    monkeypatch.setattr(gateway, "_action_procs", {})
    home = str(tmp_path / "home")
    gateway.run_action("hermes-update", hermes_dir=home)
    hermes_cli.hermes_cli_info()

    cli.version = "hermes 2"
    update.returncode = 0
    assert gateway.read_action_status("hermes-update", hermes_dir=home)["exit_code"] == 0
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
    # Chat never pays for the check again, whatever its result was.
    assert cli.calls == 1
