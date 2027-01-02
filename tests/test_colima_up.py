"""Runs deploy/launchd/bin/colima-up.sh against stand-ins for Lima and Colima.

The script decides whether a PID file is stale and whether a VM died. A wrong
answer can kill an unrelated program or open a live database's disk twice, so
each decision is exercised with real processes.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "launchd" / "bin" / "colima-up.sh"

STUBS = {
    "tailscale": "echo 100.64.0.1",
    # Status comes from a file; like Lima, an unsound PID file means Broken.
    "limactl": """
echo "$*" >> "$T/limactl-calls"
[ "$1" = list ] || exit 0
for f in vz.pid ha.pid; do
    [ -f "$LIMA_HOME/colima/$f" ] && [ -f "$T/pid-files-matter" ] && { echo Broken; exit 0; }
done
if [ -s "$T/next-statuses" ]; then
    head -1 "$T/next-statuses"
    sed 1d "$T/next-statuses" > "$T/rest" && mv "$T/rest" "$T/next-statuses"
else
    cat "$T/status"
fi
""",
    # Like colima: stays up after the VM stops, and exits 0 on SIGTERM.
    "colima": """
echo "$*" >> "$T/colima-calls"
trap 'echo TERM >> "$T/colima-calls"; exit 0' TERM
while :; do sleep 0.05; done
""",
    # Two uses: ask the host agent, and ping the monitor.
    "curl": """
