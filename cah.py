#!/usr/bin/env python3
"""
Manage this home's connection(s) to CloudAtHome cloud server(s).

Usage:
    python cah.py register [myhome] --token <api-token-from-the-dashboard> [--cloudserver-url URL]
    python cah.py start myhome [--port PORT] [--no-reconnect]
    python cah.py list
    python cah.py remove myhome [-y|--yes] [-f|--force]

Each registration gets its own profile directory under providers/<profile>/, so the
same client can stay connected to several cloud servers side by side (one `runserver`
process per profile, each with its own port). `--cloudserver-url` is optional: if
omitted, it falls back to `default_cloudserver_url` in home.yaml, or otherwise to
a hardcoded default (the public demo server) -- so registering against the default
server is just `python cah.py register --token <token>`.
"""
import argparse
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlparse

try:
    import requests
except ImportError:
    print('Error: requests is not installed. Run: pip install requests', file=sys.stderr)
    sys.exit(1)

try:
    import yaml
except ImportError:
    print('Error: pyyaml is not installed. Run: pip install pyyaml', file=sys.stderr)
    sys.exit(1)

_HOME_DIR = Path(__file__).resolve().parent
_MANAGE_PY = _HOME_DIR / 'django' / 'manage.py'

DEFAULT_CLOUDSERVER_URL = 'http://cloudathome.retalia.org'
DEFAULT_HOME_CONSOLE_PORT_BASE = 8001


def _error(msg):
    print(f'Error: {msg}', file=sys.stderr)
    sys.exit(1)


def _load_yaml(path):
    try:
        return yaml.safe_load(path.read_text()) or {}
    except FileNotFoundError:
        return {}
    except Exception:
        return {}


def _load_home_yaml():
    return _load_yaml(_HOME_DIR / 'home.yaml')


def _resolve_default_cloudserver_url():
    return _load_home_yaml().get('default_cloudserver_url') or DEFAULT_CLOUDSERVER_URL


PROFILE_NAME_MAX_LEN = 40
_PROFILE_NAME_RE = re.compile(r'[a-z0-9]+(?:[-_][a-z0-9]+)*')
_PROFILE_NAME_RULE = (f"lowercase letters and digits, optionally separated by single '-' or '_', "
                      f"at most {PROFILE_NAME_MAX_LEN} characters")


def _profile_name_error(name):
    """Why `name` is not a valid profile name, or None if it is.

    Profile names become directory names under providers/ and appear in the shell
    commands we print (and in systemd unit names, see docs/running-as-a-service.md),
    so only a small, safe character set is allowed -- the same one
    _suggest_profile_name() produces. Checking this on every lookup also keeps
    paths (and remove's rmtree) inside providers/.
    """
    if _PROFILE_NAME_RE.fullmatch(name) and len(name) <= PROFILE_NAME_MAX_LEN:
        return None
    msg = f"invalid profile name '{name}': use {_PROFILE_NAME_RULE}"
    suggestion = _sanitize_for_dirname(name)[:PROFILE_NAME_MAX_LEN].strip('-')
    if suggestion not in ('home', name):
        msg += f" (e.g. '{suggestion}')"
    return msg


def profile_name(value):
    """argparse `type=` for every profile argument."""
    err = _profile_name_error(value)
    if err:
        raise argparse.ArgumentTypeError(err)
    return value


def cloudserver_url(value):
    """argparse `type=` for --cloudserver-url (also applied to home.yaml's default)."""
    parsed = urlparse(value.strip())
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise argparse.ArgumentTypeError(
            f"'{value}' is not a valid cloud server URL: expected http(s)://host[:port]")
    try:
        parsed.port  # raises on a malformed/out-of-range port
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{value}' is not a valid cloud server URL: bad port")
    return value.strip()


def tcp_port(value):
    """argparse `type=` for --port."""
    try:
        port = int(value)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"'{value}' is not a valid port: expected 1-65535")
    return port


def api_token(value):
    """argparse `type=` for --token."""
    value = value.strip()
    if not value or any(c.isspace() for c in value):
        raise argparse.ArgumentTypeError('API token must be a single non-empty word')
    return value


def readable_file(value):
    """argparse `type=` for --public-key/--private-key."""
    path = Path(value).expanduser()
    if not path.is_file():
        raise argparse.ArgumentTypeError(f"'{value}' is not a file")
    if not os.access(path, os.R_OK):
        raise argparse.ArgumentTypeError(f"'{value}' is not readable")
    return path


