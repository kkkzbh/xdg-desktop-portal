# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: Copyright © the xdg-desktop-portal contributors

import errno
import os
import signal
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

import dbus
import dbusmock
import pytest

import tests.xdp_doc_utils as xdp_doc
import tests.xdp_utils as xdp


@pytest.fixture
def xdp_app_info() -> xdp.AppInfo:
    return xdp.AppInfoHost(app_id="")


@pytest.fixture
def xdp_available_executables() -> list[str]:
    return ["true", "bwrap", "fusermount3"]


def wait_for(predicate):
    deadline = time.monotonic() + 10
    while not predicate():
        assert time.monotonic() < deadline, (
            "Document portal did not reach expected state"
        )
        time.sleep(0.01)


def mount_id(path: Path):
    # Read the mount table without issuing a request to a stopped FUSE daemon.
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split()
        if fields[4] == str(path):
            return fields[0]
    return None


class PortalSession:
    """Run the actual document portal on a private bus and temporary XDG dirs."""

    def __init__(self, root, runtime, env, portal, store, monkeypatch):
        self.root = root
        self.runtime = runtime
        root.mkdir()
        runtime.mkdir(mode=0o700, exist_ok=True)
        self.env = env.copy()
        self.env.pop("LD_PRELOAD", None)
        self.env.pop("XDG_DESKTOP_PORTAL_TEST_APP_INFO_KIND", None)
        self.env["XDG_RUNTIME_DIR"] = str(runtime)
        for variable in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
            directory = root / variable.lower()
            directory.mkdir()
            self.env[variable] = str(directory)
        self.portal_path = portal
        self.store_path = store
        self.monkeypatch = monkeypatch
        self.processes = []
        self.cleanup = ExitStack()
        self.bus = dbusmock.PrivateDBus(dbusmock.BusType.SESSION)
        self.cleanup.callback(self.bus.stop)

    def start(self):
        # PrivateDBus.start changes the caller's bus address. Each client below
        # explicitly connects to its own bus, leaving the harness bus intact.
        with self.monkeypatch.context() as patch:
            patch.setenv("DBUS_SESSION_BUS_ADDRESS", "")
            self.bus.start()
        self.env["DBUS_SESSION_BUS_ADDRESS"] = self.bus.address
        self.connection = dbus.bus.BusConnection(self.bus.address)
        self.cleanup.callback(self.connection.close)
        store = self.spawn(self.store_path)
        wait_for(
            lambda: (
                self.connection.name_has_owner(
                    "org.freedesktop.impl.portal.PermissionStore"
                )
                or store.poll() is not None
            )
        )
        assert store.poll() is None, self.log(store)

    @staticmethod
    def stop_process(process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)

    def spawn(self, executable, *args, gated=False):
        command = [str(executable), *args]
        if gated:
            command = [
                sys.executable,
                "-c",
                (
                    "import os,sys; sys.stdin.buffer.read(1); "
                    "os.execv(sys.argv[1], sys.argv[1:])"
                ),
                *command,
            ]
        path = self.root / f"process-{len(self.processes)}.log"
        log = self.cleanup.enter_context(path.open("wb"))
        process = subprocess.Popen(
            command,
            env=self.env,
            stdin=subprocess.PIPE if gated else subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        self.cleanup.callback(self.stop_process, process)
        self.processes.append((process, path))
        return process

    def log(self, process):
        return next(path for p, path in self.processes if p is process).read_text()

    def start_portal(self, *args, gated=False, mount_namespace=False):
        if mount_namespace:
            return self.spawn(
                "bwrap",
                "--bind",
                "/",
                "/",
                "--dev-bind",
                "/dev",
                "/dev",
                "--die-with-parent",
                "--",
                str(self.portal_path),
                *args,
                gated=gated,
            )
        return self.spawn(self.portal_path, *args, gated=gated)

    def owner_pid(self):
        if not self.connection.name_has_owner("org.freedesktop.portal.Documents"):
            return None
        return self.connection.call_blocking(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "GetConnectionUnixProcessID",
            "s",
            ("org.freedesktop.portal.Documents",),
        )

    def ready(self, process):
        wait_for(lambda: self.owner_pid() == process.pid or process.poll() is not None)
        assert process.poll() is None, self.log(process)
        documents = xdp.get_document_portal_iface(self.connection)
        assert xdp_doc.get_mountpoint(documents) == self.runtime / "doc"
        assert mount_id(self.runtime / "doc") is not None
        return documents

    def export(self, process):
        documents = self.ready(process)
        path = self.root / "document"
        path.write_bytes(b"a document still accessible through its original mount")
        doc_id = xdp_doc.export_file(documents, path)
        exported = self.runtime / "doc" / doc_id / path.name
        assert exported.read_bytes() == path.read_bytes()
        return exported


@pytest.fixture
def sessions(
    tmp_path,
    xdp_env,
    xdg_document_portal_path,
    xdg_permission_store_path,
    monkeypatch,
):
    try:
        xdp.ensure_fuse_supported()
    except xdp.FuseNotSupportedException as error:
        pytest.skip(str(error))

    cleanup = ExitStack()
    runtimes = set()

    def cleanup_mount(runtime, env):
        mount = runtime / "doc"
        if mount_id(mount) is not None:
            subprocess.run(
                ["fusermount3", "-u", "-z", str(mount)],
                env=env,
                check=True,
                capture_output=True,
            )

    @contextmanager
    def session(name, runtime=None):
        root = tmp_path / name
        if runtime is None:
            runtime = tmp_path / f"{name}-runtime"
        portal_session = PortalSession(
            root,
            runtime,
            xdp_env,
            xdg_document_portal_path,
            xdg_permission_store_path,
            monkeypatch,
        )
        if runtime not in runtimes:
            runtimes.add(runtime)
            # The processes are stopped by their session contexts first.
            # Reclaim a disconnected mount even if a test failed after SIGKILL.
            cleanup.callback(cleanup_mount, runtime, portal_session.env)
        with portal_session.cleanup:
            portal_session.start()
            yield portal_session

    with cleanup:
        yield session


class TestDocumentMount:
    @pytest.mark.parametrize("replace", [False, True])
    @pytest.mark.parametrize("mount_namespace", [False, True])
    def test_other_bus_preserves_live_mount(self, sessions, replace, mount_namespace):
        with sessions("first") as first:
            original = first.start_portal()
            exported = first.export(original)
            mount = first.runtime / "doc"
            original_id = mount_id(mount)
            # Pin the original mount like an already-running Flatpak sandbox.
            # Without this, the original daemon may exit on external unmount,
            # hiding the reported "running but no longer mounted" state.
            descriptor = os.open(mount, os.O_PATH | os.O_DIRECTORY)
            try:
                with sessions("second", first.runtime) as second:
                    contender = second.start_portal(
                        *(["--replace"] if replace else []),
                        mount_namespace=mount_namespace,
                    )
                    contender.wait(timeout=10)
                    assert contender.returncode != 0
                    assert "Unable to acquire document mount" in second.log(contender)
                    assert mount_id(mount) == original_id
                    assert original.poll() is None
                    assert exported.read_bytes() == (
                        b"a document still accessible through its original mount"
                    )
                assert mount_id(mount) == original_id
                assert exported.read_bytes().startswith(b"a document")
                first.ready(original)
            finally:
                os.close(descriptor)

    def test_separate_runtime_directories(self, sessions):
        with sessions("first") as first, sessions("second") as second:
            original = first.start_portal()
            first_document = first.export(original)
            original_id = mount_id(first.runtime / "doc")
            other = second.start_portal()
            second.export(other)
            other.terminate()
            assert other.wait(timeout=10) == 0
            assert mount_id(first.runtime / "doc") == original_id
            assert first_document.read_bytes().startswith(b"a document")
            first.ready(original)

    def test_existing_live_mount(self, sessions):
        with sessions("first") as first:
            original = first.start_portal()
            exported = first.export(original)
            mount = first.runtime / "doc"
            original_id = mount_id(mount)
            # A lock pathname alone is not evidence that an existing FUSE
            # mount is dead. Replace the directory entry while its original
            # inode may still be locked, forcing the mount-state check.
            lock = first.runtime / "doc.lock"
            lock.touch()
            lock.rename(first.root / "original.lock")
            descriptor = os.open(mount, os.O_PATH | os.O_DIRECTORY)
            try:
                with sessions("second", first.runtime) as second:
                    contender = second.start_portal()
                    assert contender.wait(timeout=10) != 0
                    assert "still in use" in second.log(contender)
                    assert mount_id(mount) == original_id
                    assert original.poll() is None
                    assert exported.read_bytes().startswith(b"a document")
            finally:
                os.close(descriptor)

    @pytest.mark.parametrize("crash", [False, True])
    def test_restart(self, sessions, crash):
        with sessions("session") as session:
            original = session.start_portal()
            session.export(original)
            if crash:
                original.kill()
            else:
                original.terminate()
            assert original.wait(timeout=10) == (-signal.SIGKILL if crash else 0)
            replacement = session.start_portal()
            session.export(replacement)

    def test_restart_after_crash_with_disconnected_mount(self, sessions):
        with sessions("session") as session:
            original = session.start_portal()
            session.export(original)
            original_id = mount_id(session.runtime / "doc")
            # Stop the auto_unmount helper from cleaning up, so the next
            # instance has to deal with an actually disconnected FUSE mount.
            helpers = subprocess.run(
                ["pgrep", "-P", str(original.pid), "-x", "fusermount3"],
                capture_output=True,
                text=True,
                check=False,  # pgrep exits with 1 if there is no helper
            ).stdout.split()
            for helper in helpers:
                os.kill(int(helper), signal.SIGSTOP)
            try:
                original.kill()
                assert original.wait(timeout=10) == -signal.SIGKILL
                if helpers:
                    assert mount_id(session.runtime / "doc") == original_id
                    with pytest.raises(OSError) as error:
                        (session.runtime / "doc").stat()
                    assert error.value.errno == errno.ENOTCONN
                replacement = session.start_portal()
                session.export(replacement)
            finally:
                for helper in helpers:
                    try:
                        os.kill(int(helper), signal.SIGCONT)
                    except ProcessLookupError:
                        pass

    @pytest.mark.parametrize("attempt", range(5))
    def test_immediate_restart_after_crash(self, sessions, attempt):
        # Races the next instance against the auto_unmount helper of the
        # crashed one; the helper must never remove the new mount.
        with sessions("session") as session:
            original = session.start_portal()
            session.ready(original)
            original.kill()
            original.wait(timeout=10)
            replacement = session.start_portal()
            session.ready(replacement)
            replacement_id = mount_id(session.runtime / "doc")
            time.sleep(0.5)
            assert mount_id(session.runtime / "doc") == replacement_id
            assert replacement.poll() is None
            session.export(replacement)

    def test_failed_init_releases_ownership(self, sessions):
        with sessions("session") as session:
            mount = session.runtime / "doc"
            mount.write_bytes(b"not a directory")
            rejected = session.start_portal()
            assert rejected.wait(timeout=10) != 0
            mount.unlink()
            session.export(session.start_portal())

    def test_replace_without_previous_owner(self, sessions):
        with sessions("session") as session:
            session.export(session.start_portal("--replace"))

    def test_replace_waits_for_previous_owner(self, sessions):
        with sessions("session") as session:
            original = session.start_portal()
            session.export(original)
            original_id = mount_id(session.runtime / "doc")
            original.send_signal(signal.SIGSTOP)
            try:
                replacement = session.start_portal("--replace")
                wait_for(
                    lambda: (
                        session.owner_pid() == replacement.pid
                        or replacement.poll() is not None
                    )
                )
                assert replacement.poll() is None, session.log(replacement)
                assert mount_id(session.runtime / "doc") == original_id
            finally:
                original.send_signal(signal.SIGCONT)
            assert original.wait(timeout=10) == 20
            session.export(replacement)

    def test_replacement_during_handover(self, sessions):
        with sessions("session") as session:
            original = session.start_portal()
            session.export(original)
            original_id = mount_id(session.runtime / "doc")
            original.send_signal(signal.SIGSTOP)
            try:
                intermediate = session.start_portal("--replace")
                wait_for(lambda: session.owner_pid() == intermediate.pid)
                intermediate_name = session.connection.get_name_owner(
                    "org.freedesktop.portal.Documents"
                )
                replacement = session.start_portal("--replace")
                wait_for(lambda: session.owner_pid() == replacement.pid)
                # The intermediate instance must stay on the bus until the
                # actual mount owner has completed the handover. Losing the
                # well-known name must not let the next replacement overtake it.
                properties = dbus.Interface(
                    session.connection.get_object(
                        intermediate_name,
                        "/org/freedesktop/portal/documents",
                        introspect=False,
                    ),
                    "org.freedesktop.DBus.Properties",
                )
                assert (
                    properties.Get("org.freedesktop.portal.Documents", "version") == 5
                )
                assert mount_id(session.runtime / "doc") == original_id
            finally:
                original.send_signal(signal.SIGCONT)
            assert original.wait(timeout=10) == 20
            assert intermediate.wait(timeout=10) == 20
            session.export(replacement)

    @pytest.mark.parametrize("attempt", range(5))
    def test_concurrent_startup(self, sessions, attempt):
        with sessions("first") as first, sessions("second", first.runtime) as second:
            a = first.start_portal(gated=True)
            b = second.start_portal(gated=True)
            # Release both exec barriers; either bus is allowed to win.
            for process in (a, b):
                process.stdin.write(b"x")
                process.stdin.close()
            wait_for(lambda: a.poll() is not None or b.poll() is not None)
            assert (a.poll() is None) != (b.poll() is None)
            winner, loser = (first, second) if a.poll() is None else (second, first)
            live, rejected = (a, b) if a.poll() is None else (b, a)
            assert rejected.returncode != 0
            assert "fuse init failed" in loser.log(rejected)
            winner.export(live)