case "$*" in *--unix-socket*) [ -f "$T/agent-answers" ]; exit ;; esac
echo "${@: -1}" >> "$T/pings"
[ -f "$T/ping-slow" ] && sleep 1
[ ! -f "$T/ping-fails" ] || { echo "curl: (6) no such host" >&2; exit 6; }
""",
    "lsof": 'cat "$T/disk-holders" 2>/dev/null',
}


class Mac:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.lima = root / ".colima" / "_lima"
        self.vm = self.lima / "colima"
        self.net = self.lima / "_networks" / "user-v2" / "usernet_user-v2.pid"
        self.disk = self.lima / "_disks" / "colima" / "datadisk"
        for d in (self.vm, self.net.parent, self.disk.parent, root / "bin", root / "hrserv/logs"):
            d.mkdir(parents=True)
        self.disk.touch()
        for name, body in STUBS.items():
            stub = root / "bin" / name
            stub.write_text(f"#!/bin/bash\n{body}\n")
            stub.chmod(0o755)
        self.status("Stopped")
        self.processes: list[subprocess.Popen[str]] = []

    def status(self, value: str) -> None:
        tmp = self.root / "status.new"
        tmp.write_text(value + "\n")
        tmp.rename(self.root / "status")

    def process(self, *args: str) -> subprocess.Popen[str]:
        """A live process whose command line holds the given arguments."""
        p = subprocess.Popen(
            ["/bin/bash", "-c", "while :; do sleep 0.1; done", *args],
            text=True,
            start_new_session=True,
        )
        self.processes.append(p)
        return p

    def start(self, **env: str) -> subprocess.Popen[str]:
        with (self.root / "log").open("a") as log:
            p = subprocess.Popen(
                ["/bin/bash", str(SCRIPT)],
                stdout=log,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
                env={
                    "PATH": f"{self.root / 'bin'}:/usr/bin:/bin:/usr/sbin:/sbin",
                    "HOME": str(self.root),
                    "T": str(self.root),
                    "HRSERV_DIR": str(self.root / "hrserv"),
                    "TAILSCALE_BIN": str(self.root / "bin" / "tailscale"),
                    "COLIMA_BIN": str(self.root / "bin" / "colima"),
                    "LIMACTL_BIN": str(self.root / "bin" / "limactl"),
                    "WATCH_SECS": "0.1",
                    **env,
                },
            )
        self.processes.append(p)
        return p

    def read(self, name: str) -> str:
        f = self.root / name
        return f.read_text() if f.exists() else ""

    def wait_for(self, condition: Callable[[], bool], what: str) -> None:
        deadline = time.monotonic() + 15
        while not condition():
            assert time.monotonic() < deadline, f"no {what}; log:\n{self.read('log')}"
            time.sleep(0.02)

    def started(self) -> None:
        self.wait_for(lambda: "start" in self.read("colima-calls"), "colima start")

    def checks(self) -> int:
        return self.read("limactl-calls").count("list")

    def more_checks(self, n: int) -> None:
        target = self.checks() + n
        self.wait_for(lambda: self.checks() >= target, "further status checks")

    def run_vm(self, **env: str) -> subprocess.Popen[str]:
        """Start, and let the watcher see the VM running."""
        p = self.start(**env)
        self.started()
        self.status("Running")
        self.more_checks(3)
        return p


@pytest.fixture
def mac(tmp_path: Path) -> Iterator[Mac]:
    m = Mac(tmp_path)
    yield m
    for p in m.processes:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(p.pid, signal.SIGKILL)
        p.wait(timeout=10)


def _stale(mac: Mac) -> None:
    """Lima believes the saved PIDs, and the host agent is gone."""
    mac.status("Stopped")
    (mac.root / "pid-files-matter").touch()


# --- State left by an unclean shutdown ---------------------------------------


def test_clean_boot_starts_colima_without_switching_the_context(mac: Mac) -> None:
    mac.start()
    mac.started()
    assert mac.read("colima-calls") == "start --foreground --activate=false\n"


@pytest.mark.parametrize("name", ["vz.pid", "ha.pid"])
@pytest.mark.parametrize(
    "args",
    [
        ("AudioHelper",),
        ("hostagent", "{lima}/colima-avserv/ha.pid"),
        ("colima start avserv --foreground",),
    ],
    ids=["program", "other VM", "other colima"],
)
def test_reused_pid_loses_its_file_and_nobody_is_killed(
    mac: Mac, name: str, args: tuple[str, ...]
) -> None:
    """The other VM's folder starts with our folder's name."""
    _stale(mac)
    other = mac.process(*(a.format(lima=mac.lima.resolve()) for a in args))
    (mac.vm / name).write_text(f"{other.pid}\n")
    mac.start()
    mac.started()
    assert other.poll() is None, "an unrelated program was killed"
    assert not (mac.vm / name).exists()


def test_live_host_agent_that_does_not_answer_is_left_alone(mac: Mac) -> None:
    """Removing its files would start a second VM on a live database's disk."""
    _stale(mac)
    agent = mac.process("hostagent", "--pidfile", f"{mac.vm.resolve()}/ha.pid")
    for name in ("vz.pid", "ha.pid"):
        (mac.vm / name).write_text(f"{agent.pid}\n")
    assert mac.start().wait(timeout=15) == 1
    assert agent.poll() is None
    assert (mac.vm / "vz.pid").exists() and (mac.vm / "ha.pid").exists()
    assert mac.read("colima-calls") == ""


def test_live_host_agent_is_recognised_through_a_linked_folder(mac: Mac) -> None:
    """Lima puts the resolved folder in its command line."""
    _stale(mac)
    real = mac.root / "elsewhere"
    (mac.root / ".colima").rename(real)
    (mac.root / ".colima").symlink_to(real)
    agent = mac.process("hostagent", "--pidfile", f"{(real / '_lima/colima').resolve()}/ha.pid")
    (mac.vm / "ha.pid").write_text(f"{agent.pid}\n")
    assert mac.start().wait(timeout=15) == 1
    assert (mac.vm / "ha.pid").exists()