def _validate_profile_name(name):
    err = _profile_name_error(name)
    if err:
        _error(err)


def _sanitize_for_dirname(s):
    return re.sub(r'[^a-z0-9]+', '-', s.lower()).strip('-') or 'home'


def _suggest_profile_name(providers_dir, ssh_host):
    """Default profile directory name: sanitized ssh host, disambiguated with a numeric suffix."""
    base = _sanitize_for_dirname(ssh_host or '')[:PROFILE_NAME_MAX_LEN].strip('-')
    if not (providers_dir / base).exists():
        return base
    n = 2
    while True:
        suffix = f'-{n}'
        candidate = base[:PROFILE_NAME_MAX_LEN - len(suffix)].strip('-') + suffix
        if not (providers_dir / candidate).exists():
            return candidate
        n += 1


def _profile_config_path(name):
    _validate_profile_name(name)
    config_path = _HOME_DIR / 'providers' / name / 'config.yaml'
    if not config_path.exists():
        _error(f"no such profile: {name} (run 'python cah.py register {name} ...' first, "
               f"or 'python cah.py list' to see what's registered)")
    return config_path


def _pick_free_port(providers_dir):
    base = _load_home_yaml().get('home_console_port_base', DEFAULT_HOME_CONSOLE_PORT_BASE)
    used = set()
    if providers_dir.exists():
        for cfg_path in providers_dir.glob('*/config.yaml'):
            port = _load_yaml(cfg_path).get('home_console_port')
            if port:
                used.add(port)
    port = base
    while port in used:
        port += 1
    return port


def _is_port_open(port):
    try:
        with socket.create_connection(('127.0.0.1', int(port)), timeout=0.3):
            return True
    except OSError:
        return False


def _console_url(port):
    # runserver binds 0.0.0.0; localhost is the address to actually open.
    return f'http://localhost:{port}/'


def _run_manage(config_path, *cmd_args, capture=True, extra_env=None):
    env = dict(os.environ, HOME_CONFIG=str(config_path), **(extra_env or {}))
    return subprocess.run(
        [sys.executable, str(_MANAGE_PY), *cmd_args],
        env=env,
        capture_output=capture,
        text=True,
    )


