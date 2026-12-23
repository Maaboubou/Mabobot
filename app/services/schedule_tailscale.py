"""An ICMP check against one known Tailscale peer on the Mabobot host."""
import ipaddress
import json
import re
import subprocess

from app.services.terminal_access import _tailscale_binary
from app.utils.subprocess_utils import apply_hidden_process_defaults


_LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
_TAILSCALE_NETWORKS = tuple(map(ipaddress.ip_network, ('100.64.0.0/10', 'fd7a:115c:a1e0::/48')))


def normalize_peer(value):
    name = value.strip().lower().removesuffix('.') if isinstance(value, str) else ''
    if len(name) > 253 or not re.fullmatch(rf'{_LABEL}(?:\.{_LABEL})*', name) or not re.search('[a-z]', name):
        raise ValueError('请提供 Tailscale 设备名或 MagicDNS 名称')
    return name


def probe_peer(name):
    binary = _tailscale_binary()
    if not binary:
        raise RuntimeError('Mabobot 主机未安装 Tailscale CLI')
    options = apply_hidden_process_defaults(dict(capture_output=True, encoding='utf-8', errors='replace', timeout=6))

    def run(*args):
        try:
            result = subprocess.run([binary, *args], **options)
        except FileNotFoundError as exc:
            raise RuntimeError('Mabobot 主机未安装 Tailscale CLI') from exc
        except (subprocess.TimeoutExpired, OSError):
            return '', ''
        output = result.stdout + '\n' + result.stderr
        if re.search(r'failed to connect to local tailscaled|tailscaled (?:is )?not running|'
                     r'failed to connect to (?:the )?local tailscale service', output, re.I):
            raise RuntimeError('Mabobot 主机的 Tailscale 服务未启动')
        return result.stdout.strip() or result.stderr, output

    raw, _ = run('status', '--json')
    try:
        status = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(status, dict) or status.get('BackendState') != 'Running':
        return False

    matches = []
    for peer in (status.get('Peer') or {}).values():
        dns_name = (peer.get('DNSName') or '').lower().rstrip('.')
        if name in {dns_name, dns_name.split('.')[0], (peer.get('HostName') or '').lower()}:
            matches.append(peer)
    if len(matches) != 1:
        return False
    for raw in matches[0].get('TailscaleIPs') or []:
        try:
            address = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if any(address in network for network in _TAILSCALE_NETWORKS):
            _, output = run('ping', '--icmp', '--c=1', '--timeout=3s', str(address))
            if re.search(r'\bpong\s+from\s+\S+', output, re.I):
                return True
    return False