@pytest.mark.parametrize("case", ["lima", "unreadable", "empty"])
def test_unknown_owner_of_a_pid_changes_nothing(mac: Mac, case: str) -> None:
    _stale(mac)
    other = mac.process("lima-driver-vz")
    (mac.vm / "vz.pid").write_text("" if case == "empty" else f"{other.pid}\n")
    if case == "unreadable":
        ps = mac.root / "bin" / "ps"
        ps.write_text("#!/bin/bash\nexit 1\n")
        ps.chmod(0o755)
    assert mac.start().wait(timeout=15) == 1
    assert (mac.vm / "vz.pid").exists()
    assert mac.read("colima-calls") == ""


def test_answering_host_agent_means_hands_off(mac: Mac) -> None:
    _stale(mac)
    (mac.root / "agent-answers").touch()
    other = mac.process("AudioHelper")
    (mac.vm / "vz.pid").write_text(f"{other.pid}\n")
    mac.start()
    mac.started()
    assert (mac.vm / "vz.pid").exists()


def test_disk_still_open_means_no_second_vm(mac: Mac) -> None:
    (mac.root / "disk-holders").write_text("4242\n")
    assert mac.start().wait(timeout=15) == 1
    assert mac.read("colima-calls") == ""
    assert "4242" in mac.read("log")


def test_the_script_never_force_stops_a_vm(mac: Mac) -> None:
    _stale(mac)
    (mac.vm / "vz.pid").write_text(f"{mac.process('AudioHelper').pid}\n")
    mac.start()
    mac.started()
    assert "stop" not in mac.read("limactl-calls")


# --- The network file every VM shares ----------------------------------------


@pytest.mark.parametrize("live", [True, False], ids=["live", "reused"])
def test_shared_network_file_goes_only_when_its_pid_is_another_program(
    mac: Mac, live: bool
) -> None:
    args = ("usernet", "-p", str(mac.net.resolve())) if live else ("AudioHelper",)
    # As one argument, so that the command line reads as Lima's does.
    owner = mac.process(" ".join(args))
    mac.net.write_text(f"{owner.pid}\n")
    mac.start()
    mac.started()
    assert mac.net.exists() is live
    assert owner.poll() is None


def test_network_file_rewritten_during_the_cleanup_is_put_back(mac: Mac) -> None:
    """The other VM may start the network between our check and the removal."""
    mac.net.write_text(f"{mac.process('AudioHelper').pid}\n")
    mv = mac.root / "bin" / "mv"
    mv.write_text(
        '#!/bin/bash\n[ "$1" = -n ] || echo 777 > "$1"\nexec /bin/mv "$@"\n', encoding="utf-8"
    )
    mv.chmod(0o755)
    mac.start()
    mac.started()
    assert mac.net.read_text() == "777\n"


# --- A VM that stops later ---------------------------------------------------


def _agent_log(mac: Mac, line: str) -> None:
    (mac.vm / "ha.stderr.log").write_text(f'{{"level":"info","msg":"{line}"}}\n')


ASKED = "Received SIGINT, shutting down the host agent"
DIED = "Driver stopped due to error: `EOF`"


def test_requested_stop_ends_colima_cleanly(mac: Mac) -> None:
    """Exit 0: launchd leaves it stopped, and a plain kickstart works again."""
    p = mac.run_vm()
    _agent_log(mac, ASKED)
    mac.status("Stopped")
    assert p.wait(timeout=15) == 0
    assert mac.read("colima-calls").endswith("TERM\n")


def test_forced_stop_counts_as_requested(mac: Mac) -> None:
    """It logs nothing, but it removes Lima's record of the boot."""
    p = mac.run_vm()
    _agent_log(mac, "Time sync")
    mac.status("Stopped")
    assert p.wait(timeout=15) == 0


@pytest.mark.parametrize("line", [DIED, "Time sync"], ids=["driver error", "agent killed"])
def test_dead_vm_ends_colima_as_a_failure(mac: Mac, line: str) -> None:
    """Anything but exit 0 makes launchd run the script again."""
    p = mac.run_vm()
    (mac.vm / "boot-session.tmp").write_text("BOOT\n")
    _agent_log(mac, line)
    mac.status("Stopped")
    assert p.wait(timeout=15) == -signal.SIGKILL
    kept = list((mac.root / "hrserv" / "logs").glob("vm-death-*.log"))
    assert len(kept) == 1 and line in kept[0].read_text()


