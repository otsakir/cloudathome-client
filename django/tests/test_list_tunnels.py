import os
from io import StringIO

import pytest
from django.core.management import call_command

from domains.models import Domain, ProxyEntry


def _run():
    out = StringIO()
    call_command('list_tunnels', stdout=out)
    return out.getvalue()


def _row(output, address):
    return next(line.split() for line in output.splitlines() if line.startswith(address + ' '))


@pytest.mark.django_db
def test_lists_public_address_tunnel_port_and_home_target():
    domain = Domain.objects.create(name='a.example.com')
    ProxyEntry.objects.create(domain=domain, scheme='http', public_port=80, home_port=3000, tunnel_port=2000)
    ProxyEntry.objects.create(domain=domain, scheme='http', public_port=8080, home_port=3001, tunnel_port=2001)
    ProxyEntry.objects.create(domain=domain, scheme='https', public_port=443, home_port=3443, tunnel_port=2002)
    ProxyEntry.objects.create(scheme='tcp', public_port=10003, home_host='192.168.1.5', home_port=5432, tunnel_port=2003)

    out = _run()

    assert _row(out, 'http://a.example.com') == ['http://a.example.com', '2000', 'localhost:3000', 'closed']
    assert _row(out, 'http://a.example.com:8080')[1:3] == ['2001', 'localhost:3001']
    assert _row(out, 'https://a.example.com')[1:3] == ['2002', 'localhost:3443']
    # TCP entries are reached on the cloud's own host (cloudserver_url's, per conftest).
    assert _row(out, 'tcp://cloud.example.com:10003')[1:3] == ['2003', '192.168.1.5:5432']


@pytest.mark.django_db
def test_open_tunnel_whose_ssh_process_is_gone_is_shown_closed():
    domain = Domain.objects.create(name='a.example.com')
    ProxyEntry.objects.create(domain=domain, scheme='http', public_port=80, home_port=3000, tunnel_port=2000,
                              tunnel_status='open', tunnel_pid=os.getpid())
    ProxyEntry.objects.create(domain=domain, scheme='http', public_port=8080, home_port=3001, tunnel_port=2001,
                              tunnel_status='open', tunnel_pid=None)

    out = _run()

    assert _row(out, 'http://a.example.com')[-1] == 'open'
    assert 'closed (ssh process gone)' in next(l for l in out.splitlines() if l.startswith('http://a.example.com:8080'))


@pytest.mark.django_db
def test_error_status_shows_first_line_of_reason():
    domain = Domain.objects.create(name='a.example.com')
    ProxyEntry.objects.create(domain=domain, scheme='http', public_port=8085, home_port=3000, tunnel_port=2000,
                              tunnel_status='error', tunnel_error='public port no longer offered\ndetails')

    assert 'error: public port no longer offered' in _run()


@pytest.mark.django_db
def test_no_entries():
    assert 'No tunnels yet' in _run()
