"""Explicit host-interface binder & Docker healthcheck CLI."""
import ipaddress
import socket
import sys

import httpx
import uvicorn

from . import config as C


def bind_addresses() -> list[str]:
    addresses = list(dict.fromkeys(x.strip() for x in C.WEB_BIND.split(",") if x.strip()))
    if not addresses:
        raise ValueError("Explicit web interface required")
    for value in addresses:
        addr = ipaddress.ip_address(value)
        if addr.version != 4 or addr.is_multicast:
            raise ValueError(f"Unsupported bind address: {value}")
    return addresses


def bind_sockets(addresses: list[str], port: int) -> list[socket.socket]:
    sockets: list[socket.socket] = []
    try:
        for address in addresses:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((address, port))
                sock.listen(2048)
                sockets.append(sock)
            except OSError:
                sock.close()
                if address in ("127.0.0.1", "0.0.0.0"):
                    raise
        if not sockets:
            raise RuntimeError("Failed to bind any configured web socket")
        return sockets
    except Exception:
        for sock in sockets:
            sock.close()
        raise


def run_healthcheck() -> int:
    try:
        r = httpx.get(f"http://127.0.0.1:{C.WEB_PORT}/health", timeout=4.0, trust_env=False)
        return 0 if r.status_code == 200 and r.json().get("ok") else 1
    except Exception:
        return 1


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "health":
        sys.exit(run_healthcheck())

    sockets = bind_sockets(bind_addresses(), C.WEB_PORT)
    try:
        config = uvicorn.Config(
            "app.main:app",
            host="127.0.0.1",
            port=C.WEB_PORT,
            access_log=False,
            proxy_headers=False,
            timeout_graceful_shutdown=20,
            ws_ping_interval=20,
            ws_ping_timeout=20,
        )
        uvicorn.Server(config).run(sockets=sockets)
    finally:
        for sock in sockets:
            sock.close()


if __name__ == "__main__":
    main()
