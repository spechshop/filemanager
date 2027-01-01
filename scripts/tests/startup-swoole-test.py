#!/usr/bin/env python3
"""Local real-runtime regression: actual supervisor, middleware and bridges.

Runs in disposable copies with empty .env, synthetic tokens, loopback listeners
and Codex/GPT disabled. Never starts installers or contacts external services.
"""
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import ssl
import subprocess
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import urllib.parse

ROOT = Path(__file__).resolve().parents[2]
PHP = os.environ.get('SECURITY_PHP_BINARY', 'php')


def until(predicate, timeout=12):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError('Timed out waiting for local process lifecycle')


def processes():
    result = {}
    for entry in Path('/proc').glob('[0-9]*/stat'):
        try:
            fields = entry.read_text().rsplit(')', 1)[1].split()
            result[int(entry.parent.name)] = (int(fields[1]), fields[0])
        except (OSError, ValueError):
            pass
    return result


def descendants(pid):
    table = processes()
    found = {pid}
    while True:
        added = {p for p, (parent, _) in table.items() if parent in found} - found
        if not added:
            return found - {pid}
        found |= added


def process_arguments(entry):
    args = entry.read_bytes().rstrip(b'\0').split(b'\0')
    if len(args) == 1:
        role = (entry.parent / 'comm').read_text().rstrip()
        if role in ('server.php', 'middleware.php', 'pty.php', 'lsp.js', 'pty.js'):
            for fd in (entry.parent / 'fd').glob('*'):
                try:
                    target = os.readlink(fd)
                except OSError:
                    continue
                if Path(target).name == role:
                    return [args[0], os.fsencode(target)]
        return args[0].split(b' ', 1)
    return args


def free_port():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        return listener.getsockname()[1]


class StartupTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='fm-startup-')
        self.root = Path(self.temp.name) / 'application'
        self.root.mkdir()
        self.child = None
        self.owned = set()
        self.log = (self.root / 'startup.log').open('w+')
        # Real deployment dependency is read-only; the loader sees the empty
        # fixture .env through cwd. Never copy live credentials into the test.
        for name in ['libspech', 'vendor', 'node_modules', 'js', 'css', 'img']:
            if (ROOT / name).exists():
                (self.root / name).symlink_to(ROOT / name, target_is_directory=True)
        shutil.copytree(ROOT / 'plugins', self.root / 'plugins')
        for name in ['server.php', 'middleware.php', 'pty.js', 'pty.php', 'lsp.js']:
            shutil.copy2(ROOT / name, self.root / name)
        (self.root / 'scripts/security').mkdir(parents=True)
        shutil.copy2(ROOT / 'scripts/runtime-exec.sh', self.root / 'scripts/runtime-exec.sh')
        for helper in ('terminal-profile.sh', 'terminal-command.sh', 'process-entry.cjs'):
            shutil.copy2(ROOT / 'scripts' / helper, self.root / 'scripts' / helper)
        shutil.copy2(ROOT / 'scripts/security/bridge-auth.cjs', self.root / 'scripts/security/bridge-auth.cjs')
        shutil.copy2(ROOT / 'scripts/security/fs-broker.py', self.root / 'scripts/security/fs-broker.py')
        (self.root / '.env').write_text('')
        (self.root / 'files').mkdir()
        (self.root / 'tokens.json').write_text(json.dumps({'fixture': {'expire': 9999999999}}))
        self.config = json.loads((ROOT / 'plugins/configInterface.json').read_text())
        self.http_host = '127.0.0.1'
        self.ports = [free_port() for _ in range(3)]
        self.config.update(host='127.0.0.1', port=self.ports[0], ssl=True)
        self.config['serverSettings'].update(
            ssl_cert_file=str(ROOT / 'fullchain.pem'), ssl_key_file=str(ROOT / 'privkey.pem'),
            worker_num=1, max_wait_time=5)
        self.config['fileManager'].pop('processName', None)
        self.config['fileManager'].update(autoRestart=True, ptyBackend='node',
            services={'pty': True, 'lsp': True, 'gpt': False, 'codex': False})
        self.env = {**os.environ, 'FILEMANAGER_CONFIG_FILE': str(self.root / 'plugins/configInterface.json'),
            'FILEMANAGER_DATA_DIR': str(self.root / '.runtime'),
            'FILEMANAGER_TOKENS_FILE': str(self.root / 'tokens.json'),
            'FILEMANAGER_PTY_PORT': str(self.ports[1]), 'FILEMANAGER_LSP_PORT': str(self.ports[2]),
            'FILEMANAGER_BRIDGE_SECRET': 'synthetic-startup-secret-' * 3,
            'FILEMANAGER_ORIGIN': f'https://127.0.0.1:{self.ports[0]}',
            'FILEMANAGER_INITIAL_DIRECTORY': str(self.root / 'files'),
            'FILEMANAGER_ALLOWED_ROOTS': json.dumps([str(self.root / 'files')])}
        context = ssl._create_unverified_context()  # local fixture certificate
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))

    def save_config(self):
        self.config['allowObservable'] = []  # restart is explicit in these tests
        (self.root / 'plugins/configInterface.json').write_text(json.dumps(self.config))

    def start(self, write_config=True, expect_fallback=False):
        if write_config:
            self.save_config()
        self.child = subprocess.Popen([PHP, 'server.php'], cwd=self.root, env=self.env,
            stdout=self.log, stderr=subprocess.STDOUT, start_new_session=True)
        return self.ready(expect_fallback=expect_fallback)

    def ready(self, previous=None, expect_fallback=False):
        address = self.root / '.runtime/server-address'
        def check():
            self.assertIsNone(self.child.poll(), self.output())
            if not address.exists():
                return False
            pid, port = map(int, address.read_text().split()[:2])
            if not expect_fallback:
                self.assertEqual(port, self.ports[0])
            if pid == previous:
                return False
            try:
                with self.http.open(f'https://{self.http_host}:{port}/', timeout=0.5) as response:
                    return pid if response.status == 200 and b'<html' in response.read().lower() else False
            except (OSError, urllib.error.URLError):
                return False
        try:
            return until(check)
        except AssertionError as error:
            raise AssertionError(str(error) + '\n' + self.output()) from error

    def output(self):
        return (self.root / 'startup.log').read_text()

    def service_pid(self, script):
        for pid in descendants(self.child.pid):
            try:
                args = process_arguments(Path(f'/proc/{pid}/cmdline'))
                if str(self.root / script).encode() in args:
                    return pid
            except OSError:
                pass
        return None

    def assert_reaped(self, pids):
        until(lambda: not (set(processes()) & pids))

    def detached_terminal(self):
        # Create a real authenticated shell, then disconnect the client. The
        # session must persist until server shutdown and be reaped with it.
        script = """
const WebSocket = require('ws');
const ws = new WebSocket('ws://127.0.0.1:' + process.argv[1] + '/fixture-shell', {
  headers: {'X-FileManager-Bridge': process.env.FILEMANAGER_BRIDGE_SECRET}
});
ws.on('error', () => process.exit(1));
ws.on('open', () => {
  ws.send("printf '%s' $$ > shutdown-shell.pid\\n");
  setTimeout(() => ws.close(), 500);
});
ws.on('close', () => process.exit(0));
"""
        subprocess.run(['node', '-e', script, str(self.ports[1])], cwd=self.root,
            env=self.env, check=True, timeout=5, capture_output=True)
        marker = self.root / 'files/shutdown-shell.pid'
        until(lambda: marker.exists() and marker.read_text().strip())
        shell = int(marker.read_text())
        self.assertIn(shell, descendants(self.child.pid))
        self.owned.add(shell)
        return shell

    def stop(self, sig=signal.SIGTERM):
        self.owned |= descendants(self.child.pid)
        self.child.send_signal(sig)
        self.assertEqual(self.child.wait(timeout=12), 0, self.output())
        self.assert_reaped(self.owned)
        self.assertNotIn('Fatal error', self.output())
        self.assertNotIn('API must be called', self.output())
        self.assertNotIn('WARNING', self.output())

    def test_occupied_port_is_saved_and_reused_after_restart(self):
        self.config['fileManager']['services'] = dict.fromkeys(['pty', 'lsp', 'gpt', 'codex'], False)
        config_file = Path(self.env['FILEMANAGER_CONFIG_FILE'])
        address = self.root / '.runtime/server-address'
        with socket.socket() as blocker:
            blocker.bind(('127.0.0.1', self.ports[0]))
            blocker.listen()
            self.start(expect_fallback=True)
            selected = int(address.read_text().split()[1])
            self.assertNotIn(selected, (0, self.ports[0]))
            self.assertEqual(json.loads(config_file.read_text()), {**self.config, 'port': selected})
            self.stop()
        # The original port is now free. A fresh supervisor must read the saved port.
        self.ports[0] = selected
        self.start(write_config=False)
        self.assertEqual(int(address.read_text().split()[1]), selected)
        self.assertEqual(json.loads(config_file.read_text()), {**self.config, 'port': selected})
        self.stop()

    def test_occupied_pty_port_is_replaced_and_reused(self):
        config_file = Path(self.env['FILEMANAGER_CONFIG_FILE'])
        self.config['fileManager']['services'] = {'pty': True, 'lsp': False, 'gpt': False, 'codex': False}
        # Manual configured port (blocked) must win over the free environment candidate.
        self.config['fileManager']['ptyPort'] = self.ports[1]
        self.env['FILEMANAGER_PTY_PORT'] = str(free_port())
        blocker = socket.socket()
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(('127.0.0.1', self.ports[1]))
        blocker.listen()
        def listening(port):
            try:
                socket.create_connection(('127.0.0.1', port), timeout=1).close()
                return True
            except OSError:
                return False
        try:
            self.start()
            until(lambda: self.service_pid('pty.js'))
            saved = json.loads(config_file.read_text())['fileManager']['ptyPort']
            self.assertNotIn(saved, (0, self.ports[1]))
            self.assertEqual(int((self.root / '.runtime/pty-port').read_text().strip()), saved)
            until(lambda: listening(saved))
            request = urllib.request.Request(
                f'https://127.0.0.1:{self.ports[0]}/fileManagerSettings?tokenBrowser=fixture',
                headers={'Authorization': 'Bearer fixture'})
            with self.http.open(request) as response:
                self.assertEqual(json.load(response)['settings']['ptyPort'], saved)
            request = urllib.request.Request(
                f'https://127.0.0.1:{self.ports[0]}/fileManagerServices?tokenBrowser=fixture',
                headers={'Authorization': 'Bearer fixture'})
            with self.http.open(request) as response:
                pty = next(s for s in json.load(response)['services'] if s['id'] == 'pty')
            self.assertEqual(pty['port'], saved)
            self.assertTrue(pty['running'])
            self.stop()
            # The blocked original port is still the environment override; the
            # persisted fallback port must win and be reused.
            self.start(write_config=False)
            until(lambda: self.service_pid('pty.js'))
            until(lambda: listening(saved))
            self.assertEqual(json.loads(config_file.read_text())['fileManager']['ptyPort'], saved)
            self.assertEqual(int((self.root / '.runtime/pty-port').read_text().strip()), saved)
            self.stop()
        finally:
            blocker.close()

    def test_pty_port_fallback_works_when_config_persist_fails(self):
        config_file = Path(self.env['FILEMANAGER_CONFIG_FILE'])
        self.config['fileManager']['services'] = {'pty': True, 'lsp': False, 'gpt': False, 'codex': False}
        self.config['fileManager']['ptyPort'] = self.ports[1]
        lock_directory = Path(str(config_file) + '.lock')
        if lock_directory.is_dir():
            shutil.rmtree(lock_directory)
        else:
            lock_directory.unlink(missing_ok=True)
        lock_directory.mkdir()
        blocker = socket.socket()
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(('127.0.0.1', self.ports[1]))
        blocker.listen()
        def listening(port):
            try:
                socket.create_connection(('127.0.0.1', port), timeout=1).close()
                return True
            except OSError:
                return False
        try:
            self.start()
            until(lambda: self.service_pid('pty.js'))
            self.assertEqual(json.loads(config_file.read_text())['fileManager']['ptyPort'], self.ports[1])
            active = int((self.root / '.runtime/pty-port').read_text().strip())
            self.assertNotIn(active, (0, self.ports[1]))
            until(lambda: listening(active))
            request = urllib.request.Request(
                f'https://127.0.0.1:{self.ports[0]}/fileManagerServices?tokenBrowser=fixture',
                headers={'Authorization': 'Bearer fixture'})
            with self.http.open(request) as response:
                pty = next(s for s in json.load(response)['services'] if s['id'] == 'pty')
            self.assertEqual(pty['port'], active)
            self.assertTrue(pty['running'])
            self.assertIn('Falha ao persistir a porta', self.output())
            self.stop()
        finally:
            blocker.close()

    def test_pty_port_setting_validated_and_saved(self):
        self.config['fileManager']['services'] = dict.fromkeys(['pty', 'lsp', 'gpt', 'codex'], False)
        self.start()
        url = f'https://127.0.0.1:{self.ports[0]}/fileManagerSettings'
        config_file = Path(self.env['FILEMANAGER_CONFIG_FILE'])

        def save(value):
            request = urllib.request.Request(url,
                data=urllib.parse.urlencode({'autoRestart': 'true', 'ptyBackend': 'node', 'ptyPort': value}).encode(),
                headers={'Authorization': 'Bearer fixture', 'Origin': self.env['FILEMANAGER_ORIGIN']})
            with self.http.open(request) as response:
                return json.load(response)['settings']['ptyPort']

        for invalid in ('not-a-port', '0', '65536'):
            with self.assertRaises(urllib.error.HTTPError) as error:
                save(invalid)
            self.assertEqual(error.exception.code, 422)
        self.assertEqual(save(str(self.ports[1])), self.ports[1])
        self.assertEqual(json.loads(config_file.read_text())['fileManager']['ptyPort'], self.ports[1])
        self.assertEqual(save(''), self.ports[1])
        self.assertNotIn('ptyPort', json.loads(config_file.read_text())['fileManager'])
        self.stop()

    def test_kernel54_lists_after_authentication(self):
        self.config['fileManager']['services'] = dict.fromkeys(['pty', 'lsp', 'gpt', 'codex'], False)
        wrapper = self.root / 'python-kernel54'
        wrapper.write_text("""#!/usr/bin/python3
import ctypes, os, sys
class Filter(ctypes.Structure):
    _fields_=[('code',ctypes.c_ushort),('jt',ctypes.c_ubyte),('jf',ctypes.c_ubyte),('k',ctypes.c_uint)]
class Program(ctypes.Structure):
    _fields_=[('len',ctypes.c_ushort),('filter',ctypes.POINTER(Filter))]
filters=(Filter*4)(Filter(0x20,0,0,0), Filter(0x15,0,1,437), Filter(0x06,0,0,0x50000|38), Filter(0x06,0,0,0x7fff0000))
program=Program(4,filters)
libc=ctypes.CDLL(None,use_errno=True)
assert libc.prctl(38,1,0,0,0)==0
assert libc.prctl(22,2,ctypes.byref(program),0,0)==0
os.execv('/usr/bin/python3',['python3']+sys.argv[1:])
""")
        wrapper.chmod(0o700)
        self.env['FILEMANAGER_PYTHON'] = str(wrapper)
        (self.root / 'tokens.json').write_text(json.dumps({'fixture': {
            'expire': 9999999999, 'allowedRoots': [str(self.root / 'files')], 'terminal': True}}))
        (self.root / 'files/proof.txt').write_text('kernel54')
        self.start()
        for endpoint in ('/checkToken', '/treeDetails?dir=/', '/syncPath'):
            request = urllib.request.Request(f'https://127.0.0.1:{self.ports[0]}' + endpoint,
                data=b'{}' if endpoint == '/checkToken' else None,
                headers={'Authorization':'Bearer fixture', 'Content-Type':'application/json'})
            with self.http.open(request, timeout=5) as response:
                self.assertEqual(response.status, 200)
                data=json.loads(response.read())
                if endpoint == '/checkToken': self.assertTrue(data['success'])
                else: self.assertIn('proof.txt', json.dumps(data))
        self.stop()

    def test_missing_ws_does_not_create_respawn_loop(self):
        modules = self.root / 'node_modules'
        if modules.is_symlink(): modules.unlink()
        (modules / 'intelephense').mkdir(parents=True)
        shutil.copy2(ROOT / 'codex-agent.js', self.root / 'codex-agent.js')
        self.config['fileManager']['services'] = {'pty': False, 'lsp': True, 'gpt': False, 'codex': True}
        self.start()
        time.sleep(1)
        self.assertIsNone(self.service_pid('lsp.js'))
        self.assertIsNone(self.service_pid('codex-agent.js'))
        self.assertIn('Dependências Node indisponíveis (ws)', self.output())
        self.assertNotIn('abnormal exit', self.output())
        self.stop()

    def test_trash_http_under_search_only_ancestor(self):
        if os.geteuid() == 0:
            self.skipTest('permission regression requires an unprivileged user')
        self.config['fileManager']['services'] = dict.fromkeys(['pty', 'lsp', 'gpt', 'codex'], False)
        (self.root / 'tokens.json').write_text(json.dumps({'fixture': {
            'expire': 9999999999, 'allowedRoots': [str(self.root / 'files')]}}))
        item = self.root / 'files/recover.txt'
        item.write_text('recoverable content')
        parent = Path(self.temp.name)
        parent.chmod(0o111)

        def trash(action, **data):
            request = urllib.request.Request(f'https://127.0.0.1:{self.ports[0]}/trash',
                data=json.dumps({'action': action, **data}).encode(),
                headers={'Authorization': 'Bearer fixture', 'Content-Type': 'application/json'})
            with self.http.open(request, timeout=5) as response:
                self.assertEqual(response.status, 200)
                result = json.loads(response.read())
                self.assertTrue(result['success'], result)
                return result
        try:
            self.start()
            self.assertEqual(trash('list')['entries'], [])
            self.assertEqual((self.root / '.runtime/trash').stat().st_mode & 0o777, 0o700)
            trash('move', files=[str(item)])
            self.assertFalse(item.exists())
            identifier = trash('list')['entries'][0]['id']
            trash('restore', ids=[identifier])
            self.assertEqual(item.read_text(), 'recoverable content')
            trash('move', files=[str(item)])
            identifier = trash('list')['entries'][0]['id']
            trash('purge', ids=[identifier])
            self.assertEqual(trash('list')['entries'], [])
            item.write_text('empty the trash')
            trash('move', files=[str(item)])
            trash('empty')
            self.assertEqual(trash('list')['entries'], [])
            outside = self.root / 'outside-sentinel'
            outside.write_text('keep')
            with self.assertRaises(urllib.error.HTTPError) as denied:
                trash('move', files=[str(outside)])
            self.assertEqual(denied.exception.code, 403)
            self.assertEqual(outside.read_text(), 'keep')
            self.stop()
        finally:
            parent.chmod(0o700)

    def test_process_name_saved_by_panel_and_visible_after_restart(self):
        middleware = self.start()
        url = f'https://127.0.0.1:{self.ports[0]}/fileManagerSettings'
        name = 'FILEMANAGER-PCG/8.5'

        def save(**fields):
            request = urllib.request.Request(url,
                data=urllib.parse.urlencode(dict(autoRestart='true', ptyBackend='node', **fields)).encode(),
                headers={'Authorization': 'Bearer fixture', 'Origin': self.env['FILEMANAGER_ORIGIN']})
            with self.http.open(request) as response:
                return json.load(response)['settings']['processName']

        with self.assertRaises(urllib.error.HTTPError) as invalid:
            save(processName='invalid name')
        self.assertEqual(invalid.exception.code, 422)
        self.assertEqual(save(processName=name), name)
        self.assertEqual(save(), name)  # older clients omit the field
        os.kill(middleware, signal.SIGTERM)
        self.ready(previous=middleware)
        def commands():
            pids = sorted({self.child.pid} | descendants(self.child.pid))
            return subprocess.check_output(['ps', '-ww', '-o', 'args=', '-p', ','.join(map(str, pids))], text=True).splitlines()
        until(lambda: self.service_pid('pty.js') and self.service_pid('lsp.js'))
        shell = self.detached_terminal()
        until(lambda: Path(f'/proc/{shell}/cmdline').read_bytes().rstrip(b'\0') == name.encode())
        rows = commands()
        self.assertEqual(set(rows), {name}, rows)
        self.assertEqual(save(processName=''), '')
        self.stop()

    def test_restart_respawn_and_sigterm(self):
        middleware = self.start()
        lsp = until(lambda: self.service_pid('lsp.js'))
        until(lambda: self.service_pid('pty.js'))
        # Both bridges belong directly to the Swoole manager, not init/screen.
        manager = processes()[lsp][0]
        self.assertEqual(processes()[manager][0], middleware)
        self.assertEqual(manager, processes()[self.service_pid('pty.js')][0])
        os.kill(lsp, signal.SIGTERM)
        until(lambda: (pid := self.service_pid('lsp.js')) and pid != lsp)
        self.assert_reaped({lsp})
        old = descendants(self.child.pid)
        self.owned |= old
        os.kill(middleware, signal.SIGTERM)
        new = self.ready(previous=middleware)
        self.assertNotEqual(new, middleware)
        self.assert_reaped(old)
        self.assertEqual(self.output().count('Starting server...'), 2)
        until(lambda: self.service_pid('pty.js'))
        self.detached_terminal()
        self.stop()

    def test_panel_can_stop_start_and_restart_managed_services(self):
        # Point the real panel controller at the disposable instance's ports.
        controller = self.root / 'plugins/Request/apps/fileManagerServices.php'
        source = controller.read_text()
        for original, replacement in [(6060, self.ports[1]), (3057, self.ports[2]),
                                      (3090, free_port()), (3091, free_port())]:
            source = source.replace(f"'port' => {original},", f"'port' => {replacement},")
        controller.write_text(source)
        self.config['fileManager']['processName'] = 'FILEMANAGER-PCG/8.5'
        self.config['fileManager']['ptyBackend'] = 'php'
        self.start()

        def action(service, operation):
            request = urllib.request.Request(
                f'https://127.0.0.1:{self.ports[0]}/fileManagerServices',
                data=urllib.parse.urlencode({'service': service, 'action': operation}).encode(),
                headers={'Authorization': 'Bearer fixture', 'Origin': self.env['FILEMANAGER_ORIGIN']})
            try:
                with self.http.open(request, timeout=15) as response:
                    result = json.loads(response.read())
                    self.assertTrue(result['success'], result)
                    return next(s for s in result['services'] if s['id'] == service)
            except Exception as error:
                raise AssertionError(f'{service} {operation}: {error}\n{self.output()}') from error

        for service, script, port in [('lsp', 'lsp.js', self.ports[2]),
                                      ('pty', 'pty.php', self.ports[1])]:
            original = until(lambda: self.service_pid(script))
            state = action(service, 'stop')
            self.assertFalse(state['enabled'])
            self.assertFalse(state['running'])
            self.assert_reaped({original})
            time.sleep(1)
            with self.assertRaises(OSError):
                socket.create_connection(('127.0.0.1', port), timeout=0.3)
            for operation in ['start', 'restart']:
                state = action(service, operation)
                self.assertTrue(state['enabled'])
                self.assertTrue(state['running'])
            state = action(service, 'stop')
            self.assertFalse(state['running'])
        # Starting the PTY through the panel on an occupied port must select and persist another.
        blocker = socket.socket()
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(('127.0.0.1', self.ports[1]))
        blocker.listen()
        try:
            state = action('pty', 'start')
            self.assertTrue(state['running'])
            self.assertNotEqual(state['port'], self.ports[1])
            self.assertEqual(state['port'], json.loads((self.root / 'plugins/configInterface.json').read_text())['fileManager']['ptyPort'])
            socket.create_connection(('127.0.0.1', state['port']), timeout=1).close()
            action('pty', 'stop')
        finally:
            blocker.close()
        self.stop()

    def test_php_backend_and_sigint(self):
        name = 'FILEMANAGER-PCG/8.5'
        self.config['fileManager'].update(ptyBackend='php', processName=name)
        self.start()
        until(lambda: self.service_pid('pty.php'))
        shell = self.detached_terminal()
        until(lambda: Path(f'/proc/{shell}/cmdline').read_bytes().rstrip(b'\0') == name.encode())
        self.stop(signal.SIGINT)

    def test_autorestart_disabled(self):
        self.config['fileManager']['autoRestart'] = False
        middleware = self.start()
        self.owned |= descendants(self.child.pid)
        os.kill(middleware, signal.SIGTERM)
        self.assertEqual(self.child.wait(timeout=12), 0, self.output())
        self.assert_reaped(self.owned)
        self.assertIn('Autorestart disabled', self.output())
        self.assertEqual(self.output().count('Starting server...'), 1)

    def test_dual_stack_http_and_tls(self):
        self.config['host'] = '0.0.0.0'
        self.config['fileManager']['services'] = dict.fromkeys(['pty', 'lsp', 'gpt', 'codex'], False)
        self.start()
        for host in ['127.0.0.1', '[::1]']:
            url = f'https://{host}:{self.ports[0]}'
            self.assertIn(url, self.output())
            request = urllib.request.Request(url + '/', headers={'Accept-Encoding': 'gzip'})
            with self.http.open(request, timeout=2) as response:
                self.assertEqual(response.status, 200)
                self.assertIsNone(response.headers.get('Content-Encoding'))
                self.assertIn(b'<html', response.read().lower())

        for version in [ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3]:
            context = ssl._create_unverified_context()
            context.minimum_version = context.maximum_version = version
            context.set_alpn_protocols(['h2'])
            with socket.create_connection(('::1', self.ports[0]), timeout=2) as connection:
                with context.wrap_socket(connection, server_hostname='localhost') as tls:
                    self.assertEqual(tls.version(), version.name.replace('_', '.'))
                    self.assertEqual(tls.selected_alpn_protocol(), 'h2')

        script = """
const WebSocket = require('ws');
const ws = new WebSocket('wss://[::1]:' + process.argv[1] + '/fixture-ipv6', {
  origin: process.env.FILEMANAGER_ORIGIN, rejectUnauthorized: false
});
ws.on('error', () => process.exit(1));
ws.on('open', () => ws.ping());
ws.on('pong', () => ws.close(1000));
ws.on('close', code => process.exit(code === 1000 ? 0 : 1));
"""
        subprocess.run(['node', '-e', script, str(self.ports[0])], cwd=self.root,
            env=self.env, check=True, timeout=5, capture_output=True)
        self.stop()

    def test_explicit_ipv6_bind(self):
        self.config['host'] = '::1'
        self.http_host = '[::1]'
        self.config['fileManager']['services'] = dict.fromkeys(['pty', 'lsp', 'gpt', 'codex'], False)
        self.start()
        self.assertIn(f'https://[::1]:{self.ports[0]}', self.output())
        self.assertNotIn(f'https://127.0.0.1:{self.ports[0]}', self.output())
        with self.assertRaises(OSError):
            socket.create_connection(('127.0.0.1', self.ports[0]), timeout=0.3)
        self.assertEqual((self.root / '.runtime/server-address').read_text().split()[3], '::1')
        self.stop()

    def test_explicit_restart_and_stop_during_backoff(self):
        self.config['fileManager']['autoRestart'] = False
        middleware = self.start()
        self.owned |= descendants(self.child.pid)
        marker = self.root / '.runtime/restart-request.json'
        marker.write_text(json.dumps({'requestedAt': int(time.time()), 'middlewarePid': middleware}))
        os.kill(middleware, signal.SIGTERM)
        middleware = self.ready(previous=middleware)
        self.assertIn('Explicit restart requested', self.output())
        self.config['fileManager']['autoRestart'] = True
        self.save_config()
        self.owned |= descendants(self.child.pid)
        os.kill(middleware, signal.SIGTERM)
        until(lambda: middleware not in processes())
        self.stop()
        self.assertEqual(self.output().count('Starting server...'), 2)

    def tearDown(self):
        # Bridges launched by the panel can outlive their spawning HTTP worker.
        scripts = {str(self.root / name).encode() for name in ['lsp.js', 'pty.js', 'pty.php']}
        for entry in Path('/proc').glob('[0-9]*/cmdline'):
            try:
                if scripts.intersection(process_arguments(entry)):
                    self.owned.add(int(entry.parent.name))
            except OSError:
                pass
        if self.child and self.child.poll() is None:
            self.owned |= descendants(self.child.pid)
            self.child.terminate()
            try:
                self.child.wait(timeout=12)
            except subprocess.TimeoutExpired:
                os.killpg(self.child.pid, signal.SIGKILL)
                self.child.wait(timeout=5)
        for pid in self.owned & set(processes()):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.log.close()
        self.temp.cleanup()


if __name__ == '__main__':
    subprocess.run([PHP, '-r', 'exit(extension_loaded("swoole") ? 0 : 1);'], check=True)
    unittest.main(verbosity=2)
