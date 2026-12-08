"""The production server address for ssh, scp and the https checks.

The server is reached by PROJECT_DOMAIN. Right after its A record is created (initinfra) the local
resolver may still answer "no such host" for a while: it caches the negative answer of a lookup
made before the record existed (initinfra itself resolves the domain before creating the record;
macOS keeps such answers for the SOA minimum TTL of the zone). Then the address comes from public
DNS over HTTPS — the answer Let's Encrypt and the users get — and ssh connects to it with
``HostKeyAlias=PROJECT_DOMAIN``, so the server's key is still checked against the domain's
known_hosts entry. Nothing is stored: a stale saved IP could point a deploy at another server.
"""
import functools
import json
import socket
import ssl
import urllib.parse
import urllib.request

from scripts.constants import project_env
from scripts.printing import print_warning

# DNS over HTTPS (JSON API); 1.1.1.1 needs no lookup itself.
DOH_RESOLVERS = ('https://1.1.1.1/dns-query', 'https://dns.google/resolve')
DOH_TIMEOUT = 5


def resolves_locally(domain: str) -> bool:
    try:
        socket.getaddrinfo(domain, 443, type=socket.SOCK_STREAM)
        return True
    except OSError:
        return False


def public_address(domain: str) -> str | None:
    """The IPv4 address of the domain's A record in public DNS (None when no resolver has one)."""
    query = urllib.parse.urlencode({'name': domain, 'type': 'A'})
    for resolver in DOH_RESOLVERS:
        request = urllib.request.Request(f'{resolver}?{query}', headers={'Accept': 'application/dns-json'})
        try:
            with urllib.request.urlopen(request, timeout=DOH_TIMEOUT) as response:
                answer = json.loads(response.read())
        except (OSError, ValueError):
            continue
        for record in answer.get('Answer') or []:
            if record.get('type') == 1 and record.get('data'):  # A (CNAMEs come first)
                return record['data']
    return None


@functools.cache
def host_of(domain: str) -> str:
    """The domain itself when it resolves locally, else its public address (warned once)."""
    if resolves_locally(domain):
        return domain
    address = public_address(domain)
    if address is None:
        return domain  # ssh reports the failure
    print_warning(
        f'{domain} does not resolve here yet (a cached answer from before its DNS record existed): '
        f'connecting to {address} from public DNS'
    )
    return address


def server_host() -> str:
    return host_of(project_env.project_domain)


def ssh_options() -> list[str]:
    """Options for ssh/scp to the server: by its address, the host key is the domain's."""
    if server_host() == project_env.project_domain:
        return []
    return ['-o', f'HostKeyAlias={project_env.project_domain}']


def ssh_command(target: str | None = None) -> list[str]:
    """``ssh`` to an explicit ``user@host`` (as given), or to the production server."""
    if target is not None:
        return ['ssh', target]
    return ['ssh', *ssh_options(), f'root@{server_host()}']


def scp_command(source: str, destination: str) -> list[str]:
    return ['scp', *ssh_options(), source, f'root@{server_host()}:{destination}']


def https_error(domain: str, timeout: float = 10) -> str | None:
    """None when the domain serves a valid certificate for itself (TLS handshake with SNI and
    verification), else the error; connects to the address public DNS gives when the local
    resolver has none yet."""
    host = host_of(domain)
    context = ssl.create_default_context()
    try:
        with socket.create_connection((host, 443), timeout=timeout) as sock:
            with context.wrap_socket(sock, server_hostname=domain):
                return None
    except ssl.SSLCertVerificationError as exc:
        return exc.verify_message or str(exc)
    except (ssl.SSLError, OSError) as exc:
        return str(exc)