def _generate_keypair(private_key_path):
    """Generate a fresh ed25519 keypair at private_key_path. Returns the public key content."""
    result = subprocess.run(
        ['ssh-keygen', '-t', 'ed25519', '-f', str(private_key_path), '-N', ''],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        _error(f'ssh-keygen failed:\n{result.stderr}')
    private_key_path.chmod(0o600)
    return private_key_path.with_suffix('.pub').read_text().strip()


def cmd_register(args):
    if bool(args.public_key) != bool(args.private_key):
        _error('--public-key and --private-key must be given together')

    url = args.cloudserver_url or _resolve_default_cloudserver_url()
    try:
        url = cloudserver_url(url)
    except argparse.ArgumentTypeError as e:  # only reachable via home.yaml's default_cloudserver_url
        _error(f'{e} (from default_cloudserver_url in home.yaml)')
    base_url = url.rstrip('/')
    if args.cloudserver_url:
        source = '--cloudserver-url'
    elif _load_home_yaml().get('default_cloudserver_url'):
        source = 'default_cloudserver_url in home.yaml'
    else:
        source = 'built-in default -- pass --cloudserver-url to use another server'
    print(f'Registering with cloud server {base_url} ({source})')
    ssh_host = urlparse(base_url).hostname
    providers_dir = _HOME_DIR / 'providers'

    if args.output:
        output_path = args.output
        profile_dir = output_path.parent
        # The profile name is the directory holding config.yaml, so it follows the same rule.
        _validate_profile_name(profile_dir.resolve().name)
    else:
        if args.profile:
            _validate_profile_name(args.profile)
            profile_dir = providers_dir / args.profile
            if profile_dir.exists():
                _error(f'profile already exists: {profile_dir}')
        else:
            profile_dir = providers_dir / _suggest_profile_name(providers_dir, ssh_host)
        output_path = profile_dir / 'config.yaml'

    with tempfile.TemporaryDirectory() as tmpdir:
        if args.public_key:
            try:
                public_key_content = args.public_key.read_text().strip()
            except FileNotFoundError:
                _error(f'public key file not found: {args.public_key}')
            if not args.private_key.exists():
                _error(f'private key file not found: {args.private_key}')
            private_key_path = args.private_key.resolve()
        else:
            print('Generating a dedicated SSH keypair for this profile...')
            tmp_private_key = Path(tmpdir) / 'ssh_key'
            public_key_content = _generate_keypair(tmp_private_key)
            private_key_path = None  # finalized below, once profile_dir exists

        print('Registering home...')
        try:
            resp = requests.post(
                f'{base_url}/api/homes/',
                json={'public_key': public_key_content},
                headers={'Authorization': f'Token {args.token}'},
                timeout=10,
            )
            resp.raise_for_status()
        except requests.RequestException as e:
            _error(f'home registration failed: {e}')

        home = resp.json()

        profile_dir.mkdir(parents=True, exist_ok=True)

        if private_key_path is None:
            private_key_path = profile_dir / 'ssh_key'
            shutil.move(str(tmp_private_key), str(private_key_path))
            shutil.move(str(tmp_private_key) + '.pub', str(private_key_path) + '.pub')
            private_key_path = private_key_path.resolve()

        home_console_port = _pick_free_port(providers_dir)

        config = {
            'cloudlink': {
                'cloudserver_url': base_url,
                'auth_token': args.token,
                'home_slug': home['slug'],
                'ssh': {
                    'host': ssh_host,
                    'port': home['ssh_port'],
                    'username': home['ssh_username'],
                    'private_key_path': str(private_key_path),
                },
                'ports': {
                    'base': home['port_base'],
                    'count': home['port_count'],
                },
                'tcp_ports': {
                    'base': home['tcp_port_base'],
                    'count': home['tcp_port_count'],
                },
            },
            'database': 'db.sqlite3',
            'home_console_port': home_console_port,
        }

        with open(output_path, 'w') as f:
            yaml.dump(config, f, default_flow_style=False, sort_keys=False)

        _refresh_inbound_port_ranges(config, output_path)

    profile_name = profile_dir.name
    print(f'\nDone. Configuration written to: {output_path}')
    print(f'  home_slug    : {home["slug"]}')
    print(f'  ssh_username : {home["ssh_username"]}')
    print(f'  ssh_host     : {ssh_host}:{home["ssh_port"]}')
    print(f'  port range   : {home["port_base"]} – {home["port_base"] + home["port_count"] - 1}')
    print(f'  console port : {home_console_port}')

    print('\nInitializing profile database...')
    result = _run_manage(output_path, 'migrate')

    if result.returncode == 0:
        print(f'\nStart this profile with:\n  python cah.py start {profile_name}')
    else:
        print(f'Warning: automatic migration failed:\n{result.stderr}', file=sys.stderr)
        print('\nRegistration succeeded, but you need to run migrations yourself before starting:')
        print(f'  HOME_CONFIG={output_path} python django/manage.py migrate')
        print(f'  python cah.py start {profile_name}')


def _refresh_inbound_port_ranges(data, config_path):
    """Re-fetch the cloud's current HTTP/HTTPS inbound ports -- the scheme's default
    port plus its shared alternate range -- and cache them into config.yaml. Runs at
    `register` and again on every `start`, since these are global cloud-side config
    that can change independently of this home's own registration -- a value cached
    only at register could go stale indefinitely."""
    cl = data.setdefault('cloudlink', {})
    base_url = cl.get('cloudserver_url', '').rstrip('/')
    token = cl.get('auth_token')
    if not base_url or not token:
        return
    changed = False
    for scheme in ('http', 'https'):
        try:
            resp = requests.get(
                f'{base_url}/api/config/inbound-ports/{scheme}/',
                headers={'Authorization': f'Token {token}'},
                timeout=5,
            )
            resp.raise_for_status()
            body = resp.json()
        except (requests.RequestException, ValueError) as e:
            print(f'Warning: could not refresh {scheme} port range ({e}); keeping cached value.', file=sys.stderr)
            continue
        ranges = body.get('ranges') or []
        new_val = {}
        # Older clouds don't return default_port; Django then falls back to 80/443.
        if body.get('default_port') is not None:
            new_val['default'] = body['default_port']
        if ranges:
            new_val.update(base=ranges[0]['port_base'], count=ranges[0]['port_count'])
        new_val = new_val or None
        key = f'{scheme}_ports'
        if cl.get(key) != new_val:
            changed = True
            if new_val is None:
                cl.pop(key, None)
            else:
                cl[key] = new_val
    if changed:
        with open(config_path, 'w') as f:
            yaml.dump(data, f, default_flow_style=False, sort_keys=False)


def cmd_start(args):
    config_path = _profile_config_path(args.profile)
    data = _load_yaml(config_path)

    port = args.port
    if port is None:
        port = data.get('home_console_port')
        if port is None:
            port = _pick_free_port(_HOME_DIR / 'providers')
            data['home_console_port'] = port
            with open(config_path, 'w') as f:
                yaml.dump(data, f, default_flow_style=False, sort_keys=False)
            print(f'Assigned port {port} to this profile (saved to config.yaml)')

    print('Refreshing inbound port ranges from cloud...')
    _refresh_inbound_port_ranges(data, config_path)

    print(f'Starting Home Console for "{args.profile}" on port {port}...')
    print(f'Home Console: {_console_url(port)}')
    env = dict(os.environ, HOME_CONFIG=str(config_path))
    # Reconnecting happens inside the Home Console (domains.supervisor), not
    # here, so the process that owns the tunnels is the one watching them --
    # and keeps reconnecting them whenever they drop, e.g. the internet going down.
    if args.no_reconnect:
        print('Not reconnecting tunnels (--no-reconnect): they stay as they are and are not supervised.')
    else:
        print('Tunnels will be reconnected, and kept up, by the Home Console.')
        env['CAH_TUNNEL_SUPERVISOR'] = '1'
        env['CAH_START_ID'] = uuid.uuid4().hex
    os.chdir(_MANAGE_PY.parent)
    os.execvpe(sys.executable, [sys.executable, str(_MANAGE_PY), 'runserver', f'0.0.0.0:{port}'], env)


def cmd_list(args):
    providers_dir = _HOME_DIR / 'providers'
    profile_dirs = sorted(p for p in providers_dir.iterdir() if p.is_dir()) if providers_dir.exists() else []

    rows = []
    for profile_dir in profile_dirs:
        config_path = profile_dir / 'config.yaml'
        if not config_path.exists():
            continue
        data = _load_yaml(config_path)
        cl = data.get('cloudlink', {})
        port = data.get('home_console_port')
        running = 'yes' if port and _is_port_open(port) else 'no'
        rows.append((profile_dir.name, cl.get('cloudserver_url', '-'), cl.get('home_slug', '-'),
                     _console_url(port) if port else '-', running))

    if not rows:
        print('No profiles registered yet. Run: python cah.py register --token <token>')
        return

    header = ('NAME', 'CLOUD', 'SLUG', 'CONSOLE', 'RUNNING')
    widths = [max(len(str(r[i])) for r in (header, *rows)) for i in range(len(header))]

    def fmt(row):
        return '  '.join(str(v).ljust(w) for v, w in zip(row, widths))

    print(fmt(header))
    for row in rows:
        print(fmt(row))


def cmd_status(args):
    config_path = _profile_config_path(args.profile)
    data = _load_yaml(config_path)
    cl = data.get('cloudlink', {})
    port = data.get('home_console_port')
    if port:
        console = f'{_console_url(port)} ({"running" if _is_port_open(port) else "not running"})'
    else:
        console = f'not started yet (python cah.py start {args.profile})'

    print(f'Profile:      {args.profile}')
    print(f'Cloud server: {cl.get("cloudserver_url", "-")} (home slug: {cl.get("home_slug", "-")})')
    print(f'Home Console: {console}')
    print(flush=True)
    result = _run_manage(config_path, 'list_tunnels', capture=False, extra_env={'CAH_QUIET_BANNER': '1'})
    sys.exit(result.returncode)


def cmd_remove(args):
    config_path = _profile_config_path(args.profile)
    profile_dir = config_path.parent
    data = _load_yaml(config_path)
    cloudserver_url = data.get('cloudlink', {}).get('cloudserver_url', '(unknown cloud server)')

    if not args.yes:
        print(f'This will disconnect all tunnels, release the home slot on {cloudserver_url},')
        print(f'revoke this profile\'s API token, and permanently delete {profile_dir}')
        print('(database, certificates, SSH key).')
        if args.force:
            print('--force: local files will be deleted even if the cloud server is unreachable '
                  'or rejects the deregistration.')
        if input('Continue? [y/N]: ').strip().lower() != 'y':
            print('Aborted.')
            return

    deregister_args = ['deregister', '--force'] if args.force else ['deregister']
    result = _run_manage(config_path, *deregister_args)
    sys.stdout.write(result.stdout)
    if result.returncode != 0:
        sys.stderr.write(result.stderr)
        if not args.force:
            print(f'\nDeregistration failed -- {profile_dir} was NOT deleted. '
                  f'Fix the issue above and re-run to retry, or pass --force to remove it '
                  f'locally regardless.', file=sys.stderr)
            sys.exit(1)
        print(f'\nWarning: deregistration reported errors, but --force was given -- '
              f'deleting {profile_dir} anyway. The cloud server may still hold stale records '
              f'for this home.', file=sys.stderr)

    shutil.rmtree(profile_dir)
    print(f'Removed profile "{args.profile}".')


def cmd_reset_host_key(args):
    config_path = _profile_config_path(args.profile)
    manage_args = ['reset_host_key', '--yes'] if args.yes else ['reset_host_key']
    result = _run_manage(config_path, *manage_args, capture=False)
    sys.exit(result.returncode)


def main():
    parser = argparse.ArgumentParser(description='Manage CloudAtHome home-side profiles',
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    subparsers = parser.add_subparsers(dest='command', required=True)

    p_register = subparsers.add_parser('register', help='Register this home with a cloud server')
    p_register.add_argument('profile', type=profile_name, nargs='?', default=None,
                             help='Profile name: a local label for this cloud connection, used as '
                                  'the directory name under providers/ (default: derived from the '
                                  'cloud server hostname)')
    p_register.add_argument('--cloudserver-url', type=cloudserver_url, default=None,
                             help='Base URL of the cloud server (default: home.yaml\'s '
                                  f'default_cloudserver_url, or {DEFAULT_CLOUDSERVER_URL})')
    p_register.add_argument('--token', type=api_token, required=True, help='API token, from the cloud server dashboard')
    p_register.add_argument('--public-key', type=readable_file, default=None,
                             help='Path to an existing SSH public key (default: generate a new '
                                  'dedicated keypair for this profile)')
    p_register.add_argument('--private-key', type=readable_file, default=None,
                             help='Path to an existing SSH private key (must be given together with --public-key)')
    p_register.add_argument('-o', '--output', type=Path, default=None,
                             help='Output path for config.yaml (default: providers/<profile>/config.yaml)')
    p_register.set_defaults(func=cmd_register)

    p_start = subparsers.add_parser('start', help='Start the Home Console for a profile')
    p_start.add_argument('profile', type=profile_name, help='Profile name (see: python cah.py list)')
    p_start.add_argument('--port', type=tcp_port, default=None,
                          help='Port to serve on (default: auto-assigned and remembered per profile)')
    p_start.add_argument('--no-reconnect', action='store_true',
                          help='Neither reconnect tunnels on startup nor automatically reconnect them when they drop')
    p_start.set_defaults(func=cmd_start)

    p_list = subparsers.add_parser('list', help='List registered profiles')
    p_list.set_defaults(func=cmd_list)

    p_status = subparsers.add_parser('status', help="Show a profile's Home Console URL and its tunnels")
    p_status.add_argument('profile', type=profile_name, help='Profile name (see: python cah.py list)')
    p_status.set_defaults(func=cmd_status)

    p_remove = subparsers.add_parser('remove', help='Deregister a profile from its cloud server and delete it locally')
    p_remove.add_argument('profile', type=profile_name, help='Profile name (see: python cah.py list)')
    p_remove.add_argument('-y', '--yes', action='store_true', help='Skip the confirmation prompt')
    p_remove.add_argument('-f', '--force', action='store_true',
                           help='Delete the profile locally even if the cloud server is unreachable '
                                'or refuses to release the home slot / revoke the token')
    p_remove.set_defaults(func=cmd_remove)

    p_reset_host_key = subparsers.add_parser(
        'reset-host-key',
        help="Forget the cloud server's trusted SSH host key (after the cloud was rebuilt/redeployed)")
    p_reset_host_key.add_argument('profile', type=profile_name, help='Profile name (see: python cah.py list)')
    p_reset_host_key.add_argument('-y', '--yes', action='store_true', help='Skip the confirmation prompt')
    p_reset_host_key.set_defaults(func=cmd_reset_host_key)

    # Show every subcommand's flags in the top-level -h, built from the
    # subparsers themselves so it can't drift from the real options.
    # Swapping format_usage()'s 7-char "usage: " for a 2-space indent, so
    # wrapped continuation lines shift left by the same 5 to stay aligned.
    usages = []
    for sub in (p_register, p_start, p_list, p_status, p_remove, p_reset_host_key):
        first, *rest = sub.format_usage().rstrip().splitlines()
        usages.append('\n'.join(['  ' + first.removeprefix('usage: ')] + [line[5:] for line in rest]))
    parser.epilog = 'commands:\n' + '\n'.join(usages) + '\n\nRun "cah.py <command> -h" for details on a command\'s options.'

    args = parser.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
