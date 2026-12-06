from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
import threading
import time
import typing
from collections.abc import Awaitable, Callable, Iterable, Iterator, MutableMapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

if typing.TYPE_CHECKING:
    from types import FrameType


ASGIApp = Callable[..., Awaitable[None]]

logger = logging.getLogger("pilot.daemon")

SOCKET_FDS_VARIABLE = "PILOT_DAEMON_SOCKET_FDS"
# Where a request's scope holds the event that says its client has gone.
CLIENT_GONE = "pilot.client_gone"
SYSTEMD_FIRST_FD = 3
LISTEN_BACKLOG = 2048


class Traffic:
    """The finished requests, the requests in flight, and the time of the last request."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests = 0
        self.in_flight = 0
        self.last_request = time.monotonic()

    @contextmanager
    def track(self) -> Iterator[None]:
        """Count one request as in flight for the block, then as finished."""
        with self._lock:
            self.in_flight += 1
        try:
            yield
        finally:
            with self._lock:
                self.in_flight -= 1
                self.requests += 1
                self.last_request = time.monotonic()

    @property
    def idle_seconds(self) -> float:
        """Seconds since the last request finished, or since the start before the first."""
        return time.monotonic() - self.last_request


class SocketRouter:
    """Send each HTTP request to the app that owns the local port its connection arrived on.

    It never routes by Host header or path, so one listener's clients cannot reach another's app."""

    def __init__(self, apps: dict[int, ASGIApp], traffic: Traffic) -> None:
        self.apps = apps
        self.traffic = traffic

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            return
        server = scope.get("server")
        app = self.apps.get(server[1]) if server else None
        with self.traffic.track():
            if app is None:
                await send_status(send, 404, b"Not Found")
            else:
                await app(scope, receive, send)


async def send_status(send: Callable, status: int, body: bytes) -> None:
    """Answer with a plain text status."""
    headers = [(b"content-type", b"text/plain"), (b"content-length", str(len(body)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class AdminApp:
    """A bench's Admin on a pool of threads. While it fails to load it answers 503, and a request loads
    it again at most once every `retry_seconds`, so a repaired bench serves without a daemon restart."""

    retry_seconds = 10.0

    def __init__(self, name: str, bench_root: Path, threads: int) -> None:
        self.name = name
        self.bench_root = bench_root
        self.threads = threads
        self.app: ASGIApp | None = None
        self.finish_requests: Callable[[], None] = lambda: None
        self.loading = threading.Lock()
        self.last_attempt = 0.0
        self.load()

    def load(self) -> None:
        """Load the Admin. A failure is logged with its traceback, and the Admin stays unloaded."""
        self.last_attempt = time.monotonic()
        try:
            from a2wsgi import WSGIMiddleware

            from admin.backend.app import create_app
            from admin.backend.central_bootstrap import install_central_bootstrap_watcher

            app = create_app(self.bench_root)
            install_central_bootstrap_watcher(app, self.bench_root)
            middleware = WSGIMiddleware(stop_when_client_gone(app), workers=self.threads)
        except Exception:
            logger.exception("the Admin of %s failed to load", self.name)
            return
        self.finish_requests = middleware.executor.shutdown
        self.app = DisconnectWatch(middleware)

    @property
    def is_retry_due(self) -> bool:
        """Whether the Admin is unloaded and its last load was long enough ago."""
        return self.app is None and time.monotonic() - self.last_attempt >= self.retry_seconds

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        # The lock keeps a second request from loading while one already does, off the event loop.
        if self.is_retry_due and self.loading.acquire(blocking=False):
            try:
                await asyncio.to_thread(self.load)
            finally:
                self.loading.release()
        if self.app is None:
            await send_status(send, 503, b"Admin Unavailable")
            return
        await self.app(scope, receive, send)


class DisconnectWatch:
    """Tell a threaded app when its client has gone.

    uvicorn drops what is sent on a closed connection without an error, so an event stream would run
    on and keep its thread. This sets an event in the request's scope, which `stop_when_client_gone`
    reads between two chunks."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        request = WatchedRequest(scope, receive)
        try:
            await self.app(scope, request.receive, send)
        finally:
            request.stop()


