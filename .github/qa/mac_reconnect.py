import asyncio
import hashlib
import ipaddress
import json
import os
import secrets
from pathlib import Path
import re
import signal
import sqlite3
import statistics
import subprocess
import sys
import time

from mac_qa_summary import OPEN_PHASES, OPEN_TIMES, PAIR_PHASES

TASK = Path(sys.argv[1]).resolve()
APP = TASK / 'installed' / 'AnJ Cloud.app'
EXE = APP / 'Contents/MacOS/AnJ Cloud'
PROFILE = TASK / 'profile'
PARENT = TASK / 'parent'
ROOT = PARENT / 'anj-cloud'
DATABASE = PROFILE / 'manifest.sqlite'
SECURITY = '/usr/bin/security'
KEYCHAIN = Path.home() / 'Library/Keychains/login.keychain-db'
SERVICE = 'cloud.anj.anj-cloud'
RESULT = TASK / 'guest-results.json'
SELECTED_PATH = 'Open This Cloud File.txt'
RESIDENT_PATH = 'Resident/verified.txt'


def settings(values):
    with sqlite3.connect(DATABASE) as db:
        db.execute('CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        db.executemany('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)', values.items())


def event_time(event):
    return round(event['elapsedMicros'] / 1000, 3)


def observed(event, name, **details):
    return event['event'] == name and all(event.get(key) == value for key, value in details.items())


def events_since(before):
    output = []
    for path in (PROFILE / 'sync-timing').glob('*.jsonl'):
        if path not in before:
            for line in path.read_text().splitlines():
                try:
                    output.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return sorted(output, key=lambda event: event['elapsedMicros'])


def open_timings(before):
    events = events_since(before)
    milestones = [
        ('savedRowsPublished', 'savedRowsPublished', {}),
        ('selectionRequested', 'selection', {}),
        ('listingStarted', 'listingStarted', {}),
        ('selectionStarted', 'selectionStarted', {}),
        ('selectionUsable', 'selectionResult', {'usable': True}),
        ('selectionRefused', 'selectionResult', {'usable': False}),
        ('editorAccepted', 'editorAccepted', {}),
        ('editorRefused', 'editorRefused', {}),
        ('listingCompleted', 'listingResult', {'complete': True}),
        ('auditSettled', 'passCheckpoint', {'completed': True, 'listed': True}),
    ]
    return {key: event['elapsedMicros'] for key, name, details in milestones
            if (event := next((event for event in events if observed(event, name, **details)), None))}


def kill_own_process(process):
    if not process.request_stop():
        return 'stopped before the request'
    try:
        process.wait(22)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(4)
        return 'forced'
    return 'stopped after the request'


def settle_native_helpers():
    # XCUITest launches the app and its test runner through LaunchServices.
    # Only executables below this run's installation or DerivedData belong here.
    prefixes = (str(EXE), str(TASK / 'derived' / 'Build' / 'Products') + '/')
    for stop in (signal.SIGTERM, signal.SIGKILL):
        for _ in range(10):
            output = subprocess.check_output(['/bin/ps', '-A', '-ww', '-o', 'pid=,command='], text=True)
            pids = []
            for row in output.splitlines():
                pid, _, command = row.strip().partition(' ')
                if command.lstrip().startswith(prefixes):
                    pids.append(int(pid))
            if not pids:
                return True
            for pid in pids:
                try:
                    os.kill(pid, stop)
                except ProcessLookupError:
                    pass
            time.sleep(0.1)
    return False


