from __future__ import annotations

import http.client
import logging
import os
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from a2wsgi import WSGIMiddleware

from pilot.core.server.daemon.web import (
    AdminApp,
    ASGIApp,
    DisconnectWatch,
    Listener,
    Traffic,
    WebServer,
    adopt_sockets,
    keep_sockets_across_exec,
    open_sockets,
    pop_inherited_fds,
    stop_when_client_gone,
    until_gone,
)


def listening_socket() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    return sock


def is_open(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


stream_released = threading.Event()
stream_was_incremental: list[bool] = []


def admin_app(environ, start_response):
    start_response("200 OK", [("Content-Type", "text/plain")])
    if environ["PATH_INFO"] == "/stream":
        return stream()
    return [f"admin {environ['REMOTE_ADDR']}".encode()]


def stream() -> Iterator[bytes]:
    yield b"first\n"
    stream_was_incremental.append(stream_released.wait(timeout=5))
    yield b"second\n"


def echo_app(environ, start_response):
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [environ["wsgi.input"].read()]


class Endless:
    """A WSGI app that streams a chunk every 50 ms until stopped, and says when its response closed."""

    def __init__(self) -> None:
        self.stopped = threading.Event()
        self.closed = threading.Event()

    def __call__(self, environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])
        return self.chunks()

    def chunks(self) -> Iterator[bytes]:
        try:
            while not self.stopped.is_set():
                yield b"tick\n"
                time.sleep(0.05)
        finally:
            self.closed.set()


def watched(app) -> ASGIApp:
    return DisconnectWatch(WSGIMiddleware(stop_when_client_gone(app)))


def read_first_chunk_and_leave(port: int) -> None:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        received = b""
        while b"tick" not in received:
            received += client.recv(1024)


async def other_app(scope, receive, send) -> None:
    body = f"other {scope['client'][0]}".encode()
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": body})