def test_deaths_in_a_row_stop_the_restarts(mac: Mac) -> None:
    deaths = mac.root / ".hrserv" / "vm-deaths"
    deaths.parent.mkdir()
    now = int(time.time())
    deaths.write_text(f"{now - 300}\n{now - 200}\n{now - 100}\n")
    p = mac.run_vm()
    _agent_log(mac, DIED)
    mac.status("Stopped")
    mac.wait_for(lambda: "needs a person" in mac.read("log"), "message")
    time.sleep(0.5)
    assert p.poll() is None


def test_old_deaths_do_not_count(mac: Mac) -> None:
    deaths = mac.root / ".hrserv" / "vm-deaths"
    deaths.parent.mkdir()
    old = int(time.time()) - 7200
    deaths.write_text(f"{old}\n{old}\n{old}\n")
    p = mac.run_vm()
    _agent_log(mac, DIED)
    mac.status("Stopped")
    assert p.wait(timeout=15) == -signal.SIGKILL
    assert len(deaths.read_text().splitlines()) == 1


@pytest.mark.parametrize("status", ["Broken", "", "Running"])
def test_only_a_stopped_vm_is_acted_on(mac: Mac, status: str) -> None:
    """Broken, or no answer from Lima, may still be a live VM."""
    p = mac.run_vm()
    _agent_log(mac, DIED)
    mac.status(status)
    mac.more_checks(8)
    assert p.poll() is None
    assert mac.read("colima-calls").count("TERM") == 0


def test_vm_that_has_not_started_yet_is_not_dead(mac: Mac) -> None:
    p = mac.start()
    mac.started()
    _agent_log(mac, DIED)
    mac.more_checks(8)
    assert p.poll() is None


def test_broken_is_reported_once_and_not_while_starting(mac: Mac) -> None:
    """Lima says Broken for a moment on every start."""
    mac.start()
    mac.started()
    mac.status("Broken")
    mac.more_checks(4)
    assert "Lima reports" not in mac.read("log")
    mac.status("Running")
    mac.more_checks(3)
    mac.status("Broken")
    mac.more_checks(5)
    assert mac.read("log").count("WARNING: Lima reports") == 1


def test_short_stop_is_ridden_out(mac: Mac) -> None:
    """Colima restarts the VM itself on some starts."""
    p = mac.run_vm()
    _agent_log(mac, ASKED)
    (mac.root / "next").write_text("Stopped\nStopped\nRunning\n" * 3)
    (mac.root / "next").rename(mac.root / "next-statuses")
    mac.wait_for(lambda: mac.read("next-statuses") == "", "statuses read")
    mac.more_checks(2)
    assert p.poll() is None


def test_watcher_ends_with_colima(mac: Mac) -> None:
    p = mac.run_vm()
    p.terminate()
    assert p.wait(timeout=15) == 0
    time.sleep(0.5)
    before = mac.checks()
    time.sleep(0.5)
    assert mac.checks() == before, "the watcher outlived colima"


# --- The alert ---------------------------------------------------------------

PING_URL = "https://ping.invalid/x"


def _monitor(mac: Mac, line: str = f"VM_PING_URL={PING_URL}") -> None:
    env = mac.root / ".hrserv" / "vm.env"
    env.parent.mkdir(exist_ok=True)
    env.write_text(line + "\n")


def _pings(mac: Mac) -> list[str]:
    return mac.read("pings").splitlines()


def _die(mac: Mac) -> None:
    (mac.vm / "boot-session.tmp").write_text("BOOT\n")
    _agent_log(mac, DIED)
    mac.status("Stopped")


