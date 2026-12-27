"""`main.py serve`: the API listener and the ops listener in one process (PID 1 in the
container), with the shutdown sequence the standard asks for."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import socket
import sys
from typing import NoReturn

import uvicorn

import logging_setup
from config import Settings
from ops import OpsState, create_ops_app
from server import create_app
from store import StoreError, open_store

log = logging.getLogger("part_finder")

DRAIN_DELAY = 5.0  # keep accepting while Kubernetes removes the pod from the endpoints
IDLE_TIMEOUT = 120  # seconds, keep-alive


class _Server(uvicorn.Server):
    """A uvicorn server that leaves signal handling to `run` (two servers, one set of signals)."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def _bind(host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    sock.set_inheritable(True)
    return sock


def _config(app, settings: Settings) -> uvicorn.Config:
    return uvicorn.Config(
        app, log_config=None, access_log=False, server_header=False,
        timeout_keep_alive=IDLE_TIMEOUT, timeout_graceful_shutdown=max(1, int(settings.shutdown_timeout)),
    )


async def _run(settings: Settings, api: _Server, api_sock, ops: _Server | None, ops_sock, state: OpsState):
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    signals_seen: list[int] = []

    def on_signal(sig):
        signals_seen.append(sig)
        if len(signals_seen) > 1:  # a second signal: stop waiting
            api.force_exit = True
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, on_signal, sig)

    tasks = [asyncio.create_task(api.serve(sockets=[api_sock]))]
    if ops is not None:
        tasks.append(asyncio.create_task(ops.serve(sockets=[ops_sock])))
    watcher = asyncio.create_task(stop.wait())
    try:
        # A server that stops by itself (it failed) ends the run too.
        await asyncio.wait([watcher, *tasks], return_when=asyncio.FIRST_COMPLETED)
        if stop.is_set():
            state.draining = True
            if signals_seen[0] == signal.SIGTERM:
                # Still serving, but /readyz now says 503.
                log.info("shutdown requested; draining", extra={"drain_seconds": DRAIN_DELAY})
                deadline = loop.time() + DRAIN_DELAY
                while loop.time() < deadline and len(signals_seen) < 2 and not tasks[0].done():
                    await asyncio.sleep(0.05)
            else:
                log.info("interrupt received; shutting down")
        api.should_exit = True
        await tasks[0]
    finally:
        watcher.cancel()
        if ops is not None:
            ops.should_exit = True
        await asyncio.gather(*tasks, return_exceptions=True)
    return 0 if all(t.done() and not t.cancelled() and t.exception() is None for t in tasks) else 1


def run(settings: Settings) -> int:
    logging_setup.configure(settings.log_level)
    logging_setup.add_secret(settings.api_key)
    log.info("config", extra={"settings": settings.describe()})

    try:
        api_sock = _bind(settings.listen_host, settings.listen_port)
    except OSError as e:
        log.error("cannot listen on %s:%d: %s", settings.listen_host, settings.listen_port, e.strerror or e)
        return 1
    ops_sock = None
    if settings.metrics_port is not None:
        try:
            ops_sock = _bind(settings.metrics_host, settings.metrics_port)
        except OSError as e:
            log.error("cannot listen on %s:%d: %s", settings.metrics_host, settings.metrics_port, e.strerror or e)
            api_sock.close()
            return 1

    try:
        store = open_store(settings.store_url, settings.cache_max_entries)
    except StoreError as e:
        log.error("%s", e)
        return 1
    try:
        app = create_app(
            store=store, ttl=settings.cache_ttl, map_ttl=settings.cache_map_ttl,
            max_stale=settings.cache_max_stale, api_key=settings.api_key, max_batch=settings.max_batch, upc_budget=settings.upc_budget,
            app_version=settings.app_version, app_commit=settings.app_commit,
        )
    except Exception:
        log.exception("startup failed")
        return 1

    state = OpsState()
    api = _Server(_config(app, settings))
    ops = _Server(_config(create_ops_app(state), settings)) if ops_sock else None
    log.info("started", extra={
        "version": settings.app_version, "commit": settings.app_commit,
        "listen": f"{settings.listen_host}:{settings.listen_port}",
        "metrics_listen": f"{settings.metrics_host}:{settings.metrics_port}" if ops_sock else "off",
    })
    try:
        code = asyncio.run(_run(settings, api, api_sock, ops, ops_sock, state))
    except SystemExit as e:  # uvicorn exits this way when it cannot start
        log.error("server failed to start")
        return e.code if isinstance(e.code, int) and e.code else 1
    except Exception:
        log.exception("server failed")
        return 1
    store.close()
    log.info("stopped")
    return code


def run_and_exit(settings: Settings) -> NoReturn:
    """`run`, then end the process at once. Lookups run in threads, which cannot be cancelled: a
    normal exit would wait for the ones that outlived SHUTDOWN_TIMEOUT."""
    code = run(settings)
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