class WatchedRequest:
    """One request whose connection is watched once its body, if it has one, was read."""

    def __init__(self, scope: dict, receive: Callable) -> None:
        self.gone = scope[CLIENT_GONE] = threading.Event()
        self._receive = receive
        self.watcher: asyncio.Task | None = None
        headers = dict(scope.get("headers", []))
        self.has_body = headers.get(b"content-length", b"0") != b"0" or b"transfer-encoding" in headers
        if not self.has_body:
            self.watch()

    async def receive(self) -> dict:
        """The next message for the app. Without a body the watcher owns the connection's messages."""
        if not self.has_body:
            return {"type": "http.request", "body": b"", "more_body": False}
        message = await self._receive()
        if message["type"] == "http.disconnect":
            self.gone.set()
        elif not message.get("more_body", False):
            self.watch()
        return message

    def watch(self) -> None:
        """Wait for the disconnect, which is also what uvicorn reports when the response is complete."""
        self.watcher = asyncio.get_running_loop().create_task(self.wait_until_gone())

    async def wait_until_gone(self) -> None:
        while (await self._receive())["type"] != "http.disconnect":
            pass
        self.gone.set()

    def stop(self) -> None:
        """Stop watching; the request is over."""
        if self.watcher is not None:
            self.watcher.cancel()


def stop_when_client_gone(app: Callable) -> Callable:
    """A WSGI app whose response ends once its client has gone, as a failed write ended it under a
    server that writes from the app's own thread."""

    def guarded(environ: dict, start_response: Callable) -> Iterator[bytes]:
        gone = environ["asgi.scope"].get(CLIENT_GONE)
        return until_gone(app(environ, start_response), gone)

    return guarded


def until_gone(chunks: Iterable[bytes], gone: threading.Event | None) -> Iterator[bytes]:
    """The chunks until the event is set, closing the response either way."""
    try:
        for chunk in chunks:
            if gone is not None and gone.is_set():
                return
            yield chunk
    finally:
        close = getattr(chunks, "close", None)
        if close is not None:
            close()


