from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
import typing
from pathlib import Path

from pilot.core.server.daemon.restart import RestartWatch
from pilot.core.server.daemon.service import PilotDaemonService
from pilot.core.server.daemon.web import (
    Listener,
    Traffic,
    WebServer,
    keep_sockets_across_exec,
    pop_inherited_fds,
)

if typing.TYPE_CHECKING:
    from pilot.config import BenchConfig
    from pilot.internal.tasks.worker import TaskWorker

logger = logging.getLogger("pilot.daemon")


class PilotDaemon:
    """The Pilot process. On a host it serves every systemd bench's Admin and task worker, and the
    monitor; given a bench root, that bench's Admin and task worker only.

    SIGHUP drains and re-execs in place; SIGTERM and SIGINT drain and exit."""

    restart_after_requests = 5000
    restart_idle_seconds = 600.0
    drain_seconds = 30
    join_seconds = 5.0
    worker_check_seconds = 15.0
    # Threads per Admin, which bound its concurrent requests and open event streams.
    admin_threads = 4

    def __init__(self, bench_root: Path | None = None) -> None:
        self.bench_root = bench_root
        self.traffic = Traffic()
        self.draining = threading.Event()
        self.restarting = threading.Event()
        # A second exit signal: the requests still on their threads are not waited for.
        self.stopping_now = threading.Event()
        self.monitor_stop = threading.Event()
        self.monitor_threads: list[threading.Thread] = []
        self.worker_roots: list[Path] = []
        self.workers: list[TaskWorker] = []
        self.serves_admin = False
        self.web: WebServer | None = None

    @property
    def is_host(self) -> bool:
        """Whether this process serves the whole host rather than one bench."""
        return self.bench_root is None

    def run(self) -> None:
        """Serve until a signal, then re-exec or exit."""
        admin_benches = self.get_admin_benches()
        self.serves_admin = bool(admin_benches)
        self.worker_roots = self.get_worker_roots()
        listeners = self.get_listeners(admin_benches)
        self.web = WebServer(listeners, self.traffic, self.drain_seconds, pop_inherited_fds(os.environ))
        if not self.is_host and not self.web.sockets:
            # A host daemon has other work; a bench's has none, so its process manager must see it fail.
            raise SystemExit(f"The Admin of {self.bench_root} cannot listen on its port.")
        # Workers start before the handlers: a signal that arrives while one starts must not drain
        # through the registry lock that start holds.
        self.start_work()
        for signal_number in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            signal.signal(signal_number, self.drain)

        RestartWatch(
            self.traffic,
            self.draining,
            lambda: self.has_active_task,
            self.restart_after_requests,
            self.restart_idle_seconds,
        ).start()
        self.web.serve(self.drain)
        self.finish()

    def get_admin_benches(self) -> list[tuple[Path, BenchConfig]]:
        """The benches whose Admin this process serves, with their configs."""
        if self.bench_root is None:
            return PilotDaemonService().get_admin_benches()

        from pilot.config import BenchConfig

        return [(self.bench_root, BenchConfig.read(self.bench_root, validate=False))]

    def get_worker_roots(self) -> list[Path]:
        """The benches whose task worker this process runs."""
        if self.bench_root is None:
            return [path for path, _ in PilotDaemonService().get_systemd_benches()]
        return [self.bench_root]

    def get_listeners(self, admin_benches: list[tuple[Path, BenchConfig]]) -> list[Listener]:
        """A listener per Admin. An Admin whose port another Admin has is logged and left out; one that
        fails to load keeps its listener, which answers 503 until a later load succeeds."""
        listeners: list[Listener] = []
        for path, config in admin_benches:
            port = config.admin.internal_port
            if any(listener.port == port for listener in listeners):
                logger.error("the Admin of %s is not served: another Admin has port %s", config.name, port)
                continue
            listeners.append(Listener.for_admin(config.name, path, port, self.admin_threads))
        return listeners

    def start_work(self) -> None:
        """Start the task workers, and the monitor on a Linux host."""
        from pilot.internal.tasks.worker import task_workers
        from pilot.managers.platform import HostPlatform

        self.workers = [task_workers.start(root) for root in self.worker_roots]
        threading.Thread(target=self.keep_workers_alive, name="worker-watch", daemon=True).start()
        if self.is_host and HostPlatform().is_linux:
            from pilot.core.server.monitoring import start_monitor_threads

            self.monitor_threads = start_monitor_threads(self.monitor_stop)

    def keep_workers_alive(self) -> None:
        """Start a worker again whose thread ended. One ends at once when another process holds its
        bench's worker lock, and nothing else would start it when that process leaves."""
        from pilot.internal.tasks.worker import task_workers

        while not self.draining.wait(self.worker_check_seconds):
            self.workers = [task_workers.start(root) for root in self.worker_roots]

    @property
    def has_active_task(self) -> bool:
        """Whether a served bench has a task queued or running. An unreadable state counts as active."""
        from pilot.managers.task import TaskActivityReader

        for root in self.worker_roots:
            try:
                if TaskActivityReader(root).read().active:
                    return True
            except Exception:
                return True
        return False

    @property
    def has_live_worker(self) -> bool:
        """Whether a task worker thread still runs, which after a drain means it waits for a task."""
        return any(worker.is_alive() for worker in self.workers)

    def drain(self, signal_number: int, frame: typing.Any = None) -> None:
        """Start the drain. An exit signal beats a pending SIGHUP, and a second exit signal stops at once.

        A SIGHUP while a task runs is ignored: tasks are children of this process, and an exec would
        orphan them."""
        assert self.web is not None, "drain() runs only while serving"
        is_restart = signal_number == signal.SIGHUP
        if self.draining.is_set():
            if not is_restart:
                if not self.restarting.is_set():
                    self.stopping_now.set()
                self.web.stop(force=self.stopping_now.is_set())
                self.restarting.clear()
                self.web.close_sockets()
            return
        if is_restart:
            if self.has_active_task:
                logger.info("SIGHUP ignored: a task is running")
                return
            if self.draining.is_set():
                # An exit signal arrived while this one read the task state, and it wins.
                return
            self.restarting.set()
        else:
            self.web.close_sockets()
        self.draining.set()
        logger.info("%s: drain after %d requests", signal.Signals(signal_number).name, self.traffic.requests)
        self.stop_work()
        self.web.stop()

    def stop_work(self) -> None:
        """End the Admins' event streams, and stop the task workers and the monitor."""
        if self.serves_admin:
            from admin.backend.draining import start_draining

            start_draining()

        from pilot.internal.tasks.worker import task_workers

        task_workers.request_drain()
        self.monitor_stop.set()

    def finish(self) -> None:
        """After the web server returned: re-exec when asked and no task runs, else exit.

        A request still on its thread finishes first, unless a second exit signal came. On an exit the
        process manager's stop timeout bounds the wait; nothing bounds a restart in place, so that one
        waits the drain time again."""
        assert self.web is not None, "finish() runs only after serving"
        self.stop_work()
        if not self.stopping_now.is_set():
            self.web.finish_requests(self.drain_seconds if self.restarting.is_set() else None)
        deadline = time.monotonic() + self.join_seconds
        for thread in self.monitor_threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        for worker in self.workers:
            worker.join(max(0.0, deadline - time.monotonic()))

        if self.restarting.is_set() and not self.has_live_worker:
            self.reexec()
        else:
            self.exit_now()

    def reexec(self) -> None:
        """Replace this process with a fresh one: same PID, same listening sockets."""
        assert self.web is not None, "reexec() runs only after serving"
        logger.info("re-exec")
        keep_sockets_across_exec(list(self.web.sockets.values()), os.environ)
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, sys.orig_argv)

    def exit_now(self) -> None:
        """Exit without waiting for a task worker, which waits for its running task.

        A running task outlives this process, and the next process's worker reconciles it. A restart
        that a task held up exits 1, so a supervisor that restarts only on failure starts the next one."""
        if self.has_live_worker:
            logger.warning("a task is still running: the next process's worker takes it over")
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(1 if self.restarting.is_set() else 0)