@pytest.mark.parametrize(
    "line",
    [
        f"VM_PING_URL={PING_URL}",
        f'VM_PING_URL="{PING_URL}/"\r',
        f'VM_PING_URL="{PING_URL}"   # the check',
    ],
    ids=["plain", "quoted, slash, CRLF", "comment"],
)
def test_dead_vm_alerts_before_colima_ends(mac: Mac, line: str) -> None:
    """launchd kills what is left of the job once colima is gone, so an alert
    sent afterwards might never leave."""
    _monitor(mac, line)
    p = mac.run_vm()
    mac.wait_for(lambda: _pings(mac) == [PING_URL], "heartbeat")
    (mac.root / "ping-slow").touch()
    _die(mac)
    mac.wait_for(lambda: _pings(mac) == [PING_URL, f"{PING_URL}/fail"], "alert")
    assert p.poll() is None, "colima ended before the alert was sent"
    assert p.wait(timeout=15) == -signal.SIGKILL


def test_every_death_alerts_again(mac: Mac) -> None:
    """The monitor tells only a change, so a heartbeat must come in between."""
    _monitor(mac)
    for _ in range(2):
        (mac.root / "colima-calls").unlink(missing_ok=True)
        p = mac.run_vm()
        mac.wait_for(lambda: _pings(mac)[-1:] == [PING_URL], "heartbeat")
        _die(mac)
        assert p.wait(timeout=15) == -signal.SIGKILL
    assert _pings(mac) == [PING_URL, f"{PING_URL}/fail"] * 2


def test_vm_left_down_alerts_and_the_heartbeat_stops(mac: Mac) -> None:
    _monitor(mac)
    p = mac.run_vm(MAX_DEATHS_PER_HOUR="0", PING_SECS="0")
    _die(mac)
    mac.wait_for(lambda: f"{PING_URL}/fail" in _pings(mac), "alert")
    time.sleep(0.5)
    assert _pings(mac).count(f"{PING_URL}/fail") == 1
    assert _pings(mac)[-1] == f"{PING_URL}/fail"
    assert p.poll() is None


def test_requested_stop_sends_no_alert(mac: Mac) -> None:
    _monitor(mac)
    p = mac.run_vm()
    _agent_log(mac, ASKED)
    mac.status("Stopped")
    assert p.wait(timeout=15) == 0
    assert f"{PING_URL}/fail" not in _pings(mac)


@pytest.mark.parametrize("status", ["Stopped", "Broken", ""])
def test_no_heartbeat_unless_the_vm_runs(mac: Mac, status: str) -> None:
    _monitor(mac)
    mac.start(PING_SECS="0")
    mac.started()
    mac.status(status)
    mac.more_checks(5)
    assert _pings(mac) == []


def test_heartbeat_is_not_sent_at_every_check(mac: Mac) -> None:
    _monitor(mac)
    mac.run_vm(PING_SECS="3600")
    mac.more_checks(8)
    assert _pings(mac) == [PING_URL]


def test_heartbeat_repeats(mac: Mac) -> None:
    _monitor(mac)
    mac.run_vm(PING_SECS="1")
    mac.wait_for(lambda: len(_pings(mac)) >= 3, "repeated heartbeats")


def test_url_added_later_is_used_without_a_restart(mac: Mac) -> None:
    """A restart takes uploads down."""
    mac.run_vm(PING_SECS="0")
    assert "nobody is told" in mac.read("log")
    _monitor(mac)
    mac.wait_for(lambda: _pings(mac) != [], "heartbeat")


def test_unreachable_monitor_never_blocks_the_recovery(mac: Mac) -> None:
    _monitor(mac)
    (mac.root / "ping-fails").touch()
    p = mac.run_vm(PING_SECS="0")
    mac.more_checks(5)
    assert mac.read("log").count("heartbeat was not sent") == 1, "one line per outage"
    _die(mac)
    assert p.wait(timeout=15) == -signal.SIGKILL
    log = mac.read("log")
    assert "alert was not sent" in log
    assert PING_URL not in log, "the URL works like a password"