@contextmanager
def serving(apps: dict[str, ASGIApp | None]) -> Iterator[dict[str, int]]:
    """Serve each app on its own loopback socket; an app of None leaves its socket without one."""
    sockets = {name: listening_socket() for name in apps}
    ports = {name: sock.getsockname()[1] for name, sock in sockets.items()}
    listeners = [Listener(name, "127.0.0.1", ports[name], app or other_app) for name, app in apps.items()]
    web = WebServer(listeners, Traffic(), 1, [sock.detach() for sock in sockets.values()])
    for name, app in apps.items():
        if app is None:
            del web.router.apps[ports[name]]
    thread = threading.Thread(target=web.serve, args=(lambda signal_number, frame: None,), daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not web.server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    try:
        yield ports
    finally:
        web.stop()
        thread.join(timeout=5)
        for sock in web.sockets.values():
            sock.close()


def get(port: int, path: str = "/", headers: dict[str, str] | None = None) -> tuple[int, str]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request("GET", path, headers=headers or {})
    response = connection.getresponse()
    result = response.status, response.read().decode()
    connection.close()
    return result


def test_each_socket_reaches_only_its_own_app() -> None:
    apps: dict[str, ASGIApp | None] = {
        "admin": WSGIMiddleware(admin_app),
        "other": other_app,
        "unknown": None,
    }
    with serving(apps) as ports:
        # A Host header naming another listener changes nothing: the socket decides.
        admin = get(ports["admin"], headers={"Host": f"127.0.0.1:{ports['other']}"})
        other = get(ports["other"], "/admin", headers={"Host": f"127.0.0.1:{ports['admin']}"})
        unknown = get(ports["unknown"])

    assert admin == (200, "admin 127.0.0.1")
    assert other == (200, "other 127.0.0.1")
    assert unknown == (404, "Not Found")


def test_forwarded_for_does_not_change_the_client_address() -> None:
    forwarded = {"X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "https"}
    with serving({"admin": WSGIMiddleware(admin_app), "other": other_app}) as ports:
        admin = get(ports["admin"], headers=forwarded)
        other = get(ports["other"], headers=forwarded)

    assert admin == (200, "admin 127.0.0.1")
    assert other == (200, "other 127.0.0.1")


def test_a_query_string_never_reaches_the_log(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    with serving({"admin": WSGIMiddleware(admin_app)}) as ports:
        assert get(ports["admin"], "/?sid=one-time-token")[0] == 200

    assert "one-time-token" not in caplog.text


class Repairable:
    """create_app for a bench whose Admin fails to load until it is repaired."""

    def __init__(self) -> None:
        self.is_repaired = False
        self.loads = 0

    def __call__(self, bench_root):
        self.loads += 1
        if not self.is_repaired:
            raise RuntimeError("broken bench.toml")
        return admin_app


@pytest.fixture
def repairable(monkeypatch: pytest.MonkeyPatch) -> Repairable:
    create_app = Repairable()
    monkeypatch.setattr("admin.backend.app.create_app", create_app)
    monkeypatch.setattr(
        "admin.backend.central_bootstrap.install_central_bootstrap_watcher", lambda app, bench_root: None
    )
    return create_app


def test_an_admin_that_fails_to_load_answers_503_and_serves_once_repaired(
    tmp_path, repairable: Repairable, caplog: pytest.LogCaptureFixture
) -> None:
    admin = AdminApp("one", tmp_path, threads=1)
    assert "the Admin of one failed to load" in caplog.text and "broken bench.toml" in caplog.text

    with serving({"admin": admin}) as ports:
        broken = get(ports["admin"])
        repairable.is_repaired = True
        too_soon = get(ports["admin"])
        admin.retry_seconds = 0
        repaired = get(ports["admin"])

    assert broken == too_soon == (503, "Admin Unavailable")
    assert repaired == (200, "admin 127.0.0.1")
    assert repairable.loads == 2


def test_a_wsgi_stream_arrives_in_chunks() -> None:
    stream_released.clear()
    stream_was_incremental.clear()
    with serving({"admin": WSGIMiddleware(admin_app)}) as ports:
        connection = http.client.HTTPConnection("127.0.0.1", ports["admin"], timeout=10)
        connection.request("GET", "/stream")
        response = connection.getresponse()
        first = response.readline()
        stream_released.set()
        rest = response.read()
        connection.close()

    assert (first, rest) == (b"first\n", b"second\n")
    assert stream_was_incremental == [True]


def test_a_stream_closes_once_its_client_has_gone() -> None:
    endless = Endless()
    with serving({"admin": watched(endless)}) as ports:
        read_first_chunk_and_leave(ports["admin"])

        assert endless.closed.wait(timeout=2)


def test_an_unwatched_stream_runs_on_after_its_client_has_gone() -> None:
    endless = Endless()
    with serving({"admin": WSGIMiddleware(endless)}) as ports:
        read_first_chunk_and_leave(ports["admin"])

        assert not endless.closed.wait(timeout=0.5)
        endless.stopped.set()


def test_a_watched_admin_still_serves_a_request_and_its_body() -> None:
    body = b"x" * 100_000
    with serving({"admin": watched(admin_app), "echo": watched(echo_app)}) as ports:
        admin = get(ports["admin"])
        connection = http.client.HTTPConnection("127.0.0.1", ports["echo"], timeout=5)
        connection.request("POST", "/", body=body, headers={"Content-Length": str(len(body))})
        echoed = connection.getresponse().read()
        connection.close()

    assert admin == (200, "admin 127.0.0.1")
    assert echoed == body


class Chunks:
    def __init__(self) -> None:
        self.is_closed = False

    def __iter__(self) -> Iterator[bytes]:
        return iter([b"one", b"two", b"three"])

    def close(self) -> None:
        self.is_closed = True


def test_until_gone_stops_and_closes_the_response_once_the_client_has_gone() -> None:
    chunks, gone = Chunks(), threading.Event()
    response = until_gone(chunks, gone)

    first = next(response)
    gone.set()

    assert (first, list(response), chunks.is_closed) == (b"one", [], True)


@pytest.mark.parametrize("gone", [threading.Event(), None], ids=["client still there", "no watch"])
def test_until_gone_passes_every_chunk_while_the_client_is_there(gone: threading.Event | None) -> None:
    chunks = Chunks()

    assert list(until_gone(chunks, gone)) == [b"one", b"two", b"three"]
    assert chunks.is_closed


def test_finishing_requests_waits_at_most_the_timeout() -> None:
    released = threading.Event()
    listener = Listener("slow", "127.0.0.1", 0, other_app, lambda: released.wait(5))
    web = WebServer([listener], Traffic(), 1, [])
    start = time.monotonic()

    web.finish_requests(0.1)

    assert 0.1 <= time.monotonic() - start < 2
    released.set()
    web.close_sockets()


def test_closed_sockets_refuse_new_connections() -> None:
    web = WebServer([Listener("admin", "127.0.0.1", 0, other_app)], Traffic(), 1, [])
    port = web.sockets[0].getsockname()[1]

    web.close_sockets()

    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", port), timeout=1)


def test_inherited_sockets_are_matched_by_port_and_the_rest_closed() -> None:
    kept, unneeded = listening_socket(), listening_socket()
    kept_port = kept.getsockname()[1]
    kept_fd, unneeded_fd = kept.detach(), unneeded.detach()

    sockets = adopt_sockets({kept_port}, [kept_fd, unneeded_fd])

    assert sockets[kept_port].fileno() == kept_fd
    assert not is_open(unneeded_fd)
    sockets[kept_port].close()


def test_a_listener_without_an_inherited_socket_binds_its_own() -> None:
    inherited = listening_socket()
    inherited_port = inherited.getsockname()[1]
    listeners = [
        Listener("inherited", "127.0.0.1", inherited_port, other_app),
        Listener("new", "127.0.0.1", 0, other_app),
    ]

    sockets = open_sockets(listeners, [inherited.detach()])

    assert sockets[inherited_port].getsockname()[1] == inherited_port
    assert sockets[0].getsockname()[1] != 0
    for sock in sockets.values():
        sock.close()


def test_a_port_that_cannot_be_bound_leaves_the_others_serving() -> None:
    taken = listening_socket()
    listeners = [
        Listener("taken", "127.0.0.1", taken.getsockname()[1], other_app),
        Listener("free", "127.0.0.1", 0, other_app),
    ]

    sockets = open_sockets(listeners, [])

    assert list(sockets) == [0]
    sockets[0].close()
    taken.close()


def test_systemd_descriptors_are_used_only_when_passed_to_this_process() -> None:
    passed = {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "2", "LISTEN_FDNAMES": "a:b", "HOME": "/home"}
    other = {"LISTEN_PID": "1", "LISTEN_FDS": "2"}

    assert pop_inherited_fds(passed) == [3, 4]
    assert passed == {"HOME": "/home"}
    assert pop_inherited_fds(other) == []
    assert pop_inherited_fds({}) == []


def test_sockets_kept_across_exec_come_back_and_win_over_systemd(tmp_path) -> None:
    sockets = [listening_socket(), listening_socket()]
    other_fd = os.open(tmp_path / "file", os.O_CREAT | os.O_WRONLY)
    os.set_inheritable(other_fd, True)
    environment = {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "1"}

    keep_sockets_across_exec(sockets, environment)

    assert all(os.get_inheritable(sock.fileno()) for sock in sockets)
    assert not os.get_inheritable(other_fd)
    assert pop_inherited_fds(environment) == [sock.fileno() for sock in sockets]
    assert environment == {}
    os.close(other_fd)
    for sock in sockets:
        sock.close()


def test_traffic_counts_finished_requests_and_those_in_flight() -> None:
    traffic = Traffic()

    with traffic.track():
        assert (traffic.in_flight, traffic.requests) == (1, 0)

    assert (traffic.in_flight, traffic.requests) == (0, 1)
    assert traffic.idle_seconds < 1


@pytest.mark.parametrize("host", ["127.0.0.1", "::1"])
def test_a_listener_binds_the_family_of_its_address(host: str) -> None:
    sock = Listener("other", host, 0, other_app).bind()

    assert sock.family == (socket.AF_INET6 if ":" in host else socket.AF_INET)
    sock.close()
