"""Owned-fixture-only runner for I0/I1. No installed Agent import or launch."""
from contextlib import contextmanager
import argparse
import json
import os
from pathlib import Path
import socket
import tempfile
import time
import unittest
from unittest.mock import patch


@contextmanager
def owned_network_only():
    """Deny DNS/egress and existing localhost services; register port-0 fixtures."""
    owned = {}
    original_bind, original_close = socket.socket.bind, socket.socket.close
    original_connect, original_connect_ex = socket.socket.connect, socket.socket.connect_ex
    original_lookup = socket.getaddrinfo

    def allowed(address):
        return (isinstance(address, tuple) and len(address) == 2
                and address[0] == "127.0.0.1" and address[1] in owned.values())

    def bind(sock, address):
        if address != ("127.0.0.1", 0):
            raise AssertionError("offline_bind_forbidden")
        result = original_bind(sock, address)
        owned[id(sock)] = sock.getsockname()[1]
        return result

    def close(sock):
        owned.pop(id(sock), None)
        return original_close(sock)

    def connect(sock, address):
        if not allowed(address):
            raise AssertionError("offline_connect_forbidden")
        return original_connect(sock, address)

    def connect_ex(sock, address):
        if not allowed(address):
            raise AssertionError("offline_connect_forbidden")
        return original_connect_ex(sock, address)

    def lookup(host, port, *args, **kwargs):
        if not allowed((host, port)):
            raise AssertionError("offline_dns_forbidden")
        return original_lookup(host, port, *args, **kwargs)

    with patch.object(socket.socket, "bind", bind), patch.object(socket.socket, "close", close), \
         patch.object(socket.socket, "connect", connect), patch.object(socket.socket, "connect_ex", connect_ex), \
         patch.object(socket, "getaddrinfo", lookup):
        yield


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--report', help='Write a new public JSON report under docs/integration')
    args = parser.parse_args(argv)
    report_path = None
    if args.report:
        report_path = Path(args.report).resolve()
        root = Path(__file__).resolve().parents[1] / 'docs' / 'integration'
        if not report_path.is_relative_to(root) or report_path.exists():
            parser.error('report must be a new path under docs/integration')
    started = time.monotonic()
    names = ["conversation", "local_settings", "assistant", "chat", "asr", "gateway",
             "c_bridge", "dialog", "http_status_contract", "agent_adapter", "agent_supervisor",
             "hermes_acceptance", "agent_bridge", "speech_queue", "agent_native", "agent_weather", "agent_service",
             "worker_protocol", "integration_config", "integration_package", "integration_cli",
             "auto_session_wire", "auto_session_seams", "auto_session_owned_stdio",
             "network_pairing_contract", "network_pairing_store", "network_pairing_transport"]
    with tempfile.TemporaryDirectory(prefix="ferro-i01-offline-") as temp, \
         patch.dict(os.environ, {"LOCALAPPDATA": temp, "HERMES_HOME": temp}), owned_network_only():
        suite = unittest.defaultTestLoader.loadTestsFromNames(["gateway.test_" + n for n in names])
        result = unittest.TextTestRunner(verbosity=1).run(suite)
    summary = {'mode': 'offline_gateway_and_supervisor', 'tests': result.testsRun,
        'failures': len(result.failures), 'errors': len(result.errors), 'skips': len(result.skipped),
        'seconds': round(time.monotonic() - started, 3), 'paid_calls': 0,
        'device_actions': 0, 'existing_services_contacted': 0}
    if report_path:
        report_path.write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(summary))
    return 0 if result.wasSuccessful() and not result.skipped else 1


if __name__ == "__main__":
    raise SystemExit(main())