def test_no_url_still_recovers(mac: Mac) -> None:
    p = mac.run_vm()
    _die(mac)
    assert p.wait(timeout=15) == -signal.SIGKILL
    assert _pings(mac) == []


def test_alert_that_was_not_sent_goes_out_before_the_next_heartbeat(mac: Mac) -> None:
    """Otherwise the heartbeat would say that nothing happened."""
    _monitor(mac)
    (mac.root / "ping-fails").touch()
    p = mac.run_vm()
    _die(mac)
    assert p.wait(timeout=15) == -signal.SIGKILL
    for name in ("ping-fails", "pings", "colima-calls"):
        (mac.root / name).unlink()
    mac.run_vm()
    mac.wait_for(lambda: len(_pings(mac)) >= 2, "late alert and heartbeat")
    mac.more_checks(4)
    assert _pings(mac) == [f"{PING_URL}/fail", PING_URL]


def test_vm_back_during_the_alert_is_kept_and_reported_at_once(mac: Mac) -> None:
    """Until a heartbeat arrives, the next death would not alert."""
    _monitor(mac)
    p = mac.run_vm()
    mac.wait_for(lambda: _pings(mac) == [PING_URL], "heartbeat")
    (mac.root / "ping-slow").touch()
    _die(mac)
    mac.wait_for(lambda: len(_pings(mac)) == 2, "alert")
    mac.status("Running")
    mac.wait_for(lambda: len(_pings(mac)) == 3, "heartbeat")
    assert _pings(mac)[1:] == [f"{PING_URL}/fail", PING_URL]
    assert p.poll() is None


@pytest.mark.parametrize(
    "url",
    [f"{PING_URL}?a=b", "https://host-and-secret-run-together", "secret", f"{PING_URL}[1]"],
)
def test_unusable_url_is_refused_and_not_logged(mac: Mac, url: str) -> None:
    """After a "?", the failure would be requested as a heartbeat."""
    _monitor(mac, f"VM_PING_URL={url}")
    p = mac.run_vm(PING_SECS="0")
    _die(mac)
    assert p.wait(timeout=15) == -signal.SIGKILL
    assert _pings(mac) == []
    assert "no usable VM_PING_URL" in mac.read("log")
    assert url not in mac.read("log")


@pytest.mark.parametrize("answer", ["ok", "later", "silence"])
def test_real_curl_reports_a_death_without_holding_up_the_recovery(mac: Mac, answer: str) -> None:
    """The stand-in cannot show that curl gives up in time or sees an error."""
    got: list[tuple[str, str]] = []

    class Monitor(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            got.append((self.path, body))
            if self.path.endswith("/fail") and answer == "silence":
                time.sleep(20)
            if self.path.endswith("/fail") and answer == "later":
                self.send_response(503)
                self.send_header("Retry-After", "60")
            else:
                self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Monitor)
    server.daemon_threads = True
    server.block_on_close = False
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        (mac.root / "bin" / "curl").unlink()
        _monitor(mac, f"VM_PING_URL=http://127.0.0.1:{server.server_port}/x")
        p = mac.run_vm()
        mac.wait_for(lambda: got == [("/x", "")], "heartbeat")
        _die(mac)
        assert p.wait(timeout=12) == -signal.SIGKILL
    finally:
        server.shutdown()
        server.server_close()
    assert got[1:] == [("/x/fail", "The VM died. It is being started again.")]
    assert ("alert was not sent" in mac.read("log")) is (answer != "ok")


def test_failed_heartbeat_is_tried_again_at_the_next_check(mac: Mac) -> None:
    """Until one arrives after a death, the next death would not alert."""
    _monitor(mac)
    (mac.root / "ping-fails").touch()
    mac.run_vm(PING_SECS="3600")
    mac.wait_for(lambda: len(_pings(mac)) >= 2, "second attempt")
