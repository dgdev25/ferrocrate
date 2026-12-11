#!/usr/bin/env python3
"""Minimal dockerd socket forwarder for BuildKit's integration harness."""

import json
import os
import re
import signal
import socket
import stat
import sys
import tempfile
import threading


_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._@:+-]+$")


def _allowed_roots() -> tuple[str, ...]:
    roots = [
        os.getcwd(),
        tempfile.gettempdir(),
        "/tmp",
        "/var/tmp",
        "/run",
        "/var/run",
        "/data",
    ]
    home = os.path.expanduser("~")
    if home and os.path.isabs(home):
        roots.append(home)
    return tuple(dict.fromkeys(os.path.abspath(root) for root in roots if root and root != os.sep))


def _safe_path(base_dir: str, user_path: str) -> str:
    if not user_path or "\x00" in user_path:
        raise ValueError("invalid path")
    abs_base = os.path.abspath(base_dir)
    rel = os.path.relpath(user_path, abs_base) if os.path.isabs(user_path) else user_path
    parts = [part for part in rel.split(os.sep) if part and part != "."]
    if not parts or any(part == ".." or not _SAFE_SEGMENT_RE.fullmatch(part) for part in parts):
        raise ValueError(f"invalid path: {user_path}")
    candidate = os.path.join(abs_base, *parts)
    if not os.path.abspath(candidate).startswith(abs_base + os.sep):
        raise ValueError(f"path escapes base directory: {user_path}")
    real_base = os.path.realpath(abs_base)
    resolved = os.path.realpath(candidate)
    if not resolved.startswith(real_base + os.sep):
        raise ValueError(f"resolved path escapes base directory: {user_path}")
    return resolved


def _resolve_path(user_path: str) -> str:
    if not user_path or "\x00" in user_path:
        raise ValueError("invalid path")
    if not os.path.isabs(user_path):
        return _safe_path(os.getcwd(), user_path)
    abs_input = os.path.abspath(user_path)
    for root in _allowed_roots():
        if abs_input.startswith(root + os.sep):
            return _safe_path(root, user_path)
    raise ValueError(f"path outside allowed directories: {user_path}")


def socket_path(args: list[str]) -> str | None:
    for index, arg in enumerate(args):
        if arg == "--host" and index + 1 < len(args):
            host = args[index + 1]
            return host[len("unix://") :] if host.startswith("unix://") else host
    return None


def option_path(args: list[str], name: str) -> str | None:
    for index, arg in enumerate(args):
        if arg == name and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith(f"{name}="):
            return arg.split("=", 1)[1]
    return None


def gate_path(args: list[str], routes: dict[str, str]) -> str:
    raw_config_path = option_path(args, "--config-file")
    if raw_config_path is None:
        raise ValueError("worker daemon config is missing --config-file")
    config_path = _resolve_path(raw_config_path)
    try:
        # _resolve_path allowlists path segments and checks lexical and symlink containment.
        with open(config_path, encoding="utf-8") as config_file:
            config = json.load(config_file)
    except (OSError, ValueError) as error:
        raise ValueError(f"worker daemon config cannot be read: {error}") from error

    builder = config.get("builder", {})
    entitlements = builder.get("Entitlements", builder.get("entitlements", {}))
    network_host = entitlements.get("network-host") is True
    security_insecure = entitlements.get("security-insecure") is True
    if network_host and security_insecure:
        route = "all"
    elif network_host:
        route = "network-host"
    elif security_insecure:
        route = "security-insecure"
    else:
        route = "none"
    target = routes.get(route)
    if not target:
        raise ValueError(f"worker daemon route is not configured: {route}")
    return target


def pump(source: socket.socket, destination: socket.socket) -> None:
    try:
        while data := source.recv(65536):
            destination.sendall(data)
    except OSError:
        pass
    finally:
        for connection in (source, destination):
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


PING_RESPONSE = (
    b"HTTP/1.1 200 OK\r\n"
    b"Api-Version: 1.43\r\n"
    b"Builder-Version: 2\r\n"
    b"Ostype: linux\r\n"
    b"Docker-Experimental: false\r\n"
    b"Content-Length: 0\r\n"
    b"Connection: close\r\n\r\n"
)


def request_head(connection: socket.socket) -> bytes:
    request = b""
    while b"\r\n\r\n" not in request and len(request) < 65536:
        chunk = connection.recv(4096)
        if not chunk:
            break
        request += chunk
    return request


def handle(connection: socket.socket, gate: str) -> None:
    request = request_head(connection)
    line = request.split(b"\r\n", 1)[0].split()
    if (
        len(line) >= 2
        and line[0] == b"HEAD"
        and line[1].rstrip(b"/").endswith(b"_ping")
    ):
        connection.sendall(PING_RESPONSE)
        connection.close()
        return
    upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        upstream.connect(gate)
    except OSError:
        connection.close()
        upstream.close()
        return
    if request:
        try:
            upstream.sendall(request)
        except OSError:
            connection.close()
            upstream.close()
            return
    threading.Thread(
        target=pump, args=(connection, upstream), daemon=True
    ).start()
    pump(upstream, connection)


def stop_cleanly(_signum: int, _frame: object) -> None:
    raise SystemExit(0)


def unlink_socket(path: str) -> None:
    try:
        if stat.S_ISSOCK(os.lstat(path).st_mode):
            # The caller validates path containment and lstat confirms a socket entry.
            os.unlink(path)
    except FileNotFoundError:
        pass


def main() -> int:
    raw_path = socket_path(sys.argv[1:])
    if raw_path is None:
        return 1
    try:
        path = _resolve_path(raw_path)
    except ValueError as error:
        print(f"dockerd forwarder: {error}", file=sys.stderr)
        return 2
    routes = {
        "none": os.environ.get("BK_GATE_NONE", ""),
        "network-host": os.environ.get("BK_GATE_NETWORK_HOST", ""),
        "security-insecure": os.environ.get("BK_GATE_SECURITY_INSECURE", ""),
        "all": os.environ.get("BK_GATE_ALL", ""),
    }
    try:
        gate = gate_path(sys.argv[1:], routes)
    except ValueError as error:
        print(f"dockerd forwarder: {error}", file=sys.stderr)
        return 2
    unlink_socket(path)

    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    listener.listen(128)
    signal.signal(signal.SIGINT, stop_cleanly)
    signal.signal(signal.SIGTERM, stop_cleanly)
    try:
        while True:
            connection, _ = listener.accept()
            threading.Thread(
                target=handle, args=(connection, gate), daemon=True
            ).start()
    finally:
        listener.close()
        unlink_socket(path)


if __name__ == "__main__":
    sys.exit(main())
