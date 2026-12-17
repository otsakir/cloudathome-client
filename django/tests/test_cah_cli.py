"""Argument validation in the root-level cah.py CLI."""
import argparse
import importlib.util
from pathlib import Path

import pytest

_CAH_PATH = Path(__file__).resolve().parents[2] / 'cah.py'
_spec = importlib.util.spec_from_file_location('cah', _CAH_PATH)
cah = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cah)


@pytest.mark.parametrize('name', [
    'myhome', 'home2', 'cloudathome-retalia-org', 'my_home', 'a', 'a' * 40, 'a-b_c-1',
])
def test_valid_profile_names(name):
    assert cah.profile_name(name) == name


@pytest.mark.parametrize('name', [
    '', '[provider-slug]', 'MyHome', 'my home', '../evil', 'a/b', '.hidden', '-lead', 'trail-',
    'double--dash', 'a_-b', 'ünï', 'foo$bar', 'a' * 41,
])
def test_invalid_profile_names(name):
    with pytest.raises(argparse.ArgumentTypeError):
        cah.profile_name(name)


def test_invalid_profile_name_suggests_a_fix():
    assert "(e.g. 'provider-slug')" in cah._profile_name_error('[provider-slug]')


def test_lookup_rejects_path_traversal(tmp_path, monkeypatch):
    # A config.yaml outside providers/ must not be reachable through a profile name,
    # otherwise `cah.py remove ../x -y` would rmtree outside providers/.
    monkeypatch.setattr(cah, '_HOME_DIR', tmp_path / 'repo')
    (tmp_path / 'victim').mkdir()
    (tmp_path / 'victim' / 'config.yaml').write_text('{}')
    with pytest.raises(SystemExit):
        cah._profile_config_path('../../victim')


def test_suggested_name_is_valid_and_fits(tmp_path):
    host = 'a-very-long-hostname-for-a-cloudathome-server.example.org'
    first = cah._suggest_profile_name(tmp_path, host)
    assert cah._profile_name_error(first) is None
    (tmp_path / first).mkdir()
    second = cah._suggest_profile_name(tmp_path, host)
    assert second.endswith('-2') and cah._profile_name_error(second) is None


@pytest.mark.parametrize('url', ['http://example.org', 'https://example.org:8443/', 'http://10.0.0.1'])
def test_valid_cloudserver_urls(url):
    cah.cloudserver_url(url)


@pytest.mark.parametrize('url', ['example.org', 'ftp://example.org', 'http://', 'http://host:99999'])
def test_invalid_cloudserver_urls(url):
    with pytest.raises(argparse.ArgumentTypeError):
        cah.cloudserver_url(url)


@pytest.mark.parametrize('port', ['0', '65536', '-1', 'abc'])
def test_invalid_ports(port):
    with pytest.raises(argparse.ArgumentTypeError):
        cah.tcp_port(port)


@pytest.mark.parametrize('token', ['', '   ', 'two words'])
def test_invalid_tokens(token):
    with pytest.raises(argparse.ArgumentTypeError):
        cah.api_token(token)


def test_key_file_must_exist(tmp_path):
    with pytest.raises(argparse.ArgumentTypeError):
        cah.readable_file(str(tmp_path / 'missing'))
    key = tmp_path / 'key.pub'
    key.write_text('ssh-ed25519 AAAA')
    assert cah.readable_file(str(key)) == key