@dataclass(frozen=True)
class Listener:
    """One listening address and the app that serves it."""

    name: str
    host: str
    port: int
    app: ASGIApp
    # Waits for the requests still running on threads after the server stopped.
    finish_requests: Callable[[], None] = lambda: None

    @classmethod
    def for_admin(cls, name: str, bench_root: Path, port: int, threads: int) -> Listener:
        """A bench's Admin on its loopback port, which keeps its listener even when the Admin fails to load."""
        admin = AdminApp(name, bench_root, threads)
        return cls(f"admin {name}", "127.0.0.1", port, admin, lambda: admin.finish_requests())

    def bind(self) -> socket.socket:
        """A new listening socket on this address."""
        is_ipv6 = ipaddress.ip_address(self.host).version == 6
        sock = socket.socket(socket.AF_INET6 if is_ipv6 else socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if is_ipv6:
                # "::" serves IPv6 alone, as asyncio's own listeners do.
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            sock.bind((self.host, self.port))
            sock.listen(LISTEN_BACKLOG)
        except OSError:
            sock.close()
            raise
        return sock


def pop_inherited_fds(environment: MutableMapping[str, str]) -> list[int]:
    """The listening descriptors kept across this process's own exec, else those systemd passed.

    The variables leave the environment, so tasks and the next exec never see them."""
    kept = environment.pop(SOCKET_FDS_VARIABLE, "")
    listen_pid = environment.pop("LISTEN_PID", "")
    listen_fds = environment.pop("LISTEN_FDS", "")
    environment.pop("LISTEN_FDNAMES", None)
    if kept:
        return [int(fd) for fd in kept.split(",")]
    if listen_pid == str(os.getpid()) and listen_fds:
        return list(range(SYSTEMD_FIRST_FD, SYSTEMD_FIRST_FD + int(listen_fds)))
    return []


def adopt_sockets(ports: set[int], fds: list[int]) -> dict[int, socket.socket]:
    """The inherited sockets by port. A descriptor no port needs is closed."""
    sockets: dict[int, socket.socket] = {}
    for fd in fds:
        sock = socket.socket(fileno=fd)
        port = sock.getsockname()[1]
        if port in ports and port not in sockets:
            sockets[port] = sock
        else:
            logger.info("closing an inherited socket on port %s that nothing serves", port)
            sock.close()
    return sockets


def open_sockets(listeners: list[Listener], fds: list[int]) -> dict[int, socket.socket]:
    """A listening socket per listener: an inherited one on its port, else a new one.

    A port that cannot be bound is logged and left out, so it does not stop the other listeners."""
    sockets = adopt_sockets({listener.port for listener in listeners}, fds)
    for listener in listeners:
        if listener.port in sockets:
            continue
        try:
            sockets[listener.port] = listener.bind()
        except OSError:
            logger.exception("%s cannot listen on [%s]:%s", listener.name, listener.host, listener.port)
    return sockets


def keep_sockets_across_exec(sockets: list[socket.socket], environment: MutableMapping[str, str]) -> None:
    """Let the listening sockets, and no other descriptor above 2, survive the next exec.

    Some libraries open files without close-on-exec, and they would pile up over restarts. macOS
    kills a process that closes a guarded descriptor, so the exec closes them instead."""
    fds = [sock.fileno() for sock in sockets]
    for fd in fds:
        os.set_inheritable(fd, True)
    environment[SOCKET_FDS_VARIABLE] = ",".join(str(fd) for fd in fds)
    for name in os.listdir("/dev/fd"):
        if int(name) > 2 and int(name) not in fds:
            with suppress(OSError):
                os.set_inheritable(int(name), False)


class WebServer:
    """One uvicorn server and event loop on every listening socket."""

    def __init__(
        self, listeners: list[Listener], traffic: Traffic, drain_seconds: int, fds: list[int]
    ) -> None:
        import uvicorn

        self.listeners = listeners
        self.sockets = open_sockets(listeners, fds)
        self.router = SocketRouter({listener.port: listener.app for listener in listeners}, traffic)
        # The Admin trusts its own proxy list, so uvicorn must never rewrite the client
        # from X-Forwarded-For.
        config = uvicorn.Config(
            self.router,
            # uvicorn's lines go through the daemon's logging, so each has a time.
            log_config=None,
            proxy_headers=False,
            lifespan="off",
            ws="none",
            server_header=False,
            # A request's query string can hold a one-time sign-in token.
            access_log=False,
            timeout_graceful_shutdown=drain_seconds,
        )
        self.server = uvicorn.Server(config)

    def serve(self, on_signal: Callable[[int, FrameType | None], None]) -> None:
        """Serve until stopped. uvicorn sends SIGINT and SIGTERM to on_signal.

        uvicorn closes the sockets it serves on, so it gets duplicates and the originals stay open
        for the next exec: connections wait in the kernel queue meanwhile."""
        self.server.handle_exit = on_signal  # type: ignore[method-assign,assignment]
        self.server.run(sockets=[sock.dup() for sock in self.sockets.values()])

    def stop(self, force: bool = False) -> None:
        """Stop accepting and finish the open requests; with force, stop without waiting."""
        self.server.should_exit = True
        self.server.force_exit = self.server.force_exit or force

    def finish_requests(self, timeout: float | None = None) -> None:
        """Wait for the requests that outlived the drain time, for at most `timeout` seconds. uvicorn
        drops their connections then, but an Admin request keeps its thread, and cutting one short can
        leave its work half done."""
        threads = [
            threading.Thread(target=listener.finish_requests, daemon=True) for listener in self.listeners
        ]
        for thread in threads:
            thread.start()
        deadline = None if timeout is None else time.monotonic() + timeout
        for thread in threads:
            thread.join(None if deadline is None else max(0.0, deadline - time.monotonic()))

    def close_sockets(self) -> None:
        """Close this process's listening sockets, which it kept for a restart in place. A socket
        systemd holds keeps queueing for the next process; one this process bound refuses at once,
        so a caller retries now and not after the drain."""
        for sock in self.sockets.values():
            sock.close()
