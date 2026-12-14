"""Check public bridge endpoints and bootstrap an isolated Tor client."""
from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import socket
import subprocess
import tempfile
from time import monotonic
from urllib.parse import urlsplit

from . import health_store
from .extract_bridges import parse_bridge


BOOTSTRAPPED = re.compile(rb'Bootstrapped (\d{1,3})%')


@dataclass(frozen=True)
class Result:
    status: str
    duration_ms: int
    reason: str | None = None
    bootstrap_percent: int | None = None


def elapsed_ms(started):
    return int((monotonic() - started) * 1000)


def _ip_address(value):
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def _public_address(value):
    address = _ip_address(value)
    return address.is_global and not address.is_multicast and not address.is_reserved


def tcp_check(bridge, timeout=5):
    if not _public_address(bridge.address):
        return Result('skipped', 0, 'non_public_endpoint')
    return _connect_tcp(str(_ip_address(bridge.address)), bridge.port, timeout)


def _connect_tcp(address, port, timeout):
    started = monotonic()
    try:
        with socket.create_connection((address, port), timeout=timeout):
            return Result('ok', elapsed_ms(started))
    except TimeoutError:
        return Result('timeout', elapsed_ms(started), 'connect_timeout')
    except OSError as exc:
        return Result('failed', elapsed_ms(started), type(exc).__name__)


def webtunnel_tcp_check(bridge, timeout=5):
    url = urlsplit(bridge.webtunnel_url)
    port = url.port or 443
    started = monotonic()
    try:
        answers = socket.getaddrinfo(url.hostname, port, type=socket.SOCK_STREAM)
    except OSError:
        return Result('failed', elapsed_ms(started), 'dns_lookup_failed'), None
    addresses = dict.fromkeys(answer[4][0] for answer in answers)
    if not addresses or any('%' in address or not _public_address(address) for address in addresses):
        return Result('skipped', elapsed_ms(started), 'non_public_endpoint'), None
    for remaining, address in zip(range(len(addresses), 0, -1), addresses):
        budget = timeout - (monotonic() - started)
        if budget <= 0:
            return Result('timeout', elapsed_ms(started), 'connect_timeout'), None
        result = _connect_tcp(address, port, budget / remaining)
        if result.status == 'ok':
            endpoint = f'[{address}]:{port}' if ':' in address else f'{address}:{port}'
            return Result('ok', elapsed_ms(started)), endpoint
    return Result(result.status, elapsed_ms(started), result.reason), None


def _bundled_binary(tools_dir, *names):
    for name in names:
        local = tools_dir / name
        if local.is_file() and os.access(local, os.X_OK):
            return str(local)
        executable = shutil.which(name)
        if executable:
            return executable
    return None


def _monitor_tor(process, timeout, started):
    deadline = started + timeout
    progress = 0
    pending = b''
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while monotonic() < deadline:
            if not selector.select(max(0, deadline - monotonic())):
                break
            block = os.read(process.stdout.fileno(), 4096)
            if not block:
                if progress == 0:
                    return Result('unavailable', elapsed_ms(started), 'tor_start_failed', 0)
                return Result('failed', elapsed_ms(started), 'tor_exited', progress)
            pending += block
            lines = pending.split(b'\n')
            pending = lines.pop()
            for line in lines:
                stage = BOOTSTRAPPED.search(line)
                if stage:
                    progress = int(stage[1])
                    if progress == 100:
                        return Result('ok', elapsed_ms(started), bootstrap_percent=100)
    return Result('timeout', elapsed_ms(started), 'bootstrap_timeout', progress)


def tor_check(bridge, tools_dir, timeout=90, *, webtunnel_endpoint=None):
    started = monotonic()
    tools_dir = Path(tools_dir).resolve()
    tor = _bundled_binary(tools_dir, 'tor')
    transport = None
    if bridge.transport == 'obfs4':
        transport = _bundled_binary(tools_dir, 'lyrebird', 'obfs4proxy')
    elif bridge.transport == 'webtunnel':
        transport = _bundled_binary(tools_dir, 'lyrebird')
        if not webtunnel_endpoint:
            return Result('skipped', 0, 'no_public_https_destination')
    if not tor or (bridge.transport != 'vanilla' and transport is None):
        return Result('unavailable', 0, 'tor_or_transport_missing')

    with tempfile.TemporaryDirectory(prefix='teletor-probe-') as directory:
        torrc = Path(directory) / 'torrc'
        line = bridge.line
        if webtunnel_endpoint:
            # Keep the original URL and TLS hostname, but only dial the public IP that passed TCP.
            line += f' addr={webtunnel_endpoint}'
        options = [
            'ClientOnly 1', 'RunAsDaemon 0', 'UseBridges 1', 'SocksPort auto', 'ClientUseIPv6 1',
            'Log notice stdout', f'DataDirectory {json.dumps(directory)}', f'Bridge {line}',
        ]
        if transport:
            options.append(f'ClientTransportPlugin {bridge.transport} exec {transport}')
        for option, name in (('GeoIPFile', 'geoip'), ('GeoIPv6File', 'geoip6')):
            file = tools_dir / name
            if file.is_file():
                options.append(f'{option} {json.dumps(str(file))}')
        torrc.write_text('\n'.join(options) + '\n', encoding='utf-8')
        environment = os.environ.copy()
        local_libs = tools_dir / 'lib'
        if local_libs.is_dir():
            paths = [str(local_libs)]
            if environment.get('LD_LIBRARY_PATH'):
                paths.append(environment['LD_LIBRARY_PATH'])
            environment['LD_LIBRARY_PATH'] = os.pathsep.join(paths)
        try:
            process = subprocess.Popen(
                [tor, '--defaults-torrc', '/dev/null', '-f', str(torrc)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True, env=environment,
            )
        except OSError as exc:
            return Result('unavailable', elapsed_ms(started), type(exc).__name__)
        with process:
            try:
                return _monitor_tor(process, timeout, started)
            finally:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)


def run_due_checks(database, tools_dir, limit, *, transport=None):
    if transport is None:
        health_store.schedule_latest(database)
    completed = 0
    for _ in range(limit):
        claimed = health_store.claim_check(database, transport=transport)
        if claimed is None:
            break
        row, token = claimed
        bridge = parse_bridge(row['line'], row['transport'])
        endpoint = None
        if bridge and bridge.transport == 'webtunnel':
            tcp, endpoint = webtunnel_tcp_check(bridge)
        else:
            tcp = tcp_check(bridge) if bridge else Result('skipped', 0, 'invalid_bridge_line')
        health_store.record_check(database, row['id'], token, 'tcp', tcp)
        tor = None
        if tcp.status == 'ok':
            tor = (tor_check(bridge, tools_dir, webtunnel_endpoint=endpoint) if endpoint else
                   tor_check(bridge, tools_dir))
            health_store.record_check(database, row['id'], token, 'tor', tor)
        outcome = (tor or tcp).status
        retry_after = None
        if outcome == 'unavailable' or (
            outcome in ('failed', 'timeout') and not health_store.previous_check_failed(database, row['id'], token)
        ):
            retry_after = health_store.RECHECK_SECONDS
        health_store.finish_check(database, row['id'], token, retry_after=retry_after)
        print(f"Bridge {row['id']} ({row['transport']}): TCP {tcp.status}, Tor {tor.status if tor else 'unchecked'}",
              flush=True)
        completed += 1
    return completed
