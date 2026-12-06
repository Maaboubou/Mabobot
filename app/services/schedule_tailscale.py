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
    try:
        listed = subprocess.run([binary, 'status', '--json'], **options)
        status = json.loads(listed.stdout) if listed.returncode == 0 else {}
        if not isinstance(status, dict) or status.get('BackendState') != 'Running':
            raise RuntimeError('Mabobot 主机的 Tailscale 服务未连接')
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise RuntimeError('无法读取本机 Tailscale 状态') from exc

    addresses = []
    for peer in (status.get('Peer') or {}).values():
        dns_name = (peer.get('DNSName') or '').lower().rstrip('.')
        if name in {dns_name, dns_name.split('.')[0], (peer.get('HostName') or '').lower()}:
            addresses.append(peer.get('TailscaleIPs') or [])
    if len(addresses) != 1:
        raise RuntimeError('Tailscale 中找不到唯一匹配的设备，请核对设备名或使用完整 MagicDNS 名称')
    for raw in addresses[0]:
        address = ipaddress.ip_address(raw)
        if any(address in network for network in _TAILSCALE_NETWORKS):
            break
    else:
        raise RuntimeError('Tailscale 设备没有可探测的地址')

    try:
        ping = subprocess.run([binary, 'ping', '--icmp', '--c=1', '--timeout=3s', str(address)], **options)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError('无法执行 Tailscale ping') from exc
    if ping.returncode == 0 and ping.stdout.startswith('pong from '):
        return True
    if ping.returncode and f'ping "{address}" timed out' in ping.stdout.splitlines():
        return False
    raise RuntimeError('Tailscale ping 未返回有效结果')