class LaunchedApplication:
    def __init__(self, path):
        arguments = [str(EXE), '--profile-dir', str(PROFILE), '--default-root', str(PARENT)]
        self.pid = None
        self.returncode = None
        destination = path.open('wb')
        destination.close()
        subprocess.run(['/usr/bin/open', '-n', '-F', '--stdout', str(path), '--stderr', str(path),
                        str(APP), '--args', *arguments[1:]], check=True, timeout=8)
        until = time.monotonic() + 8
        while time.monotonic() < until:
            output = subprocess.check_output(['/bin/ps', '-A', '-ww', '-o', 'pid=,command='], text=True)
            target = ' '.join(arguments)
            for row in output.splitlines():
                pid, _, command = row.strip().partition(' ')
                if command.lstrip() == target:
                    self.pid = int(pid)
                    return
            time.sleep(0.03)
        raise RuntimeError('No matching isolated LaunchServices process was found')

    def poll(self):
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            self.returncode = 0
        return self.returncode

    def request_stop(self):
        try:
            os.kill(self.pid, signal.SIGTERM)
        except ProcessLookupError:
            return False
        return True

    def kill(self):
        try:
            os.kill(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def wait(self, timeout):
        deadline = time.monotonic() + timeout
        while self.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if self.poll() is None:
            raise subprocess.TimeoutExpired(str(EXE), timeout)
        return self.returncode


def launch(label, paired):
    preexisting = set((PROFILE / 'sync-timing').glob('*.jsonl'))
    window = None
    result = {}
    with (TASK / f'client-{label}.log').open('wb') as stdout:
        start = time.monotonic()
        process = LaunchedApplication(Path(stdout.name))
        result['pid'] = process.pid
        try:
            keys = ['firstScreen'] + (['rootReply', 'connected', 'settled', 'upToDate'] if paired else [])
            end = start + (27 if paired else 15)
            window_poll = start
            while time.monotonic() < end and process.poll() is None:
                current = events_since(preexisting)
                first = next((e for e in current if observed(e, 'firstScreen')), None)
                if first:
                    result['firstScreen'] = event_time(first)
                if paired:
                    for key, name, details in [
                        ('rootReply', 'rootReply', {'authenticated': True}),
                        ('connected', 'visibleStatus', {'status': 'checkingChanges'}),
                        ('settled', 'passCheckpoint', {'current': True, 'listed': True, 'completed': True}),
                        ('upToDate', 'visibleStatus', {'status': 'upToDate'}),
                    ]:
                        match = next((e for e in current if observed(e, name, **details)), None)
                        if match:
                            result[key] = event_time(match)
                            if key == 'connected':
                                result['connected_state'] = match['status']
                            if key == 'settled':
                                result['checkpoint'] = {field: match.get(field) for field in [
                                    'folderReads', 'shareReads', 'foldersReused', 'listingReason',
                                    'uploads', 'downloads', 'transferErrors', 'dbWriteMicros']}
                now = time.monotonic()
                if window is None and now >= window_poll:
                    seen = subprocess.run([str(TASK / 'window_check'), str(process.pid)],
                                          capture_output=True, text=True, timeout=4)
                    if seen.returncode == 0:
                        first_window = json.loads(seen.stdout.splitlines()[0])
                        window = {'elapsed_ms_at_poll': round((time.monotonic() - start) * 1000, 3),
                                  'width': first_window['bounds']['Width'],
                                  'height': first_window['bounds']['Height']}
                    window_poll = now + 0.1
                if window is not None and all(key in result for key in keys if key != 'connected') and (paired or (ROOT.exists() and any(observed(e, 'passCheckpoint') for e in current))):
                    break
                time.sleep(0.03)
            result['window'] = window
            final_events = events_since(preexisting)
            result['statuses'] = [e['status'] for e in final_events if observed(e, 'visibleStatus')]
            result['local_verification_bytes'] = sum(e.get('bytes', 0) for e in final_events
                                                     if observed(e, 'localVerification'))
            result['missing'] = [key for key in keys if key not in result]
            result['native_events'] = sorted({e['event'] for e in events_since(preexisting)})
            return result
        finally:
            result['process_termination'] = kill_own_process(process)


def fingerprint():
    path = ROOT / RESIDENT_PATH
    with sqlite3.connect(DATABASE) as db:
        rows = {name: json.loads(value) for name, value in db.execute(
            'SELECT path, body FROM entries WHERE path IN (?, ?)', (RESIDENT_PATH, SELECTED_PATH))}
    resident = rows.get(RESIDENT_PATH, {})
    cloud = rows.get(SELECTED_PATH, {})
    resident_sha256 = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
    return {'resident_bytes': path.stat().st_size if path.is_file() else None,
            'resident_sha256': resident_sha256,
            'resident_verified': bool(resident.get('expectedPresent') and resident.get('etag')
                                      and resident_sha256 == resident.get('localHash') == resident.get('baselineHash')),
            'resident_status': resident.get('status'),
            'cloud_present': (ROOT / SELECTED_PATH).exists(),
            'cloud_catalogued': bool(cloud.get('etag')),
            'cloud_status': cloud.get('status')}


def checked(result):
    if result['missing'] or result['window'] is None or result['process_termination'] != 'stopped after the request':
        raise RuntimeError('Native launch did not reach expected screen or sync state')


def summary(samples):
    result = {}
    for key in ['firstScreen', 'rootReply', 'connected', 'settled', 'upToDate']:
        values = [sample[key] for sample in samples if key in sample]
        if values:
            result[key] = {'observations': len(values), 'median': statistics.median(values), 'worst': max(values)}
    return result


# The existing private QA launch/timing driver above and real gateway fixture
# below exercise an installed Release bundle in a fresh hosted login session.
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID

import gateway_harness
from gateway_harness import Harness, leaf_id, pem
from test_portable_names import FakeNextcloud

RESIDENT = b'Synthetic resident file for paired reconnect qualification.\n'
SELECTED = b'Synthetic cloud-only file.\n'


class QualificationCloud(FakeNextcloud):
    def __init__(self):
        super().__init__()
        self.items.clear()
        self.delay_audit = False
        self.audit_replies = set()
        self.audit_replied_after_editor = False
        self.open_log_baseline = set()
        self.selected_read = False
        self.selected_download = False
        self.body = {}
        self.add_file(RESIDENT_PATH, RESIDENT)
        self.add_file(SELECTED_PATH, SELECTED)

    def add_file(self, name, data):
        parent = name.rpartition('/')[0]
        if parent and parent not in self.items:
            self.store(parent, True)
        self.store(name, False)
        self.body[name] = data

    def start_audit(self):
        # Leave the selected file on the initial Home screen. The newly
        # arrived audit folders are absent from the saved GUI catalog.
        for number in range(1, 25):
            self.add_file(f'Audit-{number:02}/item.txt', f'Synthetic cloud object {number:02}\n'.encode())
        self.delay_audit = True

    def response(self, path):
        original = super().response(path)
        key = list(self.items).index(path) + 10 if path else 1
        data = self.body.get(path)
        extra = (f'<d:getcontentlength>{len(data)}</d:getcontentlength>' if data is not None
                 else '<oc:size>1</oc:size>')
        return original.replace('<oc:fileid>7</oc:fileid>',
                                f'<oc:fileid>{key}</oc:fileid><oc:permissions>RGDNVWCK</oc:permissions>{extra}')

    async def handle(self, request):
        if request.path == '/status.php':
            return web.json_response({'installed': True, 'maintenance': False, 'versionstring': '33.0.10'})
        if request.path.startswith('/ocs/'):
            return web.json_response({'ocs': {'meta': {'status': 'ok', 'statuscode': 200}, 'data': []}})
        if '/anj-cloud/' not in request.path:
            if request.path.endswith('/anj-cloud') and request.method == 'PROPFIND':
                return web.Response(status=207, body=self.multistatus([self.response('')]))
            return web.Response(status=404)
        path = self.path(request.raw_path)
        if self.delay_audit and request.method == 'PROPFIND' and request.headers.get('Depth') == '1' and path.startswith('Audit-'):
            # A bounded series of successful responses leaves time for ordinary Open
            # between listing batches and stays below the client's DAV read timeout.
            (TASK / 'audit-started').touch()
            await asyncio.sleep(3)
            response = await super().handle(request)
            if response.status == 207 and request.transport and not request.transport.is_closing():
                self.audit_replies.add(path)
                if not self.audit_replied_after_editor:
                    self.audit_replied_after_editor = any(
                        observed(event, 'editorAccepted') for event in events_since(self.open_log_baseline))
            return response
        if self.delay_audit and path == SELECTED_PATH:
            if request.method == 'PROPFIND' and request.headers.get('Depth') == '0':
                self.selected_read = True
            if request.method == 'GET':
                self.selected_download = True
        if request.method == 'GET':
            if path not in self.body:
                return web.Response(status=404)
            return web.Response(body=self.body[path], headers={'ETag': self.items[path]['etag']})
        return await super().handle(request)


def run(cloud):
    for directory in (PROFILE, PARENT):
        directory.mkdir(mode=0o700, exist_ok=True)
    profile = 'anj-test-reconnect-' + secrets.token_hex(8)
    origin = os.environ['ANJ_QA_ORIGIN']
    settings({'profileId': profile, 'desktopShortcut': 'skipped', 'server': origin})
    result = {
        'fixture': {
            'folders': sum(item['collection'] for item in cloud.items.values()),
            'files': len(cloud.body), 'fixture_bytes': sum(map(len, cloud.body.values())),
            'loopback': True, 'gateway': 'repo gateway + edge, synthetic Nextcloud DAV',
            'resident_expected_sha256': hashlib.sha256(RESIDENT).hexdigest(),
            'selected_expected_sha256': hashlib.sha256(SELECTED).hexdigest(),
            'disk_total_bytes': os.statvfs(TASK).f_blocks * os.statvfs(TASK).f_frsize,
        },
        'samples': [],
    }

    def write_result():
        RESULT.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')

    def pairing_recorded():
        with sqlite3.connect(f'{DATABASE.as_uri()}?mode=ro', uri=True, timeout=1) as db:
            recording = dict(db.execute("SELECT key,value FROM settings WHERE key IN "
                                        "('certificate','accountUid','accountOrigin')"))
        return (bool(recording.get('certificate')) and recording.get('accountUid') == 'alice'
                and recording.get('accountOrigin') == origin)

    def ui_test(name, timeout, *, observe_open=False):
        command = ['xcodebuild', 'test-without-building', '-project', str(TASK / 'MacReconnectQA.xcodeproj'),
                   '-scheme', 'MacReconnectQA', '-destination', 'platform=macOS',
                   '-derivedDataPath', str(TASK / 'derived'), '-parallel-testing-enabled', 'NO',
                   '-only-testing:OpenTests/OpenTests/' + name]
        log = TASK / f'{name}.log'
        with log.open('wb') as stdout, subprocess.Popen(
                command, stdout=stdout, stderr=subprocess.STDOUT, start_new_session=True) as test:
            phase = 'test-failed'
            try:
                deadline = time.monotonic() + timeout
                while test.poll() is None and time.monotonic() < deadline:
                    if observe_open:
                        audit = open_timings(cloud.open_log_baseline)
                        if all(name in audit for name in OPEN_TIMES):
                            (TASK / 'open-telemetry-complete').touch()
                            break
                        if 'editorRefused' in audit or 'selectionRefused' in audit:
                            (TASK / 'open-telemetry-refused').touch()
                            break
                    elif pairing_recorded():
                        result['app_enrolled'] = True
                        (TASK / 'pair-enrollment-recorded').touch()
                        break
                    time.sleep(0.1)
                status = test.wait(max(0, deadline - time.monotonic()))
                if status:
                    raise subprocess.CalledProcessError(status, command)
                phase = 'passed'
            except subprocess.TimeoutExpired:
                phase = 'timed-out'
                os.killpg(test.pid, signal.SIGKILL)
                test.wait(5)
                raise
            finally:
                stage = 'open' if observe_open else 'pair'
                output = log.read_text(errors='replace')
                lines = re.findall(r'OpenTests\.swift:(\d+)(?::\d+)?: error', output)
                phases = set(re.findall(r'\bANJ_QA_PHASE ([a-z-]+)\b', output))
                result[f'{stage}_test_status'] = phase
                result[f'{stage}_test_source_lines'] = sorted({int(line) for line in lines})
                if observe_open:
                    open_phases = result['open_ui_phases']
                    open_phases.update({name: name in phases for name in OPEN_PHASES if name not in open_phases})
                    result['open_ui_phases']['audit-started'] = (TASK / 'audit-started').is_file()
                    result['open_elapsed_micros'] = open_timings(cloud.open_log_baseline)
                else:
                    result['pair_ui_phases'] = {name: name in phases for name in PAIR_PHASES}

    try:
        result['driver_stage'] = 'root-setup'
        result['root_setup'] = launch('root-setup', False)
        result['root_directory_created'] = ROOT.exists()
        write_result()
        checked(result['root_setup'])
        result['driver_stage'] = 'pair-test'
        ui_test('testNativePair', 100)
        result['driver_stage'] = 'pair-recording'
        result['app_enrolled'] = pairing_recorded()
        write_result()
        if not result['app_enrolled']:
            raise RuntimeError('The installed app did not create its own gateway identity')
        settings({'firstSync': 'done', 'retention': 'local'})
        with sqlite3.connect(DATABASE) as db:
            db.execute('INSERT OR REPLACE INTO entries(path,body) VALUES (?,?)',
                       (SELECTED_PATH, json.dumps({'path': SELECTED_PATH, 'kind': 'file', 'override': 'cloud',
                                                  'expectedPresent': False, 'status': 'queued', 'size': 0})))
        result['driver_stage'] = 'prime'
        result['prime'] = launch('prime', True)
        write_result()
        checked(result['prime'])
        result['prime_verified'] = fingerprint()
        write_result()
        if (result['prime_verified']['resident_sha256'] != result['fixture']['resident_expected_sha256']
                or not result['prime_verified']['resident_verified']
                or not result['prime_verified']['cloud_catalogued']
                or result['prime_verified']['cloud_status'] != 'cloud-only'
                or result['prime_verified']['cloud_present']):
            raise RuntimeError('Prime did not make a verified resident file and a cloud-only selection')
        result['driver_stage'] = 'five-starts'
        for number in range(1, 6):
            time.sleep(0.5)
            sample = launch(f'cold-{number}', True)
            sample['state_after_exit'] = fingerprint()
            result['samples'].append(sample)
            write_result()
            checked(sample)
            if sample['state_after_exit'] != result['prime_verified']:
                raise RuntimeError('The fixture changed during the matched launches')
        result['summary_ms_from_dart_entry'] = summary(result['samples'])
        result['summary_screen_window_poll_ms'] = {
            'median': statistics.median(sample['window']['elapsed_ms_at_poll'] for sample in result['samples']),
            'worst': max(sample['window']['elapsed_ms_at_poll'] for sample in result['samples']),
        }
        write_result()
        result['driver_stage'] = 'open-test'
        with sqlite3.connect(DATABASE) as db:
            db.execute("DELETE FROM settings WHERE key = 'davListingAnchorV1'")
        cloud.open_log_baseline = set((PROFILE / 'sync-timing').glob('*.jsonl'))
        cloud.start_audit()
        result['open_ui_phases'] = {}
        ui_test('testOpenCloudOnlyFileDuringAudit', 100, observe_open=True)
        with sqlite3.connect(DATABASE) as db:
            operations = [json.loads(data) for data, in db.execute('SELECT body FROM operations')]
        copy = next(op for op in operations if op.get('kind') == 'working' and op.get('path') == SELECTED_PATH)
        result['open_content_sha256'] = hashlib.sha256(Path(copy['staged']).read_bytes()).hexdigest()
        result['resident_after_open_sha256'] = fingerprint()['resident_sha256']
        write_result()
        if (result['open_content_sha256'] != result['fixture']['selected_expected_sha256']
                or result['resident_after_open_sha256'] != result['fixture']['resident_expected_sha256']):
            raise RuntimeError('The Open working copy or existing resident file differs from fixture bytes')
        result['driver_stage'] = 'complete'
    except Exception as error:
        failure_types = {
            subprocess.TimeoutExpired: 'process-timeout',
            subprocess.CalledProcessError: 'process-failed',
            RuntimeError: 'expected-state-missing',
            FileNotFoundError: 'required-file-missing',
            PermissionError: 'file-access-denied',
        }
        result['driver_failure'] = failure_types.get(type(error), 'other')
        raise
    finally:
        cloud.delay_audit = False
        try:
            result['owned_native_helpers_exited'] = settle_native_helpers()
            result['audit_folders_read'] = len(cloud.audit_replies)
            result['audit_folders_expected'] = sum(path.startswith('Audit-') for path in cloud.body)
            result['audit_replied_after_editor'] = cloud.audit_replied_after_editor
            result['selected_file_read'] = cloud.selected_read
            result['selected_file_downloaded'] = cloud.selected_download
        finally:
            statuses = {}
            for purpose in ('device-key', 'invitation'):
                check_args = ['-s', SERVICE, '-a', f'anj-cloud:{profile}:{purpose}', str(KEYCHAIN)]
                subprocess.run([SECURITY, 'delete-generic-password', *check_args], capture_output=True)
                statuses[purpose] = subprocess.run([SECURITY, 'find-generic-password', *check_args],
                                                     capture_output=True).returncode == 44  # errSecItemNotFound
            result['app_created_keychain_items_absent_after_cleanup'] = statuses
            write_result()


async def main():
    cloud = QualificationCloud()
    gateway_harness.HOST = '127.0.0.1'
    gateway_harness.FakeNextcloud = lambda: cloud
    harness = Harness(listener='tcp')
    key = ec.generate_private_key(ec.SECP256R1())
    server_leaf = harness.authority.leaf(key.public_key(), gateway_harness.HOST, usage=ExtendedKeyUsageOID.SERVER_AUTH,
                                         san=[x509.IPAddress(ipaddress.ip_address(gateway_harness.HOST))])
    harness.server_crt.write_text(pem(server_leaf))
    harness.server_key.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                     serialization.NoEncryption()))
    harness.server_key.chmod(0o600)
    await harness.start()
    try:
        os.environ['ANJ_QA_ORIGIN'] = f'https://127.0.0.1:{harness.port}'
        harness.gateway.origin = os.environ['ANJ_QA_ORIGIN']
        registry = harness.gateway.registry

        async def approve_fixture(pending):
            row = registry.begin(pending['pairing_id'], pending['fingerprint'])
            if not row.get('already_active'):
                csr = x509.load_pem_x509_csr(row['csr'].encode())
                leaf = harness.authority.leaf(csr.public_key(), row['device'])
                registry.activate(row['id'], pending['fingerprint'], 'token-alice', '1', pem(leaf),
                                  leaf.not_valid_after_utc.timestamp(), leaf_id(leaf))
            return True

        harness.gateway.approve_pinned = approve_fixture
        invitation = registry.invite('alice', 'write', ca_pin=harness.gateway.ca_pin)
        (TASK / 'synthetic-invitation').write_text(invitation['code'])
        await asyncio.to_thread(run, cloud)
    finally:
        await harness.stop()


if __name__ == '__main__':
    asyncio.run(main())
