import os
from urllib.parse import urlparse

from django.core.management.base import BaseCommand

from cloudlink.config import get_config
from domains.models import ProxyEntry

# Ports a URL may leave implicit, as browsers/curl do.
_IMPLICIT_PORTS = {'http': 80, 'https': 443}


def public_address(entry, cloud_host):
    """Where the outside world reaches this entry, e.g. http://a.example.com:8080.
    TCP entries have no hostname of their own -- they're reached on the cloud's
    own host. Same format as the cloud dashboard's "Public address" column."""
    scheme = entry.scheme
    if scheme == ProxyEntry.SCHEME_TCP:
        host = cloud_host
    else:
        host = entry.domain.name if entry.domain else '?'
    port = entry.public_port
    if port is None and scheme != ProxyEntry.SCHEME_TCP:
        port = get_config().inbound_ports(scheme)[0]
    if port is None or _IMPLICIT_PORTS.get(scheme) == port:
        return f'{scheme}://{host}'
    return f'{scheme}://{host}:{port}'


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def tunnel_state(entry):
    """The entry's tunnel status as stored, corrected when it says open but its
    ssh process is gone (e.g. the Home Console was killed and never noticed)."""
    if entry.tunnel_status == ProxyEntry.TUNNEL_OPEN and not (entry.tunnel_pid and _pid_alive(entry.tunnel_pid)):
        return 'closed (ssh process gone)'
    if entry.tunnel_status == ProxyEntry.TUNNEL_ERROR and entry.tunnel_error:
        return f'error: {entry.tunnel_error.strip().splitlines()[0]}'
    return entry.tunnel_status


class Command(BaseCommand):
    help = "List this profile's tunnels: public address, cloud tunnel port, home target, status"

    def handle(self, *args, **options):
        cloud_host = urlparse(get_config().cloudserver_url).hostname or '?'
        entries = ProxyEntry.objects.select_related('domain').order_by('tunnel_port')
        if not entries:
            self.stdout.write('No tunnels yet. Add one from the Home Console.')
            return

        header = ('PUBLIC ADDRESS', 'TUNNEL PORT', 'HOME TARGET', 'STATUS')
        rows = [
            (public_address(e, cloud_host), str(e.tunnel_port), f'{e.home_host}:{e.home_port}', tunnel_state(e))
            for e in entries
        ]
        widths = [max(len(r[i]) for r in (header, *rows)) for i in range(len(header) - 1)]

        def fmt(row):
            return '  '.join([v.ljust(w) for v, w in zip(row, widths)] + [row[-1]])

        self.stdout.write(fmt(header))
        for row in rows:
            self.stdout.write(fmt(row))
